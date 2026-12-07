import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from pilot.automation import record_quality
from pilot.central import Central, CentralError
from pilot.central_content import TaskBudget
from pilot.core import PilotError, Store, load_config
from pilot.workflow import Workflow


class ConsoleContentTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        store = Store(root/'worker.db')
        cfg = load_config(Path(__file__).resolve().parents[1], 'config.example.json')
        cfg.update(source='browser', ai='oneapi', subreddits=['nocode'])
        cfg['publishing'].update(mode='automatic', enabled=True, permission_confirmed=True,
                                 permission_reference='fixture', reddit_username='test_account')
        cfg['permissions'] = dict(browser_collection=True, ai_processing=True,
                                  community_rules_reviewed=True, reference='fixture')
        cfg['community_policies'] = {'nocode': dict(automated_replies=True, automated_posts=True,
            standalone_posts=True, links_allowed=False, reference='fixture', notes='Test destination', reviewed_at=time.time())}
        self.worker = SimpleNamespace(root=root,config=cfg,catalog=[{'id':'builder','verified':True}],
            store=store,flow=Workflow(store),browser=Mock(),ensure_browser=Mock())
        self.task = dict(id='test-task-001',task_type='publish',platform='reddit',destination='r/nocode',
            brief='Explain how to plan and test a simple client portal using MeDo for a design agency.',
            delivery_mode='draft',budget_mode='token_quota')
        self.api = Mock()
        self.api.post.return_value = {'ok':True}
        self.adapter = Central(self.worker,self.api,{'accounts':{'account-id':{'platform':'reddit','username':'test_account'}}})
        self.worker.central = self.adapter
        self.result = dict(decision='recommend',title='Plan a client portal for a design agency',
            draft='I work on MeDo. Here is a starting point for a client portal.',template_id='builder')
        def review(gateway,post,catalog,config,store):
            call = store.reserve(post['id'],'model',100,config)
            store.finish_call(call,{'prompt_tokens':4,'completion_tokens':2},5,True)
            return record_quality(store,post,self.result,config)
        self.gateway = self.enter_patch('pilot.central_content.Gateway')
        self.analyze = self.enter_patch('pilot.central_content.analyze_campaign')
        self.analyze.side_effect=review

    def enter_patch(self,name):
        p=patch(name)
        self.addCleanup(p.stop)
        return p.start()

    def run_task(self, **overrides):
        task=dict(self.task,**overrides)
        self.adapter.execute(task)
        self.adapter.flush()
        return self.api.post.call_args.args[1]

    def test_draft_records_usage_and_never_enters_local_automatic_queue(self):
        payload=self.run_task()
        self.assertEqual(payload['event_type'],'completed', payload)
        content,usage=payload['results']
        self.assertFalse(content['verified'])
        self.assertEqual(content['body'],self.result['draft'])
        self.assertEqual((usage['input_tokens'],usage['output_tokens']),(4,2))
        self.assertEqual(self.worker.store.items(),[])
        self.worker.browser.publish.assert_not_called()

    def test_live_rejects_wrong_account_before_model(self):
        result=self.run_task(delivery_mode='live',account_id='another-account')
        self.assertEqual(result['event_type'],'failed')
        self.assertIn('Bind',result['output'])
        self.analyze.assert_not_called()

    def test_confirmed_write_has_an_exact_lease_check_and_permalink(self):
        def publish(job,guard):
            guard.mark_submitting(job['item_id'],self.worker.config)
            return 'https://www.reddit.com/r/nocode/comments/a1b2/client_portal/'
        self.worker.browser.publish.side_effect=publish
        payload=self.run_task(delivery_mode='live',account_id='account-id')
        self.assertEqual(payload['event_type'],'completed',payload)
        self.assertTrue(payload['results'][0]['verified'])
        self.assertEqual(self.worker.flow.outbox()[0]['permalink'],payload['permalink'])
        self.assertIn(('submission-check', {'task_id':self.task['id']}), [x.args for x in self.api.post.call_args_list])
        self.run_task(delivery_mode='live',account_id='account-id')
        self.assertEqual(self.worker.browser.publish.call_count,1)

    def test_workspace_cancellation_blocks_external_send(self):
        def handle(action,body):
            if action=='submission-check':
                raise CentralError('cancelled',409)
            return {'ok':True}
        self.api.post.side_effect=handle
        submitted=[]
        def publish(job,guard):
            guard.mark_submitting(job['item_id'],self.worker.config)
            submitted.append(True)
        self.worker.browser.publish.side_effect=publish
        result=self.run_task(delivery_mode='live',account_id='account-id')
        self.assertEqual(result['event_type'],'failed',result)
        self.assertEqual(submitted,[])
        self.assertEqual(self.worker.flow.outbox()[0]['state'],'blocked')

    def test_verified_reply_records_the_outgoing_conversation_message(self):
        source_url = 'https://www.reddit.com/r/nocode/comments/a123/project/'
        source = self.enter_patch('pilot.console_discovery.reply_source')
        source.return_value = dict(id='a123', subreddit='nocode', url=source_url,
            title='How do I make a portal?', body='I need a way to collect client requests.',
            author='reader', posted_at=time.time())
        self.enter_patch('pilot.central_content.analyze').side_effect = self.analyze.side_effect
        def publish(job, guard):
            guard.mark_submitting(job['item_id'], self.worker.config)
            return source_url+'c456/'
        self.worker.browser.publish.side_effect=publish
        result = self.run_task(task_type='respond', delivery_mode='live', destination=source_url,
                               account_id='account-id')
        self.assertEqual(result['event_type'], 'completed', result)
        content, message, usage = result['results']
        self.assertEqual((content['format'], content['permalink']), ('reply', source_url+'c456/'))
        self.assertEqual((message['kind'], message['direction'], message['body']),
                         ('message', 'sent', content['body']))

    def test_failed_verification_after_submission_preserves_uncertainty(self):
        def publish(job,guard):
            guard.mark_submitting(job['item_id'],self.worker.config)
            raise PilotError('Server returned no permalink after submit')
        self.worker.browser.publish.side_effect=publish
        payload=self.run_task(delivery_mode='live',account_id='account-id')
        self.assertEqual(payload['event_type'],'uncertain',payload)
        self.assertEqual(self.worker.flow.outbox()[0]['state'],'uncertain')

    def test_missing_usd_rate_or_low_cap_prevents_model_call(self):
        for budget in ({},{'remaining_usd':.001,'model_rates':{'m':{'input_per_million':100,'output_per_million':100}}}):
            task=dict(self.task,budget_mode='usd',worker_budget=budget)
            with self.assertRaises(PilotError): TaskBudget(self.worker.store,task).reserve('id','m',1000,self.worker.config)
        with self.worker.store.db() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM calls').fetchone()[0],0)

    def test_rejected_start_never_drafts(self):
        self.api.post.side_effect=CentralError('stale',409)
        with self.assertRaises(CentralError): self.adapter.execute(self.task)
        self.analyze.assert_not_called()
