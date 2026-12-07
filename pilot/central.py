"""Authenticated outbound worker for Growth Console tasks."""
import ctypes
import hashlib
import json
import re
from difflib import SequenceMatcher
import uuid
import os
import random
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse

from .core import PilotError
from .central_content import PLATFORMS, TaskBudget, prepare_content, readiness, send_content
from .console_discovery import LIMIT, collect_discovery, discovery_capabilities, discovery_readiness
from .discovery import rank
from .radar_fit import qualify_radar
from .radar_evidence import author_passages, request_priority

VERSION = '0.3.0-radar-v1'


class CentralError(Exception):
    def __init__(self, code, status=0):
        super().__init__(code)
        self.status = status


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise CentralError('redirect_refused', code)


def protect_secret(value, decrypt=False):
    """Windows DPAPI, scoped to the interactive worker user. Never log plaintext."""
    if os.name != 'nt':
        raise RuntimeError('Pairing credentials require Windows DPAPI')
    from ctypes import wintypes
    class Blob(ctypes.Structure):
        _fields_ = [('size', wintypes.DWORD), ('data', ctypes.POINTER(ctypes.c_ubyte))]
    buffer = ctypes.create_string_buffer(value)
    source = Blob(len(value), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    target = Blob()
    crypt = ctypes.windll.crypt32
    function = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    function.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p,
                         ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    function.restype = wintypes.BOOL
    if not function(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)):
        raise RuntimeError('Windows credential protection failed')
    try:
        return ctypes.string_at(target.data, target.size)
    finally:
        ctypes.windll.kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        ctypes.windll.kernel32.LocalFree(target.data)


class Client:
    def __init__(self, config, token):
        self.base = config['url'].rstrip('/')
        parsed = urlparse(self.base)
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password
                or parsed.query or parsed.fragment or not parsed.path.endswith('/functions/v1/worker-api')):
            raise ValueError('Console endpoint must be an HTTPS worker-api URL')
        if not token.startswith('mdw_') or len(token) < 24:
            raise ValueError('Invalid pairing token format')
        self.headers = {'Authorization': 'Bearer ' + config['anon_key'],
                        'x-worker-token': token, 'Content-Type': 'application/json'}
        self.opener = urllib.request.build_opener(NoRedirect())

    def post(self, action, body):
        if action not in ('heartbeat', 'claim', 'event', 'attention', 'diagnostics', 'diagnostic', 'submission-check'):
            raise ValueError('Unsupported console action')
        request = urllib.request.Request(self.base + '/' + action,
            data=json.dumps(body).encode(), headers=self.headers, method='POST')
        try:
            with self.opener.open(request, timeout=15) as response:
                return json.loads(response.read(2_000_000))
        except urllib.error.HTTPError as error:
            # Do not expose response bodies, headers, proxy URLs or credentials.
            raise CentralError('console_http_' + str(error.code), error.code) from None
        except (OSError, ValueError):
            raise CentralError('console_connection_failed') from None


