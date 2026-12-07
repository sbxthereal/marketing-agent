"""Live, single-page discovery for typed Growth Console tasks."""
from contextlib import contextmanager
import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.request
from urllib.parse import urlencode, urlsplit

from .browser import BrowserAttention
from .channels import source_url
from .core import PilotError, reddit_url, require_reddit_read, validate_post
from .gateway import NoRedirect, read_env


PLATFORMS = ('reddit', 'dev', 'x', 'indiehackers', 'hn', 'producthunt')
LIMIT = 5


def _channel(worker, platform):
    channel = next((ch for ch in worker.config.get('channels', []) if ch['id'] == platform and ch['type'] == platform), None)
    if not channel or not channel.get('enabled'):
        raise PilotError(f'Enable the {platform} channel on this Windows worker')
    policy = channel.get('policy', {})
    if platform == 'indiehackers' and not policy.get('site_exception'):
        raise PilotError('Indie Hackers requires a site-specific permission exception for browser automation')
    if not policy.get('collection') or not policy.get('reference'):
        raise PilotError(f'Collection is disabled for {platform} in the local channel settings')
    if not channel.get('feeds'):
        raise PilotError(f'Configure a discovery feed for {platform}')
    if platform == 'indiehackers':
        reviewed = policy.get('reviewed_at')
        if type(reviewed) not in (int, float) or not 0 <= time.time() - reviewed <= 30 * 86400:
            raise PilotError('Review the current Indie Hackers rules and record the exception before collection')
    return channel


def _x_token(worker):
    token = os.environ.get('MEDO_X_BEARER_TOKEN') or read_env(worker.root / '.env').get('MEDO_X_BEARER_TOKEN')
    if not token:
        raise PilotError('Configure an X API bearer token with recent-search access as MEDO_X_BEARER_TOKEN on Windows')
    return token


def _configured(worker, platform):
    if worker.config.get('source') != 'browser':
        raise PilotError('Choose the live Windows worker configuration')
    if platform == 'reddit':
        for community in worker.config['subreddits']:
            try:
                require_reddit_read(worker.config, community)
                return
            except PilotError:
                pass
        raise PilotError('Record Reddit commercial discovery permission for a configured subreddit')
    if platform == 'x':
        _x_token(worker)
    else:
        _channel(worker, platform)


def radar_destinations(config):
    """Explicit task destinations that read already-collected items from MeDo Radar."""
    opts = config.get('radar_discovery')
    if opts is None:
        return {}
    if not isinstance(opts, dict) or type(opts.get('enabled', False)) is not bool:
        raise PilotError('radar_discovery must have a boolean enabled setting')
    if not opts.get('enabled'):
        return {}
    destinations = opts.get('destinations')
    official = opts.get('api_version', 'legacy') == 'v1'
    if opts.get('api_version', 'legacy') not in ('legacy','v1'):
        raise PilotError('Unknown Radar API version')
    if not isinstance(destinations, dict) or not destinations or set(destinations) - (set(PLATFORMS) if official else {'reddit', 'x'}):
        raise PilotError('Choose supported Radar platforms for the configured API version')
    if type(opts.get('qualify', False)) is not bool:
        raise PilotError('radar_discovery.qualify must be true or false')
    if type(opts.get('auto_answers', False)) is not bool or (opts.get('auto_answers') and not opts.get('qualify')):
        raise PilotError('Radar auto_answers requires qualification and a boolean setting')
    for field, default, maximum in [('days', 3, 7), ('fetch_limit', 80, 200)]:
        value = opts.get(field, default)
        if type(value) is not int or not 1 <= value <= maximum:
            raise PilotError(f'radar_discovery.{field} must be between 1 and {maximum}')
    if official:
        value = opts.get('assess_per_task',12)
        if type(value) is not int or not 1 <= value <= 24:
            raise PilotError('Radar assess_per_task must be between 1 and 24')
    scopes = {}
    for platform, entries in destinations.items():
        if not isinstance(entries, list) or not 1 <= len(entries) <= 32:
            raise PilotError(f'Configure between 1 and 32 {platform} Radar destinations')
        pattern = r'(?:r/)?[a-z0-9_]{2,21}' if platform == 'reddit' else r'(?:radar|x|x_search-[a-z0-9_-]{1,60})'
        if official and platform == 'reddit':
            pattern = r'(?:radar|reddit_keyword-[a-z0-9_-]{1,60}|(?:r/)?[a-z0-9_]{2,21})'
        elif platform not in ('reddit','x'):
            pattern = 'radar'
        if any(not isinstance(name, str) or not re.fullmatch(pattern, name, re.I) for name in entries):
            raise PilotError(f'Invalid {platform} Radar destination')
        scopes[platform] = {_radar_scope(platform, name) for name in entries}
    return scopes


