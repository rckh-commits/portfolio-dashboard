"""Gamma exposure (GEX) reading for index/ETF option chains, via CBOE's free
delayed-quotes JSON feed -- no API key required, just a browser User-Agent.

Endpoint confirmed live: https://cdn.cboe.com/api/global/delayed_quotes/options/{TICKER}.json
Cash indices need an underscore prefix (_SPX, _VIX, _NDX); ETFs and single
names use the plain uppercase ticker (SPY, QQQ, AAPL). CBOE already computes
Black-Scholes greeks (including gamma) per contract at the current spot, so
we reuse those directly for the "gamma at today's price" views and only do
our own Black-Scholes math for the dynamic zero-gamma (flip) level, which
requires repricing every contract's gamma across a grid of hypothetical spot
prices -- something CBOE's static, current-spot greeks can't give us.

CBOE's feed is free but ~15 min delayed. Where the account has Moomoo LV1
real-time options market data (free for any account with US positions --
confirmed live for this account), we overlay live bid/ask/IV/greeks onto the
near-the-money contracts a calendar entry actually cares about, falling back
to CBOE's delayed values wherever Moomoo has no data or OpenD isn't running.
Moomoo doesn't carry SPX's CBOE-proprietary cash-settled index options, so
SPX itself stays CBOE-only; SPY/QQQ/IWM and single names get the overlay.
"""

import json
import math
import os
import re
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from datetime import date, timedelta

import httpx
import numpy as np

# CBOE moved this feed: cdn.cboe.com now answers every request with a 307
# to cdn-api.cboe.com (caught live -- every chain fetch started failing with
# the redirect surfaced as an error). Point at the new host directly, and
# fetch_chain also follows redirects in case it moves again.
CBOE_BASE = "https://cdn-api.cboe.com/api/global/delayed_quotes/options"

# Cash indices are served under an underscore-prefixed symbol on this feed
# (to disambiguate from a same-named equity ticker); ETFs/equities are not.
# These are also the tickers Moomoo has no option data for at all (CBOE-only
# cash-settled index products), so this set does double duty below.
INDEX_TICKERS = {"SPX", "VIX", "NDX", "RUT", "DJX", "XSP"}

# Moomoo's historical kline endpoint explicitly rejects US indices
# ("US stock indices are not supported," confirmed live) -- a liquid
# tracking ETF is close enough for realized-volatility purposes (same
# percentage moves, dividends aside). VIX has no sensible proxy -- realized
# vol "of" a volatility index isn't a meaningful thing to compute.
INDEX_VOL_PROXY = {"SPX": "SPY", "XSP": "SPY", "NDX": "QQQ", "RUT": "IWM", "DJX": "DIA"}

MOOMOO_TIMEOUT_SECONDS = float(os.environ.get("PROVIDER_TIMEOUT_SECONDS", "6"))
MOOMOO_QUOTE_CHUNK = 200
_moomoo_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="gex-moomoo")


def _call_with_timeout(fn, *args, timeout: float = MOOMOO_TIMEOUT_SECONDS):
    future = _moomoo_pool.submit(fn, *args)
    try:
        return future.result(timeout=timeout)
    except FutureTimeoutError as exc:
        raise TimeoutError(f"{fn.__name__} timed out after {timeout}s") from exc

# Calendar-spread DTE buckets, per how these are actually traded here:
# short leg 1-21 DTE, long leg 28-60 DTE (25 DTE deliberately excluded from
# both -- it sat ambiguously between the originally proposed 1-25/25-60).
SHORT_DTE_RANGE = (1, 21)
LONG_DTE_RANGE = (28, 60)

# How close spot has to sit to the flip level, in either direction, before a
# positive-gamma regime gets downgraded from GREEN to YELLOW ("still
# stabilizing, but close to flipping"). Tunable via .env without a code change.
GEX_FLIP_PROXIMITY_PCT = float(os.environ.get("GEX_FLIP_PROXIMITY_PCT", "0.75")) / 100

_CHAIN_TTL_SECONDS = 300  # on-demand refresh; avoid re-downloading a multi-MB chain on every click within a few minutes
_chain_cache: dict[str, tuple[float, dict]] = {}

_OPTION_RE = re.compile(r"^[A-Z]+(?P<yy>\d{2})(?P<mm>\d{2})(?P<dd>\d{2})(?P<cp>[CP])(?P<strike>\d{8})$")


class GexError(Exception):
    pass


def _cboe_symbol(ticker: str) -> str:
    ticker = ticker.upper()
    return f"_{ticker}" if ticker in INDEX_TICKERS else ticker


def _parse_contract(raw: dict, today: date) -> dict | None:
    m = _OPTION_RE.match(raw.get("option", ""))
    if not m:
        return None
    expiry = date(2000 + int(m["yy"]), int(m["mm"]), int(m["dd"]))
    dte = (expiry - today).days
    if dte < 0:
        return None
    return {
        "symbol": raw["option"],
        "expiry": expiry.isoformat(),
        "dte": dte,
        "type": "call" if m["cp"] == "C" else "put",
        "strike": int(m["strike"]) / 1000.0,
        "gamma": raw.get("gamma") or 0.0,
        "iv": raw.get("iv") or 0.0,
        "open_interest": raw.get("open_interest") or 0.0,
        "volume": raw.get("volume") or 0.0,
        "delta": raw.get("delta") or 0.0,
        "theta": raw.get("theta") or 0.0,
        "bid": raw.get("bid") or 0.0,
        "ask": raw.get("ask") or 0.0,
        "source": "cboe",
    }


MOOMOO_CHAIN_MAX_DTE = int(os.environ.get("MOOMOO_CHAIN_MAX_DTE", "65"))
MOOMOO_CHAIN_BAND_PCT = float(os.environ.get("MOOMOO_CHAIN_BAND_PCT", "0.20"))
MOOMOO_LEAP_BAND_PCT = float(os.environ.get("MOOMOO_LEAP_BAND_PCT", "0.40"))


