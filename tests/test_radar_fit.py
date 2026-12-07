import json
import unittest
import tempfile
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from pilot.central_content import TaskBudget, x_copy
from pilot.core import PilotError, Store
from pilot.gateway import Gateway, ModelOutputError, completion_text
from pilot.radar_fit import qualify_radar
from pilot.radar_evidence import author_passages, fit_excerpts, request_priority


PORTFOLIO = {
    'id': 'portfolio', 'name': 'Portfolio', 'verified': True, 'claims': {'portfolio_example': 'Portfolio website example.'},
    'limitations': ['Deployment must be tested.'],
}
WAITLIST = {
    'id': 'waitlist', 'name': 'Waitlist', 'verified': True, 'claims': {'waitlist_example': 'Waitlist example.'},
    'limitations': ['Email delivery is untested.'],
}
ARTICLE = {'id': 't3_abc', 'title': 'Need a portfolio website', 'body': 'How can I showcase my three projects?',
           'radar_why_useful': 'Radar inferred that hosting is included.'}
OTHER = {'id': 't3_xyz', 'title': 'Domain issue', 'body': 'Can I use a subdomain?'}
FIT = {'id': ARTICLE['id'], 'decision': 'fit', 'reason': 'The author wants a project showcase.',
       'quote': 'showcase my three projects', 'template_id': 'portfolio', 'claim_id': 'portfolio_example'}
SKIP = {'id': OTHER['id'], 'decision': 'skip', 'reason': 'Only asks about DNS.',
        'quote': '', 'template_id': '', 'claim_id': ''}
TASK = {'id': 'test-job', 'platform': 'reddit'}