def _radar_scope(platform, destination):
    name = destination.strip().lower()
    if name == 'radar' or name.startswith('reddit_keyword-'):
        return name
    return 'r/' + name.removeprefix('r/') if platform == 'reddit' else name


def native_read_available(worker, platform):
    """A Radar discovery feed alone cannot read an exact native reply target."""
    try:
        _configured(worker, platform)
    except PilotError:
        return False
    return True


def discovery_readiness(worker):
    """Report local configuration only. An actual task verifies network and feed access."""
    result = {}
    radar = radar_destinations(worker.config) if worker.config.get('source') == 'browser' else {}
    for platform in PLATFORMS:
        if platform in radar:
            result[platform] = dict(state='configured',
                detail='MeDo Radar archive configured for ' + ', '.join(sorted(radar[platform])) +
                       '. Platform login and live reply access are checked separately.')
            continue
        try:
            _configured(worker, platform)
            result[platform] = dict(state='configured', detail='Read adapter configured; run discovery to check live access')
        except PilotError as error:
            result[platform] = dict(state='not_configured', detail=str(error))
    return result


def discovery_capabilities(worker):
    return [platform + ':read' for platform, status in discovery_readiness(worker).items() if status['state'] == 'configured']


def _get_json(url, platform, token=None):
    headers = {'User-Agent': 'MeDo-Growth-Console/1.0', 'Accept': 'application/json'}
    if token:
        headers['Authorization'] = 'Bearer ' + token
    opener = urllib.request.build_opener(NoRedirect())
    try:
        with opener.open(urllib.request.Request(url, headers=headers), timeout=15) as response:
            raw = response.read(2_000_001)
    except urllib.error.HTTPError as error:
        raise PilotError(f'{platform} API returned HTTP {error.code}; check service access and rate limits') from None
    except OSError:
        raise PilotError(f'{platform} API was unreachable from Windows; check the outbound route') from None
    if len(raw) > 2_000_000:
        raise PilotError(f'{platform} returned an oversized response')
    try:
        return json.loads(raw)
    except (UnicodeDecodeError, ValueError):
        raise PilotError(f'{platform} did not return an API response; check service access') from None


@contextmanager
def _reddit_reader(worker, community):
    require_reddit_read(worker.config, community)
    if worker.attention.current():
        raise PilotError('Resolve the existing browser alert in its original Windows profile')
    worker.ensure_browser(read_destination=community)
    reader = worker.browser
    if worker.config.get('browser_backend') in ('aliasmode', 'ixbrowser'):
        reader = reader._for_post({'subreddit': community}, read_only=True)
    try:
        yield reader
    except BrowserAttention as error:
        error.details.update(activity='console_read', community=community)
        raise


def _reddit(worker, destination):
    community = destination.removeprefix('r/')
    with _reddit_reader(worker, community) as reader:
        previous_config, previous_flow = reader.config, reader.workflow
        reader.config = dict(previous_config, subreddits=[community], max_feed_pages=1, search_queries=[],
                             discover_comments=False, browser_fallback=False)
        reader.workflow = None
        try:
            return [validate_post(post, reader.config) for post in reader.collect()]
        finally:
            reader.config, reader.workflow = previous_config, previous_flow


def _dev_post(row, channel, full=False):
    if not isinstance(row, dict) or not source_url(row.get('url', ''), channel):
        raise PilotError('DEV returned an article without a verified DEV permalink')
    url = row['url'].rstrip('/')
    title = row.get('title')
    if type(title) is not str or not title.strip():
        raise PilotError('DEV returned an article without a title')
    body = row.get('body_markdown' if full else 'description') or ''
    if type(body) is not str or (full and not body.strip()):
        raise PilotError('DEV article text unavailable; check its source permalink')
    ident = hashlib.sha256(url.encode()).hexdigest()[:32]
    post = dict(id='dev:'+ident, platform='dev', platform_type='dev', kind='post', subreddit='dev', url=url,
                title=title.strip()[:1000], body=body[:10000], posted_at=str(row.get('published_at') or '')[:50],
                author=str((row.get('user') or {}).get('username') or '')[:100], discovery_source='DEV articles API')
    return post


def _dev(worker, destination):
    channel = _channel(worker, 'dev')
    # The DEV API supports tags on /articles and a chronological global /articles/latest.
    tags = {}
    for feed in channel['feeds']:
        match = re.fullmatch(r'https://dev\.to/t/([a-zA-Z0-9_]+)(?:/latest)?/?', feed)
        if match:
            tags[match[1]] = match[1]
            tags[feed] = match[1]
    if destination in ('dev', 'latest'):
        url = 'https://dev.to/api/articles/latest?per_page=5'
    elif destination in tags:
        url = 'https://dev.to/api/articles?' + urlencode({'tag':tags[destination], 'per_page':LIMIT, 'state':'fresh'})
    else:
        raise PilotError('Choose dev for the latest articles or a tag from the configured DEV feeds')
    rows = _get_json(url, 'DEV')
    if not isinstance(rows, list):
        raise PilotError('DEV returned an unexpected articles response')
    return [_dev_post(row, channel) for row in rows[:LIMIT]]