def _fetch_moomoo_chain(ticker: str, leap_min_dte: int | None = None) -> dict:
    """Build a chain from Moomoo's own option data (OpenD), the fallback when
    CBOE's free feed refuses us. Covers expiries out to MOOMOO_CHAIN_MAX_DTE
    plus, if leap_min_dte is given, the first two expiries at or beyond it.
    Strikes are limited to a band around spot (Moomoo's limits are 10 chain
    calls / 30 s and 60 snapshot calls / 30 s, so a full chain isn't free).
    Not available for cash indices (SPX etc.), which Moomoo doesn't list."""
    from moomoo import OpenQuoteContext, RET_OK

    code = f"US.{ticker}"
    host = os.environ.get("MOOMOO_OPEND_HOST", "127.0.0.1")
    port = int(os.environ.get("MOOMOO_OPEND_PORT", "11111"))
    today = date.today()
    ctx = OpenQuoteContext(host=host, port=port, is_async_connect=True)
    try:
        ctx.set_sync_query_connect_timeout(10)
        ret, snap = ctx.get_market_snapshot([code])
        if ret != RET_OK or snap is None or len(snap) == 0 or not float(snap.iloc[0].get("last_price") or 0):
            raise GexError(f"Moomoo has no quote for {ticker}")
        spot = float(snap.iloc[0]["last_price"])

        # (start, end, band) windows of at most 30 days, as Moomoo allows.
        windows: list[tuple[str, str, float]] = []
        d = 0
        while d <= MOOMOO_CHAIN_MAX_DTE:
            windows.append(((today + timedelta(days=d)).isoformat(), (today + timedelta(days=min(d + 29, MOOMOO_CHAIN_MAX_DTE))).isoformat(), MOOMOO_CHAIN_BAND_PCT))
            d += 30
        if leap_min_dte:
            ret, exps = ctx.get_option_expiration_date(code=code)
            if ret == RET_OK and exps is not None and len(exps):
                far = sorted(r for r in exps["strike_time"].tolist() if (date.fromisoformat(r) - today).days >= leap_min_dte)[:2]
                windows += [(r, r, MOOMOO_LEAP_BAND_PCT) for r in far]

        strike_by_code: dict[str, str] = {}
        for start, end, band in windows:
            ret, ch = ctx.get_option_chain(code, start=start, end=end, option_type="ALL")
            if ret != RET_OK or ch is None or len(ch) == 0:
                continue
            for _, row in ch.iterrows():
                if abs(float(row["strike_price"]) - spot) / spot <= band:
                    strike_by_code[row["code"]] = row["strike_time"]
        if not strike_by_code:
            raise GexError(f"Moomoo returned no option contracts for {ticker}")

        codes = list(strike_by_code)
        contracts = []
        for i in range(0, len(codes), MOOMOO_QUOTE_CHUNK):
            ret, snaps = ctx.get_market_snapshot(codes[i : i + MOOMOO_QUOTE_CHUNK])
            if ret != RET_OK or snaps is None:
                continue
            for _, r in snaps.iterrows():
                if not r.get("option_valid"):
                    continue
                expiry = date.fromisoformat(strike_by_code[r["code"]])
                dte = (expiry - today).days
                if dte < 0:
                    continue
                oi = float(r.get("option_open_interest") or 0.0)
                bid, ask = float(r.get("bid_price") or 0.0), float(r.get("ask_price") or 0.0)
                if not oi and not ask:
                    continue
                iv = r.get("option_implied_volatility")
                contracts.append({
                    "symbol": r["code"], "expiry": expiry.isoformat(), "dte": dte,
                    "type": str(r["option_type"]).lower(), "strike": float(r["option_strike_price"]),
                    "gamma": float(r.get("option_gamma") or 0.0), "iv": float(iv) / 100 if iv else 0.0,
                    "open_interest": oi, "volume": float(r.get("volume") or 0.0),
                    "delta": float(r.get("option_delta") or 0.0), "theta": float(r.get("option_theta") or 0.0),
                    "bid": bid, "ask": ask, "source": "moomoo",
                })
        if not contracts:
            raise GexError(f"Moomoo returned no usable option quotes for {ticker}")
        return {"ticker": ticker, "spot": spot, "source_timestamp": "Moomoo live", "contracts": contracts, "source": "moomoo"}
    finally:
        ctx.close()


def fetch_chain(ticker: str, force_refresh: bool = False, leap_min_dte: int | None = None) -> dict:
    ticker = ticker.upper()
    cache_key = f"{ticker}|{leap_min_dte or 0}"
    cached = _chain_cache.get(cache_key)
    if not force_refresh and cached and time.time() - cached[0] < _CHAIN_TTL_SECONDS:
        return cached[1]

    url = f"{CBOE_BASE}/{_cboe_symbol(ticker)}.json"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    }
    try:
        resp = httpx.get(url, headers=headers, timeout=30, follow_redirects=True)
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        # CBOE's free feed started refusing requests (403). Don't try to get
        # around that: use Moomoo's own data for anything it lists.
        if ticker in INDEX_TICKERS:
            raise GexError(
                f"Couldn't fetch the {ticker} option chain from CBOE ({exc}). "
                "Moomoo doesn't carry index options, so there is no fallback for this one."
            ) from exc
        try:
            chain = _call_with_timeout(_fetch_moomoo_chain, ticker, leap_min_dte, timeout=90)
        except Exception as m_exc:  # noqa: BLE001
            raise GexError(f"Couldn't fetch the {ticker} option chain from CBOE ({exc}) or Moomoo ({m_exc})") from m_exc
        _chain_cache[cache_key] = (time.time(), chain)
        return chain

    payload = resp.json()
    data = payload.get("data") or {}
    spot = data.get("current_price")
    if spot is None:
        raise GexError(f"CBOE response for {ticker} had no current price -- market may be closed or ticker is wrong")

    today = date.today()
    contracts = []
    for raw in data.get("options", []):
        if not raw.get("open_interest"):
            continue  # zero OI contributes zero GEX regardless of gamma -- free to drop
        parsed = _parse_contract(raw, today)
        if parsed:
            contracts.append(parsed)

    chain = {
        "ticker": ticker,
        "spot": float(spot),
        "source_timestamp": data.get("last_trade_time"),
        "contracts": contracts,
    }
    _chain_cache[cache_key] = (time.time(), chain)
    return chain


# ------------------------------------------------------------ GEX math

def _static_gex(contracts: list[dict], spot: float) -> tuple[float, dict[float, float]]:
    """Net GEX and per-strike GEX using CBOE's own current-spot gamma."""
    by_strike: dict[float, float] = {}
    total = 0.0
    for c in contracts:
        sign = 1.0 if c["type"] == "call" else -1.0
        contribution = sign * c["gamma"] * c["open_interest"] * 100 * spot * spot * 0.01
        total += contribution
        by_strike[c["strike"]] = by_strike.get(c["strike"], 0.0) + contribution
    return total, by_strike


def _bs_gamma(spot_grid: np.ndarray, strikes: np.ndarray, years: np.ndarray, ivs: np.ndarray) -> np.ndarray:
    """Black-Scholes gamma (dDelta/dSpot), vectorized: rows = spot_grid, cols = contracts."""
    years = np.maximum(years, 1 / (365 * 24))  # floor at ~1 hour to avoid div-by-zero on expiry day
    ivs = np.maximum(ivs, 1e-4)
    s = spot_grid[:, None]
    k = strikes[None, :]
    t = years[None, :]
    sigma = ivs[None, :]
    d1 = (np.log(s / k) + 0.5 * sigma * sigma * t) / (sigma * np.sqrt(t))
    return np.exp(-0.5 * d1 * d1) / math.sqrt(2 * math.pi) / (s * sigma * np.sqrt(t))


def _dynamic_flip_level(contracts: list[dict], spot: float) -> float | None:
    """Zero-gamma level: reprice every contract's gamma across a spot grid
    (Black-Scholes, using each contract's own strike/IV/DTE) and find where
    total GEX crosses zero, closest to the current spot."""
    if not contracts:
        return None

    strikes = np.array([c["strike"] for c in contracts])
    years = np.array([c["dte"] / 365.0 for c in contracts])
    ivs = np.array([c["iv"] for c in contracts])
    ois = np.array([c["open_interest"] for c in contracts])
    signs = np.array([1.0 if c["type"] == "call" else -1.0 for c in contracts])

    grid = np.linspace(spot * 0.85, spot * 1.15, 121)
    gammas = _bs_gamma(grid, strikes, years, ivs)
    contributions = gammas * (ois * signs * 100 * 0.01)[None, :] * (grid * grid)[:, None]
    totals = contributions.sum(axis=1)

    sign_changes = np.where(np.diff(np.sign(totals)) != 0)[0]
    if len(sign_changes) == 0:
        return None

    # Pick the crossing nearest current spot -- there can be more than one.
    crossing_prices = []
    for i in sign_changes:
        x0, x1 = grid[i], grid[i + 1]
        y0, y1 = totals[i], totals[i + 1]
        crossing_prices.append(x0 + (0 - y0) * (x1 - x0) / (y1 - y0))
    return min(crossing_prices, key=lambda p: abs(p - spot))