class Central:
    def __init__(self, worker, client, config=None):
        self.config = config or {}
        self.worker, self.store, self.client = worker, worker.store, client
        self.next_poll, self.failures = 0, 0
        with self.store.db() as db:
            db.executescript('''
              CREATE TABLE IF NOT EXISTS central_jobs (
                id TEXT PRIMARY KEY, state TEXT NOT NULL, created REAL NOT NULL);
              CREATE TABLE IF NOT EXISTS central_events (
                id TEXT PRIMARY KEY, action TEXT NOT NULL, payload TEXT NOT NULL,
                delivered INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL);
            ''')
            # Index historical native discoveries as well as Radar results on upgrade.
            db.execute('BEGIN IMMEDIATE')
            db.execute('''CREATE TABLE IF NOT EXISTS central_radar_reviews (
                external_id TEXT NOT NULL, catalog_version TEXT NOT NULL, task_id TEXT NOT NULL,
                PRIMARY KEY(external_id,catalog_version))''')
            db.execute('CREATE INDEX IF NOT EXISTS central_radar_reviews_task ON central_radar_reviews(task_id)')
            db.execute('''CREATE TABLE IF NOT EXISTS central_radar_retry (
                external_id TEXT PRIMARY KEY, attempts INTEGER NOT NULL, retry_at REAL NOT NULL, reason TEXT NOT NULL)''')
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='central_radar_texts'").fetchone():
                db.execute('''CREATE TABLE central_radar_texts (
                    external_id TEXT PRIMARY KEY, title TEXT NOT NULL, body TEXT NOT NULL, task_id TEXT NOT NULL)''')
                db.execute('CREATE INDEX central_radar_texts_title ON central_radar_texts(title)')
                db.execute('CREATE INDEX central_radar_texts_task ON central_radar_texts(task_id)')
                for row in db.execute("SELECT payload FROM central_events WHERE action='event' AND delivered>=0 AND id LIKE '%:completed'"):
                    receipt = json.loads(row['payload'])
                    if receipt.get('discovery',{}).get('provider') == 'MeDo Radar':
                        for item in receipt.get('results',[]):
                            if item.get('kind') == 'opportunity':
                                self._remember_radar_text(db,item['external_id'],item.get('source_title',''),
                                                          item.get('thread_text',''),receipt['task_id'])
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='central_discoveries'").fetchone():
                db.execute('CREATE TABLE central_discoveries (external_id TEXT PRIMARY KEY, task_id TEXT NOT NULL)')
                db.execute('CREATE INDEX central_discoveries_task ON central_discoveries(task_id)')
                db.execute('''INSERT OR IGNORE INTO central_discoveries
                    SELECT json_extract(item.value, '$.external_id'), json_extract(event.payload, '$.task_id')
                    FROM central_events AS event, json_each(event.payload, '$.results') AS item
                    WHERE event.delivered>=0 AND event.action='event' AND json_extract(event.payload, '$.event_type')='completed'
                    AND json_extract(item.value, '$.kind')='opportunity' AND json_extract(item.value, '$.external_id') IS NOT NULL
                    ORDER BY event.rowid''')
            interrupted = list(db.execute("SELECT id,state FROM central_jobs WHERE state IN ('running','submitting')"))
        for row in interrupted:
            with self.store.db() as db:
                has_outbox = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='outbox'").fetchone()
                attempt = db.execute('SELECT submitted FROM outbox WHERE item_id=?',('console_'+row['id'],)).fetchone() if has_outbox else None
            uncertain = row['state'] == 'submitting' or bool(attempt and attempt['submitted'])
            detail = 'Check the original account before any further send.' if uncertain else 'The task was not rerun.'
            self.finish(row['id'], 'uncertain' if uncertain else 'failed', 'Worker restarted. '+detail,
                        results=TaskBudget(self.store, {'id':row['id']}).usage())

    @classmethod
    def load(cls, worker):
        path = worker.root / 'central.json'
        if not path.exists():
            return None
        try:
            config = json.loads(path.read_text(encoding='utf-8-sig'))
            if config.get('enabled') is not True:
                return None
            secret = protect_secret((worker.root / 'runtime' / 'central-token.dpapi').read_bytes(), True).decode()
            return cls(worker, Client(config, secret), config)
        except Exception:
            worker.store.set_setting('central_status', 'Pairing configuration or Windows credential unavailable')
            return None

    def queue(self, key, action, payload, db=None):
        if db is None:
            with self.store.db() as connection:
                self.queue(key, action, payload, connection)
            return
        db.execute('INSERT OR IGNORE INTO central_events VALUES (?,?,?,0,?)',
                   (key, action, json.dumps(payload), time.time()))

    def event(self, ident, kind, message, **extra):
        key = ident + ':' + kind
        self.queue(key, 'event', dict(task_id=ident, event_type=kind,
                   idempotency_key=key, message=message, **extra))

    def finish(self, ident, kind, message, **extra):
        key = ident + ':' + kind
        payload = dict(task_id=ident, event_type=kind, idempotency_key=key,
                       message=message, output=message, **extra)
        # Result event and local completion must commit together.
        with self.store.db() as db:
            self.queue(key, 'event', payload, db)
            db.execute('UPDATE central_jobs SET state=? WHERE id=?', (kind, ident))
            if kind == 'completed':
                db.executemany('INSERT OR IGNORE INTO central_discoveries VALUES (?,?)',
                               ((item['external_id'], ident) for item in extra.get('results', [])
                                if item.get('kind') == 'opportunity'))
                db.executemany('DELETE FROM central_radar_retry WHERE external_id=?',
                               ((item['external_id'],) for item in extra.get('results',[]) if item.get('kind')=='opportunity'))
            else:
                db.execute('DELETE FROM central_discoveries WHERE task_id=?', (ident,))
                db.execute('DELETE FROM central_radar_reviews WHERE task_id=?', (ident,))
                db.execute('DELETE FROM central_radar_texts WHERE task_id=?',(ident,))

    def flush(self):
        with self.store.db() as db:
            rows = db.execute('SELECT * FROM central_events WHERE delivered=0 ORDER BY rowid LIMIT 25').fetchall()
        for row in rows:
            try:
                self.client.post(row['action'], json.loads(row['payload']))
            except CentralError as error:
                if error.status != 409:
                    raise
                # A closed/cancelled/expired task must not block later heartbeats.
                self.store.set_setting('central_warning', 'Console rejected stale task evidence; inspect task history')
                delivered = -1
            else:
                delivered = 1
            with self.store.db() as db:
                db.execute('UPDATE central_events SET delivered=? WHERE id=?', (delivered, row['id']))
                if delivered == -1 and row['action'] == 'event':
                    payload = json.loads(row['payload'])
                    if payload.get('event_type') == 'completed':
                        db.execute('DELETE FROM central_discoveries WHERE task_id=?', (payload['task_id'],))
                        db.execute('DELETE FROM central_radar_reviews WHERE task_id=?', (payload['task_id'],))
                        db.execute('DELETE FROM central_radar_texts WHERE task_id=?',(payload['task_id'],))

    def capabilities(self):
        caps = list(discovery_capabilities(self.worker))
        for platform in PLATFORMS:
            actions, _ = readiness(self.worker, platform)
            caps.extend(platform+':'+action for action in actions)
        return sorted(set(caps))

    def connectivity(self):
        status = discovery_readiness(self.worker)
        for key in PLATFORMS:
            actions, detail = readiness(self.worker, key)
            read = status.get(key, {}).get('detail', '')
            status[key] = dict(status.get(key, {}), detail=(read+' '+detail).strip(),
                               content_actions=actions)
        status['console'] = dict(state='verified', detail='Authenticated outbound HTTPS')
        return status

    def queue_attention(self, key, platform, kind, message, task_id=None):
        payload = dict(kind=kind, severity='blocking', platform=platform, instructions=message,
                       idempotency_key=key)
        if task_id is not None:
            payload['task_id'] = task_id
        self.queue(key, 'attention', payload)

    def sync_local_attention(self):
        current = self.worker.attention.current()
        if current and current.get('id'):
            self.report_browser_attention('reddit', current)
        for channel in self.worker.config.get('channels', []):
            if channel.get('type') not in ('dev','indiehackers'):
                continue
            channel_id = channel['id']
            marker = 'console.challenge.'+channel_id
            message = self.store.setting('channel.alert.'+channel_id)
            if not message.startswith('CAPTCHA/access check'):
                if self.store.setting(marker):
                    self.store.set_setting(marker, '')
                continue
            key = self.store.setting(marker) or uuid.uuid4().hex
            self.store.set_setting(marker,key)
            self.report_browser_attention(channel['type'],dict(id=key,kind='captcha',profile_label=channel_id))

    def report_browser_attention(self, platform, details, task_id=None):
        kind = {'captcha':'captcha','login':'auth_expired','account':'auth_expired'}.get(details.get('kind'),'network')
        label = str(details.get('profile_label') or platform)[:100]
        key = 'browser:'+platform+':'+str(details.get('id') or task_id)
        self.queue_attention(key,platform,kind,
            'Open the existing '+label+' profile on Windows via RDP. Resolve the access check there, then use Check and resume on Windows.',
            task_id)

    def tick(self):
        if time.monotonic() < self.next_poll:
            return
        try:
            heartbeat = self.client.post('heartbeat', dict(version=VERSION,
                capabilities=self.capabilities(), connectivity=self.connectivity()))
            self.sync_local_attention()
            self.flush()
            for run in self.client.post('diagnostics', {}).get('runs', []):
                results = self.connectivity()
                results['local_agent'] = {'state': 'verified', 'detail': 'Running in existing Windows worker; background pause preserved'}
                self.queue('diagnostic:' + run['id'], 'diagnostic',
                    dict(run_id=run['id'], results=results, connectivity=self.connectivity()))
            self.flush()
            if not heartbeat.get('global_pause', True):
                task = self.client.post('claim', {'lease_seconds': 900}).get('task')
                if task:
                    self.execute(task)
                    self.flush()
            self.failures = 0
            self.store.set_setting('central_status', 'Connected: Growth Console task adapter')
            self.store.set_setting('central_last_heartbeat', str(time.time()))
        except Exception as error:
            self.failures += 1
            detail = str(error) if isinstance(error, CentralError) else 'console_adapter_error'
            self.store.set_setting('central_status', detail)
        delay = min(300, 20 * 2 ** min(self.failures, 4)) + random.uniform(0, 3)
        self.next_poll = time.monotonic() + delay

    @staticmethod
    def _radar_text(title,body):
        return tuple(' '.join(re.findall(r'\w+',str(value).casefold()))[:2400] for value in (title,body))

    @classmethod
    def _remember_radar_text(cls,db,key,title,body,task_id):
        title,body = cls._radar_text(title,body)
        if len(title)>=12 and len(body)>=100:
            db.execute('INSERT OR IGNORE INTO central_radar_texts VALUES (?,?,?,?)',(key,title,body,task_id))

    @classmethod
    def _copied_question(cls,db,external_id,post):
        title,body = cls._radar_text(post['title'],post.get('body',''))
        if len(title)<12 or len(body)<100:
            return False
        for row in db.execute('SELECT body FROM central_radar_texts WHERE title=? AND external_id<>?',(title,external_id)):
            similarity=SequenceMatcher(None,body,row['body'])
            if similarity.real_quick_ratio()>=.96 and similarity.ratio()>=.96:
                return True
        return False

    def _reserve_radar_batch(self, task, posts, version, report=None):
        # Re-read overlapping Radar windows, then reserve unseen records before a model call.
        # A failed, interrupted or stale completion releases the reservations for a later scan.
        settings = self.worker.config['radar_discovery']
        official = settings.get('api_version') == 'v1'
        priorities = {p['id']:request_priority(author_passages(p)) for p in posts} if official else {}
        ranked = sorted(posts, key=lambda p: (priorities.get(p['id'], 0), rank(p)[0],
                                              p.get('radar_signal') in ('需求', '卡点'), p.get('posted_at', '')),
                        reverse=True)
        selected = []
        seen_count = copied = delayed = 0
        limit = settings.get('assess_per_task',12) if settings.get('api_version') == 'v1' else LIMIT
        # Keep sampling weak signals, while preserving the shared daily budget for
        # other platforms with actual requests. A one-off discovery can assess the full batch.
        sample_limit = (min(3, limit) if official and version and task.get('recurrence') == 'radar-hourly-v2'
                        else limit)
        sampled = 0
        now=time.time()
        with self.store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            for post in ranked:
                external_id = task['platform'] + ':' + post['id']
                previous = db.execute('SELECT task_id FROM central_discoveries WHERE external_id=?', (external_id,)).fetchone()
                recheck = False
                if previous and version and task.get('recurrence') in ('radar-6h-v1','radar-hourly-v2'):
                    from .radar_answers import radar_receipts
                    known = db.execute('SELECT 1 FROM central_radar_reviews WHERE external_id=? AND catalog_version=?',
                                       (external_id,version)).fetchone()
                    if not known:
                        history = list(radar_receipts(db, external_id))
                        recheck = bool(history) and all(item.get('relevance_score') == 0 for item in history)
                if previous and not recheck:
                    seen_count += 1
                elif db.execute('SELECT 1 FROM central_radar_retry WHERE external_id=? AND retry_at>?',(external_id,now)).fetchone():
                    delayed += 1
                elif settings.get('api_version') == 'v1' and self._copied_question(db,external_id,post):
                    copied += 1
                elif len(selected) < limit:
                    weak = official and priorities[post['id']] < 2
                    if weak and sampled >= sample_limit:
                        continue
                    if not previous:
                        db.execute('INSERT INTO central_discoveries VALUES (?,?)', (external_id, task['id']))
                    if version:
                        db.execute('INSERT INTO central_radar_reviews VALUES (?,?,?)', (external_id,version,task['id']))
                    self._remember_radar_text(db,external_id,post['title'],post.get('body',''),task['id'])
                    selected.append(dict(post,catalog_reassessment=recheck))
                    sampled += int(weak)
        if report is not None:
            report['duplicate_questions'] = copied
            report['pending_retry'] = delayed
            if official:
                report['direct_requests_selected'] = len(selected) - sampled
                report['other_candidates_sampled'] = sampled
        return selected, seen_count

    def _defer_radar(self,task,errors):
        with self.store.db() as db:
            for native_id,reason in errors.items():
                key=task['platform']+':'+native_id
                db.execute('DELETE FROM central_discoveries WHERE external_id=? AND task_id=?',(key,task['id']))
                db.execute('DELETE FROM central_radar_reviews WHERE external_id=? AND task_id=?',(key,task['id']))
                db.execute('DELETE FROM central_radar_texts WHERE external_id=? AND task_id=?',(key,task['id']))
                row=db.execute('SELECT attempts FROM central_radar_retry WHERE external_id=?',(key,)).fetchone()
                attempts=1+(row['attempts'] if row else 0)
                delay=min(21600,300 * (2**min(7,attempts-1)))
                db.execute('''INSERT INTO central_radar_retry VALUES (?,?,?,?) ON CONFLICT(external_id) DO UPDATE SET
                              attempts=excluded.attempts,retry_at=excluded.retry_at,reason=excluded.reason''',
                           (key,attempts,time.time()+delay,str(reason)[:240]))

    def discover(self, task, budget):
        report = {}
        posts, found = collect_discovery(self.worker, task, radar_report=report)
        fit = {}
        usage = []
        if report:
            version = (hashlib.sha256(json.dumps(self.worker.catalog, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
                       if self.worker.config['radar_discovery'].get('qualify') is True else '')
            posts, seen = self._reserve_radar_batch(task, posts, version, report)
            backlog=found-seen-report['duplicate_questions']-len(posts)
            report.update(previously_seen=seen, selected=len(posts), deferred=backlog,
                          reassessed=sum(p['catalog_reassessment'] for p in posts),catalog_version=version)
            errors={}
            fit = qualify_radar(self.worker, task, posts, budget, deferred=errors)
            if errors:
                self._defer_radar(task,errors)
                posts=[p for p in posts if p['id'] not in errors]
                report['defer_reasons']=dict.fromkeys((str(r)[:160] for r in errors.values()),True)
            report.update(model_deferred=len(errors),assessed=len(fit),pending_retry=report['pending_retry']+len(errors),
                          backlog=backlog+len(errors),deferred=backlog+len(errors),
                          fresh=sum(not p['catalog_reassessment'] for p in posts))
            usage = budget.usage()
        platform = task['platform']
        results = []
        for post in posts:
            opportunity = dict(kind='opportunity', external_id=platform+':'+post['id'],
                source_title=post['title'], platform=platform, community=post['subreddit'],
                source_url=post['url'], thread_text=post['body'], problem='', relevance_score=0,
                relevance_reason='Fetched candidate awaiting qualification.', product_match='', suggested_response='')
            if report:
                opportunity.update(source_provider='MeDo Radar', provider_source_id=post['radar_source_id'],
                                   source_published_at=post.get('posted_at'), source_health=post['radar_source_health'],
                                   source_author=post.get('author',''), catalog_reassessment=post['catalog_reassessment'])
                if post.get('radar_id'):
                    opportunity.update(radar_item_id=post['radar_id'],radar_labeled_at=post.get('radar_labeled_at'))
                opportunity.update(fit.get(post['id'], {}))
                if not opportunity['relevance_reason'].startswith('MeDo Radar'):
                    opportunity['relevance_reason'] = 'MeDo Radar. ' + opportunity['relevance_reason']
            results.append(opportunity)
        qualified = sum(item['relevance_score'] >= 60 for item in results)
        if report:
            report.update(qualified=qualified, model_calls=len(usage))
            message = (f'MeDo Radar returned {found} distinct records. {report["fresh"]} new, '
                       f'{report["assessed"]} assessed, {report["pending_retry"]} awaiting retry, '
                       f'{seen} previously seen, {report["deferred"]} deferred. '
                       f'{qualified} qualified, {len(usage)} model calls, 0 publications.')
            self.finish(task['id'], 'completed', message, results=results+usage, discovery=report)
        else:
            self.finish(task['id'], 'completed',
                f'Discovery fetched {found} distinct posts and returned {len(results)} candidates. '
                '0 qualified leads, 0 AI calls, 0 publications.', results=results)

    def execute(self, task):
        ident = str(task['id'])
        with self.store.db() as db:
            row = db.execute('SELECT state FROM central_jobs WHERE id=?', (ident,)).fetchone()
            if row:
                return  # including claimed-again jobs: never rerun after uncertainty
            db.execute('INSERT INTO central_jobs VALUES (?,\'running\',?)', (ident, time.time()))
        self.event(ident, 'started', 'Windows accepted the task.')
        try:
            self.flush()
            with self.store.db() as db:
                ack = db.execute('SELECT delivered FROM central_events WHERE id=?',(ident+':started',)).fetchone()
            if not ack or ack['delivered'] != 1:
                raise CentralError('task_start_rejected')
        except Exception:
            self.finish(ident, 'failed', 'Windows could not confirm the start. No work executed.')
            raise
        budget = TaskBudget(self.store, task)
        platform = task.get('platform','')
        try:
            if task.get('task_type')=='discover':
                self.discover(task, budget)
                return
            post, result, cfg, identity = prepare_content(self.worker,task,budget)
            live = task.get('delivery_mode') == 'live'
            content = dict(kind='content', external_id='console:'+ident,
                platform=platform, format='reply' if task['task_type']=='respond' else 'post',
                title=result.get('title') or post['title'], body=result['draft'], verified=False)
            if post.get('source_external_id') and task['task_type'] == 'respond':
                content.update(source_url=post['url'], source_external_id=post['source_external_id'],
                               source_provider=post['discovery_source'], title=post['title'])
                if not live and task.get('campaign_id'):
                    content['external_id']='radar-reply:'+task['campaign_id']+':'+post['source_external_id']
            if live:
                url = send_content(self,task,post,result,cfg,identity)
                content.update(verified=True,permalink=url)
                results = [content]
                if task['task_type'] == 'respond':
                    results.append(dict(kind='message', external_id=url,
                        platform=platform, direction='sent', subject=post['title'],
                        body=result['draft'], author_label=identity))
                self.event(ident,'action_executed','Verified publication on the bound account.',permalink=url)
                self.finish(ident,'completed','Published and verified: '+url,
                            results=results+budget.usage(),permalink=url)
            else:
                self.finish(ident,'completed','OneAPI draft saved to Content.',results=[content]+budget.usage())
        except Exception as error:
            from .browser import BrowserAttention
            if isinstance(error,BrowserAttention):
                details = error.details or {}
                if platform == 'reddit':
                    details = self.worker.attention.record(details,str(error))
                elif platform in ('dev','indiehackers'):
                    channel = next((c for c in self.worker.config.get('channels',[]) if c['type']==platform),None)
                    if channel:
                        self.worker.channels.alert(channel,str(error))
                        if details.get('kind') == 'captcha':
                            marker = 'console.challenge.'+channel['id']
                            key = self.store.setting(marker) or uuid.uuid4().hex
                            self.store.set_setting(marker,key)
                            details = dict(details,id=key)
                self.report_browser_attention(platform,details,ident)
            message = str(error)[:320] if isinstance(error,(PilotError,CentralError)) else 'Worker could not complete this task. Inspect the Windows agent.'
            with self.store.db() as db:
                state = db.execute('SELECT state FROM central_jobs WHERE id=?',(ident,)).fetchone()['state']
            uncertain = state=='submitting'
            if uncertain:
                self.queue_attention('attention:uncertain:'+ident, platform, 'publication_uncertain',
                    'Inspect the bound account and reconcile the submission before retrying.',ident)
            self.finish(ident,'uncertain' if uncertain else 'failed',message,blocker=message,results=budget.usage())
