"""Offline Chromium tests using synthetic X-shaped pages, without credentials."""
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import x_session_collector as collector
import fetch_tweets
from x_identity import verify_handle


def article(author, ident, text, *, context='', pinned=False, long=False):
    button = "<button onclick=\"this.previousElementSibling.textContent='full long body';this.remove()\">Show more</button>" if long else ''
    return f'''<article data-testid="tweet">
      <div data-testid="socialContext">{'Pinned' if pinned else context}</div>
      <a href="/{author}/status/{ident}"><time datetime="2026-12-24T07:00:00Z">now</time></a>
      <div data-testid="tweetText">{text}</div>
      {button}
    </article>'''


class CorrectnessTests(unittest.TestCase):
    def test_identity_mismatch_rejected_and_rename_verified(self):
        profile = {'id': '820202258', 'user_name': 'old'}
        self.assertTrue(verify_handle(profile, 'new', lambda _: 'new'))
        with self.assertRaises(ValueError):
            verify_handle(profile, 'wrong', lambda _: 'someoneelse')

    def test_merge_preserves_full_body_and_metadata(self):
        old = dict(text='complete body', lang='en', conversation_id='42', in_reply_to_id='41',
                   is_quote=True, quoted_tweet_id='40', like_count=1)
        new = dict(text='complete', lang=None, conversation_id=None, in_reply_to_id=None,
                   is_quote=False, quoted_tweet_id=None, like_count=0)
        merged = fetch_tweets.merge_tweet(old, new)
        self.assertEqual(merged, dict(old, like_count=0))

    def test_browser_scenarios(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as playwright:
            options = {'headless': True}
            executable = os.getenv('X_BROWSER_EXECUTABLE')
            if executable:
                options['executable_path'] = executable
            browser = playwright.chromium.launch(**options)
            try:
                page = browser.new_page()
                # The social context link must never determine authorship.
                page.set_content('<div data-testid="socialContext"><a href="/tester">tester reposted</a></div>'
                                 + article('other', '999', '$NVDA is going to zero', context='tester reposted'))
                self.assertEqual(collector._article_records(page, 'tester', False), [])
                # Nested quoted articles cannot supply the outer author's identity.
                page.set_content(article('other', '998', 'outer ' + article('tester', '997', 'inner')))
                self.assertEqual(collector._article_records(page, 'tester', False), [])
                page.set_content(article('tester', '200', 'partial', long=True))
                rows = collector._article_records(page, 'tester', False)
                self.assertEqual(rows[0]['text'], 'full long body')
                # Replaying an expanded browser record preserves richer stored fields.
                old = dict(rows[0], text='full long body with additional text',
                           conversation_id='42', is_quote=True, quoted_tweet_id='41')
                merged = fetch_tweets.merge_tweet(old, rows[0])
                self.assertEqual(merged['text'], old['text'])
                self.assertEqual(merged['conversation_id'], '42')
                self.assertTrue(merged['is_quote'])
                # A renamed identity is checked before any browser collection can write.
                self.assertTrue(verify_handle({'id': '820202258', 'user_name': 'old'},
                                              'tester', lambda _: 'tester'))
                with self.assertRaises(ValueError):
                    verify_handle({'id': '820202258', 'user_name': 'old'}, 'tester', lambda _: 'other')
            finally:
                browser.close()

    def test_browser_pinned_timeline_scrolls_to_new_post(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as playwright:
            options = {'headless': True}
            if os.getenv('X_BROWSER_EXECUTABLE'):
                options['executable_path'] = os.environ['X_BROWSER_EXECUTABLE']
            browser = playwright.chromium.launch(**options)
            try:
                page = browser.new_page()
                pinned = article('tester', '100', 'old', pinned=True).replace('2026-12-24T07:00:00Z', '2026-12-22T07:00:00Z')
                new = article('tester', '200', 'new')
                boundary = article('tester', '90', 'older').replace('2026-12-24T07:00:00Z', '2026-12-22T06:00:00Z')
                html = pinned + '<div style="height:3000px"></div><div id="later"></div>' + (
                    '<script>window.addEventListener("scroll", () => {document.querySelector("#later").innerHTML = '
                    + repr(new + boundary) + ';}, {once:true});</script>')
                page.route('https://x.com/**', lambda route: route.fulfill(status=200, content_type='text/html', body=html))
                rows, crossed = collector._collect_timeline(page, 'tester', is_reply_tab=False,
                    max_scrolls=4, stop_ids=set(), cutoff_iso='2026-12-23T12:00:00+00:00')
                self.assertTrue(crossed)
                self.assertIn('200', {r['tweet_id'] for r in rows})
            finally:
                browser.close()

    def test_pinned_old_post_cannot_stop_before_scroll(self):
        old = {'tweet_id': '100', 'created_at': 'Wed Dec 23 01:00:00 +0000 2026', '_pinned': True}
        new = {'tweet_id': '200', 'created_at': 'Thu Dec 24 07:00:00 +0000 2026'}
        boundary = {'tweet_id': '90', 'created_at': 'Wed Dec 23 01:00:00 +0000 2026'}
        from unittest.mock import MagicMock
        page = MagicMock()
        page.goto.return_value = None
        with patch.object(collector, '_article_records', side_effect=[[old], [new, boundary]]):
            rows, crossed = collector._collect_timeline(page, 'tester', is_reply_tab=False,
                max_scrolls=3, stop_ids={'90'}, cutoff_iso='2026-12-23T12:00:00+00:00')
        self.assertTrue(crossed)
        self.assertIn('200', {r['tweet_id'] for r in rows})
        page.evaluate.assert_called()

    def test_rename_failure_leaves_files_unchanged(self):
        import json
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp) / 'bloggers' / 'stable'
            directory.mkdir(parents=True)
            profile = directory / 'profile.json'
            state = directory / 'state.json'
            profile.write_text(json.dumps({'id': '820202258', 'user_name': 'old'}), encoding='utf-8')
            state.write_text(json.dumps({'username': 'old'}), encoding='utf-8')
            before = {p: p.read_bytes() for p in (profile, state)}
            with patch.object(fetch_tweets, 'DATA_DIR', Path(temp)), \
                 patch('x_identity.resolve_user_id', return_value='different'), \
                 patch.object(collector, 'collect_user') as collect:
                with self.assertRaises(SystemExit):
                    fetch_tweets.fetch('new', False, blogger_id='stable')
                collect.assert_not_called()
            self.assertEqual(before, {p: p.read_bytes() for p in (profile, state)})
            self.assertFalse((directory / 'raw_tweets.json').exists())
