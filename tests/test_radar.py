import datetime as dt
import unittest
from copy import deepcopy
from unittest.mock import patch

from pilot.core import PilotError
from pilot.radar import fetch_radar


NOW = dt.datetime(2026, 12, 2, 0, 0, tzinfo=dt.timezone.utc).timestamp()
CATALOG = {
    'sources': [
        {'id': 'reddit_subreddit-034', 'type': 'reddit_subreddit', 'enabled': True,
         'params': {'subreddit': 'nocode'}},
        {'id': 'x_search-081', 'type': 'x_search', 'enabled': True, 'params': {'query': 'app builder'}},
    ],
    'source_states': {
        'reddit_subreddit-034': {'health': 'failed', 'last_ok_at': '2026-12-01T00:00:00Z',
                                 'last_item_at': '2026-12-01T12:17:48Z'},
        'x_search-081': {'health': 'ok', 'last_ok_at': '2026-12-01T00:00:00Z'},
    },
}
REDDIT = {'platform':'reddit', 'external_id':'t3_ab12', 'source_id':'reddit_subreddit-034',
          'url':'https://www.reddit.com/r/nocode/comments/ab12/example/?tracking=a',
          'community':'nocode', 'title':'How do I update this site monthly?', 'text':'We hold a monthly event.',
          'author':'event_host', 'useful':0, 'signal_type':'需求', 'source_role':'user',
          'published_at':'2026-12-01 12:17:48', 'summary_zh':'summary should never replace original'}
X = {'platform':'x', 'external_id':'123', 'source_id':'x_search-081',
     'url':'https://x.com/creator/status/123', 'title':'', 'text':'How can I build a portfolio?',
     'author':'creator', 'signal_type':'需求', 'source_role':'user', 'useful':1,
     'published_at':'2026-12-01T15:00:00+02:00'}


class RadarTests(unittest.TestCase):
    def fetch(self, platform, destination, rows, *, catalog=None, **options):
        calls = []
        def request(path, params=None):
            calls.append((path,params))
            if path == 'strategy':
                return CATALOG if catalog is None else catalog
            return {'items': rows(params) if callable(rows) else rows}
        with patch('pilot.radar._get', side_effect=request):
            posts, stats = fetch_radar(platform, destination, now=NOW, **options)
        return posts, stats, calls

    def test_reddit_observes_real_api_schema_and_keeps_archived_data_when_collector_is_down(self):
        posts, stats, calls = self.fetch('reddit','r/NoCode',[REDDIT, REDDIT])
        self.assertEqual(2,len(calls))
        query=calls[-1][1]
        self.assertEqual('reddit_subreddit-034',query['source_id'])
        self.assertEqual('reddit',query['platform'])
        self.assertEqual('false',query['useful_only'])
        self.assertEqual(2,stats['received'])
        self.assertEqual(1,stats['duplicates'])
        self.assertEqual(1,stats['returned'])
        self.assertFalse(stats['bounded'])
        p=posts[0]
        self.assertEqual('t3_ab12',p['id'])
        self.assertEqual(REDDIT['text'],p['body'])
        self.assertEqual(REDDIT['title'],p['title'])
        self.assertFalse(p['radar_useful'])
        self.assertEqual('2026-12-01T12:17:48+00:00',p['posted_at'])
        self.assertEqual('failed',p['radar_source_health'])
        self.assertEqual(CATALOG['source_states']['reddit_subreddit-034']['last_ok_at'],p['radar_last_ok_at'])
        self.assertNotIn('?',p['url'])
        self.assertNotIn('discussion',p)

    def test_reddit_rechecks_ids_domains_labels_dates_and_community(self):
        rows=[dict(REDDIT, **change) for change in [
            {'source_id':'other'}, {'platform':'reddit_comment'}, {'community':'other'},
            {'source_role':'promo'}, {'published_at':'2026-10-15 00:00:00'}, {'published_at':'invalid'},
            {'published_at':'2026-12-02T12:00:00Z'}, {'external_id':'t1_ab12'},
            {'url':'https://evil.test/r/nocode/comments/ab12/test/'},
            {'url':'https://www.reddit.com/r/nocode/comments/ab12/test/ef21/'},
            {'url':'https://user@www.reddit.com/r/nocode/comments/ab12/'},
            {'url':'https://www.reddit.com:invalid/r/nocode/comments/ab12/'},
        ]]
        ps,stats,_=self.fetch('reddit','nocode',[*rows,REDDIT])
        self.assertEqual(1,len(ps))
        self.assertEqual(len(rows),stats['rejected'])

    def test_x_uses_native_canonical_ids_and_request_specific_signals(self):
        def different_rows(params):
            if params['signal_type']=='需求':
                return [X]
            return [dict(X,signal_type='卡点'),dict(X,external_id='124',url='https://x.com/creator/status/125',signal_type='卡点')]
        ps,stats,calls=self.fetch('x','x_search-081',different_rows,limit=4)
        self.assertEqual({'需求','卡点'},{params['signal_type'] for _,params in calls[1:]})
        self.assertTrue(all(params.get('source_id')=='x_search-081' for _,params in calls[1:]))
        self.assertEqual('x:123',ps[0]['id'])
        self.assertEqual('https://x.com/i/web/status/123',ps[0]['url'])
        self.assertEqual('2026-12-01T13:00:00+00:00',ps[0]['posted_at'])
        self.assertEqual(X['text'],ps[0]['title'])
        self.assertTrue(stats['bounded'])
        self.assertEqual((1,1),(stats['duplicates'],stats['rejected']))

    def test_odd_fetch_limit_applies_to_all_queries_together_and_reports_unread_signals(self):
        for limit, expected, bounded in ((3, [2, 1], False), (1, [1], True)):
            with self.subTest(limit=limit):
                _, stats, calls = self.fetch('x', 'radar', [], limit=limit)
                self.assertEqual([params['limit'] for _, params in calls[1:]], expected)
                self.assertEqual(stats['bounded'], bounded)

    def test_health_reported_without_posts_and_unknown_status_distinct(self):
        catalog=deepcopy(CATALOG)
        catalog['source_states']={}
        ps,stats,_=self.fetch('reddit','nocode',[],catalog=catalog)
        self.assertEqual([],ps)
        self.assertEqual('unknown',stats['sources']['reddit_subreddit-034']['health'])

    def test_invalid_configuration_or_oversized_api_response_raises(self):
        catalog=deepcopy(CATALOG)
        catalog['sources'][0]['enabled']=False
        with self.assertRaises(PilotError):
            self.fetch('reddit','nocode',[],catalog=catalog)
        for platform,destination,options in [
            ('reddit','r/elsewhere',{}), ('reddit','https://evil.test',{}), ('dev','radar',{}),
            ('x','x',{'days':8}), ('x','x',{'limit':201}), ('x','x',{'limit':False}), ('x','@user',{}),
        ]:
            with self.subTest(platform=platform,destination=destination,options=options), self.assertRaises(PilotError):
                self.fetch(platform,destination,[],**options)
        with self.assertRaises(PilotError):
            self.fetch('reddit','nocode',[REDDIT]*3,limit=2)


if __name__=='__main__':
    unittest.main()
