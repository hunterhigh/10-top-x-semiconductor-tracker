import importlib.util
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))


from raw_tweets import has_raw, migrate, read_raw, write_raw


def load_module(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / filename)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


FETCH = load_module("fetch_tweets", "fetch_tweets.py")
SESSION = load_module("x_session_collector", "x_session_collector.py")
ROSTER = load_module("roster", "roster.py")


class SessionCollectorContractTests(unittest.TestCase):
    class FakePage:
        class Locator:
            first = None

            def wait_for(self, **kwargs):
                return None

            def __init__(self):
                self.first = self

        def locator(self, selector):
            return self.Locator()

        def goto(self, *args, **kwargs):
            return None

        def evaluate(self, script):
            return None

        def wait_for_timeout(self, delay):
            return None

    def test_session_requires_both_cookie_secrets_without_echoing_values(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(SESSION.SessionCollectionError, "X_AUTH_TOKEN and X_CT0"):
                SESSION.session_cookies()
        cookies = SESSION.session_cookies("auth-secret", "csrf-secret")
        self.assertEqual([cookie["name"] for cookie in cookies], ["auth_token", "ct0"])
        self.assertEqual(cookies[0]["value"], "auth-secret")

    def test_normalizes_posts_threads_and_replies_and_filters_parent_context(self):
        base = {"tweet_id": "123", "created_at": "2026-07-24T04:00:00Z",
                "author_username": "tester", "text": "$NVDA view"}
        post = SESSION.normalize_article(base, "tester", is_reply_tab=False)
        self.assertEqual(post["kind"], "post")
        self.assertEqual(post["created_at"], "Fri Jul 24 04:00:00 +0000 2026")
        thread = SESSION.normalize_article({**base, "context_text": "Replying to @tester"}, "tester", is_reply_tab=True)
        self.assertEqual(thread["kind"], "self_thread")
        reply = SESSION.normalize_article({**base, "context_text": "Replying to @other"}, "tester", is_reply_tab=True)
        self.assertEqual(reply["kind"], "reply")
        self.assertEqual(reply["in_reply_to_username"], "other")
        self.assertIsNone(SESSION.normalize_article({**base, "author_username": "other"}, "tester", is_reply_tab=True))

    def test_rejects_records_without_stable_id_timestamp_or_timezone(self):
        base = {"tweet_id": "123", "created_at": "2026-07-24T04:00:00Z",
                "author_username": "tester", "text": "post"}
        for update in ({"tweet_id": "x"}, {"created_at": "bad"}, {"created_at": "2026-07-24T04:00:00"}):
            with self.subTest(update=update):
                self.assertIsNone(SESSION.normalize_article({**base, **update}, "tester", is_reply_tab=False))

    def test_normalized_contract_has_every_downstream_field(self):
        record = SESSION.normalize_article({
            "tweet_id": "123", "created_at": "2026-07-24T04:00:00Z",
            "author_username": "tester", "text": "plain text",
            "metric_labels": ["1,234 Likes. 2.5K Reposts. 7 Replies. 8.1K Views."],
        }, "tester", is_reply_tab=False)
        required = {
            "tweet_id", "kind", "url", "created_at", "text", "lang", "like_count",
            "retweet_count", "reply_count", "view_count",
            "conversation_id", "is_reply", "in_reply_to_id", "in_reply_to_username",
            "author_username", "is_retweet", "is_quote", "quoted_tweet_id",
            "retweeted_tweet_id", "entities", "cashtags",
        }
        self.assertEqual(set(record), required)
        self.assertEqual(record["like_count"], 1234)
        self.assertEqual(record["retweet_count"], 2500)
        self.assertEqual(record["reply_count"], 7)
        self.assertEqual(record["view_count"], 8100)

    def test_missing_engagement_labels_remain_unknown(self):
        row = SESSION.normalize_article({
            "tweet_id": "123", "created_at": "2026-07-24T04:00:00Z",
            "author_username": "tester", "text": "post", "metric_labels": ["Like", "Reply"],
        }, "tester", is_reply_tab=False)
        self.assertIsNone(row["like_count"])
        self.assertIsNone(row["reply_count"])

    def test_wrong_author_and_missing_text_are_ignored(self):
        base = {"tweet_id": "123", "created_at": "2026-07-24T04:00:00Z", "text": "x"}
        self.assertIsNone(SESSION.normalize_article({**base, "author_username": "else"}, "tester", is_reply_tab=False))
        self.assertIsNone(SESSION.normalize_article({**base, "author_username": "tester", "text": None}, "tester", is_reply_tab=False))

    def test_missing_cookie_does_not_expose_supplied_partial_secret(self):
        with self.assertRaises(SESSION.SessionCollectionError) as error:
            SESSION.session_cookies("very-secret", "")
        self.assertNotIn("very-secret", str(error.exception))

    def test_timeline_returns_only_after_crossing_saved_boundary(self):
        known = {"tweet_id": "100", "created_at": "Fri Jul 24 04:00:00 +0000 2026"}
        from unittest.mock import MagicMock
        page = MagicMock()
        page.goto.return_value = None
        with patch.object(SESSION, "_article_records", return_value=[known]):
            rows, crossed = SESSION._collect_timeline(
                page, "tester", is_reply_tab=False, max_scrolls=5,
                stop_ids={"100"}, cutoff_iso=None,
            )
        self.assertTrue(crossed)
        self.assertEqual(rows, [])
        page.evaluate.assert_called()

    def test_timeline_compares_time_boundary_as_timestamps(self):
        old = {"tweet_id": "90", "created_at": "Thu Jul 23 11:00:00 +0000 2026"}
        with patch.object(SESSION, "_article_records", return_value=[old]):
            rows, crossed = SESSION._collect_timeline(
                self.FakePage(), "tester", is_reply_tab=False, max_scrolls=5,
                stop_ids=set(), cutoff_iso="2026-07-23T12:00:00+00:00",
            )
        self.assertTrue(crossed)
        self.assertEqual(rows[0]["tweet_id"], "90")

    def test_timeline_stagnation_before_boundary_is_an_incomplete_failure(self):
        with patch.object(SESSION, "_article_records", return_value=[]):
            with self.assertRaisesRegex(SESSION.SessionCollectionError, "stopped advancing"):
                SESSION._collect_timeline(
                    self.FakePage(), "tester", is_reply_tab=False, max_scrolls=4,
                    stop_ids={"100"}, cutoff_iso=None,
                )


class RawTweetStorageTests(unittest.TestCase):
    def test_utc_month_boundaries_unknown_dates_and_incremental_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            account = Path(tmp)
            self.assertFalse(has_raw(account))
            rows = [
                {"tweet_id": "9", "created_at": "2027-01-01T01:30:00+02:00"},
                {"tweet_id": "10", "created_at": "Thu Dec 31 23:30:00 -0500 2026"},
                {"tweet_id": "8", "created_at": "bad"},
            ]
            write_raw(account, rows)
            store = account / "raw_tweets"
            self.assertTrue(has_raw(account))
            self.assertEqual([t["tweet_id"] for t in read_raw(account)], ["10", "9", "8"])
            for name, row in zip(["2026-12", "2027-01", "unknown"], rows):
                path = store / f"{name}.json"
                self.assertEqual(json.loads(path.read_bytes()), [row])
                os.utime(path, (1, 1))
            write_raw(account, rows + [{"tweet_id": "11", "created_at": "2027-01-10T11:00:00Z"}])
            self.assertEqual([p.name for p in store.iterdir() if p.stat().st_mtime != 1], ["2027-01.json"])
            self.assertEqual([t["tweet_id"] for t in read_raw(account)], ["11", "10", "9", "8"])

    def test_rejects_double_layout_and_duplicate_ids_across_months(self):
        with tempfile.TemporaryDirectory() as tmp:
            account = Path(tmp)
            row = {"tweet_id": "1", "created_at": "2026-12-25T00:00:00Z"}
            write_raw(account, [row])
            legacy = account / "raw_tweets.json"
            legacy.write_text("[]")
            for fn in (read_raw, has_raw):
                with self.assertRaisesRegex(ValueError, "both raw tweet layouts"):
                    fn(account)
            legacy.unlink()
            (account / "raw_tweets" / "2027-01.json").write_text(json.dumps([row]))
            with self.assertRaisesRegex(ValueError, "Duplicate tweet_id"):
                read_raw(account)

    def test_all_accounts_verified_before_switch_and_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bloggers"
            row = {"tweet_id": "1", "created_at": "2026-12-25T00:00:00Z", "text": "unchanged"}
            first, last = root / "first", root / "inactive"
            for account in (first, last):
                account.mkdir(parents=True)
                (account / "raw_tweets.json").write_text(json.dumps([row]))
            (last / "raw_tweets.json").write_text(json.dumps([row, row]))
            with self.assertRaisesRegex(ValueError, "Duplicate tweet_id"):
                migrate(root)
            self.assertTrue((first / "raw_tweets.json").exists())
            self.assertFalse((first / "raw_tweets").exists())
            (last / "raw_tweets.json").write_text(json.dumps([row]))
            migrate(root)
            for account in (first, last):
                self.assertFalse((account / "raw_tweets.json").exists())
                self.assertEqual(read_raw(account), [row])
            migrate(root, reverse=True)
            for account in (first, last):
                self.assertFalse((account / "raw_tweets").exists())
                self.assertEqual(read_raw(account), [row])


class FetchIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data = Path(self.temp.name) / "data"
        profile = self.data / "bloggers" / "stable" / "profile.json"
        profile.parent.mkdir(parents=True)
        profile.write_text(json.dumps({"id": "987", "user_name": "tester"}), encoding="utf-8")
        write_raw(profile.parent, [])

    def tearDown(self):
        self.temp.cleanup()

    def test_complete_collection_writes_existing_schema_and_source_receipt(self):
        collected = [{"tweet_id": "100", "kind": "reply", "created_at": "Fri Jul 24 04:00:00 +0000 2026",
                      "text": "$NVDA context", "author_username": "tester"}]
        with (patch.object(FETCH, "DATA_DIR", self.data),
              patch("x_session_collector.collect_user", return_value=collected)):
            FETCH.fetch("tester", False, blogger_id="stable")
        directory = self.data / "bloggers" / "stable"
        stored = read_raw(directory)
        state = json.loads((directory / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(stored[0]["tweet_id"], "100")
        self.assertEqual(stored[0]["kind"], "reply")
        self.assertEqual(state["newest_tweet_id"], "100")
        self.assertEqual(state["source"], "x_web_session")
        self.assertEqual(state["last_source_tweets_seen"], 1)

    def test_collection_failure_leaves_raw_and_state_unchanged(self):
        directory = self.data / "bloggers" / "stable"
        raw = directory / "raw_tweets" / "unknown.json"
        before = raw.read_bytes()
        with patch.object(FETCH, "DATA_DIR", self.data), \
             patch("x_session_collector.collect_user", side_effect=SESSION.SessionCollectionError("expired")):
            with self.assertRaises(SystemExit):
                FETCH.fetch("tester", False, blogger_id="stable")
        self.assertEqual(raw.read_bytes(), before)
        self.assertFalse((directory / "state.json").exists())

    def test_active_roster_contains_eleven_unique_accounts(self):
        rows = ROSTER.load_bloggers(ROOT / "config" / "bloggers.json")
        self.assertEqual(len(rows), 11)
        self.assertEqual(len({row["id"] for row in rows}), 11)
        self.assertEqual(len({row["username"].casefold() for row in rows}), 11)

    def test_engagement_is_finalized_once_at_24_hours_without_dropping_legacy_fields(self):
        initial = {"created_at": "Fri Jul 24 04:00:00 +0000 2026", "like_count": 2,
                   "retweet_count": 3, "reply_count": 4, "view_count": 5,
                   "quote_count": 6, "bookmark_count": 7}
        observed = {"like_count": 0, "retweet_count": 5, "reply_count": 8, "view_count": 13}
        early = datetime(2026, 7, 25, 3, 59, 59, tzinfo=timezone.utc)
        self.assertEqual(FETCH.merge_tweet(initial, observed, observed_at=early), initial)
        eligible = datetime(2026, 7, 25, 4, tzinfo=timezone.utc)
        empty = FETCH.merge_tweet(initial, {"like_count": None}, observed_at=eligible)
        self.assertEqual(empty, initial)
        captured = FETCH.merge_tweet(initial, observed, observed_at=eligible)
        self.assertEqual(captured, {**initial, **observed, "metrics_captured_at": eligible.isoformat()})
        later = FETCH.merge_tweet(captured, {"like_count": 88, "text": "full body"})
        self.assertEqual(later, {**captured, "text": "full body"})

    def test_duplicate_collection_is_idempotent_and_keeps_newest_watermark(self):
        directory = self.data / "bloggers" / "stable"
        row = {"tweet_id": "100", "created_at": "Fri Jul 24 04:00:00 +0000 2026", "text": "post"}
        write_raw(directory, [row])
        collected = [{**row, "kind": "post", "author_username": "tester"}]
        with patch.object(FETCH, "DATA_DIR", self.data), \
             patch("x_session_collector.collect_user", return_value=collected):
            FETCH.fetch("tester", False, blogger_id="stable")
        stored = read_raw(directory)
        state = json.loads((directory / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(len(stored), 1)
        self.assertEqual(state["newest_tweet_id"], "100")
        self.assertEqual(state["last_new_tweets_added"], 0)

    def test_backfill_without_a_time_bound_fails_before_collection(self):
        with patch.object(FETCH, "DATA_DIR", self.data), \
             patch("x_session_collector.collect_user") as collect:
            with self.assertRaises(SystemExit):
                FETCH.fetch("tester", True, blogger_id="stable")
        collect.assert_not_called()

    def test_profile_identity_mismatch_fails_before_collection(self):
        profile = self.data / "bloggers" / "stable" / "profile.json"
        profile.write_text(json.dumps({"id": "987", "user_name": "someone_else"}), encoding="utf-8")
        with patch.object(FETCH, "DATA_DIR", self.data), \
             patch("x_identity.resolve_user_id", return_value="someone_else"), \
             patch("x_session_collector.collect_user") as collect:
            with self.assertRaises(SystemExit):
                FETCH.fetch("tester", False, blogger_id="stable")
        collect.assert_not_called()

    def test_old_overlap_only_snapshot_succeeds_without_losing_watermark(self):
        directory = self.data / "bloggers" / "stable"
        state_path = directory / "state.json"
        state_path.write_text(json.dumps({
            "username": "tester", "newest_tweet_id": "500",
            "last_successful_fetch_utc": "2026-07-24T12:00:00+00:00",
        }), encoding="utf-8")
        older = [{"tweet_id": "499", "created_at": "Thu Jul 23 11:00:00 +0000 2026", "text": "old"}]
        with patch.object(FETCH, "DATA_DIR", self.data), \
             patch("x_session_collector.collect_user", return_value=older):
            FETCH.fetch("tester", False, blogger_id="stable")
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["newest_tweet_id"], "500")
        self.assertEqual(state["last_new_tweets_added"], 0)

    def test_no_api_key_provider_or_api_credentials_remain_in_production_entrypoints(self):
        fetch_source = (ROOT / "scripts" / "fetch_tweets.py").read_text(encoding="utf-8")
        scheduled = (ROOT / ".github" / "workflows" / "trihourly-sync.yml").read_text(encoding="utf-8")
        backfill = (ROOT / ".github" / "workflows" / "backfill.yml").read_text(encoding="utf-8")
        for content in (fetch_source, scheduled, backfill):
            self.assertNotIn("TWITTERAPI_KEY", content)
        for workflow in (scheduled, backfill):
            self.assertIn("--source public", workflow)
            self.assertNotIn("secrets.X_AUTH_TOKEN", workflow)
            self.assertNotIn("secrets.X_CT0", workflow)
        self.assertIn('state.get("source") != "x_public_mirror"', scheduled)

    def test_manual_acceptance_mode_reads_selected_branch_and_skips_paid_sync(self):
        workflow = (ROOT / ".github" / "workflows" / "trihourly-sync.yml").read_text(encoding="utf-8")
        self.assertIn("source_acceptance_only:", workflow)
        self.assertIn("x_session_acceptance:", workflow)
        self.assertIn("ref: ${{ github.ref }}", workflow)
        self.assertIn("inputs.source_acceptance_only != true", workflow)
        self.assertIn("python -m unittest discover -s tests -p", workflow)


if __name__ == "__main__":
    unittest.main()
