"""Swing setups on the hourly, 4-hour, and daily chart, implementing the
user's written swing-trading rules on top of the daily checklist
(daily_digest.py) and its shortlist (screener.py's ema20_trend_setups rule).
Originally built hourly-only; extended to also run the identical rules
against 4H (K_240M, confirmed live as a real native Moomoo bar type -- not
an aggregation of hourly bars) and daily bars, per the user's request to
"replicate" the hourly rules rather than invent separate ones per
timeframe:

1. The shortlist and its long/short bias come straight from
   ema20_trend_setups -- it already is "setups that match the daily trend,"
   and is shared across all three timeframe scans (it's about which tickers
   to look at, not which chart to look at them on).
2. Support/resistance levels per shortlisted ticker: swing highs/lows on
   the timeframe being scanned itself, unfilled gaps of GAP_MIN_PCT+
   (always sourced from daily bars -- a gap is inherently a daily-session
   concept), and the daily 20D EMA (confirmed with the user for the hourly
   case: the daily line, overlaid on the sub-daily chart -- not a
   20-period EMA of intraday bars). For the daily scan, the "overlay" bars
   and the primary bars are the same series -- no separate fetch needed.
3. A confirmed break in the setup's direction: CONFIRM_BARS consecutive
   closes (on whichever timeframe is being scanned) past a support/
   resistance level (bounce-and-hold, or break-and-hold), clearing it by
   more than BREAK_MIN_PCT. Deliberately NOT rescaled by timeframe --
   "3 consecutive closes" means 3 bars on whatever chart is being scanned,
   same as every other bar-count constant below, since the user asked to
   replicate the same rules, not re-derive new thresholds per timeframe.
4. Volume: the breakout bar's volume must exceed each of the prior 4 bars
   (on that same timeframe).
5. Candle shape: the breakout bar itself is checked for an engulfing
   pattern; a hammer/shooting-star is checked as a reversal signal at the
   level.
7-9. ATR stop, tiered take-profit, and confluence-based position sizing.
   The ATR itself always comes from the DAILY chart regardless of which
   timeframe found the setup -- unchanged from the original hourly-only
   design, since a swing trade's risk is sized off daily volatility
   whether the trigger candle was hourly, 4H, or daily.

NOT implemented: trendlines and triangle patterns (rules 3.iii and 6).
Reliable geometric pattern detection is a much bigger undertaking than
the rest of this module, and a wrong trendline is worse than none --
flagged to the user rather than faked. True of all three timeframes.
"""

import os
import sqlite3
from datetime import date, timedelta

HOURLY_LOOKBACK_DAYS = int(os.environ.get("SWING_HOURLY_LOOKBACK_DAYS", "40"))
# 4H lookback is wider than hourly's in calendar days but similar in bar
# count: RTH (9:30-16:00 ET) only yields ~2 K_240M bars/day (confirmed
# live: 13:30 and 16:00 UTC bars for a full session), so 100 calendar days
# gives a comparable ~130-170 bars of level-detection history to hourly's
# 40 days (~175 hourly bars). Daily's own lookback is calendar days ==
# trading-day-ish count already, so no such conversion is needed there --
# 250 days (~1 trading year) is a deliberately wider window since daily
# support/resistance worth swing-trading against tends to be older.
FOUR_HOUR_LOOKBACK_DAYS = int(os.environ.get("SWING_4H_LOOKBACK_DAYS", "100"))
DAILY_PRIMARY_LOOKBACK_DAYS = int(os.environ.get("SWING_DAILY_LOOKBACK_DAYS", "250"))
# Daily bars fetched purely for the hourly/4H scans' higher-timeframe
# context (gaps + the 20D EMA overlay) -- independent of either of those
# scans' own primary lookback. Unchanged from the original hourly-only
# value.
DAILY_CONTEXT_LOOKBACK_DAYS = 130
TIMEFRAMES = ("1h", "4h", "1d")
TIMEFRAME_LABELS = {"1h": "1H", "4h": "4H", "1d": "1D"}
GAP_MIN_PCT = float(os.environ.get("SWING_GAP_MIN_PCT", "0.10"))
BREAK_MIN_PCT = float(os.environ.get("SWING_BREAK_MIN_PCT", "0.01"))
CONFIRM_BARS = int(os.environ.get("SWING_CONFIRM_BARS", "3"))
VOLUME_LOOKBACK_BARS = 4
ATR_PERIOD = int(os.environ.get("SWING_ATR_PERIOD", "14"))
LEVEL_RANGE_PCT = float(os.environ.get("SWING_LEVEL_RANGE_PCT", "0.08"))
MAX_SCAN_SYMBOLS = int(os.environ.get("SWING_MAX_SCAN_SYMBOLS", "40"))
ACCOUNT_SIZE_USD = float(os.environ.get("SWING_ACCOUNT_SIZE_USD", "100000"))