def _x_post(row):
    if not isinstance(row, dict) or not re.fullmatch(r'[0-9]{1,20}', str(row.get('id', ''))):
        raise PilotError('X returned a post without an identifiable permalink')
    text = (row.get('note_tweet') or {}).get('text') or row.get('text')
    if type(text) is not str or not text.strip():
        raise PilotError('X returned an unreadable post')
    ident = str(row['id'])
    return dict(id='x:'+ident, platform='x', platform_type='x', kind='post', subreddit='x',
                url='https://x.com/i/web/status/'+ident, title=text.strip()[:180], body=text[:10000],
                posted_at=str(row.get('created_at') or '')[:50], author=str(row.get('author_id') or '')[:100],
                discovery_source='X API')


def _x(worker, destination):
    token = _x_token(worker)
    if len(destination) < 2 or len(destination) > 512 or '://' in destination or not destination.isprintable():
        raise PilotError('Enter a bounded X recent-search query in Destination')
    query = urlencode({'query':destination, 'max_results':10, 'tweet.fields':'author_id,created_at,note_tweet'})
    result = _get_json('https://api.x.com/2/tweets/search/recent?' + query, 'X', token)
    if not isinstance(result, dict) or not isinstance(result.get('meta', {}).get('result_count'), int) or result.get('errors'):
        raise PilotError('X returned an incomplete search response')
    rows = result.get('data', [])
    if not isinstance(rows,list) or len(rows) != result['meta']['result_count']:
        raise PilotError('X result count did not match the returned posts')
    return [_x_post(row) for row in rows]


def _indie(worker, destination):
    ch = _channel(worker, 'indiehackers')
    if worker.store.setting('channel.alert.indiehackers') or worker.store.setting('paused.indiehackers') == '1':
        raise PilotError('Resolve the Indie Hackers channel pause or browser alert in its Windows profile')
    if destination in (ch['id'], ch['origin'], ch['origin'] + '/'):
        feed = ch['feeds'][0]
    elif destination in ch['feeds']:
        feed = destination
    else:
        raise PilotError('Choose a locally configured Indie Hackers feed')
    cfg = worker.channels.config(ch)
    reader = worker.channels.browser(ch, cfg)
    original = reader.channel
    reader.channel = dict(original, feeds=[feed])
    try:
        return [validate_post(post, cfg) for post in reader.collect()]
    finally:
        reader.channel = original


def collect_discovery(worker, task, *, radar_report=None):
    if task.get('task_type') != 'discover' or task.get('account_id'):
        raise PilotError('Use an unassigned account for a public discovery task')
    platform = task.get('platform')
    read = {'reddit': _reddit, 'dev': _dev, 'indiehackers': _indie, 'x': _x}.get(platform)
    destination = task.get('destination')
    if not isinstance(destination, str) or not destination.strip():
        raise PilotError('Choose a discovery destination')
    if worker.config.get('source') != 'browser':
        raise PilotError('Discovery needs a live worker configuration')
    scope = _radar_scope(platform, destination)
    if scope in radar_destinations(worker.config).get(platform, set()):
        from .radar import fetch_radar
        opts = worker.config['radar_discovery']
        if opts.get('api_version') == 'v1':
            from .radar_intake import sync_radar, query_radar, radar_status
            path = worker.store.path
            try:
                sync = sync_radar(path, days=opts.get('days',3), page_size=500, max_pages=10)
            except PilotError as error:
                saved = radar_status(path)
                checkpoint = saved.get('checkpoint') or {}
                if not checkpoint.get('cursor'):
                    raise
                sync = dict(saved.get('latest_run') or {}, **checkpoint, sync_error=str(error)[:240])
            health = radar_status(path)
            # Page locally using the stable sort key so handled records cannot hide newer work.
            posts = []
            after = None
            snapshot_at = time.time()
            while True:
                page = query_radar(path, platform=platform, destination=scope, limit=200,
                                   days=opts.get('days',3), after=after, now=snapshot_at)
                posts.extend(page)
                if len(page) < 200:
                    break
                after = page[-1]
            if radar_report is not None:
                sources = health.get('sources', {})
                source_ids = {p['radar_source_id'] for p in posts}
                coverage = health.get('coverage', {}).get(platform, {})
                if scope in sources:
                    source_ids.add(scope)
                elif platform == 'reddit' and scope.startswith('r/'):
                    for key, source in sources.items():
                        subreddit = source.get('subreddit')
                        if isinstance(subreddit, str) and subreddit.lower().removeprefix('r/') == scope[2:]:
                            source_ids.add(key)
                radar_report.update(provider='MeDo Radar',api_version='v1',received=len(posts),
                    returned=len(posts),duplicates=0,rejected=0,bounded=bool(sync.get('has_more')),
                    has_more=bool(sync.get('has_more')),last_sync_at=sync.get('last_sync_at'),
                    sync_pages=sync.get('pages',0),sync_received=sync.get('received',0),
                    source_coverage={k:v for k,v in coverage.items() if k != 'source_ids'},
                    sources={k:{field:sources[k].get(field) for field in ('health','last_ok_at','last_item_at')}
                             for k in sorted(source_ids) if k in sources})
                if sync.get('sync_error'):
                    radar_report['sync_error'] = sync['sync_error']
                return posts,len(posts)
            return posts[:LIMIT],len(posts)
        posts, stats = fetch_radar(platform, scope, days=opts.get('days', 3), limit=opts.get('fetch_limit', 80))
        if radar_report is not None:
            # The console selects a bounded unseen batch before spending any model quota.
            radar_report.update(stats)
            radar_report['provider'] = 'MeDo Radar'
            return posts, len(posts)
        return posts[:LIMIT], len(posts)
    if not read:
        raise PilotError('Choose an enabled Radar destination for this platform')
    unique = {post['id']:post for post in read(worker, destination.strip())}
    return list(unique.values())[:LIMIT], len(unique)