def classify(net_gex: float, spot: float, flip_level: float | None) -> tuple[str, str, str]:
    regime = "positive" if net_gex > 0 else "negative"
    proximity_pct = abs(spot - flip_level) / spot if flip_level is not None else None

    flip_str = f"{flip_level:,.0f}" if flip_level is not None else None

    if regime == "negative":
        reason = "Net GEX is negative -- dealers are short gamma and hedging flows amplify moves. Trending/dangerous conditions for a calendar; wait for a flip back positive."
        if flip_str is not None:
            reason += f" Flip level is {flip_str} -- spot would need to cross back to that side for the regime to turn positive."
        return regime, "red", reason

    if proximity_pct is not None and proximity_pct < GEX_FLIP_PROXIMITY_PCT:
        side = "above" if spot > flip_level else "below"
        reason = (
            f"Net GEX is positive, but spot is only {proximity_pct * 100:.2f}% {side} the flip level "
            f"({flip_str}) -- a small move could flip the regime negative. Positive but fragile."
        )
        return regime, "yellow", reason

    reason = (
        f"Net GEX is positive and spot has room ({proximity_pct * 100:.2f}% away from the flip level at {flip_str}) -- "
        "dealers are stabilizing price. Favorable mean-reverting conditions for a calendar entry."
        if proximity_pct is not None
        else "Net GEX is positive -- dealers are stabilizing price. Favorable mean-reverting conditions for a calendar entry."
    )
    return regime, "green", reason


def key_strikes(by_strike: dict[float, float], spot: float, window_pct: float = 0.10, top_n: int = 5) -> dict:
    nearby = {k: v for k, v in by_strike.items() if abs(k - spot) / spot <= window_pct}
    ranked = sorted(nearby.items(), key=lambda kv: kv[1])
    accelerators = [{"strike": k, "gex": v} for k, v in ranked[:top_n] if v < 0]
    attractors = [{"strike": k, "gex": v} for k, v in reversed(ranked[-top_n:]) if v > 0]
    return {"attractors": attractors, "accelerators": accelerators}


def dte_bucket_by_strike(
    contracts: list[dict], spot: float, dte_range: tuple[int, int], window_pct: float = 0.10
) -> dict[float, float]:
    lo, hi = dte_range
    bucketed = [c for c in contracts if lo <= c["dte"] <= hi]
    _, by_strike = _static_gex(bucketed, spot)
    return {k: v for k, v in by_strike.items() if abs(k - spot) / spot <= window_pct}


def nearest_common_strike(contracts: list[dict], target: float, short_range: tuple[int, int], long_range: tuple[int, int]) -> float | None:
    short_strikes = {c["strike"] for c in contracts if short_range[0] <= c["dte"] <= short_range[1]}
    long_strikes = {c["strike"] for c in contracts if long_range[0] <= c["dte"] <= long_range[1]}
    common = short_strikes & long_strikes
    if not common:
        return None
    return min(common, key=lambda k: abs(k - target))


def iv_at(contracts: list[dict], strike: float, dte_range: tuple[int, int]) -> tuple[float | None, int | None]:
    """Average call/put IV at a strike within a DTE window, picking the
    expiration closest to the window's midpoint. Returns (iv, dte)."""
    lo, hi = dte_range
    mid = (lo + hi) / 2
    matches = [c for c in contracts if c["strike"] == strike and lo <= c["dte"] <= hi]
    if not matches:
        return None, None
    by_expiry: dict[int, list[dict]] = {}
    for c in matches:
        by_expiry.setdefault(c["dte"], []).append(c)
    best_dte = min(by_expiry.keys(), key=lambda d: abs(d - mid))
    ivs = [c["iv"] for c in by_expiry[best_dte] if c["iv"]]
    return (sum(ivs) / len(ivs) if ivs else None), best_dte


def term_structure(contracts: list[dict], strike: float) -> list[dict]:
    by_expiry: dict[int, list[dict]] = {}
    for c in contracts:
        if c["strike"] == strike:
            by_expiry.setdefault(c["dte"], []).append(c)
    curve = []
    for dte, legs in sorted(by_expiry.items()):
        ivs = [c["iv"] for c in legs if c["iv"]]
        if ivs:
            curve.append({"dte": dte, "expiry": legs[0]["expiry"], "iv": sum(ivs) / len(ivs)})

    # Percentile of each point's IV among the curve's OWN points today (0 =
    # cheapest leg on the curve right now, 100 = richest) -- NOT a
    # historical/time-based percentile like vol_stats.iv_percentile above,
    # which ranks current IV against that ticker's own past. This one only
    # exists to spot which specific expiry is unusually rich/cheap relative
    # to its neighbors on today's curve (e.g. an event month), which a
    # historical percentile can't tell you on its own.
    if len(curve) > 1:
        sorted_ivs = sorted(pt["iv"] for pt in curve)
        for pt in curve:
            pt["curve_percentile"] = sorted_ivs.index(pt["iv"]) / (len(curve) - 1) * 100
    else:
        for pt in curve:
            pt["curve_percentile"] = None
    return curve


# ---------------------------------------------------- Moomoo live overlay

def _moomoo_ticker(ticker: str) -> str | None:
    """None if Moomoo carries no option data for this product at all (SPX's
    CBOE-proprietary cash-settled index options aren't listed there)."""
    return None if ticker in INDEX_TICKERS else f"US.{ticker}"


def _fetch_underlying_overview(moomoo_code: str) -> dict | None:
    from moomoo import OpenQuoteContext, RET_OK

    host = os.environ.get("MOOMOO_OPEND_HOST", "127.0.0.1")
    port = int(os.environ.get("MOOMOO_OPEND_PORT", "11111"))
    ctx = OpenQuoteContext(host=host, port=port)
    try:
        ret, data = ctx.get_option_underlying_overview([moomoo_code])
        if ret != RET_OK or data is None or len(data) == 0:
            return None
        return data.iloc[0].to_dict()
    finally:
        ctx.close()


def underlying_volatility_stats(ticker: str) -> dict | None:
    """Current IV, IV rank/percentile, and realized (historical) volatility
    at 30/60/90/120/365-day windows -- each with its own percentile --
    straight from Moomoo's own option-underlying analytics. Far better
    grounded than a homegrown IV-rank tracker built from this app's own
    snapshot history, which would need months to accumulate a meaningful
    lookback and starts with none. Indices route through a tracking ETF
    proxy (see INDEX_VOL_PROXY) since Moomoo doesn't carry this for US
    indices directly (confirmed live: "Unknown stock. SPX"); returns None
    where no proxy exists (VIX) or the lookup failed."""
    if ticker in INDEX_TICKERS:
        proxy = INDEX_VOL_PROXY.get(ticker)
        if proxy is None:
            return None
        moomoo_code, source_ticker = f"US.{proxy}", proxy
    else:
        moomoo_code, source_ticker = f"US.{ticker}", ticker

    try:
        row = _call_with_timeout(_fetch_underlying_overview, moomoo_code, timeout=15)
    except Exception:  # noqa: BLE001 - a supplementary stat, not worth failing the whole page over
        return None
    if row is None:
        return None

    return {
        "iv": row.get("iv"),
        "iv_rank": row.get("iv_rank"),
        "iv_percentile": row.get("iv_percentile"),
        "hv_windows": [
            {"days": days, "value": row.get(f"hv_{days}d"), "percentile": row.get(f"hv_{days}d_percentile")}
            for days in (30, 60, 90, 120, 365)
        ],
        "source_ticker": source_ticker,
        "is_proxy": source_ticker != ticker,
    }


