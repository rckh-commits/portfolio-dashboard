"""Retrospective, data-grounded context for the trade-evaluation reflection.

The standard pre-trade checklist a disciplined trader is expected to run
covers technical trend/levels, the broader market's own regime, and a
plan for risk (see e.g. TradeZella's and Earn2Trade's published pre-trade
checklists) -- this module assembles the real, verifiable parts of that
picture retrospectively, as of the trade's own entry date, plus what price
actually did during the hold (max favorable/adverse excursion), so the
Gemini prompt in journal.py has real numbers to reason over instead of
inventing them. Every piece is independently best-effort: a kline fetch
failing for one leg (thin history, delisted ticker, OpenD hiccup) degrades
that section to "not available" rather than failing the whole reflection.
"""

import os
from datetime import date, datetime, timedelta

from .gex import SWING_WINDOW, _cluster_levels, _swing_points, parse_position_ticker
from .pricing import ProviderError, _call_with_timeout

PRETRADE_LOOKBACK_DAYS = 120  # ~4 months of calendar days for trend/level context before entry
MARKET_PROXY = "SPY"


def _fetch_bars_between(moomoo_code: str, start: str, end: str) -> list[dict]:
    from moomoo import AuType, KLType, OpenQuoteContext, RET_OK

    host = os.environ.get("MOOMOO_OPEND_HOST", "127.0.0.1")
    port = int(os.environ.get("MOOMOO_OPEND_PORT", "11111"))
    ctx = OpenQuoteContext(host=host, port=port)
    try:
        ret, data, _ = ctx.request_history_kline(
            moomoo_code, start=start, end=end, ktype=KLType.K_DAY, autype=AuType.QFQ,
        )
        if ret != RET_OK:
            raise ProviderError(f"kline fetch failed for {moomoo_code}: {data}")
        data = data[["time_key", "open", "high", "low", "close"]].astype(
            {"open": float, "high": float, "low": float, "close": float}
        )
        data["date"] = data["time_key"].str.slice(0, 10)
        return data[["date", "open", "high", "low", "close"]].to_dict("records")
    finally:
        ctx.close()


def _trend_read(bars: list[dict]) -> dict | None:
    """SMA20/SMA50 position and recent change, as of the last bar in the
    window -- the standard 'is this trending, and which way' read, reused
    for both the traded name and the market-regime proxy."""
    closes = [b["close"] for b in bars]
    if len(closes) < 10:
        return None
    last = closes[-1]
    sma20 = sum(closes[-20:]) / min(20, len(closes))
    sma50 = sum(closes[-50:]) / min(50, len(closes)) if len(closes) >= 20 else None
    lookback = min(20, len(closes) - 1)
    change_pct = (last / closes[-1 - lookback] - 1) * 100 if lookback else None
    return {
        "last_close": last,
        "sma20": sma20,
        "sma50": sma50,
        "above_sma20": last > sma20,
        "above_sma50": (last > sma50) if sma50 is not None else None,
        "change_pct": change_pct,
        "change_days": lookback,
    }


def _nearby_levels(bars: list[dict], spot: float, max_levels: int = 4) -> list[dict]:
    if len(bars) < SWING_WINDOW * 2 + 5:
        return []
    levels = _cluster_levels(_swing_points(bars))
    levels.sort(key=lambda lv: abs(lv["price"] - spot))
    return levels[:max_levels]


def _excursion(bars: list[dict], side: str) -> dict | None:
    """Max favorable / max adverse excursion during the hold -- shows
    whether the exit captured a fair share of the move price actually
    made, or survived a much worse drawdown than the final R-multiple
    alone would suggest, regardless of what the closing fill shows."""
    if not bars:
        return None
    highs = [b["high"] for b in bars]
    lows = [b["low"] for b in bars]
    if side == "long":
        return {"max_favorable": max(highs), "max_adverse": min(lows)}
    return {"max_favorable": min(lows), "max_adverse": max(highs)}