class RadarFitTests(unittest.TestCase):
    def setUp(self):
        self.worker = SimpleNamespace(root=Path('.'), catalog=[PORTFOLIO, WAITLIST],
                                      config={'model': 'test-model', 'ai': 'oneapi',
                                              'permissions': {'ai_processing': True},
                                              'radar_discovery': {'qualify': True}})
        self.budget = Mock()
        self.budget.reserve.return_value = 'reservation'
        gateway = patch('pilot.radar_fit.Gateway')
        self.new_gateway = gateway.start()
        self.addCleanup(gateway.stop)
        self.chat = self.new_gateway.return_value.chat
        self.usage = {'prompt_tokens': 64, 'completion_tokens': 22}

    def assess(self, *rows):
        self.chat.return_value = (json.dumps({'assessments': list(rows)}), self.usage, 35)
        return qualify_radar(self.worker, TASK, [ARTICLE, OTHER], self.budget)

    def test_fit_uses_own_source_quote_and_verified_catalog_and_tracks_actual_usage(self):
        self.worker.catalog.append(dict(PORTFOLIO, id='unverified', verified=False))
        self.worker.catalog.append(dict(WAITLIST, id='demo', demo=True))
        result = self.assess(FIT, SKIP)
        self.assertGreaterEqual(result[ARTICLE['id']]['relevance_score'], 60)
        self.assertEqual(result[ARTICLE['id']]['problem'], FIT['quote'])
        self.assertIn('portfolio_example', result[ARTICLE['id']]['product_match'])
        self.assertEqual(result[OTHER['id']]['relevance_score'], 0)
        _, messages, _ = self.chat.call_args.args
        payload = json.loads(messages[1]['content'])
        self.assertEqual({entry['id'] for entry in payload['catalog']}, {'portfolio', 'waitlist'})
        self.assertNotIn(ARTICLE['radar_why_useful'], messages[1]['content'])
        self.budget.finish_call.assert_called_once_with('reservation', self.usage, 35, True)

    def test_cross_wired_and_invented_evidence_never_qualifies(self):
        for changes in [
            {'quote': OTHER['body']}, {'quote': ARTICLE['radar_why_useful']},
            {'quote': 'I built a sample site and it worked.'}, {'template_id': 'waitlist'},
            {'claim_id': 'guaranteed_domain_hosting'}, {'template_id': 'unverified'},
        ]:
            with self.subTest(changes=changes):
                result = self.assess(dict(FIT, **changes), SKIP)[ARTICLE['id']]
                self.assertEqual((result['relevance_score'], result['product_match'], result['problem']), (0, '', ''))

    def test_quoted_problem_cannot_qualify_the_person_replying_to_it(self):
        quote = 'How can I showcase my three projects?'
        post = dict(ARTICLE, title='> '+quote, body='> '+quote+'\n\nI solved this last year.')
        self.chat.return_value = (json.dumps({'assessments':[dict(FIT,quote=quote)]}), self.usage, 10)
        result = qualify_radar(self.worker,TASK,[post],self.budget)
        self.assertEqual(0,result[post['id']]['relevance_score'])
        sent = json.loads(self.chat.call_args.args[1][1]['content'])['posts'][0]['excerpts']
        self.assertEqual(['I solved this last year.'],sent)

    def test_long_original_keeps_ending_constraints_and_never_joins_disjoint_quotes(self):
        end = 'The system must stay offline; is that possible?'
        text = 'I need a booking app for my staff. ' + 'Background about the current system. '*110 + end
        excerpts = fit_excerpts(author_passages(dict(title=text[:180], body=text)))
        self.assertEqual(2,len(excerpts))
        self.assertEqual(1,sum(t.count('I need a booking app') for t in excerpts))
        self.assertTrue(excerpts[-1].endswith(end))
        self.assertLessEqual(sum(map(len,excerpts)),2200)

    def test_markdown_examples_and_titles_accompanying_other_authors_are_excluded(self):
        example = 'Can I build a client portal for our team?'
        text = '> '+example+'\n\n```text\n'+example+'\n```\nI wrote an explanation.'
        self.assertEqual(0,request_priority(author_passages(dict(title=example,body=text))))
        self.assertEqual(2,request_priority(author_passages(dict(title='',body=example))))

    def test_provisional_match_rechecks_middle_requirement_before_recording_fit(self):
        requirement = 'It must generate signed contracts for every booking.'
        text = ARTICLE['body']+' Setup instructions.'*100+requirement+' Additional background.'*100
        post = dict(ARTICLE,body=text)
        def answer(model, messages, cap):
            excerpts = json.loads(messages[1]['content'])['posts'][0]['excerpts']
            check = dict(SKIP,id=post['id']) if any(requirement in t for t in excerpts) else FIT
            return json.dumps({'assessments':[check]}), self.usage, 5
        self.chat.side_effect = answer
        result = qualify_radar(self.worker,TASK,[post],self.budget)
        self.assertEqual(2,self.chat.call_count)
        self.assertEqual(0,result[post['id']]['relevance_score'])

    def test_unfunded_full_text_check_retains_the_source_for_retry(self):
        self.budget.reserve.side_effect = ['reserved',None]
        self.chat.return_value = json.dumps({'assessments':[FIT]}), self.usage, 5
        post = dict(ARTICLE,body=ARTICLE['body']+' Original context.'*180)
        errors = {}
        self.assertEqual({},qualify_radar(self.worker,TASK,[post],self.budget,deferred=errors))
        self.assertIn('budget',errors[post['id']])

    def test_free_hosting_with_mandatory_owned_domain_uses_no_model_quota(self):
        post=dict(ARTICLE,title='I need a free website builder',
                  body='I need a free website builder that can connect my existing domain.')
        result=qualify_radar(self.worker,TASK,[post],self.budget)
        self.assertEqual(0,result[post['id']]['relevance_score'])
        self.assertIn('domain',result[post['id']]['relevance_reason'].lower())
        self.new_gateway.assert_not_called()
        self.budget.reserve.assert_not_called()

    def test_partial_rows_only_retry_unresolved_ids_and_duplicates_do_not_qualify(self):
        for rows, expected, retry_ids in [
            ([FIT, FIT], {}, [[ARTICLE['id']], [OTHER['id']]]),
            ([FIT, dict(SKIP, id='t3_wrong')], {ARTICLE['id']: 80}, [[OTHER['id']]]),
            ([FIT], {ARTICLE['id']: 80}, [[OTHER['id']]]),
        ]:
            with self.subTest(rows=rows):
                self.chat.reset_mock()
                self.budget.finish_call.reset_mock()
                self.chat.side_effect = [(json.dumps({'assessments': rows}), self.usage, 35)] + [
                    (json.dumps({'assessments': []}), self.usage, 35)] * len(retry_ids)
                deferred = {}
                result = qualify_radar(self.worker, TASK, [ARTICLE, OTHER], self.budget, deferred=deferred)
                self.assertEqual({key: row['relevance_score'] for key, row in result.items()}, expected)
                self.assertEqual(set(deferred), {ARTICLE['id'], OTHER['id']} - expected.keys())
                self.assertEqual([[p['id'] for p in json.loads(call.args[1][1]['content'])['posts']]
                                  for call in self.chat.call_args_list[1:]], retry_ids)
                self.assertTrue(all(call.args[1:4] == (self.usage, 35, False)
                                    for call in self.budget.finish_call.call_args_list))

    def test_truncation_in_real_gateway_envelope_splits_and_settles_each_call(self):
        posts = [ARTICLE, OTHER]
        gateway = object.__new__(Gateway)
        gateway.key, gateway.endpoint, gateway.opener = 'test', 'https://example.test/chat', Mock()
        self.new_gateway.return_value = gateway
        def answer(req, timeout):
            sent = json.loads(req.data)
            ids = [row['id'] for row in json.loads(sent['messages'][1]['content'])['posts']]
            record = FIT if ids == [ARTICLE['id']] else SKIP
            truncated = len(ids) > 1
            choice = dict(finish_reason='length' if truncated else 'stop', message={
                'content': '{"assess' if truncated else json.dumps({'assessments': [record]})})
            return BytesIO(json.dumps(dict(choices=[choice], usage=self.usage)).encode())
        gateway.opener.open.side_effect = answer
        with tempfile.TemporaryDirectory() as temp:
            store = Store(Path(temp) / 'worker.db')
            quota_task = dict(TASK, budget_mode='token_quota')
            budget = TaskBudget(store, quota_task)
            self.worker.config.update(max_daily_calls=3, max_daily_tokens=50000)
            errors = {}
            result = qualify_radar(self.worker, quota_task, posts, budget, deferred=errors)
            self.assertEqual(set(result), {p['id'] for p in posts})
            self.assertEqual(errors, {})
            usage = TaskBudget(store, quota_task).usage()
            self.assertEqual(len(usage), 3)
            self.assertIn('finish_reason=length', usage[0]['error'])
            self.assertTrue(all((r['input_tokens'], r['output_tokens']) == (64, 22) for r in usage))
            self.assertEqual([r['error'] for r in usage[1:]], [None, None])
            self.assertEqual(store.summary()['usage']['budget_tokens'], 258)

    def test_budget_exhaustion_after_valid_batch_preserves_results(self):
        extra = [dict(ARTICLE, id='t3_new' + str(i)) for i in range(3)]
        self.budget.reserve.side_effect = ['one', None]
        self.chat.return_value = (json.dumps({'assessments': [
            dict(SKIP, id=p['id']) for p in extra]}), self.usage, 35)
        deferred = {}
        result = qualify_radar(self.worker, TASK, extra + [OTHER], self.budget, deferred=deferred)
        self.assertEqual(set(result), {p['id'] for p in extra})
        self.assertIn('budget', deferred[OTHER['id']])
        self.chat.assert_called_once()

    def test_refusal_defers_without_retry_and_never_counts_as_a_fit(self):
        self.chat.side_effect = ModelOutputError('refusal', 'OneAPI declined the requested completion', self.usage, 10)
        deferred = {}
        self.assertEqual(qualify_radar(self.worker, TASK, [ARTICLE], self.budget, deferred=deferred), {})
        self.assertIn('declined', deferred[ARTICLE['id']])
        self.chat.assert_called_once()

    def test_failing_scan_has_bounded_calls_and_covers_every_record(self):
        from pilot.radar_fit import MAX_CALLS
        posts = [dict(ARTICLE, id='record-' + str(i)) for i in range(24)]
        self.chat.return_value = ('{', self.usage, 2)
        deferred = {}
        self.assertEqual(qualify_radar(self.worker, TASK, posts, self.budget, deferred=deferred), {})
        self.assertEqual(set(deferred), {p['id'] for p in posts})
        self.assertEqual(self.chat.call_count, MAX_CALLS)
        self.assertEqual(self.budget.reserve.call_count, MAX_CALLS)

    def test_exhausted_budget_never_sends_content(self):
        self.budget.reserve.return_value = None
        with self.assertRaisesRegex(PilotError, 'budget'):
            self.assess(FIT, SKIP)
        self.chat.assert_not_called()
        self.budget.finish_call.assert_not_called()

    def test_rejected_credentials_propagate_and_failed_call_has_unknown_usage(self):
        self.chat.side_effect = PilotError('Gateway HTTP 401')
        with self.assertRaisesRegex(PilotError, '401'):
            self.assess(FIT, SKIP)
        call, usage, latency, ok, detail = self.budget.finish_call.call_args.args
        self.assertEqual(detail, 'Gateway HTTP 401')
        self.assertEqual((call, usage, ok), ('reservation', {}, False))
        self.assertGreaterEqual(latency, 0)
        self.budget.reserve.assert_called_once()

    def test_missing_credentials_never_consume_a_reservation(self):
        self.new_gateway.side_effect = PilotError('Configure ONEAPI_BASE_URL and ONEAPI_API_KEY')
        with self.assertRaisesRegex(PilotError, 'ONEAPI'):
            self.assess(FIT, SKIP)
        self.budget.reserve.assert_not_called()
        self.budget.finish_call.assert_not_called()

    def test_disabled_processing_and_empty_input(self):
        self.worker.config['permissions']['ai_processing'] = False
        with self.assertRaisesRegex(PilotError, 'processing'):
            self.assess(FIT, SKIP)
        self.worker.config['radar_discovery']['qualify'] = False
        self.assertEqual(self.assess(FIT, SKIP), {})
        self.assertEqual(qualify_radar(self.worker, TASK, [], self.budget), {})
        self.new_gateway.assert_not_called()
        self.budget.reserve.assert_not_called()