# --------------------------------------------------------- Key price levels

SWING_LOOKBACK_DAYS = 180  # ~6 months of daily bars
SWING_WINDOW = 3  # bars required on each side for a swing high/low
LEVEL_CLUSTER_PCT = 0.005  # merge swing points within 0.5% of each other into one level
LEVEL_RANGE_PCT = 0.15  # only keep levels within 15% of current spot -- irrelevant otherwise
MAX_KEY_LEVELS = 10


def _fetch_daily_bars(moomoo_code: str, lookback_days: int) -> list[dict]:
    from moomoo import AuType, KLType, OpenQuoteContext, RET_OK

    host = os.environ.get("MOOMOO_OPEND_HOST", "127.0.0.1")
    port = int(os.environ.get("MOOMOO_OPEND_PORT", "11111"))
    # Calendar days, not trading days -- pad well past lookback_days so
    # weekends/holidays don't leave the window short.
    start = (date.today() - timedelta(days=int(lookback_days * 1.7) + 10)).isoformat()
    end = date.today().isoformat()
    ctx = OpenQuoteContext(host=host, port=port)
    try:
        # max_count=None, not a number -- real bug caught live (see the
        # identical fix + full explanation in screener.py's
        # _fetch_daily_closes): a tight max_count silently truncates to
        # the OLDEST page of the range via undisclosed pagination,
        # dropping the most recent weeks/months of bars while still
        # returning ret == RET_OK. This was corrupting every swing-high/
        # low and moving-average read this function feeds (Key Price
        # Levels). None is the SDK's own documented way to return every
        # bar in range with no pagination to get wrong.
        ret, data, _ = ctx.request_history_kline(
            moomoo_code, start=start, end=end, ktype=KLType.K_DAY, autype=AuType.QFQ, max_count=None,
        )
        if ret != RET_OK:
            raise GexError(f"request_history_kline failed for {moomoo_code}: {data}")
        return data[["high", "low", "close"]].astype(float).to_dict("records")
    finally:
        ctx.close()


def historical_closes(ticker: str, lookback_days: int = 180) -> list[float] | None:
    """Daily closes for `ticker` over the trailing `lookback_days`, oldest
    first -- for relative price-performance comparisons (e.g. the compare
    page). Indices route through the same ETF proxy as key_price_levels/
    underlying_volatility_stats (Moomoo has no direct kline for US indices,
    confirmed live) -- unlike those two, no rescaling back to the index's
    own price level is needed here, since a normalized-to-100 relative
    return series is scale-invariant. Returns None on any failure -- a
    comparison chart missing one side is better than the whole page
    failing over it."""
    if ticker in INDEX_TICKERS:
        proxy = INDEX_VOL_PROXY.get(ticker)
        if proxy is None:
            return None
        moomoo_code = f"US.{proxy}"
    else:
        moomoo_code = f"US.{ticker}"
    try:
        bars = _call_with_timeout(_fetch_daily_bars, moomoo_code, lookback_days, timeout=15)
    except Exception:  # noqa: BLE001
        return None
    return [b["close"] for b in bars] or None


def _swing_points(bars: list[dict], window: int = SWING_WINDOW) -> list[dict]:
    """Fractal-style swing highs/lows: a bar's high (low) counts as a swing
    point if it's the highest (lowest) within `window` bars on each side --
    the standard, simplest definition of a price pivot."""
    points = []
    for i in range(window, len(bars) - window):
        neighborhood = bars[i - window : i + window + 1]
        if bars[i]["high"] == max(b["high"] for b in neighborhood):
            points.append({"price": bars[i]["high"], "type": "swing_high"})
        if bars[i]["low"] == min(b["low"] for b in neighborhood):
            points.append({"price": bars[i]["low"], "type": "swing_low"})
    return points


def _cluster_levels(points: list[dict], tolerance_pct: float = LEVEL_CLUSTER_PCT) -> list[dict]:
    """Merges nearby swing points into single levels; a level touched by
    several swing points (support/resistance that's been tested more than
    once) is more significant than a one-off spike."""
    if not points:
        return []
    points = sorted(points, key=lambda p: p["price"])
    clusters = [[points[0]]]
    for p in points[1:]:
        if abs(p["price"] - clusters[-1][-1]["price"]) / clusters[-1][-1]["price"] <= tolerance_pct:
            clusters[-1].append(p)
        else:
            clusters.append([p])
    levels = []
    for c in clusters:
        avg_price = sum(p["price"] for p in c) / len(c)
        types = {p["type"] for p in c}
        label = "support/resistance" if len(types) > 1 else ("resistance" if "swing_high" in types else "support")
        levels.append({"price": avg_price, "touches": len(c), "type": label})
    return levels


def key_price_levels(ticker: str, target_spot: float | None = None) -> list[dict]:
    """Technical support/resistance from swing highs/lows over the last
    ~6 months, plus 50/200-day moving averages and the nearest round
    numbers to spot -- so strategy strikes near a real technical level get
    weighed higher, not just wherever the option greeks happen to line up.
    Indices route through a tracking ETF proxy, same as elsewhere (Moomoo
    doesn't carry kline data for US indices directly). Returns [] (not an
    error) on any failure -- this is a supplementary signal, not required
    for the page to function.

    target_spot is the actual ticker's current spot (pass result["spot"]
    from analyze()) -- needed to scale a proxy's levels back to the real
    instrument's price terms (SPY-derived levels sit around $770, not
    SPX's ~$7,700, without this). A proxied index with no target_spot
    returns [] rather than levels silently left on the wrong scale."""
    if ticker in INDEX_TICKERS:
        proxy = INDEX_VOL_PROXY.get(ticker)
        if proxy is None or target_spot is None:
            return []
        moomoo_code = f"US.{proxy}"
    else:
        moomoo_code = f"US.{ticker}"

    try:
        bars = _call_with_timeout(_fetch_daily_bars, moomoo_code, SWING_LOOKBACK_DAYS, timeout=15)
    except Exception:  # noqa: BLE001 - a supplementary stat, not worth failing the whole page over
        return []
    if len(bars) < SWING_WINDOW * 2 + 5:
        return []

    proxy_spot = bars[-1]["close"]
    scale = (target_spot / proxy_spot) if target_spot is not None else 1.0
    spot = target_spot if target_spot is not None else proxy_spot

    levels = _cluster_levels(_swing_points(bars))
    for lv in levels:
        lv["price"] *= scale

    closes = [b["close"] for b in bars]
    if len(closes) >= 50:
        levels.append({"price": (sum(closes[-50:]) / 50) * scale, "touches": 1, "type": "50-day MA"})
    if len(closes) >= 200:
        levels.append({"price": (sum(closes[-200:]) / 200) * scale, "touches": 1, "type": "200-day MA"})

    # Round numbers near spot -- step scales with price magnitude so a
    # $7,700 index and a $50 stock each get sensibly-spaced levels.
    step = 100 if spot >= 2000 else 50 if spot >= 500 else 25 if spot >= 200 else 10 if spot >= 50 else 5
    nearest_round = round(spot / step) * step
    for mult in (-1, 0, 1):
        levels.append({"price": nearest_round + mult * step, "touches": 1, "type": "round number"})

    levels = [lv for lv in levels if abs(lv["price"] - spot) / spot <= LEVEL_RANGE_PCT]
    levels.sort(key=lambda lv: -lv["touches"])
    return levels[:MAX_KEY_LEVELS]


