"""CryptoQuant market-data API -- perpetual funding rate, open interest,
liquidations, and Coinbase premium for BTC/ETH. This is positioning/
sentiment data the Deribit-based crypto.py module doesn't have (Deribit
here only covers the options chain and its own spot/vol). Scoped to what
the free ("Basic") tier actually includes: market-data endpoints only, no
on-chain flows (those need a paid plan) -- daily resolution, 30-day
history, 10,000 credits/month, 10 requests/min. Every public function is
best-effort and returns None on failure rather than raising, matching the
rest of the app's crypto/GEX conventions.
"""

import os
from datetime import date, timedelta

import httpx

BASE_URL = "https://api.cryptoquant.com/v1"
TICKER_PATH = {"BTC": "btc", "ETH": "eth"}

# CryptoQuant's docs state funding_rates' "standard unit is percentage" --
# i.e. a returned value of 0.05 IS 0.05%, not a 0-1 fraction (confirmed via
# their docs after an initial wrong assumption here; live-sampled BTC/ETH
# over 30 days ranged ~-0.0007% to 0.01%, consistent with normal, not
# extreme, conditions). Perpetual funding is typically paid every 8h;
# CryptoQuant's free tier is daily-resolution only and doesn't document
# whether a "day" value is that day's sum or average of its 8h periods, so
# this is compared directly against the commonly-cited PER-8H extreme
# threshold as a reasonable approximation, not an exact match. Sustained
# funding beyond ~0.05-0.10% per 8h (either direction) is the standard
# "crowded"/over-leveraged perpetual positioning signal -- longs paying
# 100%+ annualized to hold, which historically precedes corrections as the
# crowded side becomes liquidation-vulnerable; the negative mirror signals
# crowded shorts. See e.g. Kraken's and Phemex's funding-rate trading-
# signal explainers.
FUNDING_EXTREME = float(os.environ.get("CRYPTOQUANT_FUNDING_EXTREME", "0.05"))  # percent, not a fraction
FUNDING_LOOKBACK_DAYS = int(os.environ.get("CRYPTOQUANT_FUNDING_LOOKBACK_DAYS", "5"))

DEFAULT_EXCHANGE = "binance"


class CryptoQuantError(Exception):
    pass


def _get(path: str, params: dict, timeout: float = 15) -> list[dict]:
    api_key = os.environ.get("CRYPTOQUANT_API_KEY")
    if not api_key:
        raise CryptoQuantError("CRYPTOQUANT_API_KEY not configured")
    resp = httpx.get(
        f"{BASE_URL}/{path}",
        params=params,
        headers={"Authorization": f"Bearer {api_key}"},
        timeout=timeout,
    )
    if resp.status_code >= 400:
        raise CryptoQuantError(f"CryptoQuant API error ({resp.status_code}) on {path}: {resp.text[:300]}")
    payload = resp.json()
    status = payload.get("status", {})
    if status.get("code") != 200:
        raise CryptoQuantError(f"CryptoQuant API error on {path}: {status}")
    return (payload.get("result") or {}).get("data") or []


def _asset_path(ticker: str) -> str:
    segment = TICKER_PATH.get(ticker.upper())
    if segment is None:
        raise CryptoQuantError(f"{ticker} is not a supported CryptoQuant asset here (only BTC/ETH are)")
    return segment


def _date_range(days: int, end: str | None) -> tuple[str, str]:
    end_date = date.fromisoformat(end) if end else date.today()
    start_date = end_date - timedelta(days=days)
    return start_date.strftime("%Y%m%d"), end_date.strftime("%Y%m%d")


def funding_rate_history(ticker: str, exchange: str = DEFAULT_EXCHANGE, days: int = 14, end: str | None = None) -> list[dict]:
    start, end_str = _date_range(days, end)
    return _get(
        f"{_asset_path(ticker)}/market-data/funding-rates",
        {"exchange": exchange, "window": "day", "from": start, "to": end_str, "limit": days + 2},
    )


