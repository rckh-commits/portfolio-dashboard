"""Crypto options data via Deribit's public API (no key required) -- the
dominant venue for listed BTC/ETH options, the only two coins with real
listed-options liquidity worth reading a chain from. Everything here is
scoped to what's actually meaningful for crypto: spot, implied/historical
vol, technical key levels, and the market-maker range (see gex.py). Full
dealer-gamma-exposure modeling (net GEX, flip level, regime) is
deliberately NOT attempted here -- that model's assumptions (dealer delta
hedging behavior inferred from OI) don't carry over from equity/index
market structure, and fabricating a "verdict" without basis would be
worse than not having one.
"""

import re
import time
from datetime import date, datetime, timedelta, timezone

import httpx

from .gex import _cluster_levels, _swing_points

DERIBIT_BASE = "https://www.deribit.com/api/v2/public"

CRYPTO_TICKERS = {"BTC", "ETH"}

SWING_LOOKBACK_DAYS = 180
SWING_WINDOW = 3
MAX_KEY_LEVELS = 10
LEVEL_RANGE_PCT = 0.15

_CHAIN_TTL_SECONDS = 300
_chain_cache: dict[str, tuple[float, dict]] = {}

_INSTRUMENT_RE = re.compile(r"^[A-Z]+-(?P<day>\d{1,2})(?P<mon>[A-Z]{3})(?P<yy>\d{2})-(?P<strike>\d+)-(?P<cp>[CP])$")
_MONTHS = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}


class CryptoError(Exception):
    pass


def _get(path: str, params: dict) -> dict:
    resp = httpx.get(f"{DERIBIT_BASE}/{path}", params=params, timeout=20)
    resp.raise_for_status()
    payload = resp.json()
    if "error" in payload:
        raise CryptoError(f"Deribit error on {path}: {payload['error']}")
    return payload["result"]


def _parse_instrument(name: str, today: date) -> tuple[date, str, float] | None:
    m = _INSTRUMENT_RE.match(name)
    if not m:
        return None
    month = _MONTHS.get(m["mon"])
    if month is None:
        return None
    expiry = date(2000 + int(m["yy"]), month, int(m["day"]))
    if (expiry - today).days < 0:
        return None
    return expiry, ("call" if m["cp"] == "C" else "put"), float(m["strike"])


def fetch_chain(ticker: str, force_refresh: bool = False) -> dict:
    """Same contract shape as gex.fetch_chain (strike/type/expiry/dte/bid/ask/...)
    so market_maker_ranges() and every downstream consumer works unchanged.
    Deribit quotes option premiums in the base currency (BTC/ETH), not
    USD -- bid/ask/mid are converted to USD here using the chain's own
    spot, since strikes are already USD and a market-maker range mixing
    units would be meaningless."""
    ticker = ticker.upper()
    if ticker not in CRYPTO_TICKERS:
        raise CryptoError(f"{ticker} has no listed options market on Deribit (only BTC/ETH do)")

    cached = _chain_cache.get(ticker)
    if not force_refresh and cached and time.time() - cached[0] < _CHAIN_TTL_SECONDS:
        return cached[1]

    try:
        rows = _get("get_book_summary_by_currency", {"currency": ticker, "kind": "option"})
        index = _get("get_index_price", {"index_name": f"{ticker.lower()}_usd"})
    except httpx.HTTPError as exc:
        raise CryptoError(f"Couldn't fetch the {ticker} options chain from Deribit: {exc}") from exc

    spot = index["index_price"]
    today = date.today()
    contracts = []
    for r in rows:
        if not r.get("open_interest"):
            continue
        parsed = _parse_instrument(r["instrument_name"], today)
        if parsed is None:
            continue
        expiry, opt_type, strike = parsed
        bid, ask = r.get("bid_price") or 0.0, r.get("ask_price") or 0.0
        contracts.append(
            {
                "symbol": r["instrument_name"],
                "expiry": expiry.isoformat(),
                "dte": (expiry - today).days,
                "type": opt_type,
                "strike": strike,
                "gamma": 0.0,  # not modeled -- see module docstring
                "iv": (r.get("mark_iv") or 0.0) / 100,
                "open_interest": r.get("open_interest") or 0.0,
                "volume": r.get("volume") or 0.0,
                "delta": 0.0,
                "bid": bid * spot,
                "ask": ask * spot,
                "source": "deribit",
            }
        )

    chain = {"ticker": ticker, "spot": float(spot), "source_timestamp": int(time.time() * 1000), "contracts": contracts}
    _chain_cache[ticker] = (time.time(), chain)
    return chain


def volatility_stats(ticker: str) -> dict | None:
    """DVOL (Deribit's implied-vol index, the crypto analogue of VIX) and
    their historical-volatility index, both native and already
    percentage-annualized -- no proxying or own realized-vol math needed,
    unlike the equity/index path."""
    ticker = ticker.upper()
    if ticker not in CRYPTO_TICKERS:
        return None
    try:
        now_ms = int(time.time() * 1000)
        dvol = _get(
            "get_volatility_index_data",
            {"currency": ticker, "start_timestamp": now_ms - 3 * 3600 * 1000, "end_timestamp": now_ms, "resolution": 3600},
        )
        hv = _get("get_historical_volatility", {"currency": ticker})
    except Exception:  # noqa: BLE001 - a supplementary stat, not worth failing the whole page over
        return None

    dvol_points = dvol.get("data") or []
    iv = dvol_points[-1][4] if dvol_points else None  # [ts, open, high, low, close]
    hv_latest = hv[-1][1] if hv else None

    return {
        "iv": iv,
        "iv_rank": None,
        "iv_percentile": None,
        "hv_windows": [{"days": None, "value": hv_latest, "percentile": None}],
        "source_ticker": ticker,
        "is_proxy": False,
        "source": "deribit",
    }


