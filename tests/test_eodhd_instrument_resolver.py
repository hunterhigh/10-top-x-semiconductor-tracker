"""Regression tests for fail-closed US symbol resolution."""

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import resolve_tickers_eodhd as resolver  # noqa: E402


NASDAQ = """Symbol|Security Name|Market Category|Test Issue|Financial Status|Round Lot Size|ETF|NextShares
ADTN|ADTRAN Holdings, Inc. - Common Stock|Q|N|N|100|N|N
ABCW|Example Corp. - Warrant|S|N|N|100|N|N
QQQ|Invesco QQQ Trust, Series 1|G|N|N|100|Y|N
ZTEST|Example Test - Common Stock|G|Y|N|100|N|N
DUP|Duplicate Inc. - Common Stock|G|N|N|100|N|N
File Creation Time: 1230202618:00|||||||
"""
OTHER = """ACT Symbol|Security Name|Exchange|CQS Symbol|ETF|Round Lot Size|Test Issue|NASDAQ Symbol
KODK|Eastman Kodak Company Common Stock|N|KODK|N|100|N|KODK
TSM|Taiwan Semiconductor Manufacturing Company Ltd. American Depositary Shares|N|TSM|N|100|N|TSM
AR|Antero Resources Corporation Common Stock|N|AR|N|100|N|AR
DUP|Duplicate Inc. Common Stock|N|DUP|N|100|N|DUP
File Creation Time: 1230202618:00|||||||
"""


def directory(url, timeout):
    return Mock(text=NASDAQ if "nasdaqlisted" in url else OTHER)


class SymbolDirectoryTests(unittest.TestCase):
    def setUp(self):
        self.listings = resolver.load_directory(directory)

    def reason(self, symbol, hint):
        return resolver.select_us_equity(symbol, hint, self.listings)[1]

    def test_exact_symbol_and_company_are_verified(self):
        for symbol, hint in (("ADTN", "Adtran"), ("KODK", "Eastman Kodak"),
                             ("TSM", "Taiwan Semiconductor Manufacturing")):
            self.assertIsNone(self.reason(symbol, hint))

    def test_everything_else_stays_unverified_with_a_reason(self):
        for symbol, hint, reason in (
            ("SPX", "S&P 500", "not_in_us_symbol_directory"), ("QQQ", "Invesco QQQ", "etf_not_auto_resolved"),
            ("ABCW", "Example", "not_common_equity"), ("ZTEST", "Example Test", "test_issue"),
            ("DUP", "Duplicate", "ambiguous_us_symbol"), ("ADTN", "Another Company", "company_name_mismatch"),
            ("AR", "Ant", "company_name_mismatch"),
        ):
            with self.subTest(symbol=symbol):
                self.assertEqual(self.reason(symbol, hint), reason)

    def test_existing_mappings_are_not_touched(self):
        review = {"unverified": [{"symbol": "ADTN", "company_name_hint": "Adtran"},
                                 {"symbol": "KODK", "company_name_hint": "Eastman Kodak"},
                                 {"symbol": "TSM", "company_name_hint": "Taiwan Semiconductor"}]}
        known = {"exchange": "US", "currency": "USD", "price_symbol": "ADTN", "verified": True}
        resolved, audit = resolver.resolve(
            review, {"ADTN": known, "TSM": {"verification_status": "manual_reviewed_unresolved"}}, self.listings)
        self.assertEqual(list(resolved), ["KODK"])
        self.assertEqual(resolved["KODK"]["instrument_id"], "US:KODK")
        self.assertEqual([row["symbol"] for row in audit], ["KODK"])

    def test_failed_or_cut_off_download_changes_nothing(self):
        for get in (Mock(side_effect=resolver.requests.ConnectionError("https://private.invalid")),
                    Mock(return_value=Mock(text=NASDAQ.rsplit("File", 1)[0]))):
            output = io.StringIO()
            with patch.object(resolver, "load_directory", side_effect=lambda: LOAD(get)), \
                    patch.object(resolver, "save_json") as save, \
                    patch.object(sys, "argv", ["resolve", "--apply"]), redirect_stdout(output):
                self.assertEqual(resolver.main(), 0)
            save.assert_not_called()
            self.assertNotIn("https://", output.getvalue())

    def test_unchanged_queue_does_not_rewrite_the_audit(self):
        with tempfile.TemporaryDirectory() as temp:
            review, tmap, audit = (Path(temp) / name for name in ("review.json", "map.json", "audit.json"))
            review.write_text(json.dumps({"unverified": [{"symbol": "SPX", "company_name_hint": "S&P 500"}]}))
            tmap.write_text("{}")
            with patch.multiple(resolver, REVIEW_PATH=review, TMAP_PATH=tmap, AUDIT_PATH=audit), \
                    patch.object(resolver, "load_directory", return_value=self.listings), \
                    patch.object(sys, "argv", ["resolve", "--apply"]), redirect_stdout(io.StringIO()):
                resolver.main()
                first = audit.read_bytes()
                resolver.main()
            self.assertEqual(audit.read_bytes(), first)


LOAD = resolver.load_directory


if __name__ == "__main__":
    unittest.main()
