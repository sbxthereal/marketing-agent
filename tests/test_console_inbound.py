"""Operator-assigned Reddit comment replies exercise actual outbox and submission checks."""
import copy
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from pilot.attention import Attention
from pilot.automation import record_quality
from pilot.browser import BrowserReader
from pilot.central import Central
from test_conversations import setup_case


class ConsoleInboundTests(unittest.TestCase):
    def setUp(self):
        setup_case(self)
        self.target['created'] = datetime.now(timezone.utc).isoformat()
        cfg = self.config
        cfg.update(ai='oneapi', max_conversation_replies=1)
        cfg['publishing']['mode'] = 'automatic'
        cfg['permissions'] = dict(browser_collection=True, ai_processing=True,
                                  community_rules_reviewed=True, reference='test fixture')
        cfg['community_policies'] = {'pilottest': dict(automated_replies=True, links_allowed=False,
            reference='fixture', notes='Local test destination', reviewed_at=time.time())}
        with self.store.db() as db:
            db.execute('UPDATE outbox SET submitted=?,updated=?', (time.time()-25000,time.time()-25000))

        self.reader = Mock(config=cfg)
        self.reader._account.return_value = 'pilot_test'
        self.reader.read_thread.side_effect = lambda post: copy.deepcopy(self.data)
        self.reader.publish.side_effect = lambda job, guard: BrowserReader.publish(self.reader, job, guard)
        self.worker = SimpleNamespace(root=Path(self.tmp.name), store=self.store, flow=self.flow,
            config=cfg, catalog=[{'id':'builder','verified':True}], browser=self.reader, ensure_browser=Mock(),
            attention=Attention(self.store))
        self.api = Mock()
        self.api.post.return_value = {'ok':True}
        self.worker.central = Central(self.worker, self.api, {'accounts':{
            'workspace-account': {'platform':'reddit','username':'pilot_test'}}})
        self.task = dict(id='inbound-1', task_type='respond', platform='reddit',
            destination=self.target['url'], brief='Answer their question about refining a screen.',
            account_id='workspace-account', delivery_mode='live', budget_mode='token_quota')
        self.draft = 'Describe the exact change to the trip screen, then test the revised layout.\n\nI work on MeDo.'
        def review(gateway, post, catalog, config, budget):
            return record_quality(budget,post,dict(decision='recommend',draft=self.draft,template_id='builder'),config)
        self.mock('pilot.central_content.Gateway')
        self.review = self.mock('pilot.central_content.analyze')
        self.review.side_effect = review
        self.mock('pilot.console_discovery._reddit_reader').side_effect = lambda *_: nullcontext(self.reader)

        # Only the reviewed target's scoped composer exists in this in-memory reader.
        scope = self.reader.page.locator.return_value
        scope.count.return_value = 1
        scope.get_by_role.return_value.count.return_value = 1
        box = scope.locator.return_value.filter.return_value
        box.count.return_value = 1
        box.evaluate.return_value = True
        box.input_value.side_effect = lambda: box.fill.call_args.args[0] if box.fill.called else ''
        form = box.locator.return_value
        form.count.return_value = 1
        self.submit = form.get_by_role.return_value
        self.submit.count.return_value = 1
        self.submit.is_enabled.return_value = True
        def persist():
            self.data['comments'].append(dict(id='t1_sent',parent_id=self.target['id'],author='pilot_test',
                body=self.draft,url=self.rootpost['url']+'sent/',created=self.target['created']))
        self.submit.click.side_effect = persist

    def mock(self, name):
        p=patch(name)
        self.addCleanup(p.stop)
        return p.start()

    def execute(self, **overrides):
        task=dict(self.task, **overrides)
        self.worker.central.execute(task)
        self.worker.central.flush()
        events=[call.args[1] for call in self.api.post.call_args_list
                if call.args[0]=='event' and call.args[1]['task_id']==task['id']]
        return events[-1]

    def test_verified_parent_comment_guard_checks_exact_lease_and_returns_child_permalink(self):
        result=self.execute()
        self.assertEqual('completed',result['event_type'],result)
        self.assertEqual(self.rootpost['url']+'sent/',result['permalink'])
        source=self.review.call_args.args[1]
        self.assertEqual((self.rootpost['id'],self.previous),(source['conversation_parent'],source['previous_reply']))
        self.api.post.assert_any_call('submission-check',{'task_id':'inbound-1'})
        self.submit.click.assert_called_once()
        repeated=self.execute(id='inbound-2')
        self.assertEqual('failed',repeated['event_type'])
        self.submit.click.assert_called_once()

    def test_verified_owned_parent_post_is_supported(self):
        with self.store.db() as db:
            db.execute("UPDATE items SET payload=json_set(payload,'$.kind','campaign') WHERE id=?", (self.rootpost['id'],))
            db.execute('UPDATE outbox SET permalink=? WHERE item_id=?',(self.rootpost['url'],self.rootpost['id']))
        self.data.update(body=self.previous,author='pilot_test')
        self.target['parent_id']=self.data['id']
        self.assertEqual('completed',self.execute()['event_type'])
        self.submit.click.assert_called_once()

    def test_unrecorded_manual_parent_and_unrelated_sibling_fail_before_model(self):
        self.target['parent_id']=self.data['id']
        self.data['author']='pilot_test'
        self.assertEqual('failed',self.execute()['event_type'])
        self.review.assert_not_called()
        self.submit.click.assert_not_called()

    def test_other_account_closed_or_uncertain_receipts_do_not_authorize(self):
        for i, (username,state) in enumerate((('other_brand','published'),('pilot_test','uncertain'),('pilot_test','cancelled'))):
            with self.subTest(username=username,state=state):
                with self.store.db() as db:
                    db.execute('UPDATE outbox SET reddit_username=?,state=?',(username,state))
                self.assertEqual('failed',self.execute(id='case-'+str(i))['event_type'])
        self.review.assert_not_called()
        self.submit.click.assert_not_called()

    def test_native_parent_changed_after_read_and_wrong_signed_in_account_fail_before_composing(self):
        self.data['comments'][0]['body']='Edited after the recorded publication.'
        self.assertEqual('failed',self.execute()['event_type'])
        self.data['comments'][0]['body']=self.previous
        self.reader._account.return_value='other_brand'
        self.assertEqual('failed',self.execute(id='inbound-2')['event_type'])
        self.submit.click.assert_not_called()
        self.reader.page.locator.assert_not_called()

    def test_rejects_public_reply_already_on_this_target_even_if_wording_differs(self):
        self.data['comments'].append(dict(id='t1_manual',parent_id=self.target['id'],author='pilot_test',
            body='I already responded to this question.',url=self.rootpost['url']+'manual/'))
        result=self.execute()
        self.assertEqual('failed',result['event_type'])
        self.assertIn('already answered',result['output'])
        self.submit.click.assert_not_called()

    def test_changed_incoming_comment_is_held_and_exact_target_duplicate_is_blocked(self):
        original=copy.deepcopy(self.data)
        self.reader.read_thread.side_effect = [original, dict(original,comments=[])]
        result=self.execute()
        self.assertIn('changed since drafting', result['output'])
        self.submit.click.assert_not_called()
        self.reader.read_thread.side_effect = lambda post: copy.deepcopy(self.data)
        self.assertEqual('completed',self.execute(id='inbound-2')['event_type'])
        self.config['max_conversation_replies']=4
        repeated=self.execute(id='inbound-3')
        self.assertIn('for this source already exists',repeated['output'])
        self.submit.click.assert_called_once()

    def test_rejected_submission_check_keeps_scoped_submit_unclicked(self):
        self.api.post.side_effect=lambda action, payload: {'ok': action!='submission-check'}
        self.assertEqual('failed',self.execute()['event_type'])
        self.api.post.assert_any_call('submission-check',{'task_id':'inbound-1'})
        self.submit.click.assert_not_called()

    def test_direct_opt_out_is_held_before_model(self):
        self.target['body']='Please stop replying.'
        self.assertEqual('failed',self.execute()['event_type'])
        self.review.assert_not_called()
        self.submit.click.assert_not_called()


if __name__=='__main__':
    unittest.main()
