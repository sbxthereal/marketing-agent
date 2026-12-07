"""Read archived Reddit and X posts from MeDo Radar, without visiting either platform."""
import datetime as dt
import json
import re
import time
import urllib.error
import urllib.request
from urllib.parse import urlencode, urlsplit, urlunsplit

from .core import PilotError
from .gateway import NoRedirect


ORIGIN = 'https://radar.dev.medo.dev'
SIGNALS = ('需求', '卡点')  # Radar's labels for user needs and blockers.
MAX_SOURCES = 4
MAX_BYTES = 4_000_000


def _get(path, params=None):
    url = ORIGIN + '/api/' + path
    if params:
        url += '?' + urlencode(params)
    request = urllib.request.Request(url, headers={
        'Accept': 'application/json', 'User-Agent': 'MeDo-Growth-Discovery/1.0',
    })
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=15) as response:
            data = response.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise PilotError(f'MeDo Radar {path} returned HTTP {exc.code}') from None
    except OSError:
        raise PilotError(f'MeDo Radar {path} was unreachable from the worker') from None
    if len(data) > MAX_BYTES:
        raise PilotError(f'MeDo Radar {path} exceeded the response size limit')
    try:
        value = json.loads(data)
    except (UnicodeError, ValueError, RecursionError):
        raise PilotError(f'MeDo Radar {path} returned invalid JSON') from None
    if not isinstance(value, dict):
        raise PilotError(f'MeDo Radar {path} returned an unexpected response')
    return value


def _publication(value):
    if not isinstance(value, str):
        return None
    try:
        published = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
        # Radar also serializes its ClickHouse UTC DateTime as 'YYYY-MM-DD HH:MM:SS'.
        if published.tzinfo is None:
            published = published.replace(tzinfo=dt.timezone.utc)
        return published.astimezone(dt.timezone.utc)
    except (ValueError, OverflowError):
        return None


def _source_health(source_id, states):
    state = states.get(source_id)
    state = state if isinstance(state, dict) else {}
    return {
        'health': str(state.get('health') or 'unknown')[:40],
        'last_ok_at': str(state.get('last_ok_at') or '')[:50],
        'last_item_at': str(state.get('last_item_at') or '')[:50],
    }


def _source_queries(platform, destination, strategy):
    sources = strategy.get('sources')
    if not isinstance(sources, list) or not isinstance(strategy.get('source_states'), dict):
        raise PilotError('MeDo Radar did not return its source catalog and health information')
    active = [source for source in sources if isinstance(source, dict) and source.get('enabled') is True
              and isinstance(source.get('id'), str) and isinstance(source.get('params'), dict)]
    if platform == 'reddit':
        community = destination.removeprefix('r/')
        if not re.fullmatch(r'[A-Za-z0-9_]{1,50}', community):
            raise PilotError('Choose a Reddit community such as r/nocode for Radar discovery')
        matching = [s['id'] for s in active if s.get('type') == 'reddit_subreddit'
                    and str(s['params'].get('subreddit', '')).casefold() == community.casefold()]
        if not matching:
            raise PilotError(f'MeDo Radar has no active Reddit community source for r/{community}')
        ids = sorted(set(matching))
        return [(sid, None) for sid in ids[:MAX_SOURCES]], len(ids) > MAX_SOURCES
    if platform == 'x':
        if destination in ('x', 'radar'):
            return [(None, signal) for signal in SIGNALS], False
        if any(s['id'] == destination and s.get('type') == 'x_search' for s in active):
            return [(destination, signal) for signal in SIGNALS], False
        raise PilotError('Choose radar or an enabled Radar X search source ID')
    raise PilotError('Radar discovery supports Reddit and X posts')


