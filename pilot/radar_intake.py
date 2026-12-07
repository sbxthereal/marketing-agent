"""A worker-local cache of the official Radar v1 change feed for private discovery."""
import contextlib
import datetime as dt
import hashlib
import json
import re
import sqlite3
import time
import urllib.error
import urllib.request
from collections import Counter
from urllib.parse import quote, urlencode, urlsplit

from .core import PilotError
from .gateway import NoRedirect
from .radar import ORIGIN, SIGNALS, _post, _publication


PLATFORMS = ('reddit', 'x', 'hn', 'producthunt', 'dev', 'indiehackers')
_SOURCE = re.compile(r'[A-Za-z0-9_-]{1,200}')
_REQUEST = re.compile(
    r"\b(?:how (?:can|do|would|should) (?:i|we)|(?:i|we) (?:need|want|can't|cannot|struggle|struggled)|"
    r"(?:i'm|i am|we're|we are) (?:looking|trying|struggling)|looking for (?:a|an|help)|"
    r"can (?:someone|anyone) (?:help|recommend)|any (?:advice|tips|recommendations)|"
    r"what (?:should|can) (?:i|we) (?:use|do))\b", re.I)
_HN_QUESTION = re.compile(r"\b(?:how|what|which|where|why|can|could|should|does|is|has|anyone|any)\b[^?\n]{1,240}\?", re.I)
_HN_SIGNATURE = re.compile(r'^\s*(location|remote|willing to relocate|technologies|r[ée]sum[ée]|email)\s*:', re.I | re.M)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS radar_v1_cursor (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), cursor TEXT, bootstrap TEXT NOT NULL,
    has_more INTEGER NOT NULL DEFAULT 1, last_sync REAL);
CREATE TABLE IF NOT EXISTS radar_v1_source (
    source_id TEXT PRIMARY KEY, health TEXT NOT NULL, last_ok_at TEXT NOT NULL,
    last_item_at TEXT NOT NULL, enabled INTEGER, checked REAL NOT NULL);
CREATE TABLE IF NOT EXISTS radar_v1_item (
    radar_id TEXT PRIMARY KEY, labeled REAL NOT NULL, platform TEXT NOT NULL,
    native_id TEXT NOT NULL, source_id TEXT NOT NULL, community TEXT NOT NULL,
    eligible INTEGER NOT NULL, priority INTEGER NOT NULL, published REAL NOT NULL, post TEXT);
CREATE INDEX IF NOT EXISTS radar_v1_native ON radar_v1_item (platform,native_id,eligible,labeled DESC,radar_id DESC);
CREATE INDEX IF NOT EXISTS radar_v1_rank ON radar_v1_item (eligible,priority DESC,published DESC,radar_id DESC);
CREATE INDEX IF NOT EXISTS radar_v1_platform ON radar_v1_item (platform,eligible,priority DESC,published DESC,radar_id DESC);
CREATE INDEX IF NOT EXISTS radar_v1_community ON radar_v1_item (platform,community,eligible,priority DESC,published DESC,radar_id DESC);
CREATE INDEX IF NOT EXISTS radar_v1_source_rank ON radar_v1_item (platform,source_id,eligible,priority DESC,published DESC,radar_id DESC);
CREATE TABLE IF NOT EXISTS radar_v1_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS radar_v1_run (
    run_id INTEGER PRIMARY KEY, started REAL NOT NULL, finished REAL, status TEXT NOT NULL, stats TEXT NOT NULL);