def _fetch_daily_bars(ticker: str, lookback_days: int) -> list[dict]:
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=int(lookback_days * 1.2) + 5)
    data = _get(
        "get_tradingview_chart_data",
        {
            "instrument_name": f"{ticker}-PERPETUAL",
            "start_timestamp": int(start.timestamp() * 1000),
            "end_timestamp": int(end.timestamp() * 1000),
            "resolution": "1D",
        },
    )
    if data.get("status") != "ok":
        return []
    return [{"high": h, "low": l, "close": c} for h, l, c in zip(data["high"], data["low"], data["close"])]


def _fetch_bars_between(ticker: str, start: str, end: str) -> list[dict]:
    """Same Deribit tradingview-chart source as _fetch_daily_bars, but for
    an explicit historical [start, end] date range (ISO date strings)
    rather than always ending 'now' -- for retrospective (hindsight)
    analysis of a past trade instead of the live structuring page."""
    start_ts = int(datetime.combine(date.fromisoformat(start), datetime.min.time(), tzinfo=timezone.utc).timestamp() * 1000)
    end_ts = int(
        (datetime.combine(date.fromisoformat(end), datetime.min.time(), tzinfo=timezone.utc) + timedelta(days=1)).timestamp()
        * 1000
    )
    data = _get(
        "get_tradingview_chart_data",
        {"instrument_name": f"{ticker}-PERPETUAL", "start_timestamp": start_ts, "end_timestamp": end_ts, "resolution": "1D"},
    )
    if data.get("status") != "ok":
        return []
    return [{"high": h, "low": l, "close": c} for h, l, c in zip(data["high"], data["low"], data["close"])]


def key_price_levels(ticker: str) -> list[dict]:
    """Same fractal swing-high/low + clustering logic as gex.key_price_levels,
    over Deribit's own perpetual-future daily bars -- no proxy needed since
    Deribit carries BTC/ETH directly."""
    ticker = ticker.upper()
    if ticker not in CRYPTO_TICKERS:
        return []
    try:
        bars = _fetch_daily_bars(ticker, SWING_LOOKBACK_DAYS)
    except Exception:  # noqa: BLE001 - a supplementary stat, not worth failing the whole page over
        return []
    if len(bars) < SWING_WINDOW * 2 + 5:
        return []

    spot = bars[-1]["close"]
    levels = _cluster_levels(_swing_points(bars, window=SWING_WINDOW))

    closes = [b["close"] for b in bars]
    if len(closes) >= 50:
        levels.append({"price": sum(closes[-50:]) / 50, "touches": 1, "type": "50-day MA"})
    if len(closes) >= 200:
        levels.append({"price": sum(closes[-200:]) / 200, "touches": 1, "type": "200-day MA"})

    step = 5000 if spot >= 20000 else 1000 if spot >= 2000 else 100 if spot >= 200 else 10
    nearest_round = round(spot / step) * step
    for mult in (-1, 0, 1):
        levels.append({"price": nearest_round + mult * step, "touches": 1, "type": "round number"})

    levels = [lv for lv in levels if abs(lv["price"] - spot) / spot <= LEVEL_RANGE_PCT]
    levels.sort(key=lambda lv: -lv["touches"])
    return levels[:MAX_KEY_LEVELS]


def analyze(ticker: str, force_refresh: bool = False) -> dict:
    """Crypto counterpart to gex.analyze() -- spot, the market-maker range
    per expiration, vol stats, and key levels, PLUS the same
    chain_picker/term_structure data the Strategy Builder and IV Term
    Structure section use for equities (both are generic over any
    contract list -- fetch_chain already emits gex-compatible contract
    dicts, see its own docstring). No net GEX / flip level / regime
    verdict (see module docstring) -- key_strikes and the short/long-
    window gamma-by-strike charts stay empty/None for the same reason,
    and the Strategy Builder's goal-based auto-structuring box stays
    equity-only (see spx_calendar.html's is_crypto guard around it)."""
    from . import gex

    chain = fetch_chain(ticker, force_refresh=force_refresh)
    contracts, spot = chain["contracts"], chain["spot"]

    strikes = {c["strike"] for c in contracts}
    strike = min(strikes, key=lambda k: abs(k - spot)) if strikes else None

    return {
        "ticker": chain["ticker"],
        "spot": spot,
        "source_timestamp": chain["source_timestamp"],
        "market_maker_ranges": gex.market_maker_ranges(contracts, spot),
        "chain_picker": gex.chain_picker_data(contracts, spot),
        "term_structure": gex.term_structure(contracts, strike) if strike is not None else [],
        "strike": strike,
        "short_dte": gex.SHORT_DTE_RANGE[0],
        "long_dte": gex.LONG_DTE_RANGE[0],
        "key_strikes": {"attractors": [], "accelerators": []},
        "regime": None,
        "net_gex": None,
        "flip_level": None,
        "verdict": None,
        "verdict_reason": None,
        "is_crypto": True,
    }
