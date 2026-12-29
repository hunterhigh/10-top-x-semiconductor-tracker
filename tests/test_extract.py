import importlib.util
import io
import json
import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("extract_script", ROOT / "scripts" / "extract.py")
extract_script = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(extract_script)


class SyncWindowTests(unittest.TestCase):
    def test_earlier_of_seven_days_and_published_overlap(self):
        today = date(2027, 1, 3)
        with TemporaryDirectory() as temp, patch.object(extract_script, "DATA_DIR", Path(temp)):
            manifest = Path(temp) / "db" / "manifest.json"
            manifest.parent.mkdir()
            for cutoff, expected in [("2026-12-31", "2026-12-27"), ("2026-12-14", "2026-12-13")]:
                with self.subTest(cutoff=cutoff):
                    manifest.write_text(json.dumps({"date_range": ["2025-01-01", cutoff]}))
                    self.assertEqual(extract_script.sync_extract_since("", today), expected)

    def test_manual_override_and_strict_calendar_date(self):
        self.assertEqual(extract_script.sync_extract_since("2026-12-08"), "2026-12-08")
        for invalid in ("2026-02-29", "2026-1-1", "20261208", "2026-W50-2", "2026-12-08\nX=1"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                extract_script.sync_extract_since(invalid)

    def test_manual_backfill_preserves_successes_and_retries_only_gaps(self):
        with TemporaryDirectory() as temp, patch.object(extract_script, "DATA_DIR", Path(temp)):
            raw, extracted = extract_script.blogger_paths("test")
            tweets = [
                {"tweet_id": str(i), "created_at": "Tue Dec 08 12:00:00 +0000 2026", "conversation_id": "1"}
                for i in range(1, 6)
            ]
            tweets.append({"tweet_id": "6", "created_at": "Mon Dec 07 23:00:00 +0000 2026"})
            successes = {"1": {"prompt_version": "extract-v2"}, "2": {"prompt_version": "extract-v1"}}
            extract_script.save_json(raw, tweets)
            extract_script.save_json(extracted, {
                **successes, "3": {"error": True}, "4": {"missing_from_model": True},
            })
            client = Mock()
            response = client.responses.create.return_value
            response.usage.input_tokens, response.usage.output_tokens = 123, 45
            response.output_text = json.dumps({"results": [{"tweet_id": k} for k in ("3", "4", "5")]})
            argv = ["extract.py", "--user", "test", "--since", "2026-12-08", "--provider", "openai", "--missing-only"]
            with patch("sys.argv", argv), patch.object(extract_script, "get_client", return_value=client), \
                 patch("time.sleep"), patch("sys.stdout", new_callable=io.StringIO) as output:
                extract_script.main()
                extract_script.main()
            client.responses.create.assert_called_once()
            self.assertIn("3 selected, 0 failed", output.getvalue())
            self.assertIn("'input_tokens': 123", output.getvalue())
            result = extract_script.load_json(extracted, {})
            self.assertEqual(set(result), {"1", "2", "3", "4", "5"})
            self.assertEqual({k: result[k] for k in successes}, successes)
            for k in ("3", "4", "5"):
                self.assertEqual(result[k]["prompt_version"], "extract-v3")
                self.assertFalse(result[k].get("missing_from_model") or result[k].get("error"))


class ContextTests(unittest.TestCase):
    def run_extraction(self, tweets, done, results, *options):
        with TemporaryDirectory() as temp, patch.object(extract_script, "DATA_DIR", Path(temp)):
            raw, extracted = extract_script.blogger_paths("test")
            extract_script.save_json(raw, tweets)
            extract_script.save_json(extracted, done)
            client = Mock()
            client.responses.create.return_value.output_text = json.dumps({"results": results})
            argv = ["extract.py", "--user", "test", "--provider", "openai", *options]
            with patch("sys.argv", argv), patch.object(extract_script, "get_client", return_value=client), \
                    patch("time.sleep"):
                extract_script.main()
            client.responses.create.assert_called_once()
            return client.responses.create.call_args.kwargs, extract_script.load_json(extracted, {})

    def test_up_to_three_previous_successes_are_context_only(self):
        tweets = [{"tweet_id": str(i), "conversation_id": "1", "text": f"body-{i}"}
                  for i in range(7, 0, -1)]
        done = {str(i): {"prompt_version": "extract-v2"} for i in range(1, 7)}
        done["5"]["missing_from_model"] = True
        done["6"]["error"] = True
        request, data = self.run_extraction(tweets, done, [
            {"tweet_id": "3", "tickers": [{"reasons": ["body-3"]}]},
            {"tweet_id": "7", "tickers": [{"reasons": ["body-4"]}]},
        ], "--limit", "1")
        self.assertIn("already processed", request["input"])
        for i in (2, 3, 4, 7):
            self.assertIn(f"body-{i}", request["input"])
        for i in (1, 5, 6):
            self.assertNotIn(f"body-{i}", request["input"])
        self.assertEqual({k: data[k] for k in done}, done)
        self.assertEqual(data["7"]["tickers"][0]["reasons"], [])

    def test_quote_context_and_reason_origin_without_reextracting_history(self):
        tweets = [{"tweet_id": "3", "text": "I added on strong guidance",
                   "quoted_author": "someone", "quoted_text": "$MU earnings beat"},
                  {"tweet_id": "2", "text": "previous v3"}, {"tweet_id": "1", "text": "previous v2"}]
        done = {"1": {"prompt_version": "extract-v2"}, "2": {"prompt_version": "extract-v3"}}
        request, data = self.run_extraction(tweets, done, [
            {"tweet_id": "3", "tickers": [{"reasons": ["strong guidance", "earnings beat"]}]},
        ])
        self.assertIn("@someone", request["input"])
        self.assertIn("$MU earnings beat", request["input"])
        self.assertNotIn("previous", request["input"])
        self.assertEqual(data["3"]["tickers"][0]["reasons"], ["strong guidance"])
        self.assertEqual({k: data[k] for k in done}, done)


class AdaptiveChunkTests(unittest.TestCase):
    def test_failed_batch_is_bisected_without_reordering(self):
        calls = []

        def extractor(tweets):
            ids = [tweet["tweet_id"] for tweet in tweets]
            calls.append(ids)
            if len(tweets) > 2:
                return None
            return [{"tweet_id": tweet_id} for tweet_id in ids]

        tweets = [{"tweet_id": str(i)} for i in range(8)]
        leaves = extract_script.extract_with_adaptive_chunks(tweets, extractor)

        self.assertEqual([len(batch) for batch, _ in leaves], [2, 2, 2, 2])
        self.assertEqual(
            [tweet["tweet_id"] for batch, _ in leaves for tweet in batch],
            [str(i) for i in range(8)],
        )
        self.assertEqual([len(call) for call in calls], [8, 4, 2, 2, 4, 2, 2])

    def test_failed_singleton_is_returned_for_resumable_error_record(self):
        tweet = {"tweet_id": "1"}
        leaves = extract_script.extract_with_adaptive_chunks([tweet], lambda _: None)
        self.assertEqual(leaves, [([tweet], None)])


if __name__ == "__main__":
    unittest.main()
