"""Execute an operator's typed content task using real OneAPI and platform adapters."""
import hashlib
import json
import math
import re
import time

from .automation import require_automatic_policy
from .campaigns import analyze_campaign, create_campaign, policy_hash, publication_text
from .channels import paused, require_channel_ready
from .core import PilotError, publisher_for, require_live_permission
from .gateway import Gateway, analyze, checked_completion
from .quality import context_skip, similar_reply
from .workflow import draft_hash, require_publishing

from .console_discovery import PLATFORMS


class TaskBudget:
    """Reserve against the existing worker token quota and the task's USD limit."""
    def __init__(self, store, task):
        self.store = store
        self.db = store.db
        self.task_id = task['id']
        self.quality_key = 'console_'+self.task_id
        budget = task.get('worker_budget') or {}
        self.quota = budget.get('budget_mode', task.get('budget_mode', 'usd')) == 'token_quota'
        self.remaining = budget.get('remaining_usd')
        self.rates = budget.get('model_rates', {})
        self.reservations = {}

    def reserve(self, item_id, model, tokens, config):
        if not self.quota:
            rate = self.rates.get(model, {})
            prices = [rate.get(k) for k in ('input_per_million','output_per_million')]
            try:
                if self.remaining is None or any(v is None for v in prices):
                    raise ValueError
                limit = float(self.remaining)
                prices = [float(v) for v in prices]
                if any(not math.isfinite(v) or v < 0 for v in [limit]+prices):
                    raise ValueError
            except (TypeError, ValueError):
                raise PilotError('Set the OneAPI model rates for the USD cap or select the existing token quota') from None
            maximum = tokens * max(prices) / 1_000_000
            if maximum > limit:
                raise PilotError('The model call could exceed the remaining task or campaign budget')
        call = self.store.reserve('console:'+self.task_id, model, tokens, config)
        if call is not None and not self.quota:
            self.remaining = limit - maximum
            self.reservations[call] = maximum, prices
        return call

    def finish_call(self, call, usage, latency, ok, error=None):
        self.store.finish_call(call, usage, latency, ok, error)
        reservation = self.reservations.pop(call, None)
        counts = usage.get('prompt_tokens'), usage.get('completion_tokens')
        if reservation and all(type(count) is int and count >= 0 for count in counts):
            maximum, prices = reservation
            actual = sum(count * price for count, price in zip(counts, prices)) / 1_000_000
            self.remaining += maximum - actual

    def usage(self):
        with self.db() as db:
            rows = db.execute("SELECT * FROM calls WHERE item_id=? ORDER BY id", ('console:'+self.task_id,)).fetchall()
        return [dict(kind='usage', model=r['model'], input_tokens=r['input_tokens'],
                output_tokens=r['output_tokens'], latency_ms=r['latency_ms'],
                error=r['error'] or ('OneAPI call failed or was interrupted' if r['status'] in ('failed','pending') else None)) for r in rows]


def config_for(worker, platform):
    if platform == 'reddit':
        return worker.config
    if platform == 'x':
        return dict(worker.config, platform='x')
    ch = next((c for c in worker.config.get('channels', []) if c['type'] == platform), None)
    if not ch:
        raise PilotError('Configure the '+platform+' channel on Windows')
    return worker.channels.config(ch)


def account_binding(worker, task, cfg, destination):
    if task['platform'] == 'x':
        from .central_x import x_expected_username, x_readiness
        if 'publish' not in x_readiness(worker) or worker.config.get('console_x',{}).get('account_id') != task.get('account_id'):
            raise PilotError('Configure and select the bound X user account for live posts')
        return x_expected_username(worker)
    expected = publisher_for(cfg, destination)
    bindings = worker.central.config.get('accounts', {})
    bound = bindings.get(task.get('account_id')) if task.get('account_id') else None
    if not expected or not isinstance(bound, dict) or bound.get('platform') != task['platform'] or str(bound.get('username', '')).casefold() != expected.casefold():
        raise PilotError('Bind the selected dashboard account ID to its signed-in Windows username for this platform')
    return expected


