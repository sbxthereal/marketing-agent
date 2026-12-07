import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from pilot.central import Central, CentralError
from pilot.central_content import readiness
from pilot.console_discovery import collect_discovery, discovery_capabilities, radar_destinations
from pilot.core import PilotError, Store, load_catalog, load_config


ROOT = Path(__file__).resolve().parents[1]


class RadarConsoleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        config = load_config(ROOT, 'config.browser.example.json')
        config['radar_discovery'] = dict(enabled=True, destinations={'reddit':['r/nocode'], 'x':['radar']})
        self.worker = SimpleNamespace(root=Path(tmp.name), config=config, catalog=load_catalog(ROOT, config),
            store=Store(Path(tmp.name)/'state.db'), attention=SimpleNamespace(current=lambda:{'kind':'captcha'}),
            ensure_browser=Mock())
        self.client = Mock()
        self.adapter = Central(self.worker, self.client)
        self.worker.central = self.adapter
        self.task = dict(id='discovery-one', task_type='discover', platform='reddit', destination='nocode')
        self.records = [self.record(i) for i in range(7)]
        self.stats = dict(received=9, duplicates=1, rejected=1, returned=7, bounded=True,
            sources={'reddit_subreddit-034': {'health':'failing', 'last_ok_at':None}})
        self.fetch = self.enter_patch('pilot.radar.fetch_radar', return_value=(self.records,self.stats))

    def enter_patch(self, name, **options):
        p = patch(name, **options)
        self.addCleanup(p.stop)
        return p.start()

    @staticmethod
    def record(i):
        return dict(id=f't3_abc{i}', title=f'How can I build a booking website for event {i}?',
                    body='I need to collect bookings for my club.', kind='post', platform='reddit', subreddit='nocode',
                    url=f'https://www.reddit.com/r/nocode/comments/abc{i}/booking/', posted_at='2026-01-01T00:00:00Z',
                    radar_source_id='reddit_subreddit-034', radar_source_health='failing', radar_signal='需求')

    def result(self, ident):
        with self.worker.store.db() as db:
            keys=(ident+':completed', ident+':failed')
            return json.loads(db.execute('SELECT payload FROM central_events WHERE id IN (?,?)',keys).fetchone()[0])

    def test_overlap_restarts_cross_native_ids_and_never_publishes(self):
        other = dict(self.task, id='older-native-task')
        self.adapter.finish(other['id'], 'completed', 'Native opportunity', results=[
            dict(kind='opportunity', external_id='reddit:t3_abc0')])
        self.adapter.execute(self.task)
        first = self.result(self.task['id'])
        self.fetch.assert_called_once_with('reddit', 'r/nocode', days=3, limit=80)
        self.assertEqual(first['discovery']['previously_seen'], 1)
        self.assertEqual(first['discovery']['deferred'], 1)
        self.assertEqual(len(first['results']), 5)
        self.assertEqual(first['discovery']['qualified'], 0)
        self.assertTrue(all(x['source_provider']=='MeDo Radar' and not x['suggested_response'] for x in first['results']))
        restarted = Central(self.worker, self.client)
        restarted.execute(dict(self.task, id='discovery-two'))
        second = self.result('discovery-two')
        self.assertEqual(second['discovery']['previously_seen'], 6)
        self.assertEqual(len(second['results']), 1)
        restarted.execute(dict(self.task, id='discovery-three'))
        third = self.result('discovery-three')
        self.assertEqual(third['results'], [])
        self.assertEqual(third['discovery']['previously_seen'], 7)
        self.worker.ensure_browser.assert_not_called()

    def test_upgrade_indexes_prior_receipts(self):
        with self.worker.store.db() as db:
            db.execute('DROP TABLE central_discoveries')
            for key, delivered in [('one',1),('cancelled',-1)]:
                payload = dict(task_id=key, event_type='completed', results=[
                    dict(kind='opportunity', external_id='reddit:t3_'+key)])
                db.execute('INSERT INTO central_events VALUES (?,?,?,?,0)',(key+':completed','event',json.dumps(payload),delivered))
        Central(self.worker,self.client)
        with self.worker.store.db() as db:
            self.assertEqual([r[0] for r in db.execute('SELECT external_id FROM central_discoveries')],['reddit:t3_one'])

    def test_failed_and_stale_completions_release_unseen_items(self):
        with patch('pilot.central.qualify_radar', side_effect=PilotError('OneAPI quota unavailable')):
            self.adapter.execute(self.task)
        self.assertEqual(self.result(self.task['id'])['event_type'], 'failed')
        self.adapter.execute(dict(self.task, id='retry'))
        self.assertEqual(self.result('retry')['discovery']['previously_seen'], 0)
        self.client.post.side_effect=CentralError('expired',409)
        self.adapter.flush()
        self.client.post.side_effect=None
        self.adapter.execute(dict(self.task, id='after-expiry'))
        self.assertEqual(self.result('after-expiry')['discovery']['previously_seen'], 0)
        self.assertEqual(len(self.result('after-expiry')['results']), 5)

    def test_verified_fit_only_and_original_source(self):
        self.worker.config['radar_discovery']['qualify'] = True
        fit = {'t3_abc0': dict(problem='I need to collect bookings', product_match='MeDo app builder',
                             relevance_reason='Exact evidence for generation', relevance_score=80)}
        qualify=self.enter_patch('pilot.central.qualify_radar',return_value=fit)
        self.adapter.execute(self.task)
        result=self.result(self.task['id'])
        self.assertEqual(result['discovery']['qualified'],1)
        self.assertEqual(result['results'][0]['source_url'],self.records[0]['url'])
        self.assertEqual(result['results'][0]['problem'],fit['t3_abc0']['problem'])
        self.assertIn('MeDo Radar',result['results'][0]['relevance_reason'])
        self.assertEqual(len(qualify.call_args.args[2]), 5)

    def test_radar_access_does_not_enable_native_reply_capability(self):
        self.worker.config['permissions'] = {}
        with patch('pilot.central_content.Gateway'), patch.dict('os.environ',{},clear=True):
            self.assertIn('x:read', discovery_capabilities(self.worker))
            self.assertNotIn('draft_reply', readiness(self.worker,'x')[0])
            self.assertNotIn('draft_reply', readiness(self.worker,'reddit')[0])
        self.fetch.assert_not_called()

    def test_unconfigured_scope_never_becomes_archive_search(self):
        with self.assertRaises(PilotError):
            collect_discovery(self.worker,dict(self.task, destination='r/unconfigured'))
        self.fetch.assert_not_called()
        self.worker.config['radar_discovery']['destinations']['x']=['https://example.com']
        with self.assertRaises(PilotError):
            radar_destinations(self.worker.config)


if __name__ == '__main__':
    unittest.main()