def _fetch_moomoo_overlay(moomoo_code: str, expiries: list[str]) -> dict[tuple[int, float, str], dict]:
    from moomoo import OpenQuoteContext, RET_OK

    host = os.environ.get("MOOMOO_OPEND_HOST", "127.0.0.1")
    port = int(os.environ.get("MOOMOO_OPEND_PORT", "11111"))
    ctx = OpenQuoteContext(host=host, port=port, is_async_connect=True)
    try:
        ctx.set_sync_query_connect_timeout(MOOMOO_TIMEOUT_SECONDS)

        codes: list[str] = []
        for expiry in expiries:
            ret, chain = ctx.get_option_chain(moomoo_code, start=expiry, end=expiry, option_type="ALL")
            if ret == RET_OK and chain is not None and len(chain) > 0:
                codes.extend(chain["code"].tolist())
        if not codes:
            return {}

        overlay: dict[tuple[int, float, str], dict] = {}
        for i in range(0, len(codes), MOOMOO_QUOTE_CHUNK):
            chunk = codes[i : i + MOOMOO_QUOTE_CHUNK]
            ret, snap = ctx.get_market_snapshot(chunk)
            if ret != RET_OK or snap is None:
                continue
            for _, row in snap.iterrows():
                if not row.get("option_valid"):
                    continue
                dte = row.get("option_expiry_date_distance")
                strike = row.get("option_strike_price")
                opt_type = row.get("option_type")
                if dte is None or strike is None or not opt_type:
                    continue
                key = (int(dte), float(strike), str(opt_type).lower())
                iv = row.get("option_implied_volatility")
                overlay[key] = {
                    "bid": float(row.get("bid_price") or 0.0),
                    "ask": float(row.get("ask_price") or 0.0),
                    "iv": float(iv) / 100 if iv else 0.0,
                    "delta": float(row.get("option_delta") or 0.0),
                    "gamma": float(row.get("option_gamma") or 0.0),
                    "open_interest": float(row.get("option_open_interest") or 0.0),
                }
        return overlay
    finally:
        ctx.close()


_OVERLAY_TTL_SECONDS = 60  # short -- the whole point is freshness, but don't re-fetch on every render
_overlay_cache: dict[str, tuple[float, dict]] = {}


def overlay_live_quotes(ticker: str, contracts: list[dict], spot: float, max_dte: int = 65, window_pct: float = 0.10, force_refresh: bool = False) -> int:
    """Best-effort: refresh near-the-money contracts in place with live Moomoo
    quotes where available. Returns how many contracts were refreshed; leaves
    `contracts` untouched (still CBOE-sourced) on any failure -- no Moomoo
    account, OpenD not running, ticker not carried, network hiccup, etc."""
    moomoo_code = _moomoo_ticker(ticker)
    if moomoo_code is None:
        return 0

    relevant = [c for c in contracts if c["dte"] <= max_dte and abs(c["strike"] - spot) / spot <= window_pct]
    if not relevant:
        return 0

    cached = _overlay_cache.get(ticker)
    if not force_refresh and cached and time.time() - cached[0] < _OVERLAY_TTL_SECONDS:
        overlay = cached[1]
    else:
        expiries = sorted({c["expiry"] for c in relevant})
        try:
            overlay = _call_with_timeout(_fetch_moomoo_overlay, moomoo_code, expiries, timeout=MOOMOO_TIMEOUT_SECONDS * 2)
        except Exception:  # noqa: BLE001 - any failure here just means "stay on CBOE data"
            return 0
        _overlay_cache[ticker] = (time.time(), overlay)

    refreshed = 0
    for c in relevant:
        live = overlay.get((c["dte"], c["strike"], c["type"]))
        if live is None:
            continue
        c.update(live)
        c["source"] = "moomoo"
        refreshed += 1
    return refreshed


def chain_picker_data(contracts: list[dict], spot: float, max_dte: int = 65, window_pct: float = 0.05) -> dict:
    """Compact per-expiry option chain (strikes near spot, both sides, with
    bid/ask/iv) for the client-side strategy builder to pick legs from and
    reprice interactively, without another round trip per interaction."""
    by_expiry: dict[int, dict] = {}
    for c in contracts:
        if c["dte"] > max_dte or abs(c["strike"] - spot) / spot > window_pct:
            continue
        exp = by_expiry.setdefault(c["dte"], {"dte": c["dte"], "expiry": c["expiry"], "strikes": {}})
        bucket = exp["strikes"].setdefault(c["strike"], {"strike": c["strike"]})
        bucket[c["type"]] = {"bid": c["bid"], "ask": c["ask"], "iv": c["iv"], "delta": c["delta"], "source": c["source"]}

    expiries = []
    for dte in sorted(by_expiry):
        exp = by_expiry[dte]
        strikes = sorted(exp["strikes"].values(), key=lambda s: s["strike"])
        expiries.append({"dte": dte, "expiry": exp["expiry"], "strikes": strikes})
    return {"expiries": expiries}


MM_RANGE_MAX_DTE = int(os.environ.get("MM_RANGE_MAX_DTE", "60"))


def market_maker_ranges(contracts: list[dict], spot: float, max_dte: int = MM_RANGE_MAX_DTE) -> list[dict]:
    """Straddle-implied expected move per expiration, a.k.a. the
    "market-maker range": mark the ATM call and put to the mid of their
    bid/ask, add the two mids together, then add/subtract that from the
    ATM strike. This is the range the options market is pricing in by
    that date -- what a market-making desk actually uses, since it falls
    directly out of what they'd quote to lay off a straddle at that
    strike. Generic over the contract shape used everywhere in this
    module (strike/type/expiry/dte/bid/ask), so it works unchanged for
    both equity/index chains (CBOE/Moomoo) and crypto chains (Deribit).
    Cut off by calendar days out (max_dte), not an expiry count -- a fixed
    expiry count meant names with frequent (e.g. weekly/0DTE) expiries got
    cut off after just a couple of weeks, while names with only monthlies
    stretched out much further than intended."""
    by_expiry: dict[str, dict] = {}
    for c in contracts:
        bucket = by_expiry.setdefault(c["expiry"], {"dte": c["dte"], "calls": {}, "puts": {}})
        bucket["calls" if c["type"] == "call" else "puts"][c["strike"]] = c

    results = []
    for expiry, data in sorted(by_expiry.items(), key=lambda kv: kv[1]["dte"]):
        if data["dte"] > max_dte:
            break  # expiries are sorted ascending by DTE, so everything after this is too far out too
        common_strikes = set(data["calls"]) & set(data["puts"])
        if not common_strikes:
            continue
        atm_strike = min(common_strikes, key=lambda k: abs(k - spot))
        call, put = data["calls"][atm_strike], data["puts"][atm_strike]
        if (call["bid"] <= 0 and call["ask"] <= 0) or (put["bid"] <= 0 and put["ask"] <= 0):
            continue  # no two-sided market to mid -- nothing crossable to quote a range from
        straddle_mid = (call["bid"] + call["ask"]) / 2 + (put["bid"] + put["ask"]) / 2
        if straddle_mid <= 0:
            continue
        results.append(
            {
                "expiry": expiry,
                "dte": data["dte"],
                "atm_strike": atm_strike,
                "straddle_mid": straddle_mid,
                "low": atm_strike - straddle_mid,
                "high": atm_strike + straddle_mid,
                "range_pct": straddle_mid / spot,
            }
        )
    return results


