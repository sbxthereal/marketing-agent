import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from pilot.central import Central
from pilot.central_content import readiness
from pilot.core import PilotError, Store, load_catalog, load_config
from pilot.radar_answers import archived_question


class ArchivedAnswerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(__file__).resolve().parents[1]
        config = load_config(root, 'config.browser.example.json')
        config.update(radar_discovery=dict(enabled=True, qualify=True, auto_answers=True,
                      destinations={'reddit':['r/nocode'],'x':['radar']}))
        config['permissions']['ai_processing'] = True
        self.worker = SimpleNamespace(root=Path(self.tmp.name), store=Store(Path(self.tmp.name)/'worker.db'),
                        config=config, catalog=load_catalog(root,config), ensure_browser=Mock())
        self.api = Mock()
        self.agent = Central(self.worker, self.api)
        self.worker.central = self.agent
        self.url = 'https://www.reddit.com/r/nocode/comments/abc/example/'
        self.item = dict(kind='opportunity', external_id='reddit:t3_abc', platform='reddit',
                         source_provider='MeDo Radar', source_published_at='2026-12-01T10:00:00Z',
                         provider_source_id='reddit_subreddit-034', source_title='I need a website for my open mic',
                         source_url=self.url, thread_text='Can I update the monthly event myself?', community='nocode',
                         relevance_score=80, product_match='MeDo app builder — generation', problem='I need a website')
        self.task = dict(id='response', task_type='respond', platform='reddit', delivery_mode='draft',
                         destination=self.url, brief='Answer the archived Radar question using the original text.',
                         budget_mode='token_quota')

    def record(self, **fields):
        self.agent.finish('intake','completed','Realistic fixture',results=[dict(self.item, **fields)],
                          discovery={'provider':'MeDo Radar'})

    def test_answer_uses_acknowledged_original_and_links_draft_to_question(self):
        self.record()
        with self.assertRaisesRegex(PilotError,'no confirmed'):
            archived_question(self.worker,self.task)
        self.agent.flush()
        with patch('pilot.central_content.Gateway'), patch('pilot.central_content.analyze') as writer, \
                patch('pilot.console_discovery.reply_source',side_effect=AssertionError('native read')), \
                patch('pilot.central.send_content',side_effect=AssertionError('public send')):
            writer.return_value=dict(decision='recommend',draft='Draft for the event organizer.')
            self.agent.execute(self.task)
            self.agent.flush()
        self.assertEqual(writer.call_args.args[1]['original_body'],self.item['thread_text'])
        event = self.api.post.call_args.args[1]
        self.assertEqual(event['event_type'],'completed',event)
        draft = event['results'][0]
        self.assertEqual((draft['format'],draft['source_url'],draft['source_external_id'],draft['verified']),
                         ('reply',self.url,self.item['external_id'],False))
        self.assertFalse(draft.get('permalink'))
        self.worker.ensure_browser.assert_not_called()

    def test_archive_cannot_be_used_for_live_or_unqualified_sources(self):
        self.record(relevance_score=0)
        self.agent.flush()
        for change in ({},{'platform':'x'},{'delivery_mode':'live'},{'destination':self.url+'untrusted'}):
            with self.assertRaises(PilotError):
                archived_question(self.worker,dict(self.task,**change))

    def test_earlier_positive_cannot_override_latest_acknowledged_hold(self):
        self.record()
        self.agent.flush()
        self.assertEqual(self.url,archived_question(self.worker,self.task)['url'])
        with self.worker.store.db() as db:
            db.execute('INSERT INTO central_radar_reviews VALUES (?,?,?)',
                       (self.item['external_id'],'latest','recheck'))
        self.agent.finish('recheck','completed','The source does not fit the current catalog.',
                          results=[dict(self.item,relevance_score=0,product_match='',problem='')],
                          discovery={'provider':'MeDo Radar'})
        self.agent.flush()
        with self.assertRaisesRegex(PilotError,'no confirmed'):
            archived_question(self.worker,self.task)

    def test_historical_qualified_receipt_still_checks_current_budget_constraint(self):
        self.record(thread_text='I need a free website builder that can connect my existing domain.')
        self.agent.flush()
        with self.assertRaisesRegex(PilotError,'(?i)domain'):
            archived_question(self.worker,self.task)

    def test_updated_catalog_reconsiders_a_held_post_once_then_uses_new_fit(self):
        self.record(relevance_score=0, problem='', product_match='')
        self.agent.flush()
        post = dict(id='t3_abc',subreddit='nocode',title=self.item['source_title'],body=self.item['thread_text'])
        task = dict(id='refresh',platform='reddit',recurrence='radar-6h-v1')
        first, seen = self.agent._reserve_radar_batch(task,[post],'a'*64)
        self.assertTrue(first[0]['catalog_reassessment'])
        self.assertEqual(seen,0)
        self.assertEqual(self.agent._reserve_radar_batch(task,[post],'a'*64), ([],1))
        self.agent.finish('refresh','failed','OneAPI unavailable')
        self.assertEqual(len(self.agent._reserve_radar_batch(dict(task,id='retry'),[post],'a'*64)[0]),1)
        self.agent.finish('retry','completed','Fit based on current catalog',results=[self.item],
                          discovery={'provider':'MeDo Radar','catalog_version':'a'*64})
        self.agent.flush()
        self.assertEqual(archived_question(self.worker,self.task)['url'],self.url)
        self.assertEqual(self.agent._reserve_radar_batch(task,[post],'b'*64),([],1))

    def test_x_archive_works_without_native_credentials_and_honors_scope(self):
        url = 'https://x.com/i/web/status/123'
        self.record(source_url=url, platform='x', external_id='x:x:123',community='x',provider_source_id='x_search-011')
        self.agent.flush()
        task=dict(self.task,platform='x',destination=url)
        self.assertEqual(archived_question(self.worker,task)['id'],'x:123')
        with patch('pilot.central_content.Gateway'), patch.dict('os.environ',{},clear=True):
            self.assertIn('draft_reply',readiness(self.worker,'x')[0])
            self.assertNotIn('reply',readiness(self.worker,'x')[0])
        self.worker.config['radar_discovery']['destinations']['x']=['x_search-012']
        with self.assertRaisesRegex(PilotError, 'outside'):
            archived_question(self.worker, task)
