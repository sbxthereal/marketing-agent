import copy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from pilot.central import Central, CentralError, Client, collect_discovery
from pilot.core import PilotError, Store, load_catalog, load_config

ROOT = Path(__file__).resolve().parents[1]


class CentralTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        config = load_config(ROOT, 'config.browser.example.json')
        config['permissions']['console_read_grants'] = {'nocode': 'Test-only browser grant'}
        self.worker = SimpleNamespace(root=Path(self.temp.name), config=config,
            catalog=load_catalog(ROOT, config), store=Store(Path(self.temp.name) / 'state.sqlite3'),
            attention=SimpleNamespace(current=lambda: None), ensure_browser=Mock())
        self.api = Mock()
        self.adapter = Central(self.worker, self.api)
        self.task = dict(id='task-1', task_type='discover', platform='reddit', destination='nocode')

    def test_outbox_retries_identical_payload_and_survives_restart(self):
        self.adapter.event('a', 'started', 'accepted')
        self.api.post.side_effect = CentralError('offline')
        with self.assertRaises(CentralError): self.adapter.flush()
        sent = copy.deepcopy(self.api.post.call_args.args)
        self.api.post.side_effect = None
        Central(self.worker, self.api).flush()
        self.assertEqual(sent, self.api.post.call_args.args)
        self.api.reset_mock()
        self.adapter.flush()
        self.api.post.assert_not_called()

    def test_interruption_reported_without_rerunning(self):
        with self.worker.store.db() as db:
            db.execute("INSERT INTO central_jobs VALUES ('task-1','running',0)")
        resumed = Central(self.worker, self.api)
        resumed.execute(self.task)
        self.worker.ensure_browser.assert_not_called()
        resumed.flush()
        self.assertEqual(self.api.post.call_args.args[1]['event_type'], 'failed')

    def test_unsupported_commands_never_touch_browser(self):
        for change in ({'task_type':'publish'}, {'platform':'unknown'},
                       {'destination':'https://evil.test'}, {'account_id':'someone'}):
            with self.assertRaises(PilotError): collect_discovery(self.worker, dict(self.task, **change))
        self.worker.ensure_browser.assert_not_called()

    def test_bounded_scan_restores_reader_and_never_enqueues(self):
        original = self.worker.config
        original['permissions']['ai_processing'] = False
        flow = object()
        self.worker.browser = SimpleNamespace(config=original, workflow=flow)
        post = dict(id='t3_abc', kind='post', subreddit='nocode', title='Question about client portals',
                    body='How can I build a client portal?', url='https://www.reddit.com/r/nocode/comments/abc/portal/')
        def collect():
            self.assertIsNone(self.worker.browser.workflow)
            self.assertFalse(self.worker.browser.config['browser_fallback'])
            self.assertEqual(self.worker.browser.config['max_feed_pages'], 1)
            return [post, post]
        self.worker.browser.collect = collect
        results, found = collect_discovery(self.worker, self.task)
        self.assertEqual(found, 1)
        self.assertEqual(len(results), 1)
        self.assertIs(self.worker.browser.config, original)
        self.assertIs(self.worker.browser.workflow, flow)
        self.assertEqual(self.worker.store.items(), [])

    def test_browser_failure_restores_state(self):
        reader = SimpleNamespace(config=self.worker.config, workflow='original', collect=Mock(side_effect=PilotError('blocked')))
        self.worker.browser = reader
        with self.assertRaisesRegex(PilotError, 'blocked'):
            collect_discovery(self.worker, self.task)
        self.assertIs(reader.config, self.worker.config)
        self.assertEqual(reader.workflow, 'original')

    def test_global_pause_does_not_claim(self):
        def api(action, body):
            return {'global_pause': True} if action == 'heartbeat' else {'runs': []}
        self.api.post.side_effect = api
        self.adapter.tick()
        self.assertNotIn('claim', [x.args[0] for x in self.api.post.call_args_list])

    def test_completion_saved_once_and_not_reexecuted(self):
        with patch('pilot.central.collect_discovery', return_value=([], 0)) as collect:
            self.adapter.execute(self.task)
            self.adapter.execute(self.task)
        collect.assert_called_once()
        self.adapter.flush()
        payload = self.api.post.call_args.args[1]
        self.assertEqual(payload['event_type'], 'completed')
        self.assertIn('0 publications', payload['output'])

    def test_failed_start_delivery_never_executes(self):
        self.api.post.side_effect = CentralError('offline')
        with patch('pilot.central.collect_discovery') as collect, self.assertRaises(CentralError):
            self.adapter.execute(self.task)
        collect.assert_not_called()
        with self.worker.store.db() as db:
            self.assertEqual(db.execute('SELECT state FROM central_jobs').fetchone()[0], 'failed')

    def test_rejects_credential_leaking_endpoints(self):
        for url in ('http://example.test/functions/v1/worker-api',
                    'https://user:pass@example.test/functions/v1/worker-api',
                    'https://example.test/functions/v1/worker-api?x=y'):
            with self.assertRaises(ValueError):
                Client({'url': url, 'anon_key': 'public'}, 'mdw_' + 'x' * 32)


if __name__ == '__main__':
    unittest.main()