def _post(row, platform, community, published, health):
    ident, url = row.get('external_id'), row.get('url')
    if not isinstance(ident, str) or not isinstance(url, str) or len(url) > 2048:
        return None
    try:
        parts = urlsplit(url)
        if parts.scheme != 'https' or parts.username or parts.password or parts.port not in (None, 443):
            return None
    except ValueError:
        return None
    if platform == 'reddit':
        match = re.fullmatch(r'/r/([a-zA-Z0-9_]+)/comments/([a-z0-9]+)(?:/[\w%.-]+)?/?', parts.path)
        if (not match or parts.hostname not in ('reddit.com', 'www.reddit.com', 'old.reddit.com')
                or match[1].casefold() != community.casefold()
                or str(row.get('community','')).casefold() != community.casefold() or ident != 't3_' + match[2]):
            return None
        native_id = ident
        url = urlunsplit(('https', 'www.reddit.com', parts.path, '', ''))
    else:
        match = re.fullmatch(r'/(?:[a-zA-Z0-9_]+|i/web)/status/(\d{1,20})/?', parts.path)
        if (not match or parts.hostname not in ('x.com', 'www.x.com', 'twitter.com', 'www.twitter.com')
                or match[1] != ident):
            return None
        native_id = 'x:' + ident
        url = 'https://x.com/i/web/status/' + ident
    body = row.get('text')
    title = row.get('title')
    body = body.strip()[:10000] if isinstance(body, str) else ''
    title = title.strip()[:1000] if isinstance(title, str) else ''
    if not title:
        title = body[:180]
    if not title:
        return None
    useful = row.get('useful')
    return dict(id=native_id, platform=platform, platform_type=platform, kind='post',
                subreddit=community, url=url, title=title, body=body, author=str(row.get('author') or '')[:100],
                posted_at=published.isoformat(), discovery_source='MeDo Radar',
                radar_source_id=row['source_id'], radar_signal=str(row.get('signal_type') or '')[:60],
                radar_source_role=str(row.get('source_role') or '')[:40],
                radar_useful=bool(useful) if type(useful) in (int, bool) and useful in (0, 1) else None,
                radar_why_useful=str(row.get('why_useful') or '')[:600],
                radar_source_health=health['health'], radar_last_ok_at=health['last_ok_at'])


def fetch_radar(platform, destination, *, days=3, limit=80, now=None):
    """Return (native posts, scan metadata) for a bounded, overlapping lookback.

    Radar's published-time offset pages can move as the dataset changes. Every run
    re-reads the window, and the consumer upserts by the platform's stable post ID.
    A full page signals potentially incomplete coverage; this is not a change cursor.
    """
    if platform not in ('reddit', 'x') or not isinstance(destination, str) or not destination.strip():
        raise PilotError('Select a Reddit or X Radar discovery destination')
    if type(days) is not int or not 1 <= days <= 7 or type(limit) is not int or not 1 <= limit <= 200:
        raise PilotError('Radar lookback must be 1–7 days and the record limit 1–200')
    now = time.time() if now is None else now
    destination = destination.strip()
    community = destination.removeprefix('r/') if platform == 'reddit' else 'x'
    strategy = _get('strategy')
    queries, bounded = _source_queries(platform, destination, strategy)
    states = strategy['source_states']
    health = {sid: _source_health(sid, states) for sid, _ in queries if sid}
    stats = dict(received=0, duplicates=0, rejected=0, returned=0, bounded=bounded, sources=health)
    posts = {}
    # Split work between signals/sources so a high-volume source cannot consume the entire scan.
    base_limit, remainder = divmod(limit, len(queries))
    for index, (source_id, signal) in enumerate(queries):
        per_query = base_limit + (1 if index < remainder else 0)
        if per_query == 0:
            stats['bounded'] = True
            break
        params = dict(platform=platform, days=days, order='published_at', limit=per_query,
                      relevant_only='false', useful_only='false')
        if source_id:
            params['source_id'] = source_id
        if signal:
            params['signal_type'] = signal
        records = _get('mentions', params).get('items')
        if not isinstance(records, list) or len(records) > per_query:
            raise PilotError('MeDo Radar returned an invalid mentions page')
        stats['received'] += len(records)
        stats['bounded'] |= len(records) == per_query
        for row in records:
            if not isinstance(row, dict):
                stats['rejected'] += 1
                continue
            sid = row.get('source_id')
            published = _publication(row.get('published_at'))
            if (row.get('platform') != platform or not isinstance(sid, str) or not sid
                    or source_id and sid != source_id or signal and row.get('signal_type') != signal
                    or row.get('source_role') in ('official','promo') or not published
                    or not now-days*86400 <= published.timestamp() <= now+300):
                stats['rejected'] += 1
                continue
            if sid not in health:
                health[sid] = _source_health(sid, states)
            post = _post(row, platform, community, published, health[sid])
            if post is None:
                stats['rejected'] += 1
            elif post['id'] in posts:
                stats['duplicates'] += 1
            else:
                posts[post['id']] = post
    result = sorted(posts.values(), key=lambda p: (p['posted_at'], p['id']), reverse=True)
    stats['returned'] = len(result)
    return result, stats
