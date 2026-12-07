"""Proxy settings used only by the worker's dedicated Reddit Chrome profile."""
import json
from urllib.parse import urlsplit

from .core import PilotError


def chrome_proxy_options(root):
    protected = root / 'runtime' / 'reddit-egress.dpapi'
    if not protected.is_file():
        return {}
    from .central import protect_secret
    try:
        settings = json.loads(protect_secret(protected.read_bytes(), decrypt=True))
        address = urlsplit(settings['server'])
        if (address.scheme != 'https' or not address.hostname or not address.port or
                address.username or address.password or address.path not in ('', '/') or
                address.query or address.fragment):
            raise ValueError
        if not all(isinstance(settings[k], str) and settings[k].strip() for k in ('username', 'password')):
            raise ValueError
    except (OSError, RuntimeError, KeyError, TypeError, ValueError):
        raise PilotError('Configure the dedicated Reddit HTTPS proxy under the Windows worker account') from None
    return {'proxy': {k: settings[k] for k in ('server', 'username', 'password')}}
