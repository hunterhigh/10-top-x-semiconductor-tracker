import io
import json
import sys
from contextlib import redirect_stdout
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import prices  # noqa: E402


class FakeResponse:
    def __init__(self, rows, status_code=200):
        self.rows = rows
        self.status_code = status_code

    def json(self):
        return self.rows

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeRequests:
    def __init__(self, response):
        self.response = response

    def get(self, url, params=None, timeout=None):
        return self.response


class PriceProviderStateTests(unittest.TestCase):
    def fetch_us(self, ak, cached):
        provider = prices.AkshareUSProvider.__new__(prices.AkshareUSProvider)
        provider._ak = ak
        doc = {
            "ticker": "ABC", "price_symbol": "ABC", "ticker_mapped": True,
            "currency": "USD", "exchange": "NASDAQ", "first_mention": "2025-12-30",
        }
        with patch.object(prices, "load_cache", return_value={"series": cached}), \
                patch.object(prices, "save_cache"), patch.object(prices.time, "sleep"):
            return prices.fetch_one(doc, {}, {"akshare_us": provider}, {"n": 0}, False,
                                    "2026-12-29", "2025-12-30")

    def test_missing_akshare_function_retries_even_without_cache(self):
        for cached in ([], [{"date": "2026-11-13", "close": 100}]):
            with self.subTest(cached=cached):
                series, _, _, _, _, source = self.fetch_us(SimpleNamespace(), cached)
                self.assertEqual(series, cached)
                self.assertEqual(source["status"], "retryable_error")
                self.assertIn("AttributeError", source["reason"])

    def test_akshare_parse_failure_retries_only_for_known_prices(self):
        fetch = Mock(side_effect=IndexError("invalid response"))
        ak = SimpleNamespace(stock_us_hist_sina=fetch)
        *_, source = self.fetch_us(ak, [])
        self.assertEqual(source["status"], "unsupported")
        fetch.assert_called_once_with(symbol="ABC", adjust="")
        fetch.reset_mock()
        cached = [{"date": "2026-11-13", "close": 100}]
        series, _, _, _, _, source = self.fetch_us(ak, cached)
        self.assertEqual(series, cached)
        self.assertEqual(source["status"], "retryable_error")
        self.assertEqual(fetch.call_count, prices.RETRY)

    def test_manual_recovery_rechecks_only_empty_us_misses(self):
        doc = {"ticker": "ABC", "price_symbol": "ABC", "ticker_mapped": True, "exchange": "US",
               "currency": "USD", "first_mention": "2026-07-31",
               "price_source_state": {"status": "unsupported", "next_retry_at": "2099-01-01T00:00:00+00:00"}}
        provider = Mock()
        provider.fetch_daily.return_value = [{"date": "2026-12-28", "close": 42}]
        args = (doc, {}, {"akshare_us": provider}, {"n": 0}, False, "2026-12-29")
        with patch.object(prices, "load_cache", return_value=None), patch.object(prices, "save_cache"):
            self.assertEqual(prices.fetch_one(*args)[-1]["status"], "unsupported")
            provider.fetch_daily.assert_not_called()
            self.assertEqual(prices.fetch_one(*args, retry_unsupported_us=True)[-1]["status"], "supported")
            provider.fetch_daily.assert_called_once()

    def test_empty_refresh_keeps_stale_series_and_complete_history(self):
        cached = [{"date": "2025-12-30", "close": 80}, {"date": "2026-11-13", "close": 100}]
        ak = SimpleNamespace(stock_us_hist_sina=Mock(return_value=[]))
        series, status, _, _, history, source = self.fetch_us(ak, cached)
        self.assertEqual(series, cached)
        self.assertEqual(status, "partial")
        self.assertEqual(history["status"], "ok")
        self.assertEqual(source["status"], "retryable_error")
        self.assertEqual(source["reason"], "provider_returned_no_new_closes:latest=2026-11-13")
        self.assertEqual(datetime.fromisoformat(source["next_retry_at"]) -
                         datetime.fromisoformat(source["checked_at"]), timedelta(hours=3))
        report = prices.us_price_summary([{"price_source_state": source, "price_series": series}],
                                         date(2026, 12, 29))
        self.assertEqual(report, {"total": 1, "stale": 1, "latest_close": "2026-11-13"})

    def test_summary_only_counts_us_prices_and_allows_five_days(self):
        docs = [{"price_source_state": {"provider": provider}, "price_series": [{"date": day}]}
                for provider, day in (("akshare_us", "2026-12-23"), ("akshare_us", "2026-12-24"),
                                      ("eodhd", "2026-12-29"))]
        self.assertEqual(prices.us_price_summary(docs, date(2026, 12, 29)),
                         {"total": 2, "stale": 1, "latest_close": "2026-12-24"})

    def provider(self, rows):
        counter = {"n": 0}
        provider = prices.EODHDProvider("test-key", counter)
        provider._requests = FakeRequests(FakeResponse(rows))
        return provider, counter

    def fetch_eodhd(self, provider):
        doc = {"ticker": "ABC", "price_symbol": "ABC.KS", "currency": "KRW",
               "exchange": "KO", "ticker_mapped": True}
        cache = {"series": [{"date": "2026-11-13", "close": 90.0}]}
        output = io.StringIO()
        with patch.object(prices, "load_cache", return_value=cache), patch.object(prices.time, "sleep"), \
                redirect_stdout(output):
            series, status, _, reason, history, source = prices.fetch_one(
                doc, {}, {"eodhd": provider}, provider._calls, False, "2026-12-29", "2025-12-30",
            )
        self.assertEqual(series, cache["series"])
        self.assertEqual(status, "partial")
        doc.update(price_reason=reason, price_history_52w=history, price_source_state=source)
        queue = {}
        prices.update_enrichment_queue(queue, doc, "2025-12-30")
        text = output.getvalue() + json.dumps([doc, queue])
        self.assertFalse(any(value in text for value in ("api_token=", "https://", provider._key)))
        return source

    def test_eodhd_failure_never_copies_authenticated_url_to_logs_or_data(self):
        url = "https://example.invalid/fixture?api_token=" + "synthetic-secret"
        for failure in (TimeoutError(url), FakeResponse({"message": url}),
                        FakeResponse([{"date": "2026-12-28", "close": url}]),
                        FakeResponse([], 500), FakeResponse([], 503), Mock(status_code=200, json=Mock(side_effect=ValueError(url)))):
            provider = prices.EODHDProvider("synthetic-secret", {"n": 0})
            provider._requests = Mock(get=Mock(side_effect=[failure] * prices.RETRY))
            source = self.fetch_eodhd(provider)
            self.assertEqual(source["status"], "retryable_error")
            self.assertEqual(provider._calls["n"], prices.RETRY)
            self.assertEqual(datetime.fromisoformat(source["next_retry_at"]) -
                             datetime.fromisoformat(source["checked_at"]), timedelta(hours=3))

    def test_eodhd_search_error_does_not_expose_url_or_change_cooldown(self):
        provider = prices.EODHDProvider("synthetic-secret", {"n": 0})
        failure = TimeoutError("https://example.invalid/fixture?api_token=" + provider._key)
        provider._requests = Mock(get=Mock(side_effect=[FakeResponse([], 404), failure]))
        source = self.fetch_eodhd(provider)
        self.assertEqual(source["status"], "unsupported")
        self.assertEqual(source["http_status"], 404)
        self.assertEqual(provider._calls["n"], 2)
        self.assertEqual(datetime.fromisoformat(source["next_retry_at"]) -
                         datetime.fromisoformat(source["checked_at"]), timedelta(days=30))

    def test_eodhd_authentication_and_quota_keep_distinct_outcomes(self):
        for code in (401, 403, 402, 429):
            provider, calls = self.provider([])
            provider._requests = FakeRequests(FakeResponse([], code))
            if code in (401, 403):
                for _ in range(2):
                    state = self.fetch_eodhd(provider)
                    self.assertEqual(state["status"], "retryable_error")
                    self.assertEqual(state["http_status"], code)
            else:
                self.assertEqual(self.fetch_eodhd(provider)["status"], "deferred")
            self.assertEqual(calls["n"], 1)

    def test_eodhd_authentication_on_lookup_or_resolved_symbol_stops_provider(self):
        found = FakeResponse([{"Code": "ABC", "Exchange": "KO", "Currency": "KRW"}])
        for code, replies in [(401, [FakeResponse([], 404), FakeResponse([], 401)]),
                              (403, [FakeResponse([], 404), found, FakeResponse([], 403)])]:
            provider, calls = self.provider([])
            get = Mock(side_effect=replies)
            provider._requests = Mock(get=get)
            for _ in range(2):
                state = self.fetch_eodhd(provider)
                self.assertEqual(state["status"], "retryable_error")
                self.assertEqual(state["http_status"], code)
            self.assertEqual(get.call_count, len(replies))
            self.assertEqual(calls["n"], len(replies))

    def test_eodhd_rejection_keeps_published_closes_when_cache_is_missing(self):
        old = [{"date": "2025-12-30", "close": 90.0}]
        doc = {"ticker": "ABC", "price_symbol": "ABC.KS", "currency": "KRW",
               "exchange": "KO", "ticker_mapped": True, "price_series": old}
        provider, calls = self.provider([])
        provider._requests = FakeRequests(FakeResponse([], 401))
        with patch.object(prices, "load_cache", return_value=None), patch.object(prices, "save_cache") as save:
            for force in (False, True):
                series, status, _, _, history, source = prices.fetch_one(
                    doc, {}, {"eodhd": provider}, calls, force, "2026-12-29", "2025-12-30")
                self.assertEqual((series, status, history["status"]), (old, "partial", "ok"))
                self.assertEqual(source["status"], "retryable_error")
            save.assert_not_called()
            self.assertEqual(calls["n"], 1)

    def test_quota_rejection_stops_every_later_request_in_the_run(self):
        for code in (402, 429):
            provider, calls = self.provider([])
            get = Mock(return_value=FakeResponse([], code))
            provider._requests = Mock(get=get)
            for _ in range(3):
                self.assertEqual(self.fetch_eodhd(provider)["status"], "deferred")
            get.assert_called_once()
            self.assertEqual(calls["n"], 1)

    def test_budget_is_shared_by_all_runs_of_one_utc_day(self):
        today = prices.datetime.now(prices.timezone.utc).date().isoformat()
        for saved, expected in (({"date": today, "calls": 20}, 20), ({"date": "2020-01-01", "calls": 20}, 0), (None, 0)):
            with patch.object(prices, "load_json", return_value=saved), patch.object(prices, "AkshareUSProvider"), \
                    patch.object(prices, "auth_status_path", return_value=None), \
                    patch.dict("os.environ", EODHD_API_KEY="test-key"):
                providers, calls = prices.build_providers(None)
            self.assertEqual(calls["n"], expected)
            get = Mock(return_value=FakeResponse([{"date": "2026-12-28", "close": 9}]))
            providers["eodhd"]._requests = Mock(get=get)
            if expected == 20:
                self.assertEqual(self.fetch_eodhd(providers["eodhd"])["status"], "deferred")
                get.assert_not_called()

    def test_one_successful_eodhd_answer_per_utc_day(self):
        now = prices.datetime.now(prices.timezone.utc)
        doc = {"ticker": "ABC", "price_symbol": "ABC.KS", "currency": "KRW", "exchange": "KO", "ticker_mapped": True}
        for checked, requests in ((now, 0), (now - timedelta(days=1), 1)):
            provider, calls = self.provider([{"date": "2026-12-29", "close": 101}])
            cache = {"series": [{"date": "2026-12-28", "close": 100}],
                     "price_source_state": {"status": "supported", "checked_at": checked.isoformat()}}
            with patch.object(prices, "load_cache", return_value=cache), patch.object(prices, "save_cache"):
                _, status, *_, source = prices.fetch_one(doc, {}, {"eodhd": provider}, calls, False, "2026-12-29")
            self.assertEqual((status, source["status"], calls["n"]), ("ok", "supported", requests))

    def test_stalest_non_us_close_is_requested_first(self):
        won = lambda day: {"currency": "KRW", "price_series": [{"date": day, "close": 1}]}
        docs = [won("2026-12-29"), won("2026-11-25"), {"currency": "KRW"}, {"currency": "USD"}]
        self.assertEqual(sorted(docs, key=prices.non_us_order), [docs[3], docs[2], docs[1], docs[0]])

    def test_search_auto_selects_only_one_exact_code_and_currency(self):
        provider, counter = self.provider([
            {"Code": "000660", "Exchange": "KO", "Currency": "KRW"},
            {"Code": "000660", "Exchange": "US", "Currency": "USD"},
            {"Code": "000661", "Exchange": "KO", "Currency": "KRW"},
        ])
        self.assertEqual(provider.resolve_symbol("000660.KS", "KRW"), "000660.KO")
        self.assertEqual(counter["n"], 1)

    def test_search_does_not_guess_when_exact_candidates_are_ambiguous(self):
        provider, _ = self.provider([
            {"Code": "ABC", "Exchange": "X", "Currency": "USD"},
            {"Code": "ABC", "Exchange": "Y", "Currency": "USD"},
        ])
        self.assertIsNone(provider.resolve_symbol("ABC", "USD"))

    def test_queue_is_keyed_by_instrument_and_clears_on_completion(self):
        queue = {"items": {}}
        doc = {
            "ticker": "ABC",
            "instrument": {"instrument_id": "US:ABC"},
            "price_history_52w": {"status": "pending", "reason": "budget"},
            "price_source_state": {
                "provider": "eodhd", "provider_symbol": "ABC.US", "status": "deferred",
                "reason": "budget", "attempts": 1, "next_retry_at": "2026-07-21T06:00:00+00:00",
            },
        }
        prices.update_enrichment_queue(queue, doc, "2025-07-21")
        self.assertIn("US:ABC", queue["items"])
        doc["price_history_52w"] = {"status": "ok"}
        prices.update_enrichment_queue(queue, doc, "2025-07-21")
        self.assertNotIn("US:ABC", queue["items"])


if __name__ == "__main__":
    unittest.main()
