"""Morning checklist digest, pushed to Telegram on trading days (see
main.py's cron job). Implements the user's written checklist:

- Major indices + VIX: where price sits vs the 20D EMA / 50D / 100D / 200D
  MAs, recent crosses, nearby support/resistance, GEX flip levels. Trend
  rule: below the 50D MA for more than a week = bearish (technicals.py).
- The two recurring-investment rules for VOO/SPY: regime off the 100D MA,
  then the buy signal for that regime (bull: at/below the 50D MA; bear:
  VIX >= 36, or SPY more than 6% below its 20D EMA).
- The swing-trading bias that follows from the market trend, which is what
  the 20D-EMA screener rule (screener.py) keys off.

The week-ahead calendar (checklist point 1: earnings, economic releases,
Fed speakers) lives in calendar_events.py and goes out as its own message
just before this one.

Text is deliberately plain: Telegram's legacy Markdown parse mode rejects
the whole message on an unmatched _ * ` or [, so none are used here.
"""

import os
from datetime import date

from . import gex, notify, technicals

VIX_BUY_TRIGGER = float(os.environ.get("DIGEST_VIX_BUY_TRIGGER", "36"))
SPY_BELOW_EMA20_PCT = float(os.environ.get("DIGEST_SPY_BELOW_EMA20_PCT", "6"))
MAX_TELEGRAM_CHARS = 3900

# name -> where the daily closes come from. SPX is the real index level
# (CBOE); QQQ/IWM stand in for NDX/RUT, which CBOE doesn't publish here.
_INDEX_ROWS = [("SPX", "cboe", "SPX"), ("QQQ", "moomoo", "US.QQQ"), ("IWM", "moomoo", "US.IWM")]
_GEX_TICKERS = ["SPX", "QQQ", "IWM"]


def _n(x: float) -> str:
    return f"{x:,.2f}" if abs(x) < 1000 else f"{x:,.0f}"


def _p(x: float | None) -> str:
    return "n/a" if x is None else f"{x:+.1f}%"


def _nearby_levels(levels: list[dict], spot: float, n: int = 2) -> tuple[list[dict], list[dict]]:
    below = sorted((l for l in levels if l["price"] < spot), key=lambda l: -l["price"])[:n]
    above = sorted((l for l in levels if l["price"] >= spot), key=lambda l: l["price"])[:n]
    return below, above


def _level_note(level: dict) -> str:
    # gex.key_price_levels tags a swing level by its own history (a broken
    # resistance now sitting below price is still "resistance" there), which
    # reads backwards next to a support/resistance split by which side of
    # spot it's on -- so only MA and round-number tags are kept verbatim.
    kind = level["type"]
    if "MA" in kind or "round" in kind:
        return kind
    return f"swing, {level['touches']} touches"


def _levels_line(levels: list[dict], spot: float) -> str | None:
    below, above = _nearby_levels(levels, spot)
    if not below and not above:
        return None
    fmt = lambda ls: ", ".join(f"{_n(l['price'])} ({_level_note(l)})" for l in ls) or "none nearby"
    return f"  support {fmt(below)} | resistance {fmt(above)}"


def _gex_line(ticker: str) -> str:
    try:
        r = gex.analyze(ticker)
    except Exception:  # noqa: BLE001 - one ticker's GEX failing shouldn't sink the digest
        return f"  GEX {ticker}: unavailable"
    flip, spot = r.get("flip_level"), r["spot"]
    if flip:
        return f"  GEX {ticker}: {r['regime']} gamma, flip {_n(flip)} (spot {(spot - flip) / flip * 100:+.1f}% vs flip)"
    return f"  GEX {ticker}: {r['regime']} gamma, no flip level found"


def _index_block(name: str, summary: dict, levels: list[dict]) -> list[str]:
    s = summary
    lines = [
        f"{name} {_n(s['close'])} -- {s['trend']}",
        f"  vs 20D EMA {_p(s['pct_ema20'])} | 50D {_p(s['pct_sma50'])} | 100D {_p(s['pct_sma100'])} | 200D {_p(s['pct_sma200'])}",
    ]
    lv = _levels_line(levels, s["close"])
    if lv:
        lines.append(lv)
    if name in _GEX_TICKERS:
        lines.append(_gex_line(name))
    lines += [f"  {c}" for c in s["crosses"]]
    return lines


def _vix_block(hist: dict) -> list[str]:
    closes = hist["closes"]
    s = technicals.summarize(closes)
    window = 20
    hi, lo = max(hist["highs"][-window:]), min(hist["lows"][-window:])
    lines = [
        f"VIX {_n(closes[-1])} (last close {hist['dates'][-1]}) | 20D EMA {_n(s['ema20'])} | 50D MA {_n(s['sma50'])} | "
        f"{window}d range {_n(lo)}-{_n(hi)}",
        f"  bear-market buy trigger: VIX at or above {VIX_BUY_TRIGGER:g} ({VIX_BUY_TRIGGER - closes[-1]:.1f} pts away)",
    ]
    lines += [f"  {c}" for c in s["crosses"]]
    return lines


