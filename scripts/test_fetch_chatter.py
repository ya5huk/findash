"""Tests for fetch_chatter. Every AssetFeed reply is mocked and every number invented."""

from contextlib import redirect_stdout
from datetime import date, timedelta
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import urllib.error
import urllib.parse

import fetch_chatter
import migrate_db


TODAY = date(2026, 12, 24)  # Thursday
LAST_DAY = TODAY - timedelta(days=2)  # the delayed data ends the day before yesterday
KEY = "test-key"


def week(values, end=LAST_DAY):
    start = end - timedelta(days=len(values) - 1)
    return [
        {"date": (start + timedelta(days=i)).isoformat(), "value": value}
        for i, value in enumerate(values)
    ]


def by_day_type(end, weekday_value=100, weekend_value=20):
    days = [end - timedelta(days=offset) for offset in range(6, -1, -1)]
    return week([weekend_value if d.weekday() >= 5 else weekday_value for d in days], end)


class FakeApi:
    """Stands in for urlopen and records what would have been sent."""

    def __init__(self, series=None, errors=None, identifiers=None, error_code="error"):
        self.error_code = error_code
        self.series = series or {}
        self.errors = errors or {}
        self.identifiers = identifiers or {}
        self.requests = []

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(request.full_url).query))
        key = (query["class"], query["identifier"])
        status = self.errors.get(key) or (None if key in self.series else 422)
        if status:
            reply = json.dumps({"success": False, "error": {"code": self.error_code}}).encode()
            raise urllib.error.HTTPError(request.full_url, status, "error", {}, io.BytesIO(reply))
        identifier = self.identifiers.get(key, key[1])
        body = {
            "success": True,
            "data": {
                "asset": {"class": key[0], "identifier": identifier, "name": f"{key[1]} name"},
                "kind": "mentions",
                "unit": "mentions per day",
                "days": 7,
                "series": self.series[key],
            },
            "meta": None,
        }
        return io.BytesIO(json.dumps(body).encode())


class ChatterTestCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name).resolve() / "finance.db"
        migrate_db.initialize(self.db)
        with sqlite3.connect(self.db) as con:
            self.account = con.execute(
                "INSERT INTO accounts(name,kind,institution,currency) VALUES(?,?,?,?)",
                ("Broker", "brokerage", "Test institution", "USD"),
            ).lastrowid
        con.close()

    def hold(self, ticker, asset_class="stock", shares=3, sold=0):
        con = sqlite3.connect(self.db)
        with con:
            security = con.execute(
                "INSERT INTO securities(ticker,asset_class,currency) VALUES(?,?,?)",
                (ticker, asset_class, "USD"),
            ).lastrowid
            for side, amount, day in (("buy", shares, "2026-01-05"), ("sell", sold, "2026-02-05")):
                if amount:
                    con.execute(
                        """INSERT INTO trades(date,account_id,security_id,side,shares,
                                              price_minor,currency)
                           VALUES(?,?,?,?,?,?,?)""",
                        (day, self.account, security, side, amount, 777777, "USD"),
                    )
        con.close()

    def run_script(self, api, environ=None, extra=()):
        out = io.StringIO()
        environ = {"ASSETFEED_API_KEY": KEY} if environ is None else environ
        with patch.object(fetch_chatter.urllib.request, "urlopen", api), redirect_stdout(out):
            code = fetch_chatter.main(
                ["--db", str(self.db), *extra], environ=environ, today=TODAY.isoformat()
            )
        return code, out.getvalue()


