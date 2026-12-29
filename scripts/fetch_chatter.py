#!/usr/bin/env python3
"""
fetch_chatter.py - which held tickers are being mentioned more than usual.

Reads current holdings from the local database (read-only), asks AssetFeed for the
daily mention counts of each ticker over the last 7 days (--days asks for more),
and prints a short report. Only the ticker symbol and asset class are sent. Nothing is written.

The key is read from ASSETFEED_API_KEY. Without it the script skips.

The data is delayed, so the report uses the newest dates that arrive. Stock and
ETF mentions fall on weekends, so for them only weekdays are compared.
"""

from __future__ import annotations

import argparse
from datetime import date
import http.client
import json
import os
from pathlib import Path
import re
import sqlite3
from statistics import median
import sys
from typing import NamedTuple, Optional
import urllib.error
import urllib.parse
import urllib.request

from findash_core.accounting import AccountingEngine
from findash_core.db import connect_db
from findash_core.migrations import UninitializedDatabaseError


API_URL = "https://api.assetfeed.com/api/v2/get_chart_data"
DEFAULT_DB = Path(__file__).resolve().parent.parent / "data" / "finance.db"
DAYS = 7
DAY_CHOICES = (3, 7, 14, 30, 90, 180, 365)  # the windows AssetFeed accepts
MIN_COMPARABLE_DAYS = 3
MIN_MENTIONS = 10
BUSY_RATIO = 2.0
STOCK_TICKER = re.compile(r"[A-Z]{1,5}(\.[AB])?")
CRYPTO_TICKER = re.compile(r"[A-Z0-9]{2,10}")


class Comparison(NamedTuple):
    day: str
    value: int
    usual: float
    busy: bool


class ApiStopped(Exception):
    """The API cannot be used for the rest of this run."""


def compare(series: list[dict], *, weekdays_only: bool) -> Optional[Comparison]:
    """Compare the newest day with the median of the earlier days of the window."""

    points = sorted(
        (str(point["date"]), int(point["value"]))
        for point in series
        if point.get("value") is not None
    )
    if weekdays_only:
        points = [p for p in points if date.fromisoformat(p[0]).weekday() < 5]
    if len(points) <= MIN_COMPARABLE_DAYS:
        return None
    day, value = points[-1]
    usual = median(count for _, count in points[:-1])
    busy = value >= MIN_MENTIONS and value >= BUSY_RATIO * usual
    return Comparison(day, value, usual, busy)


def lookup_for(ticker: str, asset_class: Optional[str]) -> tuple[tuple[str, ...], str]:
    """Return the AssetFeed classes to try and the identifier; no classes means skip."""

    if asset_class == "crypto" or ticker.endswith(".CRYPTO"):
        symbol = ticker.removesuffix(".CRYPTO")
        return (("crypto",) if CRYPTO_TICKER.fullmatch(symbol) else ()), symbol
    # A suffix such as .LSE names a foreign listing that a bare symbol would not match.
    if asset_class in ("mutual_fund", "bond") or not STOCK_TICKER.fullmatch(ticker):
        return (), ticker
    if asset_class in ("etf", "benchmark"):
        return ("etf", "stock"), ticker
    return ("stock", "etf"), ticker


def error_code(error: urllib.error.HTTPError) -> Optional[str]:
    try:
        return json.load(error)["error"]["code"]
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError):
        return None