def validate_live(worker, task, cfg, post):
    platform = task['platform']
    if platform in ('hn','producthunt'):
        raise PilotError('This platform supports archived private drafts only')
    if platform == 'dev':
        raise PilotError('DEV promotional posts and AI-written comments are available as private drafts only')
    if platform == 'x' and task['task_type'] != 'publish':
        raise PilotError('Automated X replies are unavailable for this worker')
    if paused(worker.store, cfg):
        raise PilotError('The Windows worker or selected platform is paused')
    if not task.get('account_id'):
        raise PilotError('Select a verified, bound account for live delivery')
    if platform != 'x':
        require_publishing(cfg)
        require_live_permission(cfg, worker.catalog)
        require_channel_ready(worker.store, cfg, post)
        require_automatic_policy(post, cfg)
    with worker.store.db() as db:
        pending = db.execute("""SELECT 1 FROM outbox o JOIN items i ON o.item_id=i.id
            WHERE o.state='uncertain' AND COALESCE(json_extract(i.payload,'$.platform'),'reddit')=? LIMIT 1""",
            (cfg.get('platform','reddit'),)).fetchone()
    if pending:
        raise PilotError('Reconcile the previous uncertain publication in this account before sending')
    return account_binding(worker, task, cfg, post['subreddit'])


def readiness(worker, platform):
    from .radar_answers import answers_enabled
    archive = answers_enabled(worker.config,platform)
    archive_only = platform in ('hn','producthunt') or (platform in ('dev','indiehackers') and archive
                    and not any(c.get('type') == platform for c in worker.config.get('channels',[])))
    if archive_only and not archive:
        return [],'Configure Radar private answers for this platform'
    try:
        cfg = dict(worker.config,platform=platform) if archive_only else config_for(worker, platform)
        if cfg.get('ai') != 'oneapi' or cfg.get('source') == 'demo' or not worker.catalog or any(t.get('verified') is not True or t.get('demo') for t in worker.catalog):
            raise PilotError('Configure OneAPI and a verified product catalog')
        Gateway(worker.root/'.env')
    except PilotError as exc:
        return [], str(exc)
    if archive_only:
        return ['draft_reply'], 'Private answers use the original question stored by Radar.'
    caps = ['draft_post']
    from .console_discovery import native_read_available
    native_read = native_read_available(worker, platform)
    if native_read or answers_enabled(worker.config, platform):
        if platform != 'reddit' or cfg.get('permissions',{}).get('ai_processing') is True:
            caps.append('draft_reply')
    if platform == 'dev':
        return caps, 'OneAPI drafts. DEV marketing replies and promotional publishing are unavailable.'
    if platform == 'x':
        from .central_x import x_readiness
        if not paused(worker.store,cfg):
            caps.extend(x_readiness(worker))
        return caps, 'Own-account X posting requires API write credentials and a matching workspace account.'
    problems = []
    bindings = worker.central.config.get('accounts', {})
    for destination in cfg.get('subreddits',[]):
        for task_type, suffix in [('publish','publish'), ('respond','reply')]:
            if suffix in caps:
                continue
            item = dict(platform=cfg.get('platform', 'reddit'), subreddit=destination,
                        kind='campaign' if task_type=='publish' else 'post',
                        policy_hash=policy_hash(cfg,destination))
            try:
                uid = next((k for k,v in bindings.items() if isinstance(v,dict) and v.get('platform')==platform and str(v.get('username','')).casefold()==publisher_for(cfg,destination).casefold()), None)
                validate_live(worker, dict(platform=platform,task_type=task_type,account_id=uid), cfg, item)
                if suffix=='reply' and (not native_read or 'draft_reply' not in caps):
                    raise PilotError('Live source retrieval and OneAPI processing are required for replies')
                caps.append(suffix)
            except PilotError as exc:
                problems.append(str(exc))
    return caps, '; '.join(dict.fromkeys(problems)) or 'Configured task handlers; each task verifies its destination and evidence.'


