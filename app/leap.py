"""LEAP + short-call income setup, from the user's written checklist:

1. Pick a mega cap.
2. Wait for weekly RSI to sit in the 30-45 band.
3. Buy a LEAP expiring 1+ year out.
4. Sell a ~20-delta call ~30 days out against it.
5. Aim to collect ~$500/month in premium; compare it with the LEAP's decay.
6. Stop selling calls when the stock starts running (a judgment call --
   nothing here automates it).

This module covers 1-5: it reads weekly RSI for a mega-cap watchlist, and for
a ticker in the band it picks the LEAP and the short call from CBOE's free
delayed option chain and works out what the premium does and doesn't cover.

Weekly RSI is Wilder's 14-period RSI on weekly closes, including the week in
progress -- the same number a weekly chart shows mid-week. Moomoo supplies
the bars; Yahoo's public chart feed is the fallback when OpenD is down.

Text sent to Telegram is deliberately plain (no _ * ` [): the legacy Markdown
parse mode rejects a whole message on an unmatched one.
"""

import math
import os
import sqlite3
import time
from datetime import date, timedelta

import httpx

from . import gex, notify

WATCHLIST = [
    t.strip().upper()
    for t in os.environ.get("LEAP_WATCHLIST", "MSFT,META,AAPL,GOOGL,AMZN,NVDA,AVGO,TSLA,NFLX,ORCL").split(",")
    if t.strip()
]
RSI_PERIOD = int(os.environ.get("LEAP_RSI_PERIOD", "14"))
RSI_LOW = float(os.environ.get("LEAP_RSI_MIN", "30"))
RSI_HIGH = float(os.environ.get("LEAP_RSI_MAX", "45"))
LEAP_MIN_DTE = int(os.environ.get("LEAP_MIN_DTE", "365"))
# The checklist says only "buy a LEAP". Deep in the money (~0.80) is the usual
# choice for this structure: it behaves like the stock with little time value
# to decay. Change it here if you buy them differently.
LEAP_TARGET_DELTA = float(os.environ.get("LEAP_TARGET_DELTA", "0.80"))
SHORT_TARGET_DELTA = float(os.environ.get("LEAP_SHORT_DELTA", "0.20"))
SHORT_TARGET_DTE = int(os.environ.get("LEAP_SHORT_DTE", "30"))
SHORT_DTE_RANGE = (21, 45)
TARGET_MONTHLY_PREMIUM = float(os.environ.get("LEAP_TARGET_MONTHLY_PREMIUM", "500"))
SCAN_CACHE_SECONDS = 300

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
}
_scan_cache: dict[tuple, tuple[float, list[dict]]] = {}


# ------------------------------------------------------------------ RSI

def _rsi_value(avg_gain: float, avg_loss: float) -> float:
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    return 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)


def rsi_series(closes: list[float], period: int = RSI_PERIOD) -> list[float | None]:
    """Wilder's RSI: the first average is a plain mean of the first `period`
    changes, then each later one is smoothed as (prev * (period - 1) + new) /
    period. None until there are `period` changes to average."""
    out: list[float | None] = [None] * len(closes)
    if len(closes) <= period:
        return out
    gains = losses = 0.0
    for i in range(1, period + 1):
        change = closes[i] - closes[i - 1]
        gains += max(change, 0.0)
        losses += max(-change, 0.0)
    avg_gain, avg_loss = gains / period, losses / period
    out[period] = _rsi_value(avg_gain, avg_loss)
    for i in range(period + 1, len(closes)):
        change = closes[i] - closes[i - 1]
        avg_gain = (avg_gain * (period - 1) + max(change, 0.0)) / period
        avg_loss = (avg_loss * (period - 1) + max(-change, 0.0)) / period
        out[i] = _rsi_value(avg_gain, avg_loss)
    return out


# ----------------------------------------------------------- weekly bars

def _weekly_closes_moomoo(symbol: str, ctx) -> list[float]:
    from moomoo import AuType, KLType, RET_OK

    start = (date.today() - timedelta(days=1100)).isoformat()  # ~3 years, enough for Wilder's smoothing to settle
    ret, data, _ = ctx.request_history_kline(
        f"US.{symbol}", start=start, end=date.today().isoformat(), ktype=KLType.K_WEEK, autype=AuType.QFQ, max_count=None
    )
    if ret != RET_OK:
        raise RuntimeError(f"Moomoo weekly kline failed for {symbol}: {data}")
    return data["close"].astype(float).tolist()


def _weekly_closes_yahoo(symbol: str) -> list[float]:
    resp = httpx.get(
        f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=3y&interval=1wk",
        headers=_HEADERS, timeout=30,
    )
    resp.raise_for_status()
    closes = resp.json()["chart"]["result"][0]["indicators"]["quote"][0]["close"]
    return [float(c) for c in closes if c is not None]


