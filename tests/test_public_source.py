import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import fetch_tweets
import x_public_source


class PublicSourceTests(unittest.TestCase):
    def test_failed_replies_restart_at_posts_without_mixing_mirrors(self):
        from datetime import date
        from types import SimpleNamespace
        mirrors = ('https://first.example', 'https://second.example')
        urls = []

        def respond(session, url, deadline):
            urls.append(url)
            if url == mirrors[0] + '/tester/with_replies':
                raise x_public_source.requests.HTTPError('503')
            latest = '1900000000000000001' if url.startswith(mirrors[0]) else '1900000000000000002'
            html = ''.join(
                f'<div class="timeline-item"><a class="tweet-link" href="/tester/status/{ident}"></a>'
                '<div class="tweet-header"><a class="username">@tester</a></div>'
                '<div class="tweet-content">post</div></div>'
                for ident in (latest, '1800000000000000000')
            )
            return SimpleNamespace(url=url, content=html.encode())

        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp) / 'bloggers' / 'stable'
            directory.mkdir(parents=True)
            (directory / 'profile.json').write_text(json.dumps({'id': '123', 'user_name': 'tester'}))
            with (
                patch.object(fetch_tweets, 'DATA_DIR', Path(temp)),
                patch.object(x_public_source, 'MIRRORS', mirrors),
                patch.object(x_public_source, 'public_get', side_effect=respond),
            ):
                fetch_tweets.fetch('tester', True, since_date=date(2025, 1, 1), blogger_id='stable', source='public')
            self.assertEqual(urls, [base + tab for base in mirrors for tab in ('/tester', '/tester/with_replies')])
            rows = json.loads((directory / 'raw_tweets.json').read_text())
            self.assertEqual([row['tweet_id'] for row in rows], ['1900000000000000002'])

    def test_mirror_retry_restarts_identity_timelines_and_detail_recovery(self):
        mirrors = ('https://first.example', 'https://second.example')
        complete = {'posts': 'cutoff', '/with_replies': 'end'}
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp) / 'bloggers' / 'stable'
            directory.mkdir(parents=True)
            (directory / 'profile.json').write_text(json.dumps({'id': '123', 'user_name': 'old'}))
            (directory / 'state.json').write_text(json.dumps({'last_run_utc': '2026-12-24T12:00:00+00:00'}))
            known = {'tweet_id': '100', 'created_at': 'Thu Dec 24 13:00:00 +0000 2026'}
            raw = directory / 'raw_tweets.json'
            raw.write_text(json.dumps([known]))
            with (
                patch.object(fetch_tweets, 'DATA_DIR', Path(temp)),
                patch.object(x_public_source, 'MIRRORS', mirrors),
                patch.object(x_public_source, 'verify_profile_id') as verify,
                patch.object(x_public_source, 'collect', side_effect=[
                    ([{'tweet_id': '101'}], complete), ([{'tweet_id': '102'}], complete)
                ]) as collect,
                patch.object(x_public_source, 'lookup_status', side_effect=[
                    x_public_source.requests.HTTPError('503'), {**known, 'text': 'recovered'}
                ]) as lookup,
            ):
                fetch_tweets.fetch('tester', False, blogger_id='stable', source='public')
            self.assertEqual(verify.call_args_list, [call('tester', '123', base=m) for m in mirrors])
            self.assertEqual([c.kwargs['base'] for c in collect.call_args_list], list(mirrors))
            self.assertEqual(lookup.call_args_list, [call('tester', '100', base=m) for m in mirrors])
            self.assertEqual(json.loads(raw.read_text()), [{'tweet_id': '102'}, {**known, 'text': 'recovered'}])
            state = json.loads((directory / 'state.json').read_text())
            self.assertEqual(state['source_mirror'], mirrors[1])
            self.assertEqual(state['last_new_tweets_added'], 1)

    def test_all_mirrors_fail_without_writing_any_account_files(self):
        mirrors = ('https://first.example', 'https://second.example', 'https://third.example')
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp) / 'bloggers' / 'stable'
            directory.mkdir(parents=True)
            (directory / 'profile.json').write_text(json.dumps({'id': '123', 'user_name': 'old'}))
            (directory / 'state.json').write_text(json.dumps({'last_run_utc': '2026-12-24T12:00:00+00:00'}))
            (directory / 'raw_tweets.json').write_text('[]')
            before = {p: p.read_bytes() for p in directory.iterdir()}
            with (
                patch.object(fetch_tweets, 'DATA_DIR', Path(temp)),
                patch.object(x_public_source, 'MIRRORS', mirrors),
                patch.object(x_public_source, 'verify_profile_id', side_effect=[True, ValueError('ID mismatch'), True]),
                patch.object(x_public_source, 'collect', side_effect=[
                    x_public_source.requests.HTTPError('503'),
                    ([{'tweet_id': '105'}], {'posts': 'cutoff', '/with_replies': 'unverified_end'}),
                ]) as collect,
            ):
                with self.assertRaises(SystemExit) as exc:
                    fetch_tweets.fetch('tester', False, blogger_id='stable', source='public')
            self.assertEqual(exc.exception.code, 1)
            self.assertEqual([c.kwargs['base'] for c in collect.call_args_list], [mirrors[0], mirrors[2]])
            self.assertEqual(before, {p: p.read_bytes() for p in directory.iterdir()})

    def test_absent_old_overlap_is_retained_without_claiming_new_data(self):
        from datetime import datetime, timezone, timedelta
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp) / 'bloggers' / 'stable'
            directory.mkdir(parents=True)
            now = datetime.now(timezone.utc)
            old = {'tweet_id': '123', 'created_at': (now - timedelta(hours=2)).strftime('%a %b %d %H:%M:%S %z %Y')}
            (directory / 'profile.json').write_text(json.dumps({'id': '123', 'user_name': 'tester'}))
            (directory / 'state.json').write_text(json.dumps({'username': 'tester',
                'last_successful_fetch_utc': (now - timedelta(hours=1)).isoformat()}))
            (directory / 'raw_tweets.json').write_text(json.dumps([old]))
            with patch.object(fetch_tweets, 'DATA_DIR', Path(temp)), \
                 patch.object(x_public_source, 'collect', return_value=([], {'posts': 'cutoff', '/with_replies': 'cutoff'})), \
                 patch.object(x_public_source, 'lookup_status') as lookup:
                fetch_tweets.fetch('tester', False, blogger_id='stable', source='public')
                lookup.assert_not_called()
            self.assertEqual(json.loads((directory / 'raw_tweets.json').read_text()), [old])

    def test_empty_continuation_does_not_prove_boundary(self):
        from datetime import datetime, timezone
        from unittest.mock import MagicMock
        first = MagicMock(url='https://nitter.gq/tester', headers={}, status_code=200)
        first.content = b'''<div class="timeline-item"><a class="tweet-link" href="/tester/status/1900000000000000000"></a>
        <div class="tweet-header"><a class="username">@tester</a></div><div class="tweet-content">post</div></div>
        <div class="show-more"><a href="/tester?cursor=abc">more</a></div>'''
        empty = MagicMock(url='https://nitter.gq/tester?cursor=abc', headers={}, status_code=200,
                          content=b'<div class="timeline-none">No items found</div>')
        session = MagicMock()
        session.__enter__.return_value = session
        session.get.side_effect = [first, empty, first, empty]
        with patch.object(x_public_source.requests, 'Session', return_value=session), patch.object(x_public_source.time, 'sleep'):
            _, boundaries = x_public_source.collect('tester', cutoff=datetime(2020, 1, 1, tzinfo=timezone.utc))
        self.assertEqual(set(boundaries.values()), {'unverified_end'})

    def test_old_unrendered_body_can_prove_boundary_without_being_written(self):
        from datetime import datetime, timezone
        html = '''<div class="timeline-item"><a class="tweet-link" href="/tester/status/1900000000000000000"></a>
        <div class="tweet-header"><a class="username">@tester</a></div></div>'''
        rows, _ = x_public_source.parse_page(html, 'tester', cutoff=datetime(2030, 1, 1, tzinfo=timezone.utc))
        self.assertTrue(rows[0]['_boundary_only'])

    def test_load_newest_does_not_hide_next_cursor(self):
        html = '''<div class="timeline-item show-more"><a href="/tester/with_replies">Load newest</a></div>
        <div class="show-more"><a href="/tester/with_replies?cursor=abc">Load more</a></div>'''
        self.assertEqual(x_public_source.parse_page(html, 'tester')[1], '/tester/with_replies?cursor=abc')

    def test_truncated_terminal_page_cannot_prove_cutoff(self):
        from datetime import datetime, timezone
        from unittest.mock import MagicMock
        response = MagicMock(url='https://nitter.gq/tester', headers={}, status_code=200)
        response.content = b'''<div class="timeline-item"><a class="tweet-link" href="/tester/status/1900000000000000000"></a>
        <div class="tweet-header"><a class="username">@tester</a></div><div class="tweet-content">post</div></div>'''
        session = MagicMock()
        session.__enter__.return_value = session
        session.get.return_value = response
        with patch.object(x_public_source.requests, 'Session', return_value=session), patch.object(x_public_source.time, 'sleep'):
            _, boundaries = x_public_source.collect('tester', cutoff=datetime(2020, 1, 1, tzinfo=timezone.utc))
        self.assertEqual(set(boundaries.values()), {'unverified_end'})

    def test_media_only_keeps_empty_text_and_attachment(self):
        html = '''<div class="timeline-item"><a class="tweet-link" href="/tester/status/123"></a>
        <div class="tweet-body"><div class="tweet-header"><a class="username">@tester</a></div>
        <div class="tweet-content"></div><div class="attachments"><div class="attachment image">
        <a class="still-image" href="https://pbs.twimg.com/media/example.jpg"></a></div></div></div></div>'''
        rows, _ = x_public_source.parse_page(html, 'tester')
        self.assertEqual(rows[0]['text'], '')
        self.assertEqual(rows[0]['media_urls'], ['https://pbs.twimg.com/media/example.jpg'])

    def test_article_requires_matching_author_and_full_body(self):
        from unittest.mock import MagicMock
        response = MagicMock(url='https://nitter.gq/tester/article/123',
            content=b'<article><h1>Title</h1><div class="author"><a class="fullname" href="/tester">Tester</a></div><p>Full article</p></article>')
        session = MagicMock()
        session.get.return_value = response
        self.assertEqual(x_public_source.article_text(session, 'https://nitter.gq', '/tester/article/123', 'tester', '123'),
                         'Title\nFull article')
        with self.assertRaisesRegex(ValueError, 'identity mismatch'):
            x_public_source.article_text(session, 'https://nitter.gq', '/other/article/123', 'tester', '123')
        response.content = b'<article><h1>Title</h1><div class="author"><a class="fullname" href="/other">Other</a></div><p>Body</p></article>'
        with self.assertRaisesRegex(ValueError, 'author'):
            x_public_source.article_text(session, 'https://nitter.gq', '/tester/article/123', 'tester', '123')

    def test_unrendered_article_is_not_treated_as_empty_post(self):
        html = '''<div class="timeline-item"><a class="tweet-link" href="/tester/status/123"></a>
        <div class="tweet-header"><a class="username">@tester</a></div><div class="tweet-content"></div>
        <div class="card"><a class="card-container" href="/tester/article/123">Title</a></div></div>'''
        rows, _ = x_public_source.parse_page(html, 'tester')
        self.assertEqual(rows[0]['_article_path'], '/tester/article/123')

    def test_missing_timeline_boundary_never_writes(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp) / 'bloggers' / 'stable'
            directory.mkdir(parents=True)
            (directory / 'profile.json').write_text(json.dumps({'id': '123', 'user_name': 'tester'}))
            before = {p: p.read_bytes() for p in directory.iterdir()}
            with patch.object(fetch_tweets, 'DATA_DIR', Path(temp)), \
                 patch.object(x_public_source, 'collect', return_value=([], {'posts': 'end'})):
                from datetime import date
                with self.assertRaises(SystemExit):
                    fetch_tweets.fetch('tester', True, since_date=date(2026, 12, 1), blogger_id='stable', source='public')
            self.assertEqual(before, {p: p.read_bytes() for p in directory.iterdir()})

    def test_missing_known_record_cannot_advance_watermark(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp) / 'bloggers' / 'stable'
            directory.mkdir(parents=True)
            (directory / 'profile.json').write_text(json.dumps({'id': '123', 'user_name': 'tester'}))
            (directory / 'state.json').write_text(json.dumps({'username': 'tester', 'last_run_utc': '2026-12-24T12:00:00+00:00'}))
            (directory / 'raw_tweets.json').write_text(json.dumps([{'tweet_id': '1234',
                'created_at': 'Thu Dec 24 11:00:00 +0000 2026'}]))
            before = {p: p.read_bytes() for p in directory.iterdir()}
            with patch.object(fetch_tweets, 'DATA_DIR', Path(temp)), \
                 patch.object(x_public_source, 'collect', return_value=([], {'posts': 'end'})):
                with self.assertRaises(SystemExit):
                    fetch_tweets.fetch('tester', False, blogger_id='stable', source='public')
            self.assertEqual(before, {p: p.read_bytes() for p in directory.iterdir()})

    def test_missing_authored_body_fails_closed(self):
        html = '''<div class="timeline-item"><a class="tweet-link" href="/tester/status/1900000000000000000"></a>
        <div class="tweet-header"><a class="username">@tester</a></div></div>'''
        with self.assertRaisesRegex(ValueError, 'missing body'):
            x_public_source.parse_page(html, 'tester')

    def test_profile_identity_requires_matching_banner_id(self):
        from unittest.mock import MagicMock
        response = MagicMock(url='https://nitter.gq/tester', content=b'''<div class="profile-card"></div>
          <img alt="Tester (@tester) header" src="https://pbs.twimg.com/profile_banners/123/456/1500x500">''')
        with patch.object(x_public_source, 'public_get', return_value=response):
            self.assertTrue(x_public_source.verify_profile_id('tester', '123'))
            with self.assertRaisesRegex(ValueError, 'does not match'):
                x_public_source.verify_profile_id('tester', '999')

    def test_no_banner_rejected_even_with_historical_status(self):
        from unittest.mock import MagicMock
        response = MagicMock(url='https://nitter.gq/tester', content=b'''<div class="profile-card"></div>
          <div class="timeline-item"><a class="tweet-link" href="/tester/status/1900000000000000000"></a>
          <div class="tweet-header"><a class="username">@tester</a></div><div class="tweet-content">post</div></div>''')
        with patch.object(x_public_source, 'public_get', return_value=response):
            with self.assertRaises(ValueError):
                x_public_source.verify_profile_id('tester', '123')
            with self.assertRaises(ValueError):
                x_public_source.verify_profile_id('tester', '999')

    def test_parse_excludes_reposts_and_preserves_reply(self):
        html = '''<div class="timeline-item"><a class="tweet-link" href="/tester/status/1900000000000000000"></a>
        <div class="tweet-header"><a class="username">@tester</a></div>
        <div class="replying-to"><a>@other</a></div><div class="tweet-content">$NVDA</div></div>
        <div class="timeline-item"><div class="retweet-header">Retweeted</div>
        <a class="tweet-link" href="/tester/status/1800000000000000000"></a>
        <div class="tweet-header"><a class="username">@tester</a></div><div class="tweet-content">old</div></div>'''
        rows, _ = x_public_source.parse_page(html, 'tester')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['kind'], 'reply')
        self.assertEqual(rows[0]['cashtags'], ['NVDA'])

    def test_failed_public_collection_does_not_advance_state(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp) / 'bloggers' / 'stable'
            directory.mkdir(parents=True)
            (directory / 'profile.json').write_text(json.dumps({'id': '123', 'user_name': 'tester'}))
            (directory / 'state.json').write_text(json.dumps({'username': 'tester', 'last_run_utc': '2026-12-01T00:00:00+00:00'}))
            (directory / 'raw_tweets.json').write_text('[]')
            before = {p: p.read_bytes() for p in directory.iterdir()}
            with patch.object(fetch_tweets, 'DATA_DIR', Path(temp)), \
                 patch.object(x_public_source, 'verify_profile_id', return_value=True), \
                 patch.object(x_public_source, 'collect', side_effect=ValueError('incomplete')):
                with self.assertRaises(SystemExit):
                    fetch_tweets.fetch('tester', False, blogger_id='stable', source='public')
            self.assertEqual(before, {p: p.read_bytes() for p in directory.iterdir()})

    def test_identity_mismatch_never_collects_or_writes(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp) / 'bloggers' / 'stable'
            directory.mkdir(parents=True)
            profile = directory / 'profile.json'
            profile.write_text(json.dumps({'id': '123', 'user_name': 'tester'}))
            with patch.object(fetch_tweets, 'DATA_DIR', Path(temp)), \
                 patch.object(x_public_source, 'verify_profile_id', side_effect=ValueError('ID mismatch')) as verify, \
                 patch.object(x_public_source, 'collect') as collect:
                from datetime import date
                with self.assertRaises(SystemExit):
                    fetch_tweets.fetch('renamed', True, since_date=date(2026, 12, 1), blogger_id='stable', source='public')
                verify.assert_called_once_with('renamed', '123', base=x_public_source.MIRRORS[0])
                collect.assert_not_called()
            self.assertEqual(list(directory.iterdir()), [profile])