TP_TIERS = [(0.40, 2), (0.30, 3), (0.30, 4)]  # (fraction of position, R multiple) -- 40% at 1:2, 30% at 1:3, 30% at 1:4


class SwingError(Exception):
    pass


# --------------------------------------------------------------- bar fetch

def _fetch_bars(symbol: str, ktype, start: str, end: str, ctx=None) -> list[dict]:
    from moomoo import AuType, OpenQuoteContext, RET_OK

    def _query(c):
        # max_count=None -- see screener._fetch_daily_closes for the real
        # pagination bug this avoids (a tight max_count silently drops the
        # most recent bars).
        ret, data, _ = c.request_history_kline(symbol, start=start, end=end, ktype=ktype, autype=AuType.QFQ, max_count=None)
        if ret != RET_OK:
            raise SwingError(f"kline fetch failed for {symbol}: {data}")
        return data[["time_key", "open", "high", "low", "close", "volume"]].to_dict("records")

    if ctx is not None:
        return _query(ctx)
    host = os.environ.get("MOOMOO_OPEND_HOST", "127.0.0.1")
    port = int(os.environ.get("MOOMOO_OPEND_PORT", "11111"))
    own_ctx = OpenQuoteContext(host=host, port=port, is_async_connect=True)
    own_ctx.set_sync_query_connect_timeout(10)
    try:
        return _query(own_ctx)
    finally:
        own_ctx.close()


def hourly_bars(symbol: str, lookback_days: int = HOURLY_LOOKBACK_DAYS, ctx=None) -> list[dict]:
    from moomoo import KLType

    start = (date.today() - timedelta(days=lookback_days)).isoformat()
    return _fetch_bars(symbol, KLType.K_60M, start, date.today().isoformat(), ctx=ctx)


def four_hour_bars(symbol: str, lookback_days: int = FOUR_HOUR_LOOKBACK_DAYS, ctx=None) -> list[dict]:
    """K_240M -- confirmed live as a real native Moomoo bar type (not an
    aggregation this module has to build from hourly bars itself)."""
    from moomoo import KLType

    start = (date.today() - timedelta(days=lookback_days)).isoformat()
    return _fetch_bars(symbol, KLType.K_240M, start, date.today().isoformat(), ctx=ctx)


def daily_bars(symbol: str, lookback_days: int, ctx=None) -> list[dict]:
    from moomoo import KLType

    # Calendar-day padding for weekends/holidays, same factor used
    # throughout this app (gex.py, screener.py) for the identical need.
    start = (date.today() - timedelta(days=int(lookback_days * 1.7) + 10)).isoformat()
    return _fetch_bars(symbol, KLType.K_DAY, start, date.today().isoformat(), ctx=ctx)


def primary_bars(symbol: str, timeframe: str, ctx=None) -> list[dict]:
    """Dispatches to the right fetch for whichever of TIMEFRAMES is being
    scanned. Kept as one entry point so scan_symbol doesn't need its own
    if/elif -- see TIMEFRAMES/TIMEFRAME_LABELS above for the supported
    set."""
    if timeframe == "1h":
        return hourly_bars(symbol, ctx=ctx)
    if timeframe == "4h":
        return four_hour_bars(symbol, ctx=ctx)
    if timeframe == "1d":
        return daily_bars(symbol, DAILY_PRIMARY_LOOKBACK_DAYS, ctx=ctx)
    raise SwingError(f"unknown swing timeframe {timeframe!r}, expected one of {TIMEFRAMES}")


# ------------------------------------------------------------------- ATR