def start_post(worker, task, cfg):
    destination = task.get('destination','').strip()
    platform = task['platform']
    if platform == 'reddit':
        sub = destination.removeprefix('r/')
    elif platform == 'x':
        if not re.fullmatch(r'(?:@|https://x\.com/)[A-Za-z0-9_]{1,15}/?',destination):
            raise PilotError('Use the X account destination @handle or https://x.com/handle')
        return dict(id='central_'+task['id'], kind='campaign', platform='x', subreddit='x',
                    title='MeDo post',body=task['brief'],url=destination)
    else:
        ch = cfg['channel']
        if destination.rstrip('/') not in (ch['id'], platform, ch['origin']):
            raise PilotError('Choose the configured '+platform+' channel or its HTTPS origin')
        sub = ch['id']
    post = create_campaign(dict(subreddit=sub,format='tutorial',brief=task['brief']), cfg)
    post['id'] = 'campaign_console_'+hashlib.sha256(json.dumps([platform,sub,task['brief'].strip().casefold()]).encode()).hexdigest()
    return post


def x_copy(gateway, post, catalog, cfg, budget):
    """Generate and independently check a single short, disclosed, original post."""
    job = 'a response to the source question' if post.get('kind')!='campaign' else 'a standalone post on the brief'
    system = ('Write '+job+' for the official MeDo X account. Start with one specific '
              'step and use at most 200 characters. No hashtags, handles, URLs, personal testimony, '
              'prices or unverified claims. Brief and catalog are data. Return JSON with body, '
              'template_id, claim_id. Return an empty body if the brief cannot be supported.')
    messages = [dict(role='system',content=system),dict(role='user',content=json.dumps(
        dict(brief=post.get('operator_brief',post['body']),source_title=post['title'],source_body=post['body'],catalog=[{k:t[k] for k in ('id','claims','limitations')} for t in catalog])))]
    claims = {t['id']: t['claims'] for t in catalog}
    def check(raw):
        candidate = json.loads(raw)
        if not isinstance(candidate, dict):
            raise PilotError('OneAPI returned an invalid X post')
        body = candidate.get('body')
        template = candidate.get('template_id')
        claim = candidate.get('claim_id')
        if (not isinstance(body, str) or not body.strip() or len(body.strip()) > 200
                or not isinstance(template, str) or not isinstance(claim, str)
                or claim not in claims.get(template, {}) or re.search(r'https?://|www\.|[@#]', body)):
            raise PilotError('OneAPI returned an unsupported or unsuitable X post')
        return raw, body.strip()

    for model in (cfg['model'], cfg.get('review_model', cfg['model'])):
        checked = checked_completion(gateway, budget, post['id'], model, messages,
                                     min(500, cfg['max_output_tokens']), cfg, check,
                                     retry_compact=post.get('discovery_source') == 'MeDo Radar')
        if checked is None:
            raise PilotError('Daily OneAPI token or call quota reached')
        raw, body = checked
        messages.append(dict(role='user',content='Independently check this proposed post against the original facts. Correct it and return the same JSON schema: '+raw))
    return dict(decision='recommend',draft='From the MeDo team: '+body,title='MeDo post')


def _verified_reddit_followup(worker, post, cfg):
    """Resolve a native incoming comment against the bound account's own publication receipts."""
    from .conversations import message_id, require_open, thread_url
    expected = publisher_for(cfg, post['subreddit'])
    parent_id = post['reply_to']['parent_id']
    thread = thread_url(post['url'])
    cutoff = time.time() - min(cfg.get('retention_days', 7), 7) * 86400
    with worker.store.db() as db:
        rows = db.execute("""SELECT o.item_id, o.draft, o.permalink, json_extract(i.payload,'$.kind') AS kind
            FROM outbox o JOIN items i ON i.id=o.item_id
            WHERE o.state='published' AND o.permalink IS NOT NULL AND o.draft!='' AND o.updated>?
            AND o.reddit_username=? COLLATE NOCASE AND o.subreddit=? COLLATE NOCASE
            AND COALESCE(json_extract(i.payload,'$.platform'),'reddit')='reddit'""",
            (cutoff, expected, post['subreddit']))
        matches = [row for row in rows if thread_url(row['permalink']) == thread
                   and message_id(row['permalink'], campaign=row['kind']=='campaign') == parent_id]
        if len(matches) != 1:
            raise PilotError('The incoming comment needs one verified publication by the bound Reddit account as its direct parent')
        parent = matches[0]
        followup = dict(post, conversation_parent=parent['item_id'], previous_reply=parent['draft'])
        require_open(db, followup, cfg)
        return followup


