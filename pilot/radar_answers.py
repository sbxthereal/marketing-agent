"""Read the exact original question from a confirmed Windows Radar discovery receipt."""
import json
import re

from .console_discovery import radar_destinations
from .core import PilotError
from .radar_constraints import domain_budget_hold


def answers_enabled(config, platform):
    settings = config.get('radar_discovery') or {}
    return (settings.get('auto_answers') is True and settings.get('qualify') is True
            and platform in radar_destinations(config))


def radar_receipts(db, external_id):
    """Completed Radar evidence, including later catalog checks for the same original."""
    rows = db.execute("""SELECT payload FROM central_events WHERE delivered=1 AND action='event'
        AND id IN (SELECT task_id || ':completed' FROM central_discoveries WHERE external_id=?
                   UNION SELECT task_id || ':completed' FROM central_radar_reviews WHERE external_id=?)
        ORDER BY rowid DESC""", (external_id,external_id))
    for row in rows:
        receipt = json.loads(row[0])
        if receipt.get('discovery', {}).get('provider') == 'MeDo Radar':
            for item in receipt.get('results', []):
                if (item.get('external_id') == external_id and item.get('kind') == 'opportunity'
                        and item.get('source_provider') == 'MeDo Radar'):
                    yield item


def archived_question(worker, task):
    if task.get('delivery_mode') != 'draft' or task.get('task_type') != 'respond':
        raise PilotError('Archived Radar questions support private answers only')
    platform, url = task['platform'], task['destination']
    if not answers_enabled(worker.config, platform):
        raise PilotError('Radar answers are disabled for this platform')
    scopes = radar_destinations(worker.config)[platform]
    official = worker.config['radar_discovery'].get('api_version') == 'v1'
    if official:
        from .radar_intake import native_id_for_url
        native_id = native_id_for_url(platform,url)
        if not native_id:
            raise PilotError('This link is not a native Radar discussion permalink')
    elif platform == 'reddit':
        match = re.fullmatch(r'https://www\.reddit\.com/r/([A-Za-z0-9_]+)/comments/([a-z0-9]+)(?:/[\w%.~-]+)?/?', url)
        if not match or 'r/' + match[1].lower() not in scopes:
            raise PilotError('Radar answer requires an original question in a configured community')
        native_id = 't3_' + match[2]
    else:
        match = re.fullmatch(r'https://x\.com/i/web/status/([0-9]{1,20})', url)
        if not match:
            raise PilotError('Radar answer requires a canonical X post')
        native_id = 'x:' + match[1]
    external_id = platform + ':' + native_id
    with worker.store.db() as db:
        item = next((r for r in radar_receipts(db, external_id) if r.get('platform') == platform
                     and r.get('source_url') == url), None)
    if not item or item.get('relevance_score') != 80 or not item.get('product_match') or not item.get('problem'):
        raise PilotError('Windows has no confirmed, qualified Radar question for this permalink')
    title, body = item['source_title'], item['thread_text']
    if official:
        from .radar_intake import verify_radar_receipt
        scope = 'r/' + item['community'].lower() if platform == 'reddit' else platform
        if not ({'radar',scope,item['provider_source_id']} & scopes):
            raise PilotError('The question is outside the configured Radar sources')
        if item.get('radar_item_id'):
            current = verify_radar_receipt(worker.store.path, platform, native_id, item,
                                           days=worker.config['radar_discovery'].get('days', 3))
            if not current:
                raise PilotError('The archived source changed or was withdrawn after qualification')
            from .radar_evidence import author_passages
            passages = author_passages(current)
            if not any(' '.join(item['problem'].split()) in part for part in passages):
                raise PilotError('The qualified excerpt cannot be attributed to the author of this item')
            if not any(' '.join(title.split()) in part for part in passages):
                title = passages[0][:180]
            body = '\n\n'.join(author_passages({'body':body}))
    if platform == 'x' and not ({'x', 'radar', item['provider_source_id']} & scopes):
        raise PilotError('The original X source is outside the configured Radar scope')
    reason = domain_budget_hold(dict(title=title,body=body))
    if reason:
        raise PilotError(reason)
    return dict(id=native_id, platform=platform, platform_type=platform, kind='post', url=url,
                subreddit=item['community'], title=title, body=body,
                original_body=body, discussion=[], author=item.get('source_author',''),
                posted_at=item['source_published_at'], source_external_id=external_id,
                discovery_source='MeDo Radar')