def analyze(ticker: str, strike: float | None = None, force_refresh: bool = False) -> dict:
    """Full analysis for one ticker: regime, flip level, key strikes,
    DTE-bucketed gamma, and an IV differential at `strike` (or ATM).
    force_refresh bypasses both the 5-minute CBOE chain cache and the
    1-minute live Moomoo overlay cache."""
    chain = fetch_chain(ticker, force_refresh=force_refresh)
    contracts = chain["contracts"]
    spot = chain["spot"]
    live_count = 0 if chain.get("source") == "moomoo" else overlay_live_quotes(ticker, contracts, spot, force_refresh=force_refresh)

    net_gex, by_strike_all = _static_gex(contracts, spot)
    flip_level = _dynamic_flip_level(contracts, spot)
    regime, verdict, verdict_reason = classify(net_gex, spot, flip_level)
    strikes_summary = key_strikes(by_strike_all, spot)

    short_by_strike = dte_bucket_by_strike(contracts, spot, SHORT_DTE_RANGE)
    long_by_strike = dte_bucket_by_strike(contracts, spot, LONG_DTE_RANGE)

    if strike is None:
        available = {c["strike"] for c in contracts}
        strike = min(available, key=lambda k: abs(k - spot)) if available else spot

    common_strike = nearest_common_strike(contracts, strike, SHORT_DTE_RANGE, LONG_DTE_RANGE)
    short_iv, short_dte = iv_at(contracts, common_strike, SHORT_DTE_RANGE) if common_strike else (None, None)
    long_iv, long_dte = iv_at(contracts, common_strike, LONG_DTE_RANGE) if common_strike else (None, None)
    iv_differential = (short_iv - long_iv) if (short_iv is not None and long_iv is not None) else None
    curve = term_structure(contracts, common_strike) if common_strike else []

    return {
        "ticker": ticker,
        "spot": spot,
        "source_timestamp": chain["source_timestamp"],
        "net_gex": net_gex,
        "flip_level": flip_level,
        "regime": regime,
        "verdict": verdict,
        "verdict_reason": verdict_reason,
        "key_strikes": strikes_summary,
        "short_by_strike": short_by_strike,
        "long_by_strike": long_by_strike,
        "requested_strike": strike,
        "strike": common_strike,
        "short_iv": short_iv,
        "short_dte": short_dte,
        "long_iv": long_iv,
        "long_dte": long_dte,
        "iv_differential": iv_differential,
        "term_structure": curve,
        "chain_picker": chain_picker_data(contracts, spot),
        "live_count": live_count,
        "live_available": _moomoo_ticker(ticker) is not None,
        "market_maker_ranges": market_maker_ranges(contracts, spot),
    }


# ------------------------------------------------------------- Persistence

