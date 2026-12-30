import importlib.util
import json
import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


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
        self.assertEqual(extract_script.sync_extract_since("2028-02-29"), "2028-02-29")
        for invalid in ("2026-02-29", "2026-1-1", "20261208", "2026-W50-2", "2028-02-29\nX=1"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                extract_script.sync_extract_since(invalid)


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
