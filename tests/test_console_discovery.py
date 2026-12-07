import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from pilot.console_discovery import collect_discovery, discovery_capabilities, reply_source
from pilot.core import PilotError, load_config, require_live_permission, require_reddit_read

ROOT = Path(__file__).resolve().parents[1]


class ConsoleDiscoveryTests(unittest.TestCase):
    def setUp(self):
        config = load_config(ROOT, 'config.browser.example.json')
        config['channels'] = json.loads((ROOT / 'channels.example.json').read_text())
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.worker = SimpleNamespace(config=config, root=Path(temp.name), store=Mock(), ensure_browser=Mock())
        self.worker.store.setting.return_value = ''

    def test_scope_of_reddit_read_grant(self):
        cfg = self.worker.config
        cfg['subreddits'].append('different')
        cfg['permissions']['console_read_grants'] = {'nocode': 'operator confirmed test scope'}
        require_reddit_read(cfg, 'NoCode')
        with self.assertRaises(PilotError):
            require_live_permission(cfg, [])
        with self.assertRaises(PilotError):
            require_reddit_read(cfg, 'different')

    @patch('pilot.console_discovery._get_json')
    def test_dev_uses_configured_feed_without_login(self, get):
        url = 'https://dev.to/author/question-123'
        get.return_value = [dict(url=url,title='Need help with a portal',description='What should I use?')]*2
        task = dict(task_type='discover',platform='dev',destination='help')
        posts, total = collect_discovery(self.worker, task)
        self.assertEqual(total, 1)
        self.assertEqual(posts[0]['url'], url)
        self.assertIn('tag=help', get.call_args.args[0])
        with self.assertRaises(PilotError):
            collect_discovery(self.worker, dict(task,destination='https://evil.test/feed'))
        get.assert_called_once()
        self.worker.ensure_browser.assert_not_called()

    @patch('pilot.console_discovery._get_json')
    def test_api_body_requires_same_permalink(self, get):
        url = 'https://dev.to/author/question-123'
        get.return_value = dict(url=url+'other',title='Different post',body_markdown='Some text.')
        with self.assertRaises(PilotError):
            reply_source(self.worker, 'dev', url)
        with self.assertRaises(PilotError):
            reply_source(self.worker, 'dev', 'https://company.internal/store')
        get.assert_called_once()

    @patch.dict('os.environ', {}, clear=True)
    def test_only_configured_platforms_can_claim_reads(self):
        self.assertEqual(discovery_capabilities(self.worker), ['dev:read'])
        self.worker.config['source'] = 'demo'
        self.assertEqual(discovery_capabilities(self.worker), [])

    def test_existing_indie_hackers_block_stops_before_opening_browser(self):
        with self.assertRaisesRegex(PilotError, 'site-specific'):
            collect_discovery(self.worker, dict(task_type='discover',platform='indiehackers',destination='indiehackers'))


if __name__ == '__main__':
    unittest.main()