def weekly_closes(symbol: str, ctx=None) -> tuple[list[float], str]:
    if ctx is not None:
        try:
            return _weekly_closes_moomoo(symbol, ctx), "Moomoo"
        except Exception:  # noqa: BLE001 - fall through to the public feed
            pass
    return _weekly_closes_yahoo(symbol), "Yahoo"


def _open_ctx():
    try:
        from moomoo import OpenQuoteContext

        ctx = OpenQuoteContext(
            host=os.environ.get("MOOMOO_OPEND_HOST", "127.0.0.1"),
            port=int(os.environ.get("MOOMOO_OPEND_PORT", "11111")),
            is_async_connect=True,
        )
        ctx.set_sync_query_connect_timeout(8)
        return ctx
    except Exception:  # noqa: BLE001 - OpenD down: Yahoo takes over
        return None


def scan(tickers: list[str] | None = None, force: bool = False) -> list[dict]:
    """One row per ticker: price, weekly RSI (now and last week's close),
    and whether it is inside the 30-45 band. A ticker that can't be read
    comes back with an `error` rather than failing the whole scan."""
    tickers = [t.upper() for t in (tickers or WATCHLIST)]
    key = tuple(tickers)
    cached = _scan_cache.get(key)
    if not force and cached and time.time() - cached[0] < SCAN_CACHE_SECONDS:
        return cached[1]

    ctx = _open_ctx()
    rows = []
    try:
        for t in tickers:
            try:
                closes, source = weekly_closes(t, ctx)
                series = rsi_series(closes)
                rsi = series[-1]
                if rsi is None:
                    raise ValueError("not enough weekly history for RSI")
                prev = series[-2] if len(series) > 1 else None
                in_band = RSI_LOW <= rsi <= RSI_HIGH
                if in_band:
                    status = "IN BAND"
                elif rsi < RSI_LOW:
                    status = "below band (oversold)"
                else:
                    status = "above band"
                rows.append({"ticker": t, "price": closes[-1], "rsi": rsi, "prev_rsi": prev, "in_band": in_band, "status": status, "source": source})
            except Exception as exc:  # noqa: BLE001
                rows.append({"ticker": t, "error": f"{type(exc).__name__}: {exc}"})
    finally:
        if ctx is not None:
            ctx.close()
    _scan_cache[key] = (time.time(), rows)
    return rows


# ------------------------------------------------------------- structure

def _mid(c: dict) -> float:
    return (c["bid"] + c["ask"]) / 2.0


def _closest(items: list[dict], key, target: float) -> dict | None:
    return min(items, key=lambda c: abs(key(c) - target)) if items else None


def build_structure(ticker: str) -> dict:
    """The LEAP and the 20-delta call for one ticker, from CBOE's delayed
    chain, with what the premium covers. {"error": ...} if the chain can't
    support it (no listed LEAP, no two-sided quotes)."""
    ticker = ticker.upper()
    try:
        chain = gex.fetch_chain(ticker, leap_min_dte=LEAP_MIN_DTE)
    except Exception as exc:  # noqa: BLE001
        return {"ticker": ticker, "error": str(exc)}
    spot = chain["spot"]
    calls = [c for c in chain["contracts"] if c["type"] == "call" and c["bid"] > 0 and c["ask"] > 0 and c["delta"]]

    leap_dtes = sorted({c["dte"] for c in calls if c["dte"] >= LEAP_MIN_DTE})
    if not leap_dtes:
        return {"ticker": ticker, "spot": spot, "error": f"no listed call expiry {LEAP_MIN_DTE}+ days out with two-sided quotes"}
    leap = _closest([c for c in calls if c["dte"] == leap_dtes[0]], lambda c: c["delta"], LEAP_TARGET_DELTA)

    short_pool = [c for c in calls if SHORT_DTE_RANGE[0] <= c["dte"] <= SHORT_DTE_RANGE[1] and c["strike"] > leap["strike"]]
    if not short_pool:
        return {"ticker": ticker, "spot": spot, "error": "no call expiring in 3-6 weeks with two-sided quotes"}
    short_dte = _closest([{"dte": d} for d in sorted({c["dte"] for c in short_pool})], lambda c: c["dte"], SHORT_TARGET_DTE)["dte"]
    short = _closest([c for c in short_pool if c["dte"] == short_dte], lambda c: c["delta"], SHORT_TARGET_DELTA)

    leap_cost = _mid(leap) * 100
    intrinsic = max(spot - leap["strike"], 0.0)
    extrinsic = _mid(leap) - intrinsic
    leap_theta_month = abs(leap["theta"]) * 30 * 100
    credit = _mid(short) * 100
    credit_bid = short["bid"] * 100
    notes = []
    if (leap["ask"] - leap["bid"]) / _mid(leap) > 0.05:
        notes.append("The LEAP's bid/ask spread is wider than 5% of its price, so a real fill may be worse than the mid.")
    if credit < 50:
        notes.append("The short call pays under $50, which is thin for the risk of being capped.")
    return {
        "ticker": ticker,
        "spot": spot,
        "leap": {
            "expiry": leap["expiry"], "dte": leap["dte"], "strike": leap["strike"], "delta": leap["delta"],
            "bid": leap["bid"], "ask": leap["ask"], "mid": _mid(leap), "cost": leap_cost,
            "extrinsic": extrinsic, "extrinsic_pct": extrinsic / _mid(leap) * 100 if _mid(leap) else None,
            "iv": leap["iv"] * 100, "theta_month": leap_theta_month,
        },
        "short": {
            "expiry": short["expiry"], "dte": short["dte"], "strike": short["strike"], "delta": short["delta"],
            "bid": short["bid"], "ask": short["ask"], "mid": _mid(short), "credit": credit, "credit_bid": credit_bid,
            "iv": short["iv"] * 100,
        },
        "metrics": {
            "net_debit": leap_cost - credit,
            "covers_decay": credit >= leap_theta_month,
            "premium_vs_decay": credit / leap_theta_month if leap_theta_month else None,
            "months_to_pay_for_leap": leap_cost / credit if credit > 0 else None,
            "pairs_for_target": math.ceil(TARGET_MONTHLY_PREMIUM / credit) if credit > 0 else None,
            "capital_for_target": math.ceil(TARGET_MONTHLY_PREMIUM / credit) * leap_cost if credit > 0 else None,
            "target": TARGET_MONTHLY_PREMIUM,
        },
        "notes": notes,
        "source_timestamp": chain.get("source_timestamp"),
        "chain_source": chain.get("source", "cboe"),
    }