def true_ranges(bars: list[dict]) -> list[float]:
    trs = []
    for i, b in enumerate(bars):
        if i == 0:
            trs.append(b["high"] - b["low"])
            continue
        prev_close = bars[i - 1]["close"]
        trs.append(max(b["high"] - b["low"], abs(b["high"] - prev_close), abs(b["low"] - prev_close)))
    return trs


def atr(bars: list[dict], period: int = ATR_PERIOD) -> float | None:
    trs = true_ranges(bars)
    if len(trs) < period:
        return None
    # Wilder's smoothing -- the standard ATR definition (a plain SMA of TR
    # is a common simplification, but Wilder's is what "ATR" means by
    # default in every charting platform this rule was written against).
    a = sum(trs[:period]) / period
    for tr in trs[period:]:
        a = (a * (period - 1) + tr) / period
    return a


# --------------------------------------------------------------- gap fills

def gap_levels(bars: list[dict], min_pct: float = GAP_MIN_PCT) -> list[dict]:
    """A gap of at least min_pct between a session's open and the prior
    session's close, not yet filled (price hasn't traded back through the
    prior close since). Gap up -> support at the prior close; gap down ->
    resistance at the prior close -- the edge price needs to reclaim for
    the gap to matter as a level."""
    levels = []
    for i in range(1, len(bars)):
        prev_close, open_ = bars[i - 1]["close"], bars[i]["open"]
        if not prev_close:
            continue
        gap_pct = (open_ - prev_close) / prev_close
        if abs(gap_pct) < min_pct:
            continue
        filled = any(b["low"] <= prev_close <= b["high"] for b in bars[i:])
        if filled:
            continue
        # An up gap leaves its floor (the prior close) as unfilled support;
        # a down gap leaves its ceiling as unfilled resistance -- must say
        # "support"/"resistance" verbatim so confirm_break's substring
        # check below classifies it correctly (real bug caught in testing:
        # an earlier version called every gap "support" regardless of
        # direction, which would have driven a short setup off a level
        # that's actually a floor, not a ceiling).
        kind = "support" if gap_pct > 0 else "resistance"
        levels.append(
            {
                "price": prev_close,
                "touches": 1,
                "type": f"up gap {kind}" if gap_pct > 0 else f"down gap {kind}",
                "detail": f"{gap_pct * 100:+.0f}% gap on {bars[i]['time_key'][:10]}",
            }
        )
    return levels


# ------------------------------------------------------------ level map

def level_map(symbol: str, bars: list[dict], dbars: list[dict], ctx=None) -> list[dict]:
    """bars: the timeframe actually being scanned (hourly, 4H, or daily --
    swing highs/lows are detected on whichever chart this is). dbars: the
    always-daily source for gaps and the 20D EMA overlay -- for the daily
    scan itself, the caller passes the same series for both (see
    scan_symbol), since there's no separate "higher timeframe" above daily
    in this module's rule set."""
    from . import gex, technicals

    swing_bars = [{"high": b["high"], "low": b["low"]} for b in bars]
    levels = gex._cluster_levels(gex._swing_points(swing_bars))
    levels += gap_levels(dbars)

    closes = [b["close"] for b in dbars]
    ema20 = technicals.ema_series(closes, 20)
    if ema20 and ema20[-1] is not None:
        levels.append({"price": ema20[-1], "touches": 1, "type": "20D EMA"})

    spot = bars[-1]["close"]
    return [lv for lv in levels if abs(lv["price"] - spot) / spot <= LEVEL_RANGE_PCT]


# ------------------------------------------------------------ candle shape

def is_engulfing(prev: dict, cur: dict, bullish: bool) -> bool:
    prev_body = abs(prev["close"] - prev["open"])
    if prev_body == 0:
        return False
    if bullish:
        return cur["close"] > cur["open"] and cur["close"] >= prev["open"] and cur["open"] <= prev["close"]
    return cur["close"] < cur["open"] and cur["open"] >= prev["close"] and cur["close"] <= prev["open"]