class RequestTests(ChatterTestCase):
    def test_skips_without_a_key_and_sends_nothing(self):
        self.hold("ACME")
        api = FakeApi()
        code, out = self.run_script(api, environ={})
        self.assertEqual(code, 0)
        self.assertIn("ASSETFEED_API_KEY is not set", out)
        self.assertEqual(api.requests, [])

    def test_sends_only_the_ticker_of_held_securities(self):
        self.hold("ACME", shares=3)
        self.hold("GONE", shares=2, sold=2)
        api = FakeApi({("stock", "ACME"): week([50] * 7)})
        self.run_script(api)
        self.assertEqual(len(api.requests), 1)
        request = api.requests[0]
        self.assertEqual(
            request.full_url,
            "https://api.assetfeed.com/api/v2/get_chart_data"
            "?class=stock&identifier=ACME&kind=mentions&days=7",
        )
        self.assertEqual(request.get_header("Authorization"), f"Bearer {KEY}")
        self.assertIsNone(request.data)

    def test_maps_crypto_and_skips_what_it_cannot_match_safely(self):
        self.hold("BTC.CRYPTO", asset_class="crypto")
        self.hold("ACME.LSE")
        self.hold("FUND", asset_class="mutual_fund")
        api = FakeApi({("crypto", "BTC"): week([50] * 7)}, identifiers={("crypto", "BTC"): "bitcoin"})
        _, out = self.run_script(api)
        self.assertEqual(len(api.requests), 1)
        self.assertIn("Nothing unusual: BTC.CRYPTO", out)
        self.assertIn("Not checked (no safe match): ACME.LSE, FUND", out)

    def test_falls_back_to_the_etf_class(self):
        self.hold("IDXX")
        api = FakeApi({("etf", "IDXX"): week([50] * 7)})
        _, out = self.run_script(api)
        self.assertEqual(len(api.requests), 2)
        self.assertIn("Nothing unusual: IDXX", out)

    def test_a_different_asset_in_the_reply_is_not_used(self):
        self.hold("ACME")
        api = FakeApi(
            {("stock", "ACME"): week([10, 10, 10, 10, 10, 10, 900])},
            identifiers={("stock", "ACME"): "ACMX"},
        )
        _, out = self.run_script(api)
        self.assertIn("Not found in AssetFeed: ACME", out)
        self.assertNotIn("900", out)

    def test_a_rejected_key_or_a_rate_limit_stops_the_run(self):
        self.hold("AAAA")
        self.hold("BBBB")
        for status, text in ((401, "rejected the API key"), (429, "rate or monthly limit")):
            api = FakeApi(errors={("stock", "AAAA"): status})
            code, out = self.run_script(api)
            self.assertEqual(code, 0)
            self.assertEqual(len(api.requests), 1)
            self.assertIn(text, out)
            self.assertIn("Not checked (stopped early): AAAA, BBBB", out)

    def test_a_longer_window_can_be_asked_for(self):
        self.hold("ACME")
        api = FakeApi({("stock", "ACME"): week([50] * 30)})
        self.run_script(api, extra=["--days", "30"])
        self.assertTrue(api.requests[0].full_url.endswith("&days=30"))

    def test_a_window_the_key_does_not_include_is_explained(self):
        self.hold("ACME")
        api = FakeApi(errors={("stock", "ACME"): 403}, error_code="tier_restricted")
        _, out = self.run_script(api, extra=["--days", "30"])
        self.assertIn("does not include 30 days", out)
        self.assertNotIn("rejected", out)

    def test_an_exhausted_limit_is_said_in_words(self):
        self.hold("ACME")
        for status in (402, 429):
            _, out = self.run_script(FakeApi(errors={("stock", "ACME"): status}))
            self.assertIn("rate or monthly limit reached", out)

    def test_the_report_says_how_recent_the_counts_are(self):
        self.hold("ACME")
        _, out = self.run_script(FakeApi({("stock", "ACME"): week([50] * 7)}))
        self.assertIn(f"Counts run up to {LAST_DAY.isoformat()}.", out)

    def test_a_network_failure_is_a_warning(self):
        self.hold("ACME")

        def offline(request, timeout=None):
            raise urllib.error.URLError("offline")

        code, out = self.run_script(offline)
        self.assertEqual(code, 0)
        self.assertIn("could not reach AssetFeed", out)


class ComparisonTests(ChatterTestCase):
    def report(self, series, ticker="ACME", asset_class="stock"):
        self.hold(ticker, asset_class=asset_class)
        symbol = ticker.split(".")[0]
        kind = "crypto" if asset_class == "crypto" else "stock"
        _, out = self.run_script(FakeApi({(kind, symbol): series}))
        return out

    def test_reports_a_busy_latest_day(self):
        #        Wed  Thu  Fri  Sat Sun  Mon  Tue
        out = self.report(week([100, 120, 110, 30, 20, 90, 300]))
        self.assertIn("Talked about more than usual:", out)
        self.assertIn(
            "ACME (ACME name): 300 mentions on 2026-12-22, usual 105 (2.9x)", out
        )

    def test_quiet_weekends_never_make_a_normal_week_look_busy(self):
        for offset in range(7):
            end = LAST_DAY - timedelta(days=offset)
            judged = fetch_chatter.compare(by_day_type(end), weekdays_only=True)
            self.assertFalse(judged.busy, end.strftime("%A"))
            self.assertEqual(judged.value, 100, end.strftime("%A"))
            self.assertLess(date.fromisoformat(judged.day).weekday(), 5)

    def test_a_weekend_day_is_not_judged_for_stocks(self):
        out = self.report(week([100, 100, 100, 100, 100, 20, 900], end=date(2026, 12, 20)))
        self.assertIn("Nothing unusual: ACME", out)

    def test_crypto_uses_every_day(self):
        out = self.report(
            week([100, 100, 100, 100, 400], end=date(2026, 12, 20)),
            ticker="BTC.CRYPTO",
            asset_class="crypto",
        )
        self.assertIn("400 mentions on 2026-12-20, usual 100 (4.0x)", out)

    def test_a_handful_of_mentions_is_not_news(self):
        out = self.report(week([1, 1, 1, 0, 0, 1, 9]))
        self.assertIn("Nothing unusual: ACME", out)

    def test_too_few_days_to_compare(self):
        out = self.report(week([100, 100, 500]))
        self.assertIn("Not enough days to compare: ACME", out)


if __name__ == "__main__":
    unittest.main()