def reply_source(worker, platform, url):
    """Read the exact submitted source. Only redirect-free canonical per-platform targets are accepted."""
    if not isinstance(url,str) or len(url) > 2048:
        raise PilotError('Provide a source permalink')
    parts = urlsplit(url)
    if parts.query or parts.fragment:
        raise PilotError('Use a direct post permalink without tracking parameters or fragments')
    if platform == 'reddit' and reddit_url(url, worker.config['subreddits']):
        path = re.fullmatch(r'/r/(\w+)/comments/([a-zA-Z0-9]+)(?:/([\w%-]+))?(?:/([a-zA-Z0-9]+))?/?', parts.path)
        if not path:
            raise PilotError('Provide a Reddit thread or comment permalink in a configured subreddit')
        community, thread_id, _, comment_id = path.groups()
        with _reddit_reader(worker, community) as reader:
            post = dict(id='t3_'+thread_id, kind='post', subreddit=community, url=url)
            if comment_id:
                from .conversations import target_post
                data = reader.read_thread(post)
                target = next((c for c in data['comments'] if c['id'] == 't1_'+comment_id), None)
                if not target:
                    raise PilotError('The selected Reddit comment is no longer visible')
                if data.get('closed'):
                    raise PilotError('This Reddit thread is locked or archived')
                post = target_post(dict(post, id=target['id']), data, target)
            else:
                post = reader.enrich(post)
                if post.get('closed'):
                    raise PilotError('This Reddit thread is locked or archived')
            return validate_post(post, worker.config)
    if platform == 'dev':
        ch = _channel(worker, 'dev')
        if source_url(url, ch):
            row = _get_json('https://dev.to/api/articles' + parts.path.rstrip('/'), 'DEV')
            post = _dev_post(row, ch, full=True)
            if post['url'] == url.rstrip('/'):
                return post
    if platform == 'indiehackers':
        ch = _channel(worker, platform)
        if worker.store.setting('paused.indiehackers') == '1' or worker.store.setting('channel.alert.indiehackers'):
            raise PilotError('Resolve the existing Indie Hackers browser alert or pause')
        if source_url(url, ch):
            cfg = worker.channels.config(ch)
            reader = worker.channels.browser(ch, cfg)
            key = hashlib.sha256(url.rstrip('/').encode()).hexdigest()[:32]
            post = reader.enrich(dict(id=platform+':'+key, kind='post', platform=platform, subreddit=platform, url=url))
            if reader.page.url.rstrip('/') != url.rstrip('/'):
                raise PilotError('Indie Hackers redirected the requested source thread')
            return validate_post(post, cfg)
    if platform == 'x' and parts.scheme == 'https' and parts.netloc == 'x.com':
        match = re.fullmatch(r'/(?:i/web|[A-Za-z0-9_]{1,15})/status/([0-9]{1,20})/?', parts.path)
        if match:
            result = _get_json('https://api.x.com/2/tweets/' + match[1] + '?tweet.fields=author_id,created_at,note_tweet', 'X', _x_token(worker))
            post = _x_post(result.get('data'))
            if post['id'] == 'x:' + match[1]:
                return post
    raise PilotError('The source permalink does not identify a readable post on the selected platform')