# ----------------------------------------------------------------- alerts

def format_structure_text(s: dict) -> str:
    lv, sh, m = s["leap"], s["short"], s["metrics"]
    lines = [
        f"Buy LEAP: {lv['expiry']} {lv['strike']:g} call, delta {lv['delta']:.2f}, mid {lv['mid']:.2f} = ${lv['cost']:,.0f} ({lv['dte']} days out)",
        f"Sell call: {sh['expiry']} {sh['strike']:g} call, delta {sh['delta']:.2f}, mid {sh['mid']:.2f} = ${sh['credit']:,.0f} ({sh['dte']} days out)",
        f"Premium vs LEAP decay: ${sh['credit']:,.0f} collected vs about ${lv['theta_month']:,.0f} a month of decay ({'covers it' if m['covers_decay'] else 'does NOT cover it'})",
    ]
    if m["months_to_pay_for_leap"]:
        lines.append(
            f"The LEAP's ${lv['cost']:,.0f} cost itself takes about {m['months_to_pay_for_leap']:.0f} months of this premium to earn back."
        )
    if m["pairs_for_target"]:
        lines.append(f"${m['target']:,.0f}/month would take {m['pairs_for_target']} LEAP + call pair(s), about ${m['capital_for_target']:,.0f} of LEAPs.")
    lines += s["notes"]
    return "\n".join(lines)


def send_leap_alerts(conn: sqlite3.Connection) -> dict:
    """One alert per ticker per ISO week while its weekly RSI sits in the
    band. The week is in the title (not the RSI, which moves every day), so
    the alerts table's dedup key lets it through once per week."""
    rows = scan(force=True)
    iso = date.today().isocalendar()
    raised = []
    for r in rows:
        if not r.get("in_band"):
            continue
        s = build_structure(r["ticker"])
        body = f"{r['ticker']} weekly RSI {r['rsi']:.1f} (band {RSI_LOW:g}-{RSI_HIGH:g}), price {r['price']:.2f}\n\n"
        body += format_structure_text(s) if "error" not in s else f"Could not build the structure: {s['error']}"
        title = f"LEAP setup: {r['ticker']} weekly RSI in {RSI_LOW:g}-{RSI_HIGH:g} ({iso.year}-W{iso.week:02d})"
        if notify.create_alert(conn, "screener", f"US.{r['ticker']}", title, body, severity="watch"):
            raised.append(r["ticker"])
    return {"scanned": len(rows), "in_band": [r["ticker"] for r in rows if r.get("in_band")], "alerts_raised": raised}


def digest_lines() -> list[str]:
    """A short block for the morning digest."""
    rows = scan()
    ok = [r for r in rows if "error" not in r]
    if not ok:
        return ["LEAP watchlist: unavailable"]
    hits = [r for r in ok if r["in_band"]]
    lines = ["", f"LEAP WATCHLIST (weekly RSI {RSI_LOW:g}-{RSI_HIGH:g})"]
    if hits:
        lines.append("  in band: " + ", ".join(f"{r['ticker']} {r['rsi']:.0f}" for r in hits))
    else:
        nearest = sorted(ok, key=lambda r: min(abs(r["rsi"] - RSI_LOW), abs(r["rsi"] - RSI_HIGH)))[:3]
        lines.append("  none in band. Closest: " + ", ".join(f"{r['ticker']} {r['rsi']:.0f}" for r in nearest))
    return lines