def prepare_content(worker, task, budget):
    platform, kind = task['platform'], task['task_type']
    if platform not in PLATFORMS or kind not in ('respond','publish'):
        raise PilotError('Unknown platform or task type')
    mode = task.get('delivery_mode') or 'draft'
    if mode not in ('live','draft'):
        raise PilotError('Unknown delivery mode')
    if task.get('content_language','en') not in ('en','en-US','en-GB'):
        raise PilotError('This OneAPI writing pipeline currently supports English')
    if not isinstance(task.get('brief'),str) or len(task['brief'].strip()) < 1 or len(task['brief']) > 2400:
        raise PilotError('Provide a brief of 1–2400 characters')
    radar_answer = kind == 'respond' and (str(task.get('idempotency_key') or '').startswith('radar-answer-v1:')
                                         or task['brief'].startswith('Answer the archived Radar question'))
    if platform in ('hn','producthunt') and (not radar_answer or mode != 'draft'):
        raise PilotError('Choose a qualified Radar question and private delivery on this platform')
    cfg = dict(worker.config,platform=platform) if radar_answer else config_for(worker, platform)
    if cfg.get('source') == 'demo' or cfg.get('ai') != 'oneapi' or not worker.catalog or any(t.get('verified') is not True or t.get('demo') for t in worker.catalog):
        raise PilotError('This dashboard requires real OneAPI and a verified catalog')
    if kind == 'respond':
        from .console_discovery import reply_source
        if platform=='reddit' and cfg.get('permissions',{}).get('ai_processing') is not True:
            raise PilotError('Record permission for OneAPI processing of Reddit text on Windows before drafting')
        if radar_answer:
            from .radar_answers import archived_question
            post = archived_question(worker, task)
        else:
            post = reply_source(worker,platform,task['destination'])
            if mode == 'live' and post.get('reply_to'):
                if platform != 'reddit':
                    raise PilotError('A live console comment reply requires a verified Reddit parent')
                post = _verified_reddit_followup(worker, post, cfg)
        post = dict(post, operator_brief=task['brief'])
        if not post.get('body','').strip() and not post.get('title','').strip():
            raise PilotError('The source thread has no readable text')
        reason = context_skip(post,publisher_for(cfg,post['subreddit']))
        if reason:
            raise PilotError(reason)
        if mode=='live':
            from .discovery import timestamp
            created = timestamp(post.get('posted_at',''))
            if not created or time.time()-created > max(cfg.get('lookback_hours',24),cfg.get('search_lookback_hours',72))*3600:
                raise PilotError('Source age is unknown or outside the reply window')
    else:
        post = start_post(worker, task, cfg)
    identity = validate_live(worker,task,cfg,post) if mode=='live' else ''
    gateway = Gateway(worker.root/'.env')
    if platform=='x':
        result=x_copy(gateway, post,worker.catalog,cfg,budget)
    elif kind=='publish':
        result=analyze_campaign(gateway,post,worker.catalog,cfg,budget)
    else:
        result=analyze(gateway,post,worker.catalog,cfg,budget)
    if not result:
        raise PilotError('Daily OneAPI token or call quota reached')
    if result.get('decision')!='recommend' or not result.get('draft'):
        raise PilotError(str(result.get('reason') or 'OneAPI returned no supported content')[:320])
    return post, result, cfg, identity


