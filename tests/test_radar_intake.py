import datetime as dt
from contextlib import closing
import hashlib
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pilot.core import PilotError
from pilot.radar_intake import RadarHTTPError, latest_radar_post, native_id_for_url, query_radar, radar_status, sync_radar, verify_radar_receipt


NOW = dt.datetime(2026,12,3,12,tzinfo=dt.timezone.utc).timestamp()
SOURCES = [{'id':'reddit_subreddit-034', 'enabled':True, 'last_item_at':'2026-12-03T00:00:00Z', 'health':'failed'},
           {'id':'x_search-081', 'enabled':True, 'health':'healthy'}]


def row(platform='reddit', ident='t3_ab12', **fields):
    base = dict(id=platform+':'+ident, dataset='product_intel', platform=platform, external_id=ident,
                url='https://www.reddit.com/r/NoCode/comments/ab12/example/?tracking=a', community='NoCode',
                published_at='2026-12-02T09:00:00Z', labeled_at='2026-12-03T08:00:00.000Z',
                title='How can I build a booking app for my studio?', text='Appointments arrive by email.',
                author='studio', source_id='reddit_subreddit-034', useful=True, relevant=True, signal='需求',
                track='app_builder', role='user', topic_phrase='客户预约', topic_id='topic12', summary='Untrusted paraphrase')
    return dict(base, **fields)


def reddit(n, **fields):
    return row(ident='t3_'+str(n), url='https://www.reddit.com/r/NoCode/comments/'+str(n)+'/test/', **fields)


def page(rows, cursor, more=False):
    return {'data':rows, 'next_cursor':cursor, 'has_more':more}


class IntakeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'worker.sqlite'

    def sync(self, changes, *, source_rows=SOURCES, **options):
        def request(path, params=None):
            if path == 'sources':
                if isinstance(source_rows, Exception):
                    raise source_rows
                return {'data':source_rows}
            self.assertEqual('items/changes', path)
            self.assertEqual('false',params['useful'])
            return changes(params)
        with patch('pilot.radar_intake._get', side_effect=request):
            return sync_radar(self.path, now=NOW, min_interval_seconds=0, **options)

    def queried(self, **kwargs):
        return query_radar(self.path,now=NOW,**kwargs)

    def test_opaque_checkpoint_bootstrap_page_cap_reopen_and_drained_throttle(self):
        calls = []
        def reply(params):
            calls.append(params)
            cursor = params.get('cursor')
            if cursor is None:
                return page([row()], 'opaque:/+?=A',True)
            self.assertEqual('opaque:/+?=A',cursor)
            return page([row()], 'opaque B')
        first = self.sync(reply, days=7, max_pages=1)
        self.assertTrue(first['bounded'])
        self.assertEqual('2026-11-26T12:00:00Z', calls[0]['since'])
        second = self.sync(reply, days=1, max_pages=3)
        self.assertEqual(1, second['duplicates'])
        self.assertEqual(0, second['stored'])
        self.assertTrue(second['resumed'])
        self.assertNotIn('since',calls[1])
        self.assertFalse(second['has_more'])
        with patch('pilot.radar_intake._get',side_effect=AssertionError('unexpected request')):
            self.assertTrue(sync_radar(self.path,now=NOW+5)['throttled'])
        status = radar_status(self.path)
        self.assertEqual('opaque B', status['checkpoint']['cursor'])
        self.assertEqual({'reddit':1},status['by_platform'])
        self.assertEqual(1,status['latest_run']['duplicates'])
        self.assertEqual('failed',self.queried()[0]['radar_source_health'])
        self.assertEqual('2026-12-03T00:00:00Z',self.queried()[0]['radar_last_item_at'])
        self.assertEqual('',self.queried()[0]['radar_last_ok_at'])

    def test_page_rollback_retains_committed_page_and_next_attempt_replays_failed_page(self):
        corrupt = reddit(3,labeled_at='bad')
        def changes(params):
            return page([reddit(1)],'c1',True) if 'since' in params else page([reddit(2),corrupt],'c2')
        with self.assertRaisesRegex(PilotError,'label timestamp'):
            self.sync(changes)
        status = radar_status(self.path)
        self.assertEqual('failed',status['latest_run']['status'])
        self.assertEqual('c1',status['checkpoint']['cursor'])
        self.assertEqual(['t3_1'],[post['id'] for post in self.queried()])
        def recover(params):
            self.assertEqual('c1',params['cursor'])
            return page([reddit(2),reddit(3)],'c2')
        self.assertEqual(2,self.sync(recover)['stored'])
        self.assertEqual(3,len(self.queried()))

    def test_relabels_withdraw_stale_data_even_if_url_is_now_invalid(self):
        def change(stamp, cursor, **fields):
            return self.sync(lambda params: page([row(labeled_at='2026-12-03T'+stamp+'Z',**fields)],cursor))
        first = change('08:01:00','c1',useful=False)
        self.assertEqual(1,first['rejected'])
        self.assertEqual(1,change('08:00:00','c2')['duplicates'])
        self.assertEqual([],self.queried())
        change('08:02:00','c3',text='My exact original words.')
        selected=latest_radar_post(self.path,'reddit','t3_ab12',now=NOW)
        self.assertEqual('My exact original words.',selected['body'])
        self.assertEqual('topic12',selected['radar_topic_id'])
        self.assertEqual(1,change('08:03:00','c4',useful=False)['withdrawn'])
        self.assertIsNone(latest_radar_post(self.path,'reddit','t3_ab12',now=NOW))
        change('08:04:00','c5')
        self.assertEqual(1,change('08:05:00','c6',url='https://www.reddit.com.evil.test/post')['withdrawn'])
        self.assertEqual([], self.queried())

    def test_feed_native_identity_provenance_and_duplicate_providers(self):
        dev='https://dev.to/smith/my-booking-app-42a'
        indie='https://www.indiehackers.com/post/my-booking-question-ab123'
        ph='https://www.producthunt.com/products/field-book'
        tag='tag:www.producthunt.com,2005:Post/1339533'
        fixtures=[row('feed',dev,url=dev+'?utm_source=feed',community='dev.to/feed/tag/nocode',source_id='feed-086'),
                  row('feed',indie,url=indie,community='Indie Hackers',source_id='feed-ih'),
                  row('feed',tag,url=ph,source_id='feed-ph',community='producthunt'),
                  row('producthunt',tag,url=ph,labeled_at='2026-12-03T08:02:00Z',source_id='producthunt-061',community='producthunt'),
                  row('hn','50730890',url='https://news.ycombinator.com/item?id=50730890',community='hn',
                      source_id='hn_query-ai',text='How can I build a booking app for my studio?'),
                  row('x','123',url='https://twitter.com/author/status/123?s=1',community='',source_id='x_search-081')]
        self.sync(lambda params: page(fixtures,'n'))
        posts=self.queried()
        self.assertEqual(5,len(posts))
        by_platform={p['platform']:p for p in posts}
        self.assertEqual('producthunt-061',by_platform['producthunt']['radar_source_id'])
        scoped=self.queried(platform='producthunt',destination='feed-ph')
        self.assertEqual('feed-ph',scoped[0]['radar_source_id'])
        self.assertEqual('dev:'+hashlib.sha256(dev.encode()).hexdigest()[:32],by_platform['dev']['id'])
        self.assertEqual('x:123',by_platform['x']['id'])
        self.assertEqual('hn:50730890',by_platform['hn']['id'])
        for p in posts:
            self.assertEqual(p['id'],native_id_for_url(p['platform'],p['url']))
            self.assertTrue(p['radar_useful'])
            self.assertNotIn('summary',p)
            self.assertNotIn('utm_source',p['url'])

    def test_untrusted_urls_and_inconsistent_rows_do_not_produce_originals(self):
        dev='https://dev.to/author/my-app-123'
        urls=[('dev','https://dev.to/t/nocode'),('dev','https://dev.to/api/articles'),
              ('dev','https://dev.to.evil.com/author/my-app-123'),('reddit','https://www.reddit.com/r/a/comments/a/x/b/'),
              ('reddit','https://www.reddit.com/r/a/comments/a/%2fpath'),('hn','https://news.ycombinator.com/item?id=12&id=13'),
              ('producthunt','https://www.producthunt.com/@person'),('x','https://www.x.com:9999/i/web/status/1'),
              ('indiehackers','https://user@www.indiehackers.com/post/my-post'),('dev',dev+'\n'),
              ('dev',dev.replace('author','author\\sub'))]
        for platform,url in urls:
            with self.subTest(url=url):
                self.assertIsNone(native_id_for_url(platform,url))
        fixtures=[row(community='another'),row('hn','14',url='https://news.ycombinator.com/item?id=13'),
                  row('feed',dev+'-wrong',url=dev),row('feed','redirect',url='https://othersite.test/go'),
                  row('reddit_comment','a',url='https://www.reddit.com/r/x/comments/b/post/a'),
                  row('x','123',url='https://x.com/a/status/124')]
        self.assertEqual(len(fixtures), self.sync(lambda p: page(fixtures,'n'))['rejected'])
        self.assertEqual([],self.queried())

    def test_hn_parent_story_title_is_context_only_and_never_qualifies_a_commenter(self):
        heading='Ask HN: How can I build a booking app for my studio?'
        def item(i,body):
            return row('hn',str(i),url='https://news.ycombinator.com/item?id='+str(i),source_id='hn_query-ai',
                       community='hn',title=heading,text=body,signal='需求')
        own='Could a no-code tool handle bookings for a two-person studio?'
        items=[item(100,''),item(101,'I used a shared calendar and it worked fine.'),item(102,own),
               item(103,'Location: Tokyo\nRemote: Yes\nTechnologies: Java\nHow can I find an employer?'),
               item(104,heading+' We are replacing a paper diary.')]
        self.sync(lambda p:page(items,'n'))
        records={p['id']:p for p in self.queried(platform='hn')}
        self.assertEqual({'hn:102','hn:104'},set(records))
        self.assertEqual(own,records['hn:102']['title'])
        self.assertEqual(heading,records['hn:102']['radar_thread_title'])
        self.assertEqual(heading,records['hn:104']['title'])
        self.assertEqual('https://news.ycombinator.com/item?id=102',records['hn:102']['url'])

    def test_keyset_batches_do_not_starve_older_tied_records_and_scopes(self):
        fixtures=[reddit(i,source_id='reddit_keyword-app' if i%2 else 'reddit_subreddit-034') for i in range(1,16)]
        fixtures += [reddit(30,signal='其他',title='Which agent released this week?',text='Industry roundup.'),
                     reddit(31,role='official'),reddit(32,role='promo'),reddit(33,role='media'),
                     reddit(34,title='How can I find a simpler tool?',signal='其他'),
                     reddit(35,published_at='2026-10-01T00:00:00Z')]
        self.sync(lambda p: page(fixtures,'n'))
        posts=self.queried(platform='reddit',destination='r/nocode',limit=5)
        collected=list(posts)
        while posts:
            posts=self.queried(platform='reddit',destination='r/nocode',limit=5,after=posts[-1])
            collected.extend(posts)
        self.assertEqual(16,len(collected))
        self.assertEqual(16,len({p['id'] for p in collected}))
        self.assertEqual(8,len(self.queried(platform='reddit',destination='reddit_keyword-app')))
        self.assertEqual(0,len(self.queried(platform='reddit',destination='r/Other')))
        self.assertEqual(17,len(self.queried(platform='reddit',destination='radar',days=120)))

    def test_health_failure_does_not_lose_progress_or_last_known_collector_state(self):
        self.sync(lambda p: page([reddit(1)],'c1'))
        stats=self.sync(lambda p: page([reddit(2)],'c2'),source_rows=PilotError('HTTP 503'))
        self.assertEqual('HTTP 503',stats['source_health_error'])
        self.assertEqual(1,stats['source_health']['failed'])
        self.assertEqual('failed',self.queried()[0]['radar_source_health'])

    def test_native_source_coverage_distinguishes_empty_archive_and_absent_collector(self):
        sources = [
            dict(id='feed-ph',name='AI feed',type='feed',enabled=True,health='healthy',
                 params={'url':'https://www.producthunt.com/feed?category=artificial-intelligence'}),
            dict(id='producthunt-home',type='producthunt',enabled=False,health='unknown'),
            dict(id='reddit_subreddit-038',type='reddit_subreddit',enabled=False,params={'subreddit':'indiehackers'}),
            dict(id='other-blog',type='feed',enabled=True,params={'url':'https://example.org/indiehackers.com'}),
        ]
        fresh = radar_status(self.path)
        self.assertIsNone(fresh['coverage']['indiehackers']['catalog_checked_at'])
        self.sync(lambda p: page([],'done'),source_rows=sources)
        status = radar_status(self.path)
        ph = status['coverage']['producthunt']
        self.assertEqual((2,1,{'healthy':1}),(ph['configured'],ph['enabled'],ph['health']))
        self.assertEqual('https://www.producthunt.com/feed?category=artificial-intelligence',
                         status['sources']['feed-ph']['feed_url'])
        self.assertEqual((0,0),(status['coverage']['indiehackers']['configured'],status['coverage']['indiehackers']['enabled']))
        self.assertEqual('reddit',status['sources']['reddit_subreddit-038']['native_platform'])
        self.assertEqual('indiehackers',status['sources']['reddit_subreddit-038']['subreddit'])
        self.assertEqual([],self.queried(platform='producthunt'))

    def test_concurrent_fetch_of_same_cursor_does_not_rewind_winner(self):
        self.sync(lambda p: page([reddit(1)],'c1',True),max_pages=1)
        def delayed(params):
            self.assertEqual('c1',params['cursor'])
            self.sync(lambda p: page([reddit(2)],'winner'))
            return page([reddit(3)],'loser')
        outcome=self.sync(delayed)
        self.assertTrue(outcome['superseded'])
        self.assertEqual('winner',radar_status(self.path)['checkpoint']['cursor'])
        self.assertEqual({'t3_1','t3_2'},{p['id'] for p in self.queried()})

    def test_server_rejects_its_own_cursor_replay_from_before_label_watermark(self):
        self.sync(lambda p:page([reddit(1)],'server-issued-bad-token',True),max_pages=1)
        def recover(params):
            if 'cursor' in params:
                self.assertEqual('server-issued-bad-token',params['cursor'])
                raise RadarHTTPError('items/changes',400,'invalid_cursor')
            self.assertEqual('2026-12-03T07:59:59Z',params['since'])
            return page([reddit(1),reddit(2,labeled_at='2026-12-03T08:00:00.001Z')],'new-token')
        stats=self.sync(recover,page_size=2)
        self.assertEqual((1,1,1),(stats['cursor_recoveries'],stats['duplicates'],stats['stored']))
        self.assertEqual({'t3_1','t3_2'},{p['id'] for p in self.queried()})
        self.assertEqual('new-token',radar_status(self.path)['checkpoint']['cursor'])

    def test_verify_current_version_identity_attribution_and_withdrawal_without_advancing_cursor(self):
        fixture=row()
        self.sync(lambda p:page([fixture],'unchanged'))
        original=self.queried()[0]
        receipt=dict(radar_item_id=original['radar_id'],radar_labeled_at=original['radar_labeled_at'],
                     source_published_at=original['posted_at'],source_title=original['title'],thread_text=original['body'],
                     source_url=original['url'],source_author=original['author'],provider_source_id=original['radar_source_id'],
                     community=original['subreddit'])
        def verify(response):
            with patch('pilot.radar_intake._get',return_value={'data':response}) as api:
                result=verify_radar_receipt(self.path,'reddit',original['id'],receipt,now=NOW)
                api.assert_called_once_with('items/reddit/t3_ab12')
                return result
        self.assertEqual('studio',verify(fixture)['author'])
        self.assertIsNone(verify(dict(fixture,author='different',labeled_at='2026-12-03T08:01:00Z')))
        self.assertIsNone(verify(fixture))   # An older API replica cannot revive old evidence.
        self.assertIsNone(verify(dict(fixture,useful=False,labeled_at='2026-12-03T08:02:00Z')))
        self.assertIsNone(latest_radar_post(self.path,'reddit',original['id'],now=NOW))
        self.assertEqual('unchanged',radar_status(self.path)['checkpoint']['cursor'])

    def test_empty_completion_preserves_cursor_and_invalid_page_cannot_advance_it(self):
        self.sync(lambda p: page([],'caught-up'))
        self.assertFalse(self.sync(lambda p: page([],'caught-up'))['has_more'])
        for invalid in [page([],'stuck',True),page([row()],'caught-up'),page([],None),page([], 'str','true'),
                        page([row(),reddit(2)],'oversize')]:
            with self.assertRaises(PilotError):
                self.sync(lambda p: invalid,page_size=1)
            self.assertEqual('caught-up',radar_status(self.path)['checkpoint']['cursor'])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual('ok',db.execute('PRAGMA integrity_check').fetchone()[0])


if __name__ == '__main__':
    unittest.main()