def open_interest_history(ticker: str, exchange: str = DEFAULT_EXCHANGE, days: int = 14, end: str | None = None) -> list[dict]:
    start, end_str = _date_range(days, end)
    return _get(
        f"{_asset_path(ticker)}/market-data/open-interest",
        {"exchange": exchange, "window": "day", "from": start, "to": end_str, "limit": days + 2},
    )


def recent_liquidations(ticker: str, exchange: str = DEFAULT_EXCHANGE, days: int = 3, end: str | None = None) -> list[dict]:
    start, end_str = _date_range(days, end)
    return _get(
        f"{_asset_path(ticker)}/market-data/liquidations",
        {"exchange": exchange, "window": "day", "from": start, "to": end_str, "limit": days + 2},
    )


def coinbase_premium_history(ticker: str, days: int = 14, end: str | None = None) -> list[dict]:
    start, end_str = _date_range(days, end)
    return _get(
        f"{_asset_path(ticker)}/market-data/coinbase-premium-index",
        {"window": "day", "from": start, "to": end_str, "limit": days + 2},
    )


def crowded_positioning_read(avg_funding: float | None) -> str | None:
    if avg_funding is None:
        return None
    if avg_funding >= FUNDING_EXTREME:
        return "crowded_long"
    if avg_funding <= -FUNDING_EXTREME:
        return "crowded_short"
    return "neutral"


def positioning_snapshot(ticker: str, exchange: str = DEFAULT_EXCHANGE, as_of: str | None = None) -> dict | None:
    """Best-effort bundle for the crypto structuring page (as_of=None, i.e.
    now) and for retrospective hindsight review (as_of=a past trade's
    entry date): latest + recent-average funding rate (with the crowded/
    neutral read), open-interest trend, recent liquidation totals, and
    Coinbase premium, all as of that date. Each field degrades
    independently -- returns None only if funding data itself (the core
    signal) fails, which also covers the free tier's 30-day history limit:
    a too-old as_of date gets a clean 400 from the API, caught here rather
    than silently falling back to today's (wrong) data."""
    try:
        funding = funding_rate_history(ticker, exchange, days=FUNDING_LOOKBACK_DAYS + 2, end=as_of)
    except Exception:  # noqa: BLE001
        return None
    if not funding:
        return None

    recent = funding[-FUNDING_LOOKBACK_DAYS:]
    rates = [f["funding_rates"] for f in recent if f.get("funding_rates") is not None]
    avg_funding = sum(rates) / len(rates) if rates else None
    latest_funding = funding[-1].get("funding_rates")

    result = {
        "ticker": ticker.upper(),
        "exchange": exchange,
        "as_of": as_of,
        "latest_funding": latest_funding,
        "avg_funding": avg_funding,
        "funding_lookback_days": FUNDING_LOOKBACK_DAYS,
        "positioning_read": crowded_positioning_read(avg_funding),
        "open_interest_change_pct": None,
        "liquidations_7d": None,
        "coinbase_premium": None,
    }

    try:
        oi = open_interest_history(ticker, exchange, days=14, end=as_of)
        oi_vals = [float(o["open_interest"]) for o in oi if o.get("open_interest") is not None]
        if len(oi_vals) >= 2 and oi_vals[0]:
            result["open_interest_change_pct"] = (oi_vals[-1] / oi_vals[0] - 1) * 100
    except Exception:  # noqa: BLE001
        pass

    try:
        liqs = recent_liquidations(ticker, exchange, days=7, end=as_of)
        long_usd = sum(l.get("long_liquidations_usd") or 0 for l in liqs)
        short_usd = sum(l.get("short_liquidations_usd") or 0 for l in liqs)
        if long_usd or short_usd:
            result["liquidations_7d"] = {"long_usd": long_usd, "short_usd": short_usd}
    except Exception:  # noqa: BLE001
        pass

    try:
        premium = coinbase_premium_history(ticker, days=1, end=as_of)
        if premium:
            result["coinbase_premium"] = premium[-1].get("coinbase_premium_index")
    except Exception:  # noqa: BLE001
        pass

    return result