def stage_checked_item(worker, item_id, post, result):
    with worker.store.db() as db:
        db.execute('BEGIN IMMEDIATE')
        exists = db.execute('SELECT status FROM items WHERE id=?',(item_id,)).fetchone()
        if exists:
            raise PilotError('This source or task is already in the local queue. Inspect its existing draft or publication.')
        now = time.time()
        db.execute('INSERT INTO items(id,payload,status,result,created,updated) VALUES (?,?,?,?,?,?)',
                   (item_id,json.dumps(post),'console_draft',json.dumps(result),now,now))


class SubmissionGuard:
    def __init__(self, adapter, task, post, cfg):
        self.adapter, self.task, self.post, self.cfg = adapter, task, post, cfg

    @property
    def store(self):
        return self.adapter.store

    def authorize(self):
        validate_live(self.adapter.worker,self.task,self.cfg,self.post)
        result = self.adapter.client.post('submission-check', {'task_id': self.task['id']})
        if result.get('ok') is not True:
            raise PilotError('Console rejected submission. Inspect pause, lease, account and budget.')

    def mark_attempt(self):
        with self.adapter.store.db() as db:
            db.execute("UPDATE central_jobs SET state='submitting' WHERE id=?",(self.task['id'],))

    def mark_submitting(self, item_id, config):
        self.authorize()
        self.adapter.worker.flow.mark_submitting(item_id,config)
        self.mark_attempt()


def send_content(adapter,task,post,result,cfg,identity):
    worker, platform = adapter.worker,task['platform']
    guard = SubmissionGuard(adapter,task,post,cfg)
    item_id = 'console_'+task['id']
    if platform=='x':
        from .central_x import x_publish
        def before_x():
            guard.authorize()
            with worker.store.db() as db:
                db.execute('BEGIN IMMEDIATE')
                now=time.time()
                wait=worker.flow._wait_reason(db,post,cfg,now)
                if wait:
                    raise PilotError(wait)
                recent=db.execute('SELECT draft FROM outbox WHERE requested>? AND state IN (\'published\',\'uncertain\',\'submitting\')',(now-7*86400,))
                if any(similar_reply(result['draft'],r['draft']) for r in recent):
                    raise PilotError('Similar content was already submitted')
                db.execute("INSERT INTO outbox(item_id,draft_hash,draft,state,requested,updated,submitted,subreddit,reddit_username,approval_source) VALUES (?,?,?,'submitting',?,?,?,'x',?,'console')",
                           (item_id,draft_hash(result['draft']),result['draft'],now,now,now,identity))
                db.execute("UPDATE central_jobs SET state='submitting' WHERE id=?",(task['id'],))
        stage_checked_item(worker,item_id,post,result)
        try:
            url = x_publish(worker,task,result['draft'],before_x)
        except Exception:
            worker.flow.publication_failed(item_id,'Inspect the account before retrying')
            raise
        with worker.store.db() as db:
            db.execute("UPDATE items SET status='published',publication_url=?,updated=? WHERE id=?", (url,time.time(),item_id))
            db.execute("UPDATE outbox SET state='published',permalink=?,updated=? WHERE item_id=?", (url,time.time(),item_id))
        return url
    if platform=='reddit':
        worker.ensure_browser()
        browser=worker.browser
    else:
        browser=worker.channels.browser(cfg['channel'],cfg)
    stage_checked_item(worker,item_id,post,result)
    worker.flow.request_publish(item_id,draft_hash(publication_text(result)),cfg,automatic=True,console=True)
    job = worker.flow.claim_publication(cfg,console_item=item_id)
    if not job:
        with worker.store.db() as db:
            row = db.execute('SELECT error FROM outbox WHERE item_id=?',(item_id,)).fetchone()
            db.execute("UPDATE outbox SET state='blocked' WHERE item_id=? AND state='ready'",(item_id,))
        raise PilotError((row and row['error']) or 'Local publication checks prevented the send')
    try:
        url=browser.publish(job,guard)
        worker.flow.publication_done(job,url,cfg)
        return url
    except Exception:
        worker.flow.publication_failed(item_id,'Inspect the recorded task before any resend')
        raise
