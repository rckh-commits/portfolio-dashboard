"""Real short-interest confirmation data from FINRA's public Query API --
free, official, no API key or signup, confirmed live (see below). Used to
enrich the screener's short-squeeze proxy rule with actual numbers when
they're available, rather than momentum/float alone.

Two datasets, both under the (oddly-named, but not OTC-only -- confirmed
live against NYSE/Nasdaq names like AAPL/GME) "otcMarket" group:

- consolidatedShortInterest: the real FINRA-mandated short interest report
  every broker-dealer files. Authoritative (shares short, days-to-cover,
  % change vs. prior cycle) but reported bi-monthly (settlement ~15th and
  last day of each month) with roughly a 2-week publication lag -- it
  confirms whether a name already flagged by the momentum proxy actually
  carries real short interest, it doesn't catch one forming today.
- regShoDaily: daily short-sale volume by Trade Reporting Facility (the
  same data ChartExchange/shortvolume.com-style trackers use). Only covers
  TRF-reported (off-exchange/dark-pool/ATS) volume, not the full tape, but
  it's the standard free daily proxy and it IS current (verified live
  against yesterday's AAPL volume across all three facilities).

Both endpoints were verified live via direct curl before writing this --
GET with query-string filters silently ignores them and returns a fixed
preview row, so real filtering requires POST with compareFilters. Neither
needs auth. A third dataset, regShoDailyMock, looked like the "current"
Reg SHO endpoint from its docs but returns 401 both GET and POST -- it
needs a FINRA developer API key we don't have, so it's not used here.
"""

import csv
import io
import os
from datetime import date, timedelta
from functools import lru_cache

import httpx

FINRA_BASE = "https://api.finra.org/data/group/otcMarket/name"
TIMEOUT = float(os.environ.get("FINRA_TIMEOUT_SECONDS", "15"))


# Only strip a leading segment that's actually a known market code (matches
# main.py's own market->currency map) -- NOT a blind split on the first dot.
# Real bug caught live: the screener's own symbol builder
# (screener._row_symbol) leaves class-share tickers like "CRD.B" WITHOUT a
# "US." prefix (only symbols with no dot at all get one prepended), so a
# blind split("." , 1) on "CRD.B" was stripping "CRD" as if it were a
# market code and querying FINRA for ticker "B" -- which silently returned
# Barrick Mining Corporation's real short-interest data mislabeled as
# Crawford & Company Class B's. A known-prefix allowlist fixes it: "CRD.B"
# has no recognized market-code segment, so it's left untouched.
_KNOWN_MARKET_PREFIXES = {"US", "HK", "SG", "CN", "SH", "SZ"}


def _bare_ticker(symbol: str) -> str:
    if "." in symbol:
        prefix, rest = symbol.split(".", 1)
        if prefix in _KNOWN_MARKET_PREFIXES:
            return rest
    return symbol


def _query(dataset: str, filters: list[dict], limit: int = 10) -> list[dict]:
    resp = httpx.post(
        f"{FINRA_BASE}/{dataset}",
        json={"limit": limit, "compareFilters": filters},
        timeout=TIMEOUT,
    )
    resp.raise_for_status()
    text = resp.text.strip()
    if not text or text.startswith("{"):
        return []  # empty body, or a JSON error object -- either way, no rows
    return list(csv.DictReader(io.StringIO(text)))


def _eq(field: str, value: str) -> dict:
    return {"compareType": "EQUAL", "fieldName": field, "fieldValue": value}


def _candidate_settlement_dates(lookback_cycles: int = 4) -> list[str]:
    """FINRA short interest settles on (roughly) the 15th and last calendar
    day of each month, walked back to the nearest weekday when that date
    falls on a weekend -- generates the most recent candidates newest-first
    so the caller can probe until one actually has data."""
    candidates = []
    d = date.today()
    for _ in range(lookback_cycles + 1):
        for day in (_last_day_of_month(d), d.replace(day=15)):
            if day > date.today():
                continue
            while day.weekday() >= 5:  # Sat/Sun -> walk back to Friday
                day -= timedelta(days=1)
            candidates.append(day)
        d = (d.replace(day=1) - timedelta(days=1))  # previous month
    return sorted({c.isoformat() for c in candidates}, reverse=True)


def _last_day_of_month(d: date) -> date:
    next_month = d.replace(day=28) + timedelta(days=4)
    return next_month - timedelta(days=next_month.day)


@lru_cache(maxsize=1)
def _latest_settlement_date_cached(cache_key: str) -> str | None:
    """cache_key is today's date -- lru_cache keyed on it means this only
    re-probes FINRA once per calendar day, not once per screener rule call."""
    for candidate in _candidate_settlement_dates():
        try:
            rows = _query(
                "consolidatedShortInterest",
                [_eq("symbolCode", "AAPL"), _eq("settlementDate", candidate)],
                limit=1,
            )
        except httpx.HTTPError:
            continue
        if rows:
            return candidate
    return None


def latest_settlement_date() -> str | None:
    return _latest_settlement_date_cached(date.today().isoformat())


def get_short_interest(symbol: str) -> dict | None:
    """Real FINRA short-interest figures for the most recent settled cycle,
    or None if unavailable (lookup failure, or the symbol wasn't reported --
    e.g. too new to have a filed cycle yet)."""
    settlement = latest_settlement_date()
    if settlement is None:
        return None
    ticker = _bare_ticker(symbol).upper()
    try:
        rows = _query(
            "consolidatedShortInterest",
            [_eq("symbolCode", ticker), _eq("settlementDate", settlement)],
            limit=1,
        )
    except httpx.HTTPError:
        return None
    if not rows:
        return None
    row = rows[0]
    try:
        return {
            "settlement_date": settlement,
            "shares_short": float(row["currentShortPositionQuantity"]),
            "days_to_cover": float(row["daysToCoverQuantity"]) if row["daysToCoverQuantity"] else None,
            "change_pct": float(row["changePercent"]) if row["changePercent"] else None,
        }
    except (KeyError, ValueError):
        return None


def get_daily_short_volume(symbol: str, lookback_days: int = 5) -> dict | None:
    """Most recent trading day's short-sale volume (summed across all three
    TRF reporting facilities) as a % of that day's reported TRF volume.
    Walks back up to lookback_days calendar days to skip weekends/holidays
    with no data. Returns None if nothing turns up in that window."""
    ticker = _bare_ticker(symbol).upper()
    d = date.today() - timedelta(days=1)  # today's session isn't reported yet
    for _ in range(lookback_days):
        trade_date = d.isoformat()
        try:
            rows = _query(
                "regShoDaily",
                [_eq("securitiesInformationProcessorSymbolIdentifier", ticker), _eq("tradeReportDate", trade_date)],
                limit=10,
            )
        except httpx.HTTPError:
            return None
        if rows:
            try:
                short_qty = sum(float(r["shortParQuantity"]) for r in rows)
                total_qty = sum(float(r["totalParQuantity"]) for r in rows)
            except (KeyError, ValueError):
                return None
            if total_qty <= 0:
                return None
            return {
                "trade_date": trade_date,
                "short_volume_pct": short_qty / total_qty,
            }
        d -= timedelta(days=1)
    return None