def is_hammer(bar: dict, bullish: bool) -> bool:
    """Bullish hammer: small body near the top of the range, a lower wick
    at least twice the body, little/no upper wick. Shooting star (bullish=
    False) is the same shape inverted, at the top of a move."""
    rng = bar["high"] - bar["low"]
    if rng <= 0:
        return False
    body = abs(bar["close"] - bar["open"])
    upper = bar["high"] - max(bar["close"], bar["open"])
    lower = min(bar["close"], bar["open"]) - bar["low"]
    if bullish:
        return lower >= body * 2 and upper <= body * 0.5 and body / rng <= 0.35
    return upper >= body * 2 and lower <= body * 0.5 and body / rng <= 0.35


# --------------------------------------------------------------- break check

def _closes_since(bars: list[dict], predicate) -> int:
    """Trailing count of the most recent bars whose close satisfies predicate."""
    n = 0
    for b in reversed(bars):
        if predicate(b["close"]):
            n += 1
        else:
            break
    return n


# A "break" is a recent event, not just any level price currently sits on
# the right side of -- real bug caught in testing: without a recency cap,
# _closes_since happily returned streaks of 189 (the ENTIRE lookback) for
# levels price had been comfortably clear of for weeks, which isn't a
# bounce or a break, just an old level nowhere near the action. Capped to
# roughly the last trading day and a half of hourly bars.
MAX_BREAK_AGE_BARS = int(os.environ.get("SWING_MAX_BREAK_AGE_BARS", "10"))
# A bounce/rejection also needs a genuine touch: the level has to have
# actually been tested (price traded within this tolerance of it) shortly
# before the streak began -- otherwise "3 closes above a level" matches
# any level price happened to already be sitting well clear of.
TOUCH_TOLERANCE_PCT = float(os.environ.get("SWING_TOUCH_TOLERANCE_PCT", "0.015"))
TOUCH_LOOKBACK_BARS = 5


def _touched_before_streak(bars: list[dict], streak: int, price: float, from_below: bool) -> bool:
    """Did price actually trade within TOUCH_TOLERANCE_PCT of `price` in the
    few bars right before the current streak began? from_below=True checks
    lows approaching from underneath (a support bounce); False checks highs
    approaching from above (a resistance rejection)."""
    start = len(bars) - streak
    window = bars[max(0, start - TOUCH_LOOKBACK_BARS) : start + 1]
    if not window:
        return False
    if from_below:
        return min(b["low"] for b in window) <= price * (1 + TOUCH_TOLERANCE_PCT)
    return max(b["high"] for b in window) >= price * (1 - TOUCH_TOLERANCE_PCT)


def confirm_break(bars: list[dict], level: dict, side: str) -> dict | None:
    """side: 'long' or 'short'. Implements rule 3, on whichever timeframe
    `bars` is (hourly/4H/daily -- CONFIRM_BARS, MAX_BREAK_AGE_BARS etc. are
    bar counts on that same timeframe, deliberately not rescaled per
    timeframe, see module docstring):
    long + support: a genuine touch, then bounced and held 3+ consecutive
      closes above it.
    long + resistance: broken by more than BREAK_MIN_PCT, recently.
    short + support: closed below by more than BREAK_MIN_PCT, held 3+.
    short + resistance: touched, rejected, held 3+ consecutive closes below.
    Every case requires the crossing to be within MAX_BREAK_AGE_BARS of now
    -- see that constant's comment. Returns None if unconfirmed, else
    {"level", "kind", "streak", "pct"}."""
    price = level["price"]
    is_ma = level["type"] in ("20D EMA", "50-day MA", "200-day MA")  # can act as either, depending on approach side
    is_support = "support" in level["type"] or is_ma
    is_resistance = "resistance" in level["type"] or is_ma
    last = bars[-1]["close"]
    pct = (last - price) / price

    if side == "long" and is_support:
        streak = _closes_since(bars, lambda c: c > price)
        if CONFIRM_BARS <= streak <= MAX_BREAK_AGE_BARS and _touched_before_streak(bars, streak, price, from_below=True):
            return {"level": level, "kind": "support bounce", "streak": streak, "pct": pct}
    if side == "long" and is_resistance and pct > BREAK_MIN_PCT:
        streak = _closes_since(bars, lambda c: c > price)
        if streak <= MAX_BREAK_AGE_BARS:
            return {"level": level, "kind": "resistance break", "streak": streak, "pct": pct}
    if side == "short" and is_support and pct < -BREAK_MIN_PCT:
        streak = _closes_since(bars, lambda c: c < price)
        if CONFIRM_BARS <= streak <= MAX_BREAK_AGE_BARS:
            return {"level": level, "kind": "support break", "streak": streak, "pct": pct}
    if side == "short" and is_resistance:
        streak = _closes_since(bars, lambda c: c < price)
        if CONFIRM_BARS <= streak <= MAX_BREAK_AGE_BARS and _touched_before_streak(bars, streak, price, from_below=False):
            return {"level": level, "kind": "resistance rejection", "streak": streak, "pct": pct}
    return None