def _invest_line(sym: str, s: dict, spy: dict | None, vix: float | None) -> list[str]:
    bull = s["close"] > s["sma100"]
    regime = f"{sym}: {'BULL' if bull else 'BEAR'} market ({_p(s['pct_sma100'])} vs 100D MA)"
    if bull:
        hit = s["close"] <= s["sma50"]
        return [regime, f"  buy/DCA at or below the 50D MA: {'YES' if hit else 'no'} ({_p(s['pct_sma50'])} vs 50D MA)"]

    reasons = []
    if vix is not None and vix >= VIX_BUY_TRIGGER:
        reasons.append(f"VIX {_n(vix)} >= {VIX_BUY_TRIGGER:g}")
    if spy is not None and spy["pct_ema20"] < -SPY_BELOW_EMA20_PCT:
        reasons.append(f"SPY {_p(spy['pct_ema20'])} vs 20D EMA (more than {SPY_BELOW_EMA20_PCT:g}% below)")
    spy_now = _p(spy["pct_ema20"]) if spy else "n/a"
    vix_now = _n(vix) if vix is not None else "n/a"
    verdict = "YES -- " + "; ".join(reasons) if reasons else f"no (VIX {vix_now}, SPY {spy_now} vs 20D EMA)"
    return [regime, f"  bear-market buy trigger: {verdict}"]


def build_digest(today: date | None = None) -> dict:
    """{"title", "body", "bias"} -- bias is "long"/"short", off SPY's 50D MA
    trend, the same value the 20D-EMA screener rule uses."""
    from moomoo import OpenQuoteContext

    today = today or date.today()
    host = os.environ.get("MOOMOO_OPEND_HOST", "127.0.0.1")
    port = int(os.environ.get("MOOMOO_OPEND_PORT", "11111"))

    summaries: dict[str, dict] = {}
    moomoo_ok = True
    ctx = None
    try:
        ctx = OpenQuoteContext(host=host, port=port, is_async_connect=True)
        ctx.set_sync_query_connect_timeout(10)
        for sym in ("US.SPY", "US.VOO", "US.QQQ", "US.IWM"):
            try:
                s = technicals.summarize(technicals.etf_closes(sym, ctx=ctx))
                if s:
                    summaries[sym] = s
            except Exception:  # noqa: BLE001 - reported below as unavailable
                pass
    except Exception:  # noqa: BLE001
        moomoo_ok = False
    finally:
        if ctx is not None:
            ctx.close()

    lines = [f"Daily checklist -- {today.strftime('%a %Y-%m-%d')}", ""]
    lines.append("MARKET TREND (below the 50D MA for more than a week = bearish)")

    for name, source, code in _INDEX_ROWS:
        try:
            if source == "cboe":
                s = technicals.summarize(technicals.cboe_index_history(code)["closes"])
            else:
                s = summaries.get(code)
            if not s:
                raise ValueError("no data")
            spot_for_levels = s["close"] if source == "cboe" else None
            levels = gex.key_price_levels(name, target_spot=spot_for_levels)
        except Exception:  # noqa: BLE001
            lines.append(f"{name}: unavailable")
            continue
        lines += _index_block(name, s, levels)

    vix_close = None
    try:
        vix_hist = technicals.cboe_index_history("VIX")
        vix_close = vix_hist["closes"][-1]
        lines += _vix_block(vix_hist)
    except Exception:  # noqa: BLE001
        lines.append("VIX: unavailable")

    lines += ["", "RECURRING BUYS"]
    spy = summaries.get("US.SPY")
    for code in ("US.VOO", "US.SPY"):
        s = summaries.get(code)
        if s:
            lines += _invest_line(code.split(".")[1], s, spy, vix_close)
        else:
            lines.append(f"{code.split('.')[1]}: unavailable" + ("" if moomoo_ok else " (Moomoo OpenD unreachable)"))

    bias = spy["bias"] if spy else "long"
    lines += ["", "SWING BIAS: " + ("LONG" if bias == "long" else "SHORT")]
    if spy:
        lines.append(
            f"  from SPY: {spy['trend']}. Trend setups (20D EMA, 3+ closes) are on the Screener page, rule ema20_trend_setups."
        )
    try:
        from . import leap

        lines += leap.digest_lines()
    except Exception:  # noqa: BLE001 - the watchlist line must never block the checklist
        pass
    body = "\n".join(lines)
    if len(body) > MAX_TELEGRAM_CHARS:
        body = body[: MAX_TELEGRAM_CHARS - 20].rstrip() + "\n...(truncated)"
    return {"title": f"Daily checklist {today.isoformat()}", "body": body, "bias": bias}


def send_daily_digest(conn) -> dict:
    """Two messages, in checklist order: the week-ahead calendar (point 1),
    then the market read (points 2-3 and the recurring-buy rules). A
    calendar failure must never stop the market message from going out."""
    from . import calendar_events

    try:
        cal = calendar_events.build_calendar(conn)
        notify.create_alert(conn, "digest", None, cal["title"], cal["body"], severity="watch")
    except Exception as exc:  # noqa: BLE001
        notify.create_alert(
            conn, "digest", None, f"Week ahead {date.today().isoformat()}",
            f"Calendar unavailable today ({type(exc).__name__}) -- check manually.", severity="watch",
        )

    digest = build_digest()
    notify.create_alert(conn, "digest", None, digest["title"], digest["body"], severity="watch")
    return digest
