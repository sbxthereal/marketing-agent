import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pilot.core import PilotError
from pilot.reddit_egress import chrome_proxy_options


class DedicatedProxyTests(unittest.TestCase):
    def test_credential_applies_only_when_provisioned(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(chrome_proxy_options(root), {})
            (root / 'runtime').mkdir()
            (root / 'runtime/reddit-egress.dpapi').write_bytes(b'protected')
            proxy = dict(server='https://proxy.example:8893', username='test', password='test-only')
            with patch('pilot.central.protect_secret', return_value=json.dumps(proxy).encode()) as decrypt:
                self.assertEqual(chrome_proxy_options(root), {'proxy': proxy})
                decrypt.assert_called_once_with(b'protected', decrypt=True)
            proxy['server'] = 'http://proxy.example:8893'
            with patch('pilot.central.protect_secret', return_value=json.dumps(proxy).encode()):
                with self.assertRaises(PilotError):
                    chrome_proxy_options(root)
