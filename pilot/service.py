from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import signal
import threading
import time
from urllib.parse import unquote, urlparse

from .core import PilotError, Store, company_address, load_catalog, load_config, publisher_for, require_live_permission, validate_post
from .gateway import Gateway, analyze, fixture_result
from .workflow import Workflow, draft_hash, shortlist, require_publishing
from .discovery import scan_delay, timestamp
from .quality import context_skip, hold
from .platform_support import WorkerLock
from .attention import Attention
from .campaigns import analyze_campaign, create_campaign, is_campaign, publication_text, policy, require_post_policy
from .automation import Automation, automatic, require_checked
from .channels import Channels, paused


class Worker:
    def __init__(self, root, config, catalog, store):
        self.root, self.config, self.catalog, self.store = root, config, catalog, store
        if config.get('channels') and store.setting('channel.account.reddit'):
            config['publishing']['reddit_username'] = store.setting('channel.account.reddit')
            config['publishing']['enabled'] = True
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.browser = None
        self.gateway = None
        self.fixtures = json.loads((root / config['fixtures_file']).read_text(encoding='utf-8-sig')) if config['source'] == 'demo' else []
        self.flow = Workflow(store)
        self.flow.recover(isolate=bool(config.get('channels')))
        self.attention = Attention(store, 'reddit' if config.get('channels') else '')
        self.attention.recover()
        self.automation = Automation(store, self.flow, config, catalog)
        self.channels = Channels(root, config, catalog, store, self.flow)
        self.next_scan = 0
        self.idle_scans = 0
        from .central import Central
        self.central = Central.load(self)

    def ensure_browser(self, *, read_destination=None):
        if not self.browser:
            if self.config.get('browser_backend') in ('ixbrowser', 'aliasmode'):
                from .ixbrowser import ProfilePool
                self.browser = ProfilePool(self.root,self.config,self.catalog,self.flow, read_destination=read_destination)
            else:
                from .browser import BrowserReader
                self.browser = BrowserReader(self.root,self.config,self.catalog,self.flow, read_destination=read_destination)

    def publish_ready(self):
        if self.config['source'] != 'browser' or not self.config.get('publishing',{}).get('enabled'):
            return
        require_live_permission(self.config,self.catalog)
        job = self.flow.claim_publication(self.config)
        if not job:
            return
        try:
            self.ensure_browser()
            url = self.browser.publish(job,self.flow)
            self.flow.publication_done(job,url,self.config)
        except Exception as e:
            message = str(e) if isinstance(e,PilotError) else 'Browser publication failed; inspect the attempt before retrying'
            self.flow.publication_failed(job['item_id'],message)
            self.store.set_setting('message',message)
            from .browser import BrowserAttention
            if isinstance(e,BrowserAttention):
                self.attention.record(e.details, message)
            if isinstance(e,BrowserAttention) or any(x['item_id']==job['item_id'] and x['state']=='uncertain' for x in self.flow.outbox()):
                self.store.set_setting('paused.reddit' if self.config.get('channels') else 'paused','1')

    def cycle(self):
        self.reddit_controls()
        self.channels.tick()
        attention = self.attention.current()
        if attention and attention['state'] == 'checking':
            self.check_attention(attention)
            return
        profiles=self.config.get(self.config.get('browser_backend',''),{}).get('profiles',[])
        accounts=all(p.get('reddit_username') for p in profiles) if profiles else self.config.get('publishing',{}).get('reddit_username')
        if self.config.get('channels') and (not accounts or not self.config.get('publishing',{}).get('enabled')):
            # An unconfigured Reddit account must not pause unrelated channels.
            return
        self.automation.schedule()
        self.draft_campaigns()
        if attention:
            return
        from .browser import BrowserAttention
        try:
            self._cycle()
        except BrowserAttention as error:
            self.attention.record(error.details, str(error))

    def reddit_controls(self):
        action = self.store.setting('channel.command.reddit')
        if not action: return
        self.store.set_setting('channel.command.reddit','')
        try:
            if action == 'pause':
                self.attention.pause(); return
            if self.config.get('browser_backend') in ('aliasmode','ixbrowser'):
                raise PilotError('Use the assigned managed Reddit profile to sign in; its account binding stays in configuration')
            if not self.browser:
                from .browser import BrowserReader
                self.browser = BrowserReader(self.root,self.config,self.catalog,self.flow,login_only=True)
            if action == 'open':
                self.store.set_setting('paused.reddit','1')
                self.browser.page.goto('https://www.reddit.com/login/',wait_until='domcontentloaded')
                self.browser.page.bring_to_front(); return
            self.browser._guard()
            identity = self.browser._account()
            expected = self.config['publishing'].get('reddit_username','')
            if expected and identity.casefold() != expected.casefold():
                raise PilotError('Reddit account differs from its fixed binding')
            with self.store.db() as c:
                if self.attention._uncertain(c): raise PilotError('Reconcile the uncertain Reddit publication before resuming')
            self.store.set_setting('channel.account.reddit',identity)
            self.config['publishing'].update(reddit_username=identity,enabled=True)
            with self.store.db() as c:
                self.attention._write(c,None)
                self.attention._pause(c,'0')
            self.next_scan = 0
        except PilotError as error:
            self.attention.record(getattr(error,'details',{}),str(error))

    def draft_campaigns(self):
        # An explicitly queued team brief needs no Reddit access. A browser pause
        # blocks discovery/publication, while this separate queue may draft offline.
        if self.config['ai'] != 'oneapi' or self.stop.is_set():
            return
        for _ in range(self.config['max_items_per_cycle']):
            if self.stop.is_set():
                break
            post = self.store.claim(self.config['max_attempts'], kind='campaign')
            if not post:
                break
            try:
                if not self.gateway:
                    self.gateway = Gateway(self.root / '.env')
                catalog = shortlist(post,self.catalog)
                if post.get('planned_template_id'):
                    catalog = [t for t in self.catalog if t['id'] == post['planned_template_id']]
                result = analyze_campaign(self.gateway,post,catalog,self.config,self.store)
                if result is None:
                    self.store.defer_budget(post['id'])
                    break
                if result['decision']=='recommend' and self.flow.duplicate_draft(post['id'],result['draft']):
                    result=hold(result,'MeDo post repeats recent copy; choose a different useful angle')
                    result['title']=''
                self.store.complete(post['id'],result)
            except PilotError as error:
                # Keep errors on this brief; do not erase browser/CAPTCHA status.
                self.store.fail(post['id'],str(error),1)
                break

    def check_attention(self, attention):
        # Playwright is thread-affine. HTTP handlers only enqueue this check.
        try:
            if attention.get('activity') == 'console_read':
                from .core import require_reddit_read
                community = attention['community']
                require_reddit_read(self.config, community)
                self.ensure_browser(read_destination=community)
            else:
                require_live_permission(self.config, load_catalog(self.root, self.config))
                self.ensure_browser()
            self.browser.verify_attention(attention)
            if self.attention.finish(attention['id'], attention['check_id']):
                self.next_scan = 0
                self.idle_scans = 0
                self.wake.set()
        except Exception as error:
            message = str(error) if isinstance(error, PilotError) else 'Browser verification failed. Keep the original profile open and check again.'
            self.attention.finish(attention['id'], attention['check_id'], message)

    def _cycle(self):
        if paused(self.store,self.config):
            return
        self.store.expire(self.config['retention_days'])
        self.flow.expire(self.config['retention_days'])
        self.automation.queue_ready()
        self.publish_ready()
        if paused(self.store,self.config):
            return
        if self.config['source'] == 'demo':
            posts = self.fixtures
        else:
            require_live_permission(self.config, self.catalog)
            self.ensure_browser()
            from .conversations import watch
            watch(self.store,self.flow,self.browser,self.config)
            posts=[]
            if time.monotonic() >= self.next_scan:
                posts=self.browser.collect()
                self.idle_scans=0 if posts else self.idle_scans+1
                delay=scan_delay(self.config,self.idle_scans)
                self.next_scan=time.monotonic()+delay
                self.store.set_setting('next_scan_at',time.time()+delay)
        for post in posts:
            self.store.ingest(validate_post(post, self.config))
        if self.config['ai'] == 'oneapi' and not self.gateway:
            self.gateway = Gateway(self.root / '.env')
        for _ in range(self.config['max_items_per_cycle']):
            if self.stop.is_set() or paused(self.store,self.config):
                break
            post = self.store.claim(self.config['max_attempts'], kind='reply')
            if not post:
                break
            try:
                if self.config['ai'] == 'fixture':
                    result = fixture_result(post, self.catalog, self.fixtures)
                else:
                    if self.config['source'] == 'browser':
                        self.ensure_browser()
                        enriched = self.browser.enrich(post)
                        if enriched.pop('closed',False):
                            self.store.complete(post['id'],{'decision':'skip','reason':'Thread is locked or archived','template_id':'','evidence':'','claim_ids':[],'draft':''})
                            continue
                        post = validate_post(enriched,self.config)
                        self.flow.enrich(post)
                        skip=context_skip(post,self.config.get('publishing',{}).get('reddit_username',''))
                        for profile in self.config.get(self.config.get('browser_backend',''),{}).get('profiles',[]):
                            skip = skip or context_skip(post,profile['reddit_username'])
                        posted=timestamp(post.get('posted_at'))
                        if posted and time.time()-posted > max(self.config.get('lookback_hours',24),self.config.get('search_lookback_hours',72))*3600:
                            skip='Discussion is older than the discovery window'
                        if skip:
                            self.store.complete(post['id'],{'decision':'skip','reason':skip,'template_id':'','evidence':'','claim_ids':[],'draft':''})
                            continue
                    result = analyze(self.gateway, post, shortlist(post,self.catalog), self.config, self.store)
                if result is None:
                    self.store.defer_budget(post['id'])
                    self.store.set_setting('message', 'Daily model budget reached; new calls are paused until budget is available.')
                    break
                if result['decision']=='recommend' and self.flow.duplicate_draft(post['id'],result['draft']):
                    result=hold(result,'Draft is too similar to another recent reply; needs a more specific response')
                self.store.complete(post['id'], result)
                self.store.set_setting('gateway_failures', '0')
            except PilotError as e:
                from .browser import BrowserAttention
                if isinstance(e,BrowserAttention):
                    self.store.defer_attention(post['id'])
                    raise
                self.store.fail(post['id'], str(e), self.config['max_attempts'])
                if str(e).startswith('Gateway'):
                    failures = int(self.store.setting('gateway_failures', '0')) + 1
                    self.store.set_setting('gateway_failures', str(failures))
                    if str(e) in ('Gateway HTTP 401', 'Gateway HTTP 403', 'Gateway HTTP 429') or failures >= 3:
                        self.store.set_setting('paused.reddit' if self.config.get('channels') else 'paused', '1')
                        self.store.set_setting('message', 'Gateway access, quota, or repeated connection failure. Check connectivity and credentials before resuming.')
                        break
        self.store.set_setting('last_cycle', str(int(time.time())))
        self.automation.queue_ready()
        if automatic(self.config) and not paused(self.store,self.config):
            self.publish_ready()

    def run(self):
        failures = 0
        try:
            while not self.stop.is_set():
                try:
                    if self.central:
                        self.central.tick()
                    self.cycle()
                    failures = 0
                except PilotError as e:
                    self.store.set_setting('message', str(e))
                    from .browser import BrowserAttention
                    if isinstance(e,BrowserAttention) or str(e).startswith(('Live collection','Live browser','Select approved','Configure ONEAPI','Record the publishing','Browser publishing')):
                        self.store.set_setting('paused.reddit' if self.config.get('channels') else 'paused', '1')
                    else:
                        failures += 1
                        if self.browser:
                            try:
                                self.browser.close()
                            except Exception:
                                pass
                            self.browser = None
                except Exception:
                    failures += 1
                    self.store.set_setting('message', 'Transient browser/worker error; retrying with backoff.')
                    if self.browser:
                        try:
                            self.browser.close()
                        except Exception:
                            pass
                        self.browser = None
                if failures >= 5:
                    self.store.set_setting('paused.reddit' if self.config.get('channels') else 'paused','1')
                    self.store.set_setting('message','Repeated browser failure; inspect before resuming.')
                delay = min(900,30*2**failures) if failures else self.config['poll_seconds']
                if self.central:
                    delay = min(delay, 20)
                self.wake.wait(delay)
                self.wake.clear()
        finally:
            self.channels.close()
            if self.browser:
                self.browser.close()