def volume_confirmed(bars: list[dict], index: int = -1) -> tuple[bool, float]:
    """The bar at `index`'s volume vs. each of the 4 bars before it (on
    whichever timeframe `bars` is) -- confirmed only if it exceeds all four.
    Returns (confirmed, ratio vs their average). Defaults to the latest bar,
    but the caller should pass the actual breakout bar's index when the
    confirmed streak (see confirm_break) shows the crossing happened
    earlier than the latest bar -- rule 4 is about the breakout candle's
    volume, not whatever bar is most recent right now."""
    index = index if index >= 0 else len(bars) + index
    if index < VOLUME_LOOKBACK_BARS:
        return False, 0.0
    latest = bars[index]["volume"]
    prior = [b["volume"] for b in bars[index - VOLUME_LOOKBACK_BARS : index]]
    avg_prior = sum(prior) / len(prior) if prior else 0
    return (all(latest > p for p in prior) and avg_prior > 0), (latest / avg_prior if avg_prior else 0.0)


# --------------------------------------------------------- stop/target/size

def stop_loss(level_price: float, atr_value: float, side: str) -> float:
    return level_price - atr_value if side == "long" else level_price + atr_value


def take_profit_targets(entry: float, stop: float, side: str) -> list[dict]:
    risk = abs(entry - stop)
    sign = 1 if side == "long" else -1
    return [{"fraction": frac, "r_multiple": r, "price": entry + sign * risk * r} for frac, r in TP_TIERS]


def position_size(account_size: float, risk_pct: float, entry: float, stop: float) -> dict:
    """rule 9: risk $ (account_size * risk_pct) / (entry - stop) per share.
    Also flags rule 9.v: risk should be under 8% of price, ideally 3-5%."""
    per_share_risk = abs(entry - stop)
    risk_dollars = account_size * risk_pct
    shares = risk_dollars / per_share_risk if per_share_risk else 0.0
    risk_pct_of_price = per_share_risk / entry if entry else 0.0
    return {
        "risk_dollars": risk_dollars,
        "per_share_risk": per_share_risk,
        "shares": shares,
        "risk_pct_of_price": risk_pct_of_price,
        "within_guideline": risk_pct_of_price <= 0.08,
    }


def confluence_risk_pct(confirmations: dict) -> float:
    """rule 9.i-iii: count how many of {break, volume, candle shape} are
    met -- 2 of 3 -> 1% risk, all 3 -> 2%. Triangle-sourced setups (3%)
    aren't reachable since triangle detection isn't implemented (see
    module docstring); scan() never sets that source."""
    met = sum(1 for v in (confirmations.get("break"), confirmations.get("volume"), confirmations.get("candle")) if v)
    if confirmations.get("source") == "triangle":
        return 0.03
    if met >= 3:
        return 0.02
    if met >= 2:
        return 0.01
    return 0.0


# --------------------------------------------------------------- the scan

def market_caps(symbols: list[str], ctx) -> dict[str, float]:
    """Fresh total market cap per symbol (total_market_val, the standard
    shares-outstanding-times-price definition), via one batched snapshot
    call. Explicit and re-checked at scan time -- not just inherited from
    whatever ema20_trend_setups's own $10B+ screen matched whenever it last
    ran, which can be hours stale and, right at the $10B line, genuinely
    ambiguous (caught live: ENSG's total_market_val was $10.2B but its
    float-adjusted circular_market_val was $9.83B -- a name that size isn't
    solidly a large-cap by every definition, so it's worth a direct check
    rather than trusting an inherited pass)."""
    from moomoo import RET_OK

    ret, df = ctx.get_market_snapshot(symbols)
    if ret != RET_OK:
        raise SwingError(f"market snapshot failed: {df}")
    return dict(zip(df["code"], df["total_market_val"]))