def _gather_crypto(trade, underlying: str, entry_date: str, exit_date: str, pretrade_start: str) -> dict:
    """Crypto counterpart to the equity path below: Deribit's own perpetual
    daily bars (no market proxy needed -- Deribit carries BTC/ETH
    directly) for pre-entry trend/levels and hold-period excursion, plus
    CryptoQuant's funding/open-interest/liquidations/Coinbase-premium
    positioning snapshot in place of a broad-market trend read (there's no
    clean 'market index' equivalent for a 2-asset crypto universe -- perp
    positioning is the more meaningful sentiment signal here)."""
    from . import cryptoquant
    from .crypto import _fetch_bars_between as _crypto_bars_between

    result: dict = {
        "underlying": underlying,
        "is_crypto": True,
        "pretrade": None,
        "excursion": None,
        "crypto_positioning": None,
    }

    try:
        pretrade_bars = _call_with_timeout(_crypto_bars_between, underlying, pretrade_start, entry_date, timeout=20)
        if pretrade_bars:
            result["pretrade"] = {
                "trend": _trend_read(pretrade_bars),
                "nearby_levels": _nearby_levels(pretrade_bars, pretrade_bars[-1]["close"]),
            }
    except Exception:  # noqa: BLE001 - one leg's failure shouldn't block the others
        pass

    try:
        hold_bars = _call_with_timeout(_crypto_bars_between, underlying, entry_date, exit_date, timeout=20)
        if hold_bars:
            result["excursion"] = _excursion(hold_bars, trade["side"])
    except Exception:  # noqa: BLE001
        pass

    try:
        result["crypto_positioning"] = _call_with_timeout(
            cryptoquant.positioning_snapshot, underlying, "binance", entry_date, timeout=20
        )
    except Exception:  # noqa: BLE001 - also covers CryptoQuant's free-tier 30-day history limit for older trades
        pass

    return result


def gather(trade) -> dict:
    """Best-effort retrospective context for one closed (or still-open)
    trade: the traded name's own pre-entry trend/levels, the broader
    market's regime (or, for crypto, perp positioning) at entry, and the
    excursion during the hold."""
    underlying, _option_type = parse_position_ticker(trade["symbol"], trade["asset_class"])
    entry_date = trade["entry_date"][:10]
    exit_date = (trade["exit_date"] or date.today().isoformat())[:10]
    pretrade_start = (datetime.fromisoformat(entry_date) - timedelta(days=PRETRADE_LOOKBACK_DAYS)).date().isoformat()

    if trade["asset_class"] == "crypto":
        return _gather_crypto(trade, underlying, entry_date, exit_date, pretrade_start)

    moomoo_code = f"US.{underlying}"
    result: dict = {"underlying": underlying, "is_crypto": False, "pretrade": None, "market_regime": None, "excursion": None}

    try:
        pretrade_bars = _call_with_timeout(_fetch_bars_between, moomoo_code, pretrade_start, entry_date, timeout=20)
        if pretrade_bars:
            result["pretrade"] = {
                "trend": _trend_read(pretrade_bars),
                "nearby_levels": _nearby_levels(pretrade_bars, pretrade_bars[-1]["close"]),
            }
    except Exception:  # noqa: BLE001 - one leg's failure shouldn't block the others
        pass

    try:
        hold_bars = _call_with_timeout(_fetch_bars_between, moomoo_code, entry_date, exit_date, timeout=20)
        if hold_bars:
            result["excursion"] = _excursion(hold_bars, trade["side"])
    except Exception:  # noqa: BLE001
        pass

    try:
        market_bars = _call_with_timeout(
            _fetch_bars_between, f"US.{MARKET_PROXY}", pretrade_start, entry_date, timeout=20
        )
        if market_bars:
            result["market_regime"] = _trend_read(market_bars)
    except Exception:  # noqa: BLE001
        pass

    return result