def fetch_mentions(
    key: str, asset_class: str, identifier: str, days: int = DAYS
) -> Optional[dict]:
    """Return the reply's data object, or None when AssetFeed has no such series."""

    query = urllib.parse.urlencode(
        {"class": asset_class, "identifier": identifier, "kind": "mentions", "days": days}
    )
    request = urllib.request.Request(
        f"{API_URL}?{query}",
        headers={
            "Authorization": f"Bearer {key}",
            "Accept": "application/json",
            "User-Agent": "findash-fetch-chatter",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            data = json.load(response)["data"]
    except urllib.error.HTTPError as error:
        if error.code in (404, 422):
            return None
        if error.code == 403 and error_code(error) == "tier_restricted":
            raise ApiStopped(
                f"This AssetFeed key does not include {days} days of history, "
                "run again with a smaller --days"
            )
        if error.code in (401, 403):
            raise ApiStopped("AssetFeed rejected the API key or the request")
        if error.code in (402, 429):
            raise ApiStopped("AssetFeed rate or monthly limit reached, try again later")
        raise ApiStopped(f"AssetFeed answered HTTP {error.code}")
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
        raise ApiStopped("could not reach AssetFeed or read its reply")
    # A short unknown ticker finds nothing, a longer one may match by name:
    # keep a stock or ETF reply only when it is for the symbol we asked about.
    if asset_class != "crypto" and str(data["asset"]["identifier"]).upper() != identifier:
        return None
    return data


def held_securities(db_path: Path, as_of: str) -> list[tuple[str, Optional[str]]]:
    con = connect_db(db_path, readonly=True)
    try:
        con.row_factory = sqlite3.Row
        held = AccountingEngine(con).security_quantities_at(as_of)
        rows = con.execute("SELECT id, ticker, asset_class FROM securities ORDER BY ticker")
        return [
            (row["ticker"], row["asset_class"]) for row in rows if held.get(row["id"])
        ]
    finally:
        con.close()


def build_report(
    key: str, securities: list[tuple[str, Optional[str]]], days: int = DAYS
) -> list[str]:
    busy: list[str] = []
    groups: dict[str, list[str]] = {
        "Nothing unusual": [],
        "Not enough days to compare": [],
        "Not found in AssetFeed": [],
        "Not checked (no safe match)": [],
        "Not checked (stopped early)": [],
    }
    stopped = None
    newest = ""
    for ticker, stored_class in securities:
        classes, identifier = lookup_for(ticker, stored_class)
        if not classes:
            groups["Not checked (no safe match)"].append(ticker)
            continue
        if stopped:
            groups["Not checked (stopped early)"].append(ticker)
            continue
        try:
            for asset_class in classes:
                data = fetch_mentions(key, asset_class, identifier, days)
                if data is not None:
                    break
        except ApiStopped as error:
            stopped = str(error)
            groups["Not checked (stopped early)"].append(ticker)
            continue
        if data is None:
            groups["Not found in AssetFeed"].append(ticker)
            continue
        newest = max([newest, *(str(point["date"]) for point in data["series"])])
        result = compare(data["series"], weekdays_only=asset_class != "crypto")
        if result is None:
            groups["Not enough days to compare"].append(ticker)
        elif not result.busy:
            groups["Nothing unusual"].append(ticker)
        else:
            times = f" ({result.value / result.usual:.1f}x)" if result.usual else ""
            busy.append(
                f"  {ticker} ({data['asset']['name']}): {result.value} mentions "
                f"on {result.day}, usual {result.usual:g}{times}"
            )

    lines = [f"⚠️ {stopped}."] if stopped else []
    if newest:
        lines.append(f"Counts run up to {newest}.")
    if busy:
        lines += ["Talked about more than usual:", *busy]
    lines += [f"{label}: {', '.join(names)}" for label, names in groups.items() if names]
    return lines


def main(
    argv: Optional[list[str]] = None,
    *,
    environ: Optional[dict] = None,
    today: Optional[str] = None,
) -> int:
    parser = argparse.ArgumentParser(description="Report unusually mentioned holdings.")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument(
        "--days", type=int, choices=DAY_CHOICES, default=DAYS,
        help="days of history to compare against (default: 7)",
    )
    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")

    key = (os.environ if environ is None else environ).get("ASSETFEED_API_KEY", "").strip()
    if not key:
        print("fetch-chatter: ASSETFEED_API_KEY is not set, skipping.")
        return 0
    try:
        securities = held_securities(args.db, today or date.today().isoformat())
    except UninitializedDatabaseError as error:
        print(f"fetch-chatter: {error}", file=sys.stderr)
        return 1
    if not securities:
        print("fetch-chatter: no holdings to check.")
        return 0
    print("\n".join(build_report(key, securities, args.days)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
