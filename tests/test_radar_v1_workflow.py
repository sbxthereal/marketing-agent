"""Exercise official Radar intake through the actual Windows task adapter."""
from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import unquote

from pilot.central import Central
from pilot.console_discovery import PLATFORMS, collect_discovery
from pilot.core import PilotError, Store, load_catalog, load_config


class OfficialRadarWorkflowTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1]
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        config = load_config(root, 'config.browser.example.json')
        config['radar_discovery'] = dict(enabled=True, api_version='v1', qualify=True, auto_answers=True,
            destinations={p:['radar'] for p in PLATFORMS}, days=7, assess_per_task=12)
        config['permissions']['ai_processing'] = True
        self.worker = SimpleNamespace(root=Path(tmp.name), config=config, catalog=load_catalog(root, config),
                                      store=Store(Path(tmp.name)/'state.sqlite'), ensure_browser=Mock())
        self.central = Central(self.worker, Mock())
        self.worker.central = self.central
        self.rows = []
        http = patch('pilot.radar_intake._get', side_effect=self.read)
        self.addCleanup(http.stop)
        self.server = http.start()

    def record(self, platform, ident, url, **fields):
        stamp = datetime.now(timezone.utc).isoformat(timespec='milliseconds')
        row = dict(id=platform+':'+ident, dataset='product_intel', platform=platform, external_id=ident,
                   url=url, community='nocode', published_at=stamp, labeled_at=stamp,
                   title='How do I build a booking page?', text='I need a booking page for our Tuesday clinics.',
                   author='organizer', source_id='reddit_subreddit-034', useful=True, relevant=True,
                   role='user', signal='需求', track='app_builder')
        row.update(fields)
        self.rows.append(row)
        return row

    def read(self, path, params=None):
        if path=='sources':
            return {'data':[dict(id='reddit_subreddit-034', type='reddit_subreddit', enabled=True,
                                 params={'subreddit':'nocode'}, health='failed')]}
        if path=='items/changes':
            return dict(data=self.rows, next_cursor='receipt',has_more=False)
        if path.startswith('items/'):
            _, platform, external = path.split('/', 2)
            record = next(r for r in self.rows if r['id']==platform+':'+unquote(external))
            return {'data':record}
        raise AssertionError(path)

    def discover(self, platform, ident):
        task = dict(id=ident,task_type='discover', platform=platform, destination='radar', recurrence='radar-hourly-v2')
        self.central.execute(task)
        self.central.flush()
        return self.result(ident)

    def result(self, ident):
        with self.worker.store.db() as db:
            row = db.execute('SELECT payload FROM central_events WHERE id IN (?,?)',
                             (ident+':completed',ident+':failed')).fetchone()
        event = json.loads(row[0])
        self.assertEqual('completed',event['event_type'],event.get('message'))
        return event

    @staticmethod
    def matches(worker, task, posts, budget, **kwargs):
        return {p['id']:dict(relevance_score=80, problem='I need a booking page',
                             product_match='MeDo app builder — booking', relevance_reason='Supports booking forms.')
                for p in posts}

    def test_one_missing_assessment_is_retryable_without_reprocessing_completed_work(self):
        self.record('reddit','t3_abc1','https://www.reddit.com/r/nocode/comments/abc1/booking/')
        self.record('reddit','t3_abc2','https://www.reddit.com/r/nocode/comments/abc2/booking/')

        def partial(worker, task, posts, budget, *, deferred):
            deferred['t3_abc2'] = 'OneAPI returned incomplete output'
            return self.matches(worker, task, [p for p in posts if p['id']!='t3_abc2'], budget)

        with patch('pilot.central.qualify_radar',side_effect=partial):
            event = self.discover('reddit','intake1')
        self.assertEqual([r['external_id'] for r in event['results']], ['reddit:t3_abc1'])
        self.assertEqual((1,1), (event['discovery']['assessed'],event['discovery']['pending_retry']))
        with patch('pilot.central.qualify_radar',side_effect=self.matches):
            self.assertEqual([], self.discover('reddit','intake2')['results'])
            with self.worker.store.db() as db:
                db.execute('UPDATE central_radar_retry SET retry_at=0')
            recovered=self.discover('reddit','intake3')
        self.assertEqual(['reddit:t3_abc2'], [r['external_id'] for r in recovered['results']])
        self.assertEqual(0,recovered['discovery']['pending_retry'])
        self.assertEqual(1,recovered['discovery']['previously_seen'])

    def test_cross_profile_copies_do_not_spend_two_assessments(self):
        body = 'I need a booking website for our Tuesday clinics. Every week the staff have to reconcile all the appointment requests by hand.'
        self.record('reddit','t3_abc1','https://www.reddit.com/r/nocode/comments/abc1/page/',text=body)
        self.record('reddit','t3_abc2','https://www.reddit.com/r/nocode/comments/abc2/page/',text=body+' Thanks!')
        with patch('pilot.central.qualify_radar',side_effect=self.matches):
            first=self.discover('reddit','one')
            second=self.discover('reddit','two')
        self.assertEqual(1,len(first['results']))
        self.assertEqual(1,first['discovery']['duplicate_questions'])
        self.assertEqual(0,len(second['results']))

    def test_windows_can_use_committed_backlog_during_radar_outage(self):
        self.record('reddit','t3_abc1','https://www.reddit.com/r/nocode/comments/abc1/page/')
        with patch('pilot.central.qualify_radar',side_effect=self.matches):
            event = self.discover('reddit','ingest')
        self.assertEqual({'failed':1}, event['discovery']['source_coverage']['health'])
        task = dict(id='cached',task_type='discover',platform='reddit',destination='radar')
        with patch('pilot.radar_intake.sync_radar',side_effect=PilotError('Radar unavailable')):
            stats = {}
            results, _ = collect_discovery(self.worker,task,radar_report=stats)
        self.assertEqual(['t3_abc1'],[r['id'] for r in results])
        self.assertEqual('Radar unavailable',stats['sync_error'])
        self.assertIsNotNone(stats['last_sync_at'])
        self.worker.ensure_browser.assert_not_called()

    def test_hourly_sampler_preserves_budget_and_rotates_without_dropping_source_items(self):
        for n in range(7):
            self.record('reddit','t3_a'+str(n),'https://www.reddit.com/r/nocode/comments/a'+str(n)+'/sample/',
                        title='Usage report for model '+str(n),text='Sharing what I learned about model billing.')
        self.record('reddit','t3_a7','https://www.reddit.com/r/nocode/comments/a7/request/',
                    title='How do I build a website for our club?')
        with patch('pilot.central.qualify_radar',side_effect=self.matches):
            first=self.discover('reddit','hour1')
            second=self.discover('reddit','hour2')
            third=self.discover('reddit','hour3')
        self.assertEqual((1,3),(first['discovery']['direct_requests_selected'],first['discovery']['other_candidates_sampled']))
        self.assertEqual([4,3,1],[len(ev['results']) for ev in (first,second,third)])
        self.assertEqual('reddit:t3_a7',first['results'][0]['external_id'])
        self.assertEqual(8,len({p['external_id'] for ev in (first,second,third) for p in ev['results']}))

    def test_each_native_permalink_reaches_its_private_writing_path(self):
        dev = 'https://dev.to/organizer/build-an-app-4d3'
        indie = 'https://www.indiehackers.com/post/clinic-booking-example-ab12'
        self.record('reddit','t3_abc1','https://www.reddit.com/r/nocode/comments/abc1/booking/')
        self.record('x','123','https://x.com/organizer/status/123',community='x',source_id='x_search-001')
        self.record('hn','1234','https://news.ycombinator.com/item?id=1234',community='hn',source_id='hn_query-001')
        self.record('feed',dev,dev,community='dev.to',source_id='feed-dev')
        self.record('feed',indie,indie,community='Indie Hackers',source_id='feed-ih')
        self.record('producthunt','tag:www.producthunt.com,2005:Post/123',
                    'https://www.producthunt.com/posts/booking-app',community='producthunt',source_id='producthunt-001')
        response=dict(decision='recommend',draft='From the MeDo team. Start with one booking form for the clinic.')
        with patch('pilot.central.qualify_radar',side_effect=self.matches), patch('pilot.central_content.Gateway'), \
                patch('pilot.central_content.analyze',return_value=response), patch('pilot.central_content.x_copy',return_value=response), \
                patch('pilot.central.send_content',side_effect=AssertionError('unexpected publication')):
            for platform in PLATFORMS:
                with self.subTest(platform=platform):
                    found = self.discover(platform,platform+'-intake')['results'][0]
                    task = dict(id=platform+'-reply',task_type='respond',delivery_mode='draft',platform=platform,
                                destination=found['source_url'], campaign_id='campaign',
                                brief='Answer the archived Radar question in the original author’s context.')
                    self.central.execute(task)
                    result=self.result(task['id'])['results'][0]
                    self.assertEqual(found['source_url'],result['source_url'])
                    self.assertEqual('radar-reply:campaign:'+found['external_id'],result['external_id'])
                    self.assertFalse(result['verified'])
        self.worker.ensure_browser.assert_not_called()


if __name__ == '__main__':
    unittest.main()
