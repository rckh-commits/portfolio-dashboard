"""Trend math shared by the daily checklist digest (daily_digest.py) and the
20D-EMA trend screener rule (screener.py), so both read "trend" from the
exact same definition.

The user's rule: price below its 50D MA for more than a week (i.e. more
than 5 trading sessions) = bearish trend, otherwise the trend is not
bearish. Everything else here (EMA/SMA series, streaks, recent crosses) is
plain arithmetic over daily closes.
"""

import csv
import io
import os
import time

import httpx

# "More than a week" below the 50D MA = more than this many trading sessions.
BEARISH_DAYS_BELOW_50D = int(os.environ.get("TREND_BEARISH_DAYS_BELOW_50D", "5"))

CBOE_INDEX_URL = "https://cdn-api.cboe.com/api/global/us_indices/daily_prices/{name}_History.csv"
_CBOE_TTL_SECONDS = 3600
_cboe_cache: dict[str, tuple[float, dict]] = {}


def sma_series(values: list[float], n: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    if len(values) < n:
        return out
    running = sum(values[:n])
    out[n - 1] = running / n
    for i in range(n, len(values)):
        running += values[i] - values[i - n]
        out[i] = running / n
    return out


def ema_series(values: list[float], n: int) -> list[float | None]:
    """Seeded with the SMA of the first n values, then the standard
    2/(n+1) recursion -- with a few hundred bars the seed's influence is
    negligible."""
    out: list[float | None] = [None] * len(values)
    if len(values) < n:
        return out
    k = 2 / (n + 1)
    ema = sum(values[:n]) / n
    out[n - 1] = ema
    for i in range(n, len(values)):
        ema = values[i] * k + ema * (1 - k)
        out[i] = ema
    return out


def trailing_streak(closes: list[float], ma: list[float | None], above: bool) -> int:
    """Consecutive most-recent sessions with the close strictly above (or
    below) its own moving average on that same day."""
    streak = 0
    for close, m in zip(reversed(closes), reversed(ma)):
        if m is None:
            break
        if (close > m) if above else (close < m):
            streak += 1
        else:
            break
    return streak


def recent_cross(closes: list[float], ma: list[float | None], lookback: int) -> tuple[str, int] | None:
    """Most recent close-vs-MA cross within the last `lookback` sessions:
    ("above"|"below", sessions_ago) with 0 meaning the latest close."""
    for back in range(lookback):
        i = len(closes) - 1 - back
        if i < 1 or ma[i] is None or ma[i - 1] is None:
            continue
        was_above = closes[i - 1] > ma[i - 1]
        now_above = closes[i] > ma[i]
        if was_above != now_above:
            return ("above" if now_above else "below", back)
    return None


def _when(back: int) -> str:
    return "on the latest close" if back == 0 else f"{back}d ago"


def summarize(closes: list[float]) -> dict | None:
    """Trend snapshot off daily closes (oldest first). None if there isn't
    enough history for the 50D MA at least."""
    if len(closes) < 50:
        return None

    ema20 = ema_series(closes, 20)
    sma50 = sma_series(closes, 50)
    sma100 = sma_series(closes, 100)
    sma200 = sma_series(closes, 200)
    close = closes[-1]

    def pct(ma):
        return (close - ma[-1]) / ma[-1] * 100 if ma[-1] else None

    days_below_50 = trailing_streak(closes, sma50, above=False)
    days_above_50 = trailing_streak(closes, sma50, above=True)

    crosses = []
    for label, ma in (("20D EMA", ema20), ("50D MA", sma50), ("100D MA", sma100), ("200D MA", sma200)):
        c = recent_cross(closes, ma, lookback=3)
        if c:
            crosses.append(f"crossed {c[0]} the {label} {_when(c[1])}")
    if sma200[-1] is not None:
        for back in range(10):
            i = len(closes) - 1 - back
            if i < 1 or sma200[i - 1] is None:
                continue
            was_above = sma50[i - 1] > sma200[i - 1]
            now_above = sma50[i] > sma200[i]
            if was_above != now_above:
                crosses.append(f"{'golden' if now_above else 'death'} cross (50D/200D) {_when(back)}")
                break

    if days_above_50 > 0:
        trend = f"BULLISH (above 50D MA for {days_above_50}d)"
    elif days_below_50 > BEARISH_DAYS_BELOW_50D:
        trend = f"BEARISH (below 50D MA for {days_below_50}d)"
    else:
        trend = f"PULLBACK (below 50D MA for {days_below_50}d, not yet bearish)"

    return {
        "close": close,
        "ema20": ema20[-1],
        "sma50": sma50[-1],
        "sma100": sma100[-1],
        "sma200": sma200[-1],
        "pct_ema20": pct(ema20),
        "pct_sma50": pct(sma50),
        "pct_sma100": pct(sma100),
        "pct_sma200": pct(sma200) if sma200[-1] else None,
        "days_below_50": days_below_50,
        "days_above_50": days_above_50,
        "days_above_ema20": trailing_streak(closes, ema20, above=True),
        "days_below_ema20": trailing_streak(closes, ema20, above=False),
        "crosses": crosses,
        "trend": trend,
        "bias": "short" if days_below_50 > BEARISH_DAYS_BELOW_50D else "long",
    }


def cboe_index_history(name: str) -> dict:
    """Daily history for a CBOE-published index (SPX, RUT, VIX -- confirmed
    live; NDX/DJI are access-denied). Moomoo's kline endpoint rejects US
    indices outright, so this is the only free daily source for the real
    index levels and for VIX. Files carry either full OHLC (VIX) or just a
    close (SPX/RUT), oldest first."""
    hit = _cboe_cache.get(name)
    if hit and time.time() - hit[0] < _CBOE_TTL_SECONDS:
        return hit[1]

    resp = httpx.get(
        CBOE_INDEX_URL.format(name=name), headers={"User-Agent": "Mozilla/5.0"}, follow_redirects=True, timeout=20
    )
    resp.raise_for_status()
    reader = csv.DictReader(io.StringIO(resp.text))
    cols = {f.strip().upper(): f for f in (reader.fieldnames or [])}
    close_key = cols.get("CLOSE") or (reader.fieldnames or [None, None])[1]
    high_key, low_key = cols.get("HIGH"), cols.get("LOW")

    history = {"dates": [], "closes": [], "highs": [], "lows": []}
    for row in reader:
        try:
            close = float(row[close_key])
        except (KeyError, TypeError, ValueError):
            continue
        history["dates"].append(row[cols.get("DATE") or (reader.fieldnames or [""])[0]])
        history["closes"].append(close)
        history["highs"].append(float(row[high_key]) if high_key and row.get(high_key) else close)
        history["lows"].append(float(row[low_key]) if low_key and row.get(low_key) else close)

    if not history["closes"]:
        raise ValueError(f"CBOE {name} history came back empty")
    _cboe_cache[name] = (time.time(), history)
    return history


def etf_closes(symbol: str, ctx=None, count: int = 300) -> list[float]:
    """Daily closes (oldest first) for a Moomoo-carried symbol, reusing an
    already-open OpenD connection when given one (see screener's
    _fetch_daily_closes for why connection reuse matters)."""
    from .screener import _fetch_daily_closes

    return _fetch_daily_closes(symbol, count, ctx=ctx)
