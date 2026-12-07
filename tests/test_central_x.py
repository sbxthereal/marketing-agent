from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from pilot.central_x import x_publish, x_readiness
from pilot.core import PilotError


class CentralXTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.worker = SimpleNamespace(root=Path(self.temp.name),
            config={'console_x': {'enabled': True, 'username': 'MeDo', 'account_id': 'brand'}})
        self.task = {'task_type': 'publish', 'platform': 'x', 'delivery_mode': 'live',
                     'account_id': 'brand', 'destination': '@MeDo'}

    def test_credential_and_exact_identity_required(self):
        with patch('pilot.central_x._credential', return_value=''):
            self.assertEqual(x_readiness(self.worker), set())
        with patch('pilot.central_x._credential', return_value='test'), patch('pilot.central_x._request') as req:
            req.return_value = {'id': '456', 'username': 'another'}
            with self.assertRaisesRegex(PilotError, 'different identity'):
                x_publish(self.worker, self.task, 'A new feature.', self.fail)
            self.assertEqual(req.call_count, 1)

    def test_single_send_and_independent_author_confirmation(self):
        actions = []
        def request(token, route, payload=None):
            actions.append(route)
            return {'users/me': {'id':'456', 'username':'MeDo'}, 'tweets': {'id':'123'},
                    'tweets/123?tweet.fields=author_id': {'id':'123', 'author_id':'456'}}[route]
        with patch('pilot.central_x._credential', return_value='test'), patch('pilot.central_x._request', side_effect=request):
            link = x_publish(self.worker, self.task, 'An original post.', lambda: actions.append('authorized'))
        self.assertEqual(link, 'https://x.com/MeDo/status/123')
        self.assertEqual(actions, ['users/me','authorized','tweets','tweets/123?tweet.fields=author_id'])