"""


def _utc(stamp):
    return dt.datetime.fromtimestamp(stamp, dt.timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def _integer(value, minimum, maximum, name):
    if type(value) is not int or not minimum <= value <= maximum:
        raise PilotError(f'Radar {name} must be an integer between {minimum} and {maximum}')


class RadarHTTPError(PilotError):
    def __init__(self, path, status, code):
        super().__init__(f'MeDo Radar v1/{path} returned HTTP {status}')
        self.status, self.code = status, code


def _get(path, params=None):
    url = ORIGIN + '/v1/' + path
    if params:
        url += '?' + urlencode(params)
    req = urllib.request.Request(url, headers={'Accept': 'application/json', 'User-Agent': 'MeDo-Growth-Discovery/2.0'})
    try:
        with urllib.request.build_opener(NoRedirect()).open(req, timeout=20) as response:
            data = response.read(16_000_001)
    except urllib.error.HTTPError as exc:
        try:
            with exc:
                problem = json.loads(exc.read(4096))
        except (UnicodeError, ValueError, OSError, RecursionError):
            problem = {}
        raise RadarHTTPError(path, exc.code, problem.get('code') if isinstance(problem,dict) else None) from None
    except OSError:
        raise PilotError(f'MeDo Radar v1/{path} was unreachable') from None
    if len(data) > 16_000_000:
        raise PilotError(f'MeDo Radar v1/{path} exceeded its response size limit')
    try:
        result = json.loads(data)
    except (UnicodeError, ValueError, RecursionError):
        raise PilotError(f'MeDo Radar v1/{path} returned invalid JSON') from None
    if not isinstance(result, dict):
        raise PilotError(f'MeDo Radar v1/{path} returned an unexpected response')
    return result


@contextlib.contextmanager
def _db(db_path):
    with contextlib.closing(sqlite3.connect(db_path, timeout=15)) as db:
        db.row_factory = sqlite3.Row
        db.executescript(_SCHEMA)
        yield db


def _url_parts(url):
    if (not isinstance(url, str) or not 0 < len(url) <= 2048 or not url.isascii()
            or not url.isprintable() or re.search(r'[\\\s]', url)):
        return None
    try:
        parts = urlsplit(url)
        if parts.scheme == 'https' and parts.username is None and parts.password is None and parts.port in (None, 443):
            return parts
    except ValueError:
        pass
    return None


def _permalink(platform, url):
    parts = _url_parts(url)
    if not parts:
        return None
    host, path = parts.hostname, parts.path.removesuffix('/')
    if platform == 'reddit' and host in ('www.reddit.com', 'reddit.com', 'old.reddit.com'):
        match = re.fullmatch(r'/r/[A-Za-z0-9_]+/comments/([a-z0-9]+)(?:/[\w%.~-]+)?', path)
        if match and not re.search(r'%(?:2[fFeE]|5[cC]|25)|/\.{1,2}$', path, re.I):
            return 't3_' + match[1], 'https://www.reddit.com' + parts.path
    if platform == 'x' and host in ('x.com', 'www.x.com', 'twitter.com', 'www.twitter.com'):
        match = re.fullmatch(r'/(?:[A-Za-z0-9_]+|i/web)/status/([0-9]{1,20})', path)
        if match:
            return 'x:' + match[1], 'https://x.com/i/web/status/' + match[1]
    if platform == 'hn' and host == 'news.ycombinator.com' and parts.path == '/item':
        match = re.fullmatch(r'id=([1-9][0-9]{0,19})', parts.query)
        if match:
            return 'hn:' + match[1], 'https://news.ycombinator.com/item?id=' + match[1]
    if platform == 'producthunt' and host in ('producthunt.com', 'www.producthunt.com'):
        if re.fullmatch(r'/(?:posts|products|discussions)/[a-z0-9-]+|/p/[a-z0-9-]+/[a-z0-9-]+|/products/[a-z0-9-]+/launches/[a-z0-9-]+', path):
            return 'producthunt:' + path[1:], 'https://www.producthunt.com' + path
    if platform == 'dev' and host == 'dev.to':
        match = re.fullmatch(r'/([a-zA-Z0-9_-]+)/[a-zA-Z0-9_-]+', path)
        if not match or match[1].lower() in ('t', 'settings', 'search', 'organizations', 'api', 'tags', 'feed', 'admin', 'users', 'auth', 'listings', 'pod'):
            return None
        url = 'https://dev.to' + path
    elif platform == 'indiehackers' and host in ('indiehackers.com', 'www.indiehackers.com'):
        if not re.fullmatch(r'/post/[a-zA-Z0-9_-]+', path):
            return None
        url = 'https://www.indiehackers.com' + path
    else:
        return None
    return platform + ':' + hashlib.sha256(url.encode()).hexdigest()[:32], url


def native_id_for_url(platform, url):
    """Return the canonical worker post ID for a native permalink, or None."""
    native = _permalink(platform, url)
    return native[0] if native else None


def _string(row, key, maximum):
    value = row.get(key)
    return value.strip()[:maximum] if isinstance(value, str) else ''


def _native_post(row):
    platform = row['platform']
    ident = row['external_id']
    if platform == 'feed':
        parts = _url_parts(row.get('url'))
        if not parts:
            return None
        platform = {'dev.to': 'dev', 'producthunt.com': 'producthunt', 'www.producthunt.com': 'producthunt',
                    'indiehackers.com': 'indiehackers', 'www.indiehackers.com': 'indiehackers'}.get(parts.hostname)
    native = _permalink(platform, row.get('url'))
    published = _publication(row.get('published_at'))
    source = row.get('source_id')
    if not native or not published or not isinstance(source, str) or not _SOURCE.fullmatch(source):
        return None
    identity, url = native
    community = _string(row, 'community', 300) or platform
    if platform in ('reddit', 'x'):
        post = _post(dict(row, url=url, signal_type=row.get('signal'), source_role=row.get('role')), platform,
                     community if platform == 'reddit' else 'x', published, {'health':'unknown', 'last_ok_at':''})
        if not post:
            return None
    else:
        if platform == 'hn' and identity != 'hn:' + ident:
            return None
        if platform in ('dev', 'indiehackers') and native_id_for_url(platform, ident) != identity:
            return None
        if platform == 'producthunt' and (not re.fullmatch(r'tag:www\.producthunt\.com,2005:Post/[1-9][0-9]*', ident)
                                           and native_id_for_url(platform, ident) != identity):
            return None
        body = _string(row, 'text', 10000)
        heading = _string(row, 'title', 1000)
        title = heading or body[:180]
        if platform == 'hn':
            # Radar reuses a story headline on each of its comments. Its v1 item
            # has no story/comment discriminator or parent ID. Only words in the
            # item body can be attributed to the author at this native item URL.
            if not body or len(set(k.lower() for k in _HN_SIGNATURE.findall(body))) >= 2:
                return None
            title = heading if heading and heading in body else body[:180]
        if not title:
            return None
        post = dict(id=identity, platform=platform, platform_type=platform, kind='post', subreddit=community,
                    url=url, title=title, body=body, author=_string(row,'author',100), posted_at=published.isoformat(),
                    discovery_source='MeDo Radar', radar_source_id=source, radar_signal=_string(row,'signal',60),
                    radar_source_role=_string(row,'role',40), radar_useful=row['useful'],
                    radar_why_useful=_string(row,'why_useful',600))
        if platform == 'hn':
            post['radar_thread_title'] = heading
    post.update(radar_id=row['id'], radar_platform=row['platform'], radar_labeled_at=row['labeled_at'],
                radar_relevant=row.get('relevant') is True, radar_community=community,
                radar_topic=_string(row,'topic_phrase',300), radar_topic_id=_string(row,'topic_id',150),
                radar_track=_string(row,'track',60), radar_product=_string(row,'product',150),
                radar_lang=_string(row,'lang',32), radar_text_truncated=(
                    row.get('text_truncated') is True or (isinstance(row.get('text'), str) and len(row['text'].strip()) > 10000)))
    return post


def _candidate(row):
    post = _native_post(row) if row['useful'] else None
    if not post:
        return None
    asks = bool(_REQUEST.search(post['title'] + ' ' + post['body']))
    labeled_request = post['radar_signal'] in SIGNALS
    if post['platform'] == 'hn':
        asks = asks or bool(_HN_QUESTION.search(post['body']))
        if not asks:
            return None
    if (not (labeled_request or asks) or post['radar_source_role'] in ('media', 'official', 'promo')
            or post['author'].casefold() in ('', '[deleted]', 'automoderator')):
        return None
    post['radar_priority'] = 2 * int(labeled_request) + int(asks)
    return post


def _apply(db, row):
    # A structurally incomplete change cannot safely invalidate an older cached copy.
    if (not isinstance(row, dict) or not isinstance(row.get('platform'), str)
            or not isinstance(row.get('external_id'), str) or not row['external_id']
            or len(row['external_id']) > 4096 or row.get('id') != row['platform'] + ':' + row['external_id']
            or row.get('dataset') != 'product_intel' or type(row.get('useful')) is not bool):
        raise PilotError('MeDo Radar returned a change without a valid versioned identity')
    labeled = _publication(row.get('labeled_at'))
    if not labeled:
        raise PilotError('MeDo Radar returned a change without a label timestamp')
    rid, version = row['id'], labeled.timestamp()
    previous = db.execute('SELECT labeled,eligible FROM radar_v1_item WHERE radar_id=?', (rid,)).fetchone()
    if previous and previous['labeled'] >= version:
        return 'duplicates'
    post = _candidate(row)
    if post:
        published = _publication(post['posted_at']).timestamp()
        fields = (post['platform'], post['id'], post['radar_source_id'], post['subreddit'].lower(),
                  1, post['radar_priority'], published, json.dumps(post, ensure_ascii=False))
        status = 'stored'
    else:
        # Preserve the latest version even when the first observation is a withdrawal.
        # The watermark prevents an older replay from reviving a withdrawn question.
        if not previous and row['platform'] not in (*PLATFORMS, 'feed'):
            return 'rejected'
        fields = ('','','','',0,0,0,None)
        status = 'withdrawn' if previous and previous['eligible'] else 'rejected'
    db.execute('INSERT OR REPLACE INTO radar_v1_item VALUES (?,?,?,?,?,?,?,?,?,?)', (rid, version, *fields))
    return status


def _source_detail(row):
    kind = _string(row, 'type', 60)
    params = row.get('params') if isinstance(row.get('params'), dict) else {}
    platform = {'reddit_subreddit':'reddit', 'reddit_keyword':'reddit', 'hn_query':'hn', 'producthunt':'producthunt',
                'x_search':'x', 'x_account':'x', 'indiehackers':'indiehackers', 'dev':'dev'}.get(kind)
    feed_url = ''
    if kind == 'feed':
        parts = _url_parts(params.get('url'))
        if parts:
            platform = {'dev.to':'dev', 'producthunt.com':'producthunt', 'www.producthunt.com':'producthunt',
                        'indiehackers.com':'indiehackers', 'www.indiehackers.com':'indiehackers'}.get(parts.hostname)
            if platform:
                feed_url = 'https://' + parts.hostname + parts.path
                if platform == 'producthunt' and re.fullmatch(r'category=[a-z0-9-]+', parts.query):
                    feed_url += '?' + parts.query
    return dict(native_platform=platform, type=kind, name=_string(row,'name',250), feed_url=feed_url,
                subreddit=_string(params,'subreddit',50) if kind=='reddit_subreddit' else '')


def _sources(db, now):
    rows = _get('sources').get('data')
    if not isinstance(rows, list) or len(rows) > 10000:
        raise PilotError('MeDo Radar returned an invalid source catalog')
    records, details = [], {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get('id'), str) or not _SOURCE.fullmatch(row['id']):
            raise PilotError('MeDo Radar returned an invalid source ID')
        records.append((row['id'], _string(row,'health',40) or 'unknown', _string(row,'last_ok_at',50),
                        _string(row,'last_item_at',50), row['enabled'] if type(row.get('enabled')) is bool else None, now))
        details[row['id']] = _source_detail(row)
    with db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute('SELECT 1 FROM radar_v1_source WHERE checked > ? LIMIT 1', (now,)).fetchone():
            return
        db.execute('DELETE FROM radar_v1_source')
        db.executemany('INSERT INTO radar_v1_source VALUES (?,?,?,?,?,?)', records)
        db.executemany('INSERT OR REPLACE INTO radar_v1_meta VALUES (?,?)',
                       [('source_details',json.dumps(details, ensure_ascii=False)),('catalog_checked_at',_utc(now))])


def _save_run(db, run_id, stats, status, finished=None):
    db.execute('UPDATE radar_v1_run SET stats=?,status=?,finished=? WHERE run_id=?',
               (json.dumps(stats, ensure_ascii=False), status, finished, run_id))


def sync_radar(db_path, *, days=3, page_size=200, max_pages=10, now=None, min_interval_seconds=60):
    """Apply up to max_pages of changes to this worker DB. Page and cursor commit together.

    The first call fixes the label-time bootstrap point. Subsequent calls resume the opaque
    cursor, including after a page failure. A caught-up worker can coalesce nearby polls.
    """
    _integer(days, 1, 365, 'bootstrap days')
    _integer(page_size, 1, 500, 'page size')
    _integer(max_pages, 1, 100, 'page cap')
    _integer(min_interval_seconds, 0, 86400, 'minimum sync interval')
    now = time.time() if now is None else now
    start_clock = time.monotonic()
    stats = dict(provider='MeDo Radar', pages=0, received=0, stored=0, withdrawn=0, rejected=0, duplicates=0,
                 resumed=False, bounded=False, has_more=True, throttled=False, last_sync_at=None, cursor_recoveries=0)
    with _db(db_path) as db:
        with db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('INSERT OR IGNORE INTO radar_v1_cursor(singleton,bootstrap) VALUES(1,?)', (_utc(now-days*86400),))
            state = db.execute('SELECT * FROM radar_v1_cursor').fetchone()
            cursor, since = state['cursor'], state['bootstrap']
            stats.update(resumed=bool(cursor), has_more=bool(state['has_more']),
                         last_sync_at=_utc(state['last_sync']) if state['last_sync'] is not None else None)
            if not state['has_more'] and state['last_sync'] is not None and 0 <= now-state['last_sync'] < min_interval_seconds:
                stats['throttled'] = True
                stats['source_health'] = dict(db.execute('SELECT health,count(*) FROM radar_v1_source GROUP BY health'))
                return stats
            run_id = db.execute("INSERT INTO radar_v1_run(started,status,stats) VALUES(?,'running',?)",
                                (now,json.dumps(stats))).lastrowid
            db.execute('DELETE FROM radar_v1_run WHERE run_id < ? AND (finished IS NOT NULL OR started < ?)',
                       (run_id-40,now-86400))
        try:
            try:
                _sources(db, now)
            except PilotError as error:
                stats['source_health_error'] = str(error)
            stats['source_health'] = dict(db.execute('SELECT health,count(*) FROM radar_v1_source GROUP BY health'))
            for _ in range(max_pages):
                params = {'useful':'false','full_text':'true','limit':page_size}
                params['cursor' if cursor else 'since'] = cursor or since
                try:
                    page = _get('items/changes', params)
                except RadarHTTPError as exc:
                    if not cursor or exc.status != 400 or exc.code != 'invalid_cursor':
                        raise
                    # Radar occasionally rejects an opaque token it generated for a
                    # long feed identifier. Replay from *before* the committed label
                    # time; native publication time cannot safely recover this feed.
                    high = db.execute("SELECT value FROM radar_v1_meta WHERE key='last_labeled_at'").fetchone()
                    params.pop('cursor')
                    params['since'] = _utc(_publication(high[0]).timestamp() - 1) if high else since
                    page = _get('items/changes', params)
                    if page.get('next_cursor') == cursor and page_size > 1:
                        params['limit'] = max(1, page_size // 2)
                        page = _get('items/changes', params)
                    stats['cursor_recoveries'] += 1
                rows, next_cursor, more = page.get('data'), page.get('next_cursor'), page.get('has_more')
                if (not isinstance(rows, list) or len(rows) > params['limit'] or not isinstance(next_cursor, str)
                        or not next_cursor or len(next_cursor) > 8192 or type(more) is not bool
                        or (more and not rows) or (rows and next_cursor == cursor)):
                    raise PilotError('MeDo Radar returned an invalid changes page or stalled cursor')
                with db:
                    db.execute('BEGIN IMMEDIATE')
                    current = db.execute('SELECT cursor FROM radar_v1_cursor').fetchone()[0]
                    if current != cursor:
                        # Another poll committed while our HTTPS request was in flight.
                        # Its checkpoint wins. A later poll can continue from there.
                        stats['superseded'] = True
                        break
                    counts = Counter(_apply(db,row) for row in rows)
                    if rows:
                        through = max(_publication(row['labeled_at']) for row in rows).isoformat(timespec='milliseconds')
                        db.execute("""INSERT INTO radar_v1_meta(key,value) VALUES('last_labeled_at',?)
                            ON CONFLICT(key) DO UPDATE SET value=MAX(value,excluded.value)""", (through,))
                    db.execute('UPDATE radar_v1_cursor SET cursor=?,has_more=?,last_sync=? WHERE singleton=1',
                               (next_cursor,more,now))
                    cursor = next_cursor
                    for key, count in counts.items():
                        stats[key] += count
                    stats.update(received=stats['received']+len(rows), pages=stats['pages']+1,
                                 has_more=more, last_sync_at=_utc(now), bounded=more)
                    _save_run(db,run_id,stats,'running')
                if not more:
                    break
            with db:
                state = db.execute('SELECT has_more,last_sync FROM radar_v1_cursor').fetchone()
                stats.update(has_more=bool(state['has_more']), bounded=bool(state['has_more']),
                             last_sync_at=_utc(state['last_sync']) if state['last_sync'] is not None else None)
                _save_run(db,run_id,stats,'completed',now + time.monotonic() - start_clock)
        except Exception as exc:
            with db:
                stats['error'] = str(exc) if isinstance(exc,PilotError) else type(exc).__name__
                _save_run(db,run_id,stats,'failed',now + time.monotonic() - start_clock)
            raise
        return stats


def _scope(platform, destination):
    if not destination or destination == 'radar' or destination == platform:
        return [], []
    if not isinstance(destination, str) or not platform:
        raise PilotError('Select a platform for a scoped Radar query')
    if platform == 'reddit' and not destination.startswith(('reddit_keyword-', 'reddit_subreddit-')):
        community = destination.removeprefix('r/').lower()
        if not re.fullmatch(r'[a-z0-9_]{1,50}', community):
            raise PilotError('Invalid Radar subreddit')
        return ['p.community=?'], [community]
    if not _SOURCE.fullmatch(destination):
        raise PilotError('Invalid Radar source ID')
    return ['p.source_id=?'], [destination]


def _rows(db, filters, params, limit):
    sql = """SELECT p.post,s.health,s.last_ok_at,s.last_item_at FROM radar_v1_item AS p
        LEFT JOIN radar_v1_source AS s ON s.source_id=p.source_id WHERE p.eligible=1 AND """
    sql += ' AND '.join(filters)
    # Two different Radar records can describe one native URL (e.g. a Product
    # Hunt launch in a feed and in the platform's own collection).
    scope = ' AND newer.source_id=p.source_id' if 'p.source_id=?' in filters else ''
    sql += """ AND NOT EXISTS (SELECT 1 FROM radar_v1_item AS newer
            WHERE newer.platform=p.platform AND newer.native_id=p.native_id AND newer.eligible=1
            AND (newer.labeled,newer.radar_id)>(p.labeled,p.radar_id)""" + scope + """)
        ORDER BY p.priority DESC,p.published DESC,p.radar_id DESC LIMIT ?"""
    result = []
    for row in db.execute(sql, [*params,limit]):
        post = json.loads(row['post'])
        post.update(radar_source_health=row['health'] or 'unknown', radar_last_ok_at=row['last_ok_at'] or '',
                    radar_last_item_at=row['last_item_at'] or '')
        result.append(post)
    return result


def query_radar(db_path, *, platform=None, destination=None, limit=200, days=30, now=None, after=None):
    """Read eligible original posts in priority order. Pass the last post as after for the next page.

    platform=None queries all supported platforms. 'radar' means all sources on the platform.
    A subreddit (r/name) or source ID narrows the search. Use a fixed now for a multi-page scan.
    """
    _integer(limit, 1, 1000, 'query limit')
    _integer(days, 1, 365, 'publication days')
    if platform is not None and platform not in PLATFORMS:
        raise PilotError('Unknown native Radar platform')
    now = time.time() if now is None else now
    filters, params = _scope(platform, destination)
    filters.append('p.published BETWEEN ? AND ?')
    params.extend([now-days*86400,now+300])
    if platform:
        filters.append('p.platform=?')
        params.append(platform)
    if after is not None:
        if not isinstance(after, dict) or type(after.get('radar_priority')) is not int or not isinstance(after.get('radar_id'),str):
            raise PilotError('Use the last Radar post as the local page cursor')
        published = _publication(after.get('posted_at'))
        if not published:
            raise PilotError('Local Radar page cursor has an invalid timestamp')
        filters.append('(p.priority,p.published,p.radar_id)<(?,?,?)')
        params.extend([after['radar_priority'],published.timestamp(),after['radar_id']])
    with _db(db_path) as db:
        return _rows(db, filters, params, limit)


def latest_radar_post(db_path, platform, native_id, *, days=30, now=None):
    """Recheck current eligibility and the original source evidence before using a receipt."""
    _integer(days, 1, 365, 'publication days')
    now = time.time() if now is None else now
    with _db(db_path) as db:
        rows = _rows(db, ['p.platform=?','p.native_id=?','p.published BETWEEN ? AND ?'],
                     [platform,native_id,now-days*86400,now+300],1)
        return rows[0] if rows else None


def verify_radar_receipt(db_path, platform, native_id, receipt, *, days=30, now=None):
    """Verify a qualified private-draft receipt against its exact current official API record.

    Return None when the record was withdrawn, changed, or cannot be linked to this worker's
    stored original. Transport and invalid upstream responses raise PilotError for a retry.
    """
    _integer(days, 1, 365, 'publication days')
    now = time.time() if now is None else now
    rid = receipt.get('radar_item_id')
    if not isinstance(rid,str) or not native_id or native_id_for_url(platform, receipt.get('source_url')) != native_id:
        return None
    provider, separator, external = rid.partition(':')
    if not separator or provider not in (*PLATFORMS,'feed') or not external or len(external)>4096:
        return None
    with _db(db_path) as db:
        if not db.execute('SELECT 1 FROM radar_v1_item WHERE radar_id=? AND platform=? AND native_id=? AND eligible=1',
                          (rid,platform,native_id)).fetchone():
            return None
        try:
            row = _get('items/' + provider + '/' + quote(external,safe='')).get('data')
        except RadarHTTPError as exc:
            if exc.status == 404:
                return None
            raise
        if not isinstance(row,dict) or row.get('id') != rid:
            raise PilotError('Radar did not return the requested original record')
        with db:
            db.execute('BEGIN IMMEDIATE')
            _apply(db,row)
            saved = db.execute('SELECT labeled,eligible FROM radar_v1_item WHERE radar_id=?',(rid,)).fetchone()
            post = _candidate(row)
            if not post or not saved or not saved['eligible'] or saved['labeled'] != _publication(row['labeled_at']).timestamp():
                return None
            if (platform,native_id) != (post['platform'],post['id']):
                return None
            fields = {'source_title':'title', 'thread_text':'body', 'source_author':'author', 'community':'subreddit',
                      'source_url':'url','provider_source_id':'radar_source_id'}
            if any(receipt.get(old) != post[new] for old,new in fields.items()):
                return None
            published = _publication(post['posted_at'])
            if published != _publication(receipt.get('source_published_at')) or not now-days*86400 <= published.timestamp() <= now+300:
                return None
            qualified_version = _publication(receipt.get('radar_labeled_at'))
            if not qualified_version or qualified_version > _publication(row['labeled_at']):
                return None
            source = db.execute('SELECT health,last_item_at,last_ok_at FROM radar_v1_source WHERE source_id=?',
                                (post['radar_source_id'],)).fetchone()
            post.update(radar_source_health=source['health'] if source else 'unknown',
                        radar_last_item_at=source['last_item_at'] if source else '',
                        radar_last_ok_at=source['last_ok_at'] if source else '')
            return post


def radar_status(db_path):
    """Return the committed label-time checkpoint, latest sync evidence, and collector health."""
    with _db(db_path) as db:
        db.execute('BEGIN')
        state = db.execute('SELECT * FROM radar_v1_cursor').fetchone()
        run = db.execute('SELECT * FROM radar_v1_run ORDER BY run_id DESC LIMIT 1').fetchone()
        meta = dict(db.execute('SELECT key,value FROM radar_v1_meta'))
        details = json.loads(meta.get('source_details','{}'))
        sources = {r['source_id']: dict(details.get(r['source_id'], {}), health=r['health'],
                                        last_ok_at=r['last_ok_at'], last_item_at=r['last_item_at'],
                                        enabled=bool(r['enabled']) if r['enabled'] is not None else None,
                                        checked_at=_utc(r['checked']))
                   for r in db.execute('SELECT * FROM radar_v1_source')}
        coverage = {}
        for platform in PLATFORMS:
            configured = {key:s for key,s in sources.items() if s.get('native_platform') == platform}
            enabled = [s for s in configured.values() if s['enabled']]
            coverage[platform] = dict(catalog_checked_at=meta.get('catalog_checked_at'), configured=len(configured),
                                      enabled=len(enabled), source_ids=sorted(configured),
                                      health=dict(Counter(s['health'] for s in enabled)),
                                      last_item_at=max((s['last_item_at'] for s in enabled if s['last_item_at']),default=None))
        eligible = dict(db.execute('SELECT platform,COUNT(DISTINCT native_id) FROM radar_v1_item WHERE eligible=1 GROUP BY platform'))
        latest = dict(json.loads(run['stats']), status=run['status'], run_id=run['run_id'],
                      started_at=_utc(run['started']), finished_at=_utc(run['finished']) if run['finished'] else None) if run else None
        checkpoint = dict(cursor=state['cursor'], since=state['bootstrap'], has_more=bool(state['has_more']),
                          last_sync_at=_utc(state['last_sync']) if state['last_sync'] is not None else None) if state else None
        if checkpoint:
            checkpoint['last_labeled_at'] = meta.get('last_labeled_at')
        return dict(checkpoint=checkpoint, latest_run=latest, by_platform=eligible, sources=sources, coverage=coverage)