def save_snapshot(conn: sqlite3.Connection, result: dict) -> None:
    conn.execute(
        """
        INSERT INTO gex_snapshots
            (ticker, source_timestamp, spot_price, net_gex, flip_level, regime, verdict,
             atm_strike, short_dte, long_dte, short_iv, long_iv, iv_differential, key_strikes_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            result["ticker"],
            result["source_timestamp"],
            result["spot"],
            result["net_gex"],
            result["flip_level"],
            result["regime"],
            result["verdict"],
            result["strike"],
            result["short_dte"],
            result["long_dte"],
            result["short_iv"],
            result["long_iv"],
            result["iv_differential"],
            json.dumps(result["key_strikes"]),
        ),
    )
    conn.commit()


def nearest_snapshot(conn: sqlite3.Connection, ticker: str, when: str) -> sqlite3.Row | None:
    return conn.execute(
        """
        SELECT * FROM gex_snapshots
        WHERE ticker = ?
        ORDER BY ABS(julianday(captured_at) - julianday(?))
        LIMIT 1
        """,
        (ticker, when),
    ).fetchone()


def latest_snapshot(conn: sqlite3.Connection, ticker: str) -> sqlite3.Row | None:
    """Most recent snapshot for a ticker -- the "prior run" baseline for a
    session-boundary diff, as opposed to nearest_snapshot's nearest-by-
    timestamp lookup (used for historical trade entry/exit context)."""
    return conn.execute(
        "SELECT * FROM gex_snapshots WHERE ticker = ? ORDER BY captured_at DESC LIMIT 1",
        (ticker,),
    ).fetchone()


# --------------------------------------------------- Position-level checks

_OPTION_UNDERLYING_RE = re.compile(r"^[A-Z]+\.([A-Z.]+)\d{6}([CP])\d+$")

GEX_MATERIAL_CHANGE_PCT = float(os.environ.get("GEX_MATERIAL_CHANGE_PCT", "50"))
_VERDICT_RANK = {"green": 0, "yellow": 1, "red": 2}


def parse_position_ticker(symbol: str, asset_class: str) -> tuple[str, str | None]:
    """Returns (bare underlying ticker, option_type) where option_type is
    'C'/'P' for an option or None for stock/etf. Options: strip the market
    prefix and the expiry/strike/C-or-P suffix to get the underlying.
    Stock/etf: just the bare ticker (same prefix-strip the |ticker filter
    uses)."""
    if asset_class == "option":
        m = _OPTION_UNDERLYING_RE.match(symbol)
        if m:
            return m.group(1), m.group(2)
        return symbol, None
    return symbol.split(".", 1)[1] if "." in symbol else symbol, None


_OPTION_DETAIL_RE = re.compile(r"^[A-Z]+\.([A-Z.]+)(\d{2})(\d{2})(\d{2})([CP])(\d+)$")


def parse_option_details(symbol: str) -> dict | None:
    """Full OCC-style breakdown of an option symbol: underlying, expiry
    date, call/put, and strike -- parse_position_ticker() above only keeps
    the underlying+type and throws away expiry/strike, which is exactly
    what the options position map (strike vs. expiry, per ticker) needs to
    plot each leg. Returns None for a symbol that doesn't match the
    expected US.<UNDERLYING><YYMMDD><C|P><strike*1000> shape."""
    m = _OPTION_DETAIL_RE.match(symbol)
    if not m:
        return None
    underlying, yy, mm, dd, cp, strike_str = m.groups()
    try:
        expiry = date(2000 + int(yy), int(mm), int(dd))
    except ValueError:
        return None
    return {
        "underlying": underlying,
        "expiry": expiry.isoformat(),
        "type": "call" if cp == "C" else "put",
        "strike": int(strike_str) / 1000,
    }


def effective_exposure(side: str, option_type: str | None) -> str:
    """Collapses side (long/short) + option type (call/put/None) into one
    directional read -- a short call has the same directional exposure as
    short stock, a short put the same as long stock. This is the only way
    to give one consistent for/against answer across a mixed stock/option
    book."""
    is_short = side == "short"
    if option_type == "C":
        return "bearish" if is_short else "bullish"
    if option_type == "P":
        return "bullish" if is_short else "bearish"
    return "bearish" if is_short else "bullish"


def diff_snapshots(prior: sqlite3.Row | None, current: dict) -> dict:
    """regime_flip: net GEX sign flipped. flip_cross: sign of (spot - flip
    level) differs from prior -- dealer gamma support moved to the other
    side of the current price, the most directionally meaningful signal
    since it's tied to where spot actually sits. magnitude_change_pct: how
    much net GEX's magnitude moved, even without a full flip. verdict_steps:
    0-2, how many rungs the green/yellow/red verdict moved."""
    if prior is None:
        return {"regime_flip": False, "flip_cross": False, "magnitude_change_pct": None, "verdict_steps": 0, "has_prior": False}

    regime_flip = prior["regime"] != current["regime"]

    flip_cross = False
    if prior["flip_level"] is not None and current["flip_level"] is not None:
        prior_side = prior["spot_price"] > prior["flip_level"]
        current_side = current["spot"] > current["flip_level"]
        flip_cross = prior_side != current_side

    magnitude_change_pct = None
    if prior["net_gex"]:
        magnitude_change_pct = abs(abs(current["net_gex"]) - abs(prior["net_gex"])) / abs(prior["net_gex"]) * 100

    verdict_steps = abs(_VERDICT_RANK.get(current["verdict"], 0) - _VERDICT_RANK.get(prior["verdict"], 0))

    return {
        "regime_flip": regime_flip,
        "flip_cross": flip_cross,
        "magnitude_change_pct": magnitude_change_pct,
        "verdict_steps": verdict_steps,
        "has_prior": True,
    }


def position_direction(exposure: str, diff: dict, current: dict) -> dict:
    """Decides whether this session's GEX reading is material for a
    position with the given effective exposure ('bullish'/'bearish'), and
    if so, whether it's running for or against it. Anchored to where spot
    currently sits relative to the flip level (an observable fact), not a
    price forecast -- GEX regime says whether moves get dampened or
    amplified once started, not which way price goes next."""
    if not diff.get("has_prior"):
        return {"materiality": False, "direction": "neutral", "severity": "info", "reason": "No prior snapshot yet -- nothing to compare against."}

    materiality = diff["regime_flip"] or diff["flip_cross"] or diff["verdict_steps"] == 2 or (
        diff["magnitude_change_pct"] is not None and diff["magnitude_change_pct"] >= GEX_MATERIAL_CHANGE_PCT
    )
    if not materiality:
        return {"materiality": False, "direction": "neutral", "severity": "info", "reason": "No material GEX change this session."}

    flip_level = current["flip_level"]
    low_confidence = flip_level is None
    if low_confidence:
        dealer_support_side = "above" if current["regime"] == "positive" else "below"
    else:
        dealer_support_side = "above" if current["spot"] > flip_level else "below"

    bullish_friendly = dealer_support_side == "above"
    direction = "for" if (exposure == "bullish") == bullish_friendly else "against"

    severity = "urgent" if (diff["regime_flip"] or diff["flip_cross"]) and direction == "against" else "watch"

    parts = []
    if diff["flip_cross"]:
        parts.append(f"spot crossed to the {dealer_support_side} side of the flip level")
    if diff["regime_flip"]:
        parts.append(f"regime flipped to {current['regime']}")
    if diff["verdict_steps"] == 2:
        parts.append(f"verdict jumped straight to {current['verdict']}")
    if diff["magnitude_change_pct"] is not None and diff["magnitude_change_pct"] >= GEX_MATERIAL_CHANGE_PCT:
        parts.append(f"net GEX magnitude moved {diff['magnitude_change_pct']:.0f}%")
    reason = "; ".join(parts) + (" (low-confidence: no flip level)" if low_confidence else "")

    return {"materiality": True, "direction": direction, "severity": severity, "reason": reason}


# Every strategy type the client-side Strategy Builder actually knows how
# to model (see STRATEGY_FINDERS/STRATEGY_LABELS in spx_calendar.html) --
# kept in sync manually since one lives in Python, the other in the
# template's JS. suggest_strategy() is deliberately constrained to only
# ever return one of these keys (or None): a goal that calls for
# something else (a plain long call, say) isn't force-fit into the
# closest of these six.
STRATEGY_DESCRIPTIONS = {
    "calendar": (
        "Calendar Spread -- sell a near-term option, buy the same strike further out. Wants price to pin "
        "near the current strike through the short expiry; profits from the short leg's faster time decay. "
        "Best when you expect low realized volatility / a range-bound market, not a specific direction."
    ),
    "diagonal": (
        "Diagonal Spread -- like a calendar, but the long leg sits at a different strike. Same time-decay "
        "idea, with a directional tilt built in toward that strike."
    ),
    "vertical": (
        "Vertical Spread -- both legs at the same expiry, different strikes. A defined-risk directional "
        "bet, or a credit-collecting bet that price stays on one side of a level through expiry."
    ),
    "covered_call": (
        "Covered Call -- already long (or willing to buy) 100 shares, sell a call against them for income. "
        "Mildly bullish-to-neutral; caps upside in exchange for premium and a little downside cushion."
    ),
    "cash_secured_put": (
        "Cash-Secured Put -- sell a put alone, with cash set aside to buy the shares if assigned. "
        "Bullish-to-neutral income play, or a way to get paid to wait for a lower entry."
    ),
    "market_maker_strangle": (
        "Market-Maker Range Strangle -- sell a put and a call at the edges of the options market's own "
        "priced range for that expiry (see the Market-Maker Range table above). Neutral, undefined-risk "
        "premium collection; wants price to stay inside that range through expiry."
    ),
    "long_straddle": (
        "Long Straddle -- buy a call and a put at the same strike (ATM) and expiry. Delta-neutral long "
        "volatility: profits from a big move in EITHER direction, loses the full debit to time decay if "
        "price just sits there. Best when you expect a large realized move but have no directional view -- "
        "e.g. into an earnings print or other binary catalyst, or when IV looks cheap relative to realized vol."
    ),
    "long_strangle": (
        "Long Strangle -- buy an OTM call and an OTM put, same expiry. Same delta-neutral long-vol idea as "
        "a straddle, cheaper to enter since both legs start further from the money, but needs a bigger move "
        "to reach breakeven. Best for the same big-move-either-way view when you want to pay less theta for it."
    ),
}


def suggest_strategy(ticker: str, goal: str, context: dict) -> dict | None:
    """Maps a trader's free-text goal to the best-fitting strategy type
    among the six the Strategy Builder actually supports, grounded in
    this ticker's real current conditions (spot, GEX regime, vol stats,
    key levels, the market-maker range) rather than generic options
    theory. Returns {"strategy_type": <key or None>, "reasoning": str,
    "error": None} -- strategy_type is None when nothing among the six
    genuinely fits (the reasoning says why, e.g. the goal wants a plain
    long call, which isn't one of these six), never a forced closest
    match. Returns None (not a dict) only when no GEMINI_API_KEY is
    configured at all; any API-level failure comes back as
    {"error": "..."} for the caller to show verbatim."""
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        return None
    model = os.environ.get("GEMINI_MODEL", "gemini-3.6-flash")

    strategy_list = "\n".join(f"- {key}: {desc}" for key, desc in STRATEGY_DESCRIPTIONS.items())
    context_lines = [f"Ticker: {ticker}, spot: {context.get('spot')}"]
    if context.get("regime") is not None:
        context_lines.append(
            f"GEX regime: {context['regime']}, verdict: {context['verdict']}, flip level: {context.get('flip_level')}"
        )
    if context.get("iv") is not None:
        context_lines.append(
            f"Implied vol: {context['iv']:.1f}%, IV rank: {context.get('iv_rank')}, "
            f"historical vol: {context.get('hv')}"
        )
    if context.get("key_levels"):
        levels = ", ".join(f"{lv['price']:.0f} ({lv['type']})" for lv in context["key_levels"][:5])
        context_lines.append(f"Key price levels: {levels}")
    if context.get("mm_range"):
        mm = context["mm_range"]
        context_lines.append(
            f"Market-maker range ({mm['dte']}d to expiry): {mm['low']:.0f}-{mm['high']:.0f} "
            f"(±{mm['range_pct'] * 100:.1f}%)"
        )

    prompt = (
        "A trader is using an options structuring tool that supports exactly these six strategy types:\n"
        f"{strategy_list}\n\n"
        "Current market context:\n" + "\n".join(context_lines) + "\n\n"
        f'The trader\'s stated goal: "{goal}"\n\n'
        "Pick the single best-fitting strategy_type from the six above (use the exact key, e.g. "
        '"cash_secured_put"). If none of the six genuinely fit the goal -- e.g. it calls for a plain long '
        'call/put, or something these six can\'t express -- return strategy_type "none" and say so plainly '
        "rather than forcing a bad match. In the reasoning (2-3 sentences), explain the pick using the "
        "actual market context above, not generic options theory."
    )
    try:
        resp = httpx.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            headers={"x-goog-api-key": api_key, "content-type": "application/json"},
            json={
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {
                    "thinkingConfig": {"thinkingLevel": "low"},
                    "responseMimeType": "application/json",
                    "responseSchema": {
                        "type": "OBJECT",
                        "properties": {
                            "strategy_type": {
                                "type": "STRING",
                                "enum": list(STRATEGY_DESCRIPTIONS.keys()) + ["none"],
                            },
                            "reasoning": {"type": "STRING"},
                        },
                        "required": ["strategy_type", "reasoning"],
                    },
                },
            },
            timeout=60,
        )
        if resp.status_code != 200:
            try:
                detail = resp.json().get("error", {}).get("message", resp.text)
            except Exception:  # noqa: BLE001 - fall back to raw body if it isn't JSON
                detail = resp.text
            return {"strategy_type": None, "reasoning": None, "error": f"Gemini API error ({resp.status_code}): {detail}"}

        candidates = resp.json().get("candidates") or []
        if not candidates:
            return {"strategy_type": None, "reasoning": None, "error": "Gemini returned no result."}
        parts = candidates[0].get("content", {}).get("parts", [])
        raw = "".join(p.get("text", "") for p in parts).strip()
        parsed = json.loads(raw)
        strategy_type = parsed.get("strategy_type")
        if strategy_type not in STRATEGY_DESCRIPTIONS:
            strategy_type = None
        return {"strategy_type": strategy_type, "reasoning": parsed.get("reasoning"), "error": None}
    except Exception as exc:  # noqa: BLE001 - surfaced to the user as a plain error, no candidate loaded
        return {"strategy_type": None, "reasoning": None, "error": str(exc)}


def _generate_mitigation(symbol: str, side: str, option_type: str | None, direction_info: dict, current: dict) -> str | None:
    """A short, unattended-friendly mitigation/opportunity blurb via
    Gemini, using the same call pattern as filings.synthesize_analysis but
    scoped down for a quick 2-3 sentence read -- a failure here shouldn't
    block the alert itself, just omit the blurb."""
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        return None
    model = os.environ.get("GEMINI_MODEL", "gemini-3.6-flash")
    leg_desc = f"{side} {option_type or 'stock/etf'}"
    prompt = (
        f"A trader holds a {leg_desc} position in {symbol}. Gamma exposure (GEX) just moved "
        f"materially {direction_info['direction']} this position: {direction_info['reason']}. "
        f"Current regime: {current['regime']}, verdict: {current['verdict']}, spot: {current['spot']:.2f}, "
        f"flip level: {current['flip_level']}.\n\n"
        "In 2-3 sentences, suggest a concrete way to mitigate the risk (if against) or take advantage of it "
        "(if for). Be specific and actionable, not generic. Do not restate the facts above."
    )
    try:
        resp = httpx.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            headers={"x-goog-api-key": api_key, "content-type": "application/json"},
            json={
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"thinkingConfig": {"thinkingLevel": "low"}},
            },
            timeout=60,
        )
        if resp.status_code != 200:
            return None
        candidates = resp.json().get("candidates") or []
        if not candidates:
            return None
        parts = candidates[0].get("content", {}).get("parts", [])
        return "".join(p.get("text", "") for p in parts).strip() or None
    except Exception:  # noqa: BLE001 - the alert itself still fires without a blurb
        return None


def run_position_check(conn: sqlite3.Connection) -> dict:
    """Twice-daily entry point (market open/close): for every open US
    stock/etf/option position, refresh that underlying's GEX snapshot once
    (shared across every leg on it), diff against the prior snapshot, and
    raise an alert per leg where the move is material. Non-US and
    non-applicable asset classes (crypto/forex/future) are skipped -- CBOE
    has no coverage for them -- and logged, not silently dropped."""
    from . import notify

    open_trades = conn.execute(
        "SELECT * FROM trades WHERE status = 'open' AND asset_class IN ('stock','etf','option')"
    ).fetchall()

    legs_by_underlying: dict[str, list[sqlite3.Row]] = {}
    skipped = []
    for t in open_trades:
        if not t["symbol"].startswith("US."):
            skipped.append(t["symbol"])
            continue
        underlying, _ = parse_position_ticker(t["symbol"], t["asset_class"])
        legs_by_underlying.setdefault(underlying, []).append(t)

    checked = 0
    alerts_raised = 0
    errors = []
    for underlying, legs in legs_by_underlying.items():
        try:
            prior = latest_snapshot(conn, underlying)
            current = analyze(underlying)
            save_snapshot(conn, current)
            checked += 1
        except Exception as exc:  # noqa: BLE001 - one bad ticker shouldn't stop the run
            errors.append(f"{underlying}: {exc}")
            continue

        diff = diff_snapshots(prior, current)
        for leg in legs:
            _, option_type = parse_position_ticker(leg["symbol"], leg["asset_class"])
            exposure = effective_exposure(leg["side"], option_type)
            direction_info = position_direction(exposure, diff, current)
            if not direction_info["materiality"]:
                continue

            body_parts = [direction_info["reason"]]
            blurb = _generate_mitigation(leg["symbol"], leg["side"], option_type, direction_info, current)
            if blurb:
                body_parts.append(blurb)

            title = f"GEX {direction_info['direction']} {leg['symbol']} as of {current['source_timestamp']}"
            alert_id = notify.create_alert(
                conn, "gex", leg["symbol"], title, "\n\n".join(body_parts),
                severity=direction_info["severity"],
            )
            if alert_id:
                alerts_raised += 1

    return {"checked": checked, "skipped": skipped, "alerts_raised": alerts_raised, "errors": errors}