class GatewayRecoveryTests(unittest.TestCase):
    def test_text_parts_and_unusable_completion_diagnostics(self):
        usage = {'prompt_tokens': 210, 'completion_tokens': 1200}
        def read(reason, content, **other):
            return completion_text({'choices': [{'finish_reason': reason, 'message': dict(content=content, **other)}],
                                    'usage': usage}, 83)
        self.assertEqual(read('stop', [{'type':'text','text':'{'}, {'type':'text','text':'}'}]), ('{}', usage, 83))
        for code, reason, content, other in [
            ('length', 'length', '{}', {}),
            ('non_text', 'stop', {'draft': 'private text'}, {}),
            ('empty', 'stop', '   ', {}),
            ('reasoning_only', 'stop', None, {'reasoning_content': 'private text'}),
            ('refusal', 'stop', [{'type': 'refusal', 'refusal': 'private text'}], {}),
            ('refusal', 'content_filter', None, {}),
        ]:
            with self.subTest(code=code), self.assertRaises(ModelOutputError) as caught:
                read(reason, content, **other)
            self.assertEqual((caught.exception.code, caught.exception.usage, caught.exception.latency_ms),
                             (code, usage, 83))
            self.assertNotIn('private text', str(caught.exception))

    def test_archived_x_reply_can_recover_format_failure_without_skipping_final_review(self):
        post = dict(ARTICLE, discovery_source='MeDo Radar', kind='post')
        cfg = dict(model='writer', review_model='reviewer', max_output_tokens=1200)
        budget = Mock()
        budget.reserve.side_effect = [1, 2, 3]
        gateway = Mock()
        usage = {'prompt_tokens': 200, 'completion_tokens': 500}
        body = 'Start with a portfolio page that introduces your three projects.'
        draft = json.dumps(dict(body=body, claim_id='portfolio_example', template_id='portfolio'))
        failure = ModelOutputError('length', 'OneAPI reached its output token limit', usage, 50)
        gateway.chat.side_effect = [failure, (draft, usage, 30), (draft, usage, 37)]
        result = x_copy(gateway, post, [PORTFOLIO], cfg, budget)
        self.assertIn(body, result['draft'])
        self.assertEqual([(c.args[0],c.args[2]) for c in gateway.chat.call_args_list],
                         [('writer',500),('writer',1200),('reviewer',500)])
        self.assertEqual([c.args[3] for c in budget.finish_call.call_args_list], [False,True,True])
        self.assertEqual(budget.reserve.call_count, 3)
        self.assertEqual(budget.finish_call.call_args_list[0].args[1], usage)

    def test_usd_cap_refunds_only_measured_calls_and_reserves_every_attempt(self):
        config = dict(max_daily_calls=2, max_daily_tokens=5000)
        task = dict(TASK, worker_budget={'budget_mode':'usd', 'remaining_usd':0.0022,
                    'model_rates':{'m':{'input_per_million':1,'output_per_million':2}}})
        with tempfile.TemporaryDirectory() as temp:
            store = Store(Path(temp) / 'calls.db')
            budget = TaskBudget(store, task)
            first = budget.reserve('id', 'm', 1000, config)
            budget.finish_call(first, {'prompt_tokens':100,'completion_tokens':50}, 20, False, 'Truncated')
            self.assertAlmostEqual(budget.remaining, 0.002)
            second = budget.reserve('id', 'm', 950, config)
            budget.finish_call(second, {}, 25, False)
            self.assertAlmostEqual(budget.remaining, 0.0001)
            self.assertIsNone(budget.reserve('id', 'm', 10, config))
            self.assertAlmostEqual(budget.remaining, 0.0001)
            self.assertEqual(store.summary()['usage']['budget_tokens'], 1100)
            with self.assertRaisesRegex(PilotError, 'remaining'):
                budget.reserve('id', 'm', 100, config)


if __name__ == '__main__':
    unittest.main()