def shortlist(conn: sqlite3.Connection, rule_name: str = "ema20_trend_setups") -> list[str]:
    rows = conn.execute(
        "SELECT symbol FROM screener_hits WHERE rule_name = ? AND date(scanned_at) = "
        "(SELECT MAX(date(scanned_at)) FROM screener_hits WHERE rule_name = ?) LIMIT ?",
        (rule_name, rule_name, MAX_SCAN_SYMBOLS),
    ).fetchall()
    return [r["symbol"] for r in rows]


def scan_symbol(symbol: str, side: str, timeframe: str = "1h", ctx=None) -> dict | None:
    """One ticker's full rule 2-9 pipeline on `timeframe` (one of
    TIMEFRAMES). Returns None if there's no confirmed break right now (the
    common case -- most bars aren't a breakout bar), else the full setup:
    level, confirmations, entry/stop/targets, and the risk tier."""
    bars = primary_bars(symbol, timeframe, ctx=ctx)
    if len(bars) < CONFIRM_BARS + VOLUME_LOOKBACK_BARS + 2:
        return None
    # The daily scan's own primary bars already ARE the daily series this
    # module otherwise fetches separately for gap/EMA context -- reuse
    # rather than double-fetch. Hourly and 4H both still pull an
    # independent daily series (see DAILY_CONTEXT_LOOKBACK_DAYS).
    dbars = bars if timeframe == "1d" else daily_bars(symbol, DAILY_CONTEXT_LOOKBACK_DAYS, ctx=ctx)
    if len(dbars) < 20:
        return None

    levels = level_map(symbol, bars, dbars, ctx=ctx)
    best = None
    for lv in levels:
        hit = confirm_break(bars, lv, side)
        if hit and (best is None or hit["streak"] > best["streak"]):
            best = hit
    if best is None:
        return None

    # Rules 4 and 5 are about the BREAKOUT candle specifically, which -- now
    # that confirm_break allows the crossing to be a few bars back, not only
    # the very latest one -- isn't necessarily bars[-1]. Real bug caught in
    # testing: checking the latest bar's volume/shape regardless of when the
    # streak actually started was confirming setups off a candle that had
    # nothing to do with the actual break.
    breakout_idx = len(bars) - best["streak"]
    breakout_bar, prev_bar = bars[breakout_idx], bars[breakout_idx - 1]
    vol_ok, vol_ratio = volume_confirmed(bars, index=breakout_idx)
    bullish = side == "long"
    candle_ok = is_engulfing(prev_bar, breakout_bar, bullish) or is_hammer(breakout_bar, bullish)

    confirmations = {"break": True, "volume": vol_ok, "candle": candle_ok, "source": "level"}
    risk_pct = confluence_risk_pct(confirmations)
    if risk_pct <= 0:
        return None  # rule 9: needs 2 of {break, volume, candle} at minimum

    # ATR stop always comes from the daily chart regardless of which
    # timeframe found the setup -- see module docstring.
    daily_atr = atr(dbars)
    if not daily_atr:
        return None
    entry = bars[-1]["close"]  # actionable now, even if the confirmed break was a few bars back
    stop = stop_loss(best["level"]["price"], daily_atr, side)
    if (side == "long" and stop >= entry) or (side == "short" and stop <= entry):
        return None  # ATR stop landed on the wrong side of entry -- not a usable trade
    targets = take_profit_targets(entry, stop, side)
    sizing = position_size(ACCOUNT_SIZE_USD, risk_pct, entry, stop)

    return {
        "symbol": symbol,
        "side": side,
        "timeframe": timeframe,
        "entry": entry,
        "level": best["level"],
        "kind": best["kind"],
        "streak": best["streak"],
        "volume_ratio": vol_ratio,
        "candle_confirmed": candle_ok,
        "atr": daily_atr,
        "stop": stop,
        "targets": targets,
        "risk_pct": risk_pct,
        "sizing_note": sizing,
        "as_of": bars[-1]["time_key"],
        "breakout_bar_time": breakout_bar["time_key"],
    }