def server_for(root, config, store, worker=None, *, read_only=False, bind_host='127.0.0.1'):
    if bind_host != '127.0.0.1' and (not read_only or not company_address(bind_host)):
        raise PilotError('Network access is only available on the private read-only dashboard')
    flow = Workflow(store)
    automation = Automation(store, flow, config, worker.catalog if isinstance(worker, Worker) else [])
    attention = Attention(store, 'reddit' if config.get('channels') else '')
    channels = worker.channels if isinstance(worker,Worker) else Channels(root,config,[],store,flow)
    token = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(24)
    port = config['port']
    hosts = {bind_host + ':' + str(port)}
    if bind_host == '127.0.0.1':
        hosts.add('localhost:' + str(port))
    origins = {'http://' + h for h in hosts}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            # No request bodies, queries, credentials or post text in server logs.
            pass

        def respond(self, status, data, content_type='application/json'):
            body = data.encode() if isinstance(data, str) else json.dumps(data).encode()
            self.send_response(status)
            self.send_header('Content-Type', content_type + '; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('X-Frame-Options', 'DENY')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('Content-Security-Policy', "default-src 'none'; script-src 'nonce-" + nonce + "'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
            self.end_headers()
            self.wfile.write(body)

        def host_ok(self):
            return self.headers.get('Host') in hosts and (not read_only or
                self.client_address[0] == '127.0.0.1' or company_address(self.client_address[0]))

        def do_GET(self):
            if not self.host_ok():
                return self.respond(403, {'error': 'Invalid host'})
            if self.path == '/':
                html = (root / 'pilot' / 'dashboard.html').read_text(encoding='utf-8-sig').replace('__TOKEN__', '' if read_only else token).replace('__NONCE__', nonce)
                return self.respond(200, html, 'text/html')
            if self.path == '/api/status':
                return self.respond(200, dict(store.summary(), browser_attention=attention.current(), read_only_dashboard=read_only, source=config['source'], ai=config['ai'], model=config['model'], poll_seconds=config['poll_seconds'], max_daily_calls=config['max_daily_calls'], max_daily_tokens=config['max_daily_tokens'], publishing=('automatic browser' if automatic(config) else 'reviewed browser') if config.get('publishing',{}).get('enabled') else 'disabled', automation=automation.status(), validation_snapshot=config.get('validation_snapshot',False), catalog=config['catalog_file'], efficiency=flow.metrics(), pacing=flow.pacing(config),next_scan_at=store.setting('next_scan_at')))
            if self.path == '/api/campaign-options':
                return self.respond(200, {'communities':[{'name':sub,'policy':policy(config,sub)} for sub in config['subreddits']], 'enabled':config['ai']=='oneapi'})
            if self.path == '/api/overview':
                from .insights import overview
                return self.respond(200, overview(store))
            if self.path == '/api/channels':
                return self.respond(200, {'channels':channels.status(), 'reddit_profiles':len(config.get(config.get('browser_backend',''),{}).get('profiles',[])) or 1,
                                          'allocation':'One account per platform. Add a forum only after choosing its destination and rules.'})
            if self.path == '/api/items':
                outbox = {r['item_id']:r for r in flow.outbox()}
                rows=[]
                for r in store.items():
                    platform = r['payload'].get('platform','reddit')
                    ch = next((x for x in config.get('channels',[]) if x['id']==platform),None)
                    item_config = channels.config(ch) if ch else config
                    blocker=''
                    if is_campaign(r['payload']):
                        try: require_post_policy(r['payload'],item_config)
                        except PilotError as error: blocker=str(error)
                    if automatic(config) and r['result'] and r['result']['decision']=='recommend' and r['status'] in ('review','approved'):
                        try:
                            with store.db() as c: require_checked(c,r['id'],r['payload'],r['result'],item_config)
                        except PilotError as error: blocker=str(error)
                    rows.append(dict(r,reply_account=publisher_for(item_config,r['payload']['subreddit']),draft_hash=draft_hash(publication_text(r['result'])) if r['result'] else '',publication=outbox.get(r['id']),publication_blocker=blocker))
                return self.respond(200, rows)
            return self.respond(404, {'error': 'Not found'})

        def do_POST(self):
            if read_only:
                return self.respond(403, {'error': 'Read-only company dashboard; use the local server session to make changes'})
            if not self.host_ok() or self.headers.get('Origin') not in origins or not secrets.compare_digest(self.headers.get('X-Pilot-Token', ''), token):
                return self.respond(403, {'error': 'Unauthorized local request'})
            if self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
                return self.respond(415, {'error': 'JSON required'})
            try:
                n = int(self.headers.get('Content-Length', '0'))
                if not 0 < n <= (16384 if self.path == '/api/campaigns' else 4096):
                    raise PilotError('Invalid body size')
                payload = json.loads(self.rfile.read(n))
                if not isinstance(payload, dict):
                    raise PilotError('Invalid JSON object')
                if self.path == '/api/channels/control':
                    if not worker: raise PilotError('Worker is unavailable')
                    channels.command(payload.get('channel'),payload.get('action'))
                elif self.path == '/api/control':
                    if payload.get('action') not in ('pause', 'resume'):
                        raise PilotError('Unknown action')
                    if payload['action'] == 'resume' and config['source'] == 'browser' and not config.get('channels'):
                        require_live_permission(config, load_catalog(root, config))
                    if config.get('channels'):
                        store.set_setting('paused','1' if payload['action']=='pause' else '0')
                    elif payload['action'] == 'pause':
                        attention.pause()
                    else:
                        attention.resume()
                    if payload['action'] == 'resume':
                        store.set_setting('gateway_failures', '0')
                    store.set_setting('message', 'Paused by operator' if payload['action'] == 'pause' else 'Resumes on the next scheduled cycle')
                elif self.path == '/api/attention/check':
                    if not worker:
                        raise PilotError('Worker is unavailable; no browser check was started')
                    attention.request_check(payload.get('id'))
                elif self.path == '/api/campaigns':
                    if config['ai'] != 'oneapi':
                        raise PilotError('MeDo post drafting requires OneAPI mode')
                    campaign=create_campaign(payload,config)
                    store.ingest(campaign)
                elif self.path.startswith('/api/review/'):
                    item_id = unquote(self.path[len('/api/review/'):])
                    store.review(item_id, payload.get('action'), payload.get('publication_url', ''), config['subreddits'])
                elif self.path.startswith('/api/publish/'):
                    require_live_permission(config,load_catalog(root,config))
                    flow.request_publish(unquote(self.path[len('/api/publish/'):]),payload.get('draft_hash'),config)
                elif self.path.startswith('/api/retry/'):
                    require_live_permission(config,load_catalog(root,config))
                    flow.retry_preflight(unquote(self.path[len('/api/retry/'):]),payload.get('draft_hash'),config)
                else:
                    return self.respond(404, {'error': 'Not found'})
                if worker:
                    worker.wake.set()
                return self.respond(200, {'ok': True})
            except (ValueError, PilotError, TypeError) as e:
                return self.respond(400, {'error': str(e) if isinstance(e, PilotError) else 'Invalid request'})

    return ThreadingHTTPServer((bind_host, port), Handler)


def serve(root):
    os.umask(0o077)
    root = Path(root).resolve()
    config = load_config(root)
    catalog = load_catalog(root, config)
    runtime = root / 'runtime'
    runtime.mkdir(exist_ok=True, mode=0o700)
    lock = WorkerLock(runtime / 'worker.lock')
    store = Store(runtime / 'pilot.sqlite3')
    worker = Worker(root, config, catalog, store)
    server = server_for(root, config, store, worker)
    network_server = None
    try:
        if config.get('network_dashboard_host'):
            network_server = server_for(root, config, store, read_only=True,
                                        bind_host=config['network_dashboard_host'])
    except Exception:
        server.server_close()
        lock.close()
        raise
    if network_server:
        threading.Thread(target=network_server.serve_forever, name='network-dashboard', daemon=True).start()
    thread = threading.Thread(target=worker.run, name='pilot-worker', daemon=True)
    thread.start()

    def shutdown(*_):
        worker.stop.set()
        worker.wake.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    if hasattr(signal,'SIGBREAK'):signal.signal(signal.SIGBREAK,shutdown)
    publishing=('automatic publication enabled' if automatic(config) else 'reviewed publication enabled') if config.get('publishing',{}).get('enabled') else 'publishing disabled'
    print('MeDo pilot ready: http://127.0.0.1:' + str(config['port']) + ' (' + config['source'] + '/' + config['ai'] + '; '+publishing+')', flush=True)
    if network_server:
        print('Company dashboard (read-only): http://' + config['network_dashboard_host'] + ':' + str(config['port']), flush=True)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        worker.stop.set()
        worker.wake.set()
        thread.join(timeout=70)
        server.server_close()
        if network_server:
            network_server.shutdown()
            network_server.server_close()
        lock.close()
