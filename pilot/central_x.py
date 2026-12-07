"""Publish an original X post through the official user-context API."""
import json
import os
import re
import unicodedata
import urllib.error
import urllib.request

from .core import PilotError
from .gateway import read_env


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise PilotError('X API returned an unexpected redirect')


def _settings(worker):
    return worker.config.get('console_x', {})


def x_expected_username(worker):
    return str(_settings(worker).get('username', '')).strip().lstrip('@')


def _credential(worker):
    return os.getenv('MEDO_X_USER_ACCESS_TOKEN') or read_env(worker.root / '.env').get('MEDO_X_USER_ACCESS_TOKEN')


def x_readiness(worker):
    cfg = _settings(worker)
    if (cfg.get('enabled') is True and cfg.get('account_id')
            and re.fullmatch(r'[A-Za-z0-9_]{1,15}', x_expected_username(worker))
            and _credential(worker)):
        return {'publish'}
    return set()


def _request(token, route, payload=None):
    request = urllib.request.Request('https://api.x.com/2/' + route,
        data=None if payload is None else json.dumps(payload).encode('utf-8'),
        headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'})
    try:
        with urllib.request.build_opener(_NoRedirect()).open(request, timeout=15) as response:
            result = json.load(response)
    except urllib.error.HTTPError as error:
        raise PilotError(f'X API returned HTTP {error.code} for {request.get_method()}. Check the MeDo X account token, access tier and scopes.') from None
    except (OSError, ValueError):
        raise PilotError('X API response could not be verified') from None
    if not isinstance(result, dict) or not isinstance(result.get('data'), dict):
        raise PilotError('X API returned an incomplete response')
    return result['data']


def x_publish(worker, task, text, before_submit):
    if 'publish' not in x_readiness(worker):
        raise PilotError('Configure the dedicated MeDo X account and its user-context API token on Windows')
    name = x_expected_username(worker)
    if (task.get('task_type') != 'publish' or task.get('platform') != 'x'
            or task.get('delivery_mode') != 'live' or task.get('account_id') != _settings(worker)['account_id']):
        raise PilotError('Select the bound MeDo X account for an original post')
    destination = str(task.get('destination', '')).strip().rstrip('/').lower()
    if destination not in ('@' + name.lower(), 'https://x.com/' + name.lower()):
        raise PilotError('The destination must match the bound X account')
    if not isinstance(text, str) or not text.strip() or text.lstrip().startswith('@'):
        raise PilotError('An original X post needs a nonempty standalone message')
    text = unicodedata.normalize('NFC', text.strip())
    if re.search(r'(?<!\w)@\w+', text):
        raise PilotError('Original campaign posts cannot tag other X accounts')
    weighted = re.sub(r'https?://[^\s]+', 'x' * 23, text)
    if sum(1 if ord(ch) <= 0x10ff else 2 for ch in weighted) > 280:
        raise PilotError('Shorten the post to fit the X character limit')
    token = _credential(worker)
    identity = _request(token, 'users/me')
    if str(identity.get('username','')).lower() != name.lower() or not str(identity.get('id','')).isdigit():
        raise PilotError('X authorized a different identity than the bound MeDo account')
    before_submit()
    created = _request(token, 'tweets', {'text': text})
    post_id = str(created.get('id',''))
    if not re.fullmatch(r'[1-9][0-9]{0,19}', post_id):
        raise PilotError('X returned no verifiable post ID. Reconcile this attempt before retrying.')
    evidence = _request(token, 'tweets/' + post_id + '?tweet.fields=author_id')
    if str(evidence.get('id')) != post_id or str(evidence.get('author_id')) != str(identity['id']):
        raise PilotError('X created a post but its author could not be verified. Reconcile this attempt.')
    return 'https://x.com/' + name + '/status/' + post_id