def _fmt_setup(h: dict) -> str:
    tf_label = TIMEFRAME_LABELS.get(h.get("timeframe", "1h"), "1H")
    lines = [
        f"{h['symbol'].split('.', 1)[-1]} {h['side'].upper()} [{tf_label}] -- {h['kind']} @ {h['level']['price']:.2f} ({h['level']['type']})",
        f"  entry {h['entry']:.2f} | stop {h['stop']:.2f} (ATR {h['atr']:.2f}) | streak {h['streak']} {tf_label} bars, "
        f"broke {h['breakout_bar_time']}",
        f"  volume x{h['volume_ratio']:.1f} vs prior 4 | candle confirmed: {h['candle_confirmed']} | risk {h['risk_pct'] * 100:.0f}%"
        f" ({round(h['sizing_note']['shares'])} sh on ${ACCOUNT_SIZE_USD:,.0f} acct)",
    ]
    tp = ", ".join(f"{t['fraction'] * 100:.0f}% @ {t['price']:.2f} (1:{t['r_multiple']})" for t in h["targets"])
    lines.append(f"  targets: {tp}")
    return "\n".join(lines)


def send_swing_digest(conn: sqlite3.Connection) -> dict:
    from . import notify

    hits = scan(conn)
    today = date.today().isoformat()
    if not hits:
        title = f"Swing setups {today}: none"
        body = "No confirmed breakouts (1H/4H/1D) against today's EMA shortlist."
    else:
        by_tf: dict[str, int] = {}
        for h in hits:
            by_tf[h["timeframe"]] = by_tf.get(h["timeframe"], 0) + 1
        breakdown = ", ".join(f"{TIMEFRAME_LABELS[tf]}: {by_tf[tf]}" for tf in TIMEFRAMES if tf in by_tf)
        title = f"Swing setups {today}: {len(hits)} ({breakdown})"
        body = "\n\n".join(_fmt_setup(h) for h in hits)
    notify.create_alert(conn, "swing", None, title, body, severity="watch" if hits else "info")
    return {"title": title, "body": body, "count": len(hits)}


def scan(conn: sqlite3.Connection, timeframes: tuple[str, ...] = TIMEFRAMES) -> list[dict]:
    """Runs the identical rule 2-9 pipeline against the same EMA shortlist
    once per timeframe in `timeframes` (default: all of hourly, 4H, and
    daily), combining every timeframe's hits into one flat list. The
    shortlist, large-cap filter, and SPY trend bias are computed once and
    reused across timeframes -- they don't depend on which chart is being
    scanned, only on today's daily trend."""
    from moomoo import OpenQuoteContext

    from . import screener, technicals

    symbols = shortlist(conn)
    if not symbols:
        return []

    host = os.environ.get("MOOMOO_OPEND_HOST", "127.0.0.1")
    port = int(os.environ.get("MOOMOO_OPEND_PORT", "11111"))
    ctx = OpenQuoteContext(host=host, port=port, is_async_connect=True)
    ctx.set_sync_query_connect_timeout(10)
    results = []
    try:
        # One shared connection for the whole scan (all timeframes, all
        # symbols), not one per fetch -- see _connect_and_screen's
        # docstring in screener.py for the real OpenD-saturation incident
        # that pattern avoids.
        try:
            caps = market_caps(symbols, ctx)
            symbols = [s for s in symbols if caps.get(s, 0) >= screener.LARGE_CAP_MIN_USD]
        except SwingError:
            pass  # snapshot failure shouldn't block the scan -- the shortlist is already large-cap+ from ema20_trend_setups itself
        spy = technicals.summarize(technicals.etf_closes("US.SPY", ctx=ctx))
        side = "long" if (spy and spy["bias"] == "long") else "short"
        for timeframe in timeframes:
            for symbol in symbols:
                try:
                    hit = scan_symbol(symbol, side, timeframe=timeframe, ctx=ctx)
                except Exception:  # noqa: BLE001 - one bad candidate shouldn't kill the scan
                    continue
                if hit:
                    results.append(hit)
    finally:
        ctx.close()
    return results
