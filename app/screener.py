"""Periodic screener over Moomoo's conditional stock-screen API, covering
three curated rule categories: technical, fundamental, momentum. Each rule
is a small function that builds a StockScreenRequest and returns matches.
Every rule is scoped to large-cap and above (see LARGE_CAP_MIN_USD) via the
shared _base_request builder, except _rule_short_squeeze_candidates, which
builds its own small/mid-cap request -- see that rule's own comment block
for why.
"""

import os
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from datetime import datetime, timezone

from .pricing import ProviderError

MARKET = os.environ.get("SCREENER_MARKET", "US")
RULE_TIMEOUT_SECONDS = float(os.environ.get("SCREENER_RULE_TIMEOUT_SECONDS", "90"))
# Applied to every rule via _base_request -- the whole screener is scoped to
# large-cap and above, not just the MA-stack/IV rules that originally had it.
LARGE_CAP_MIN_USD = float(os.environ.get("SCREENER_LARGE_CAP_MIN_USD", "10000000000"))

# A whole-market conditional screen is a genuinely heavy server-side query
# (tens of seconds is normal), unlike a quote lookup -- so this runs on its
# own pool with a much longer timeout, never sharing pricing.py's pool
# (which price lookups on every page load depend on staying responsive).
_screener_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="screener-rule")


def _call_with_timeout(fn, *args, timeout: float = RULE_TIMEOUT_SECONDS):
    future = _screener_pool.submit(fn, *args)
    try:
        return future.result(timeout=timeout)
    except FutureTimeoutError as exc:
        raise ProviderError(f"{fn.__name__} timed out after {timeout}s") from exc


def _connect_and_screen(build_request, ctx=None):
    """ctx: reuse an already-open OpenQuoteContext instead of opening (and
    closing) a fresh one -- real incident caught live: a rule that opens
    dozens of short-lived OpenD connections in a tight burst (two
    whole-market screens plus a per-candidate kline fetch each) can
    saturate the local OpenD gateway badly enough to time out the live
    dashboard's own requests. Default (None) keeps every existing
    caller's behavior exactly as before -- this is opt-in reuse, not a
    change to the shared connection lifecycle."""
    from moomoo import RET_OK, OpenQuoteContext

    if ctx is not None:
        request = build_request()
        ret, data = ctx.get_stock_screen(request)
        if ret != RET_OK:
            raise ProviderError(f"screener query failed: {data}")
        _last_page, _count, rows = data
        return rows

    host = os.environ.get("MOOMOO_OPEND_HOST", "127.0.0.1")
    port = int(os.environ.get("MOOMOO_OPEND_PORT", "11111"))
    own_ctx = OpenQuoteContext(host=host, port=port, is_async_connect=True)
    own_ctx.set_sync_query_connect_timeout(10)
    try:
        return _connect_and_screen(build_request, ctx=own_ctx)
    finally:
        own_ctx.close()


def _row_values(row: dict) -> dict:
    """Each result row is {'results': [{'property': {'name': <enum int>}, 'sval'/'dval'/'ival'/'bval': ...}]}
    rather than flat fields -- pivot it into {property_id: value}."""
    values = {}
    for item in row.get("results", []):
        prop_id = item.get("property", {}).get("name")
        for key in ("sval", "dval", "ival", "bval"):
            if key in item:
                values[prop_id] = item[key]
                break
    return values


def _row_symbol(row: dict, market: str) -> tuple[str, str]:
    from moomoo.quote.stock_screen_const import BasicProperty

    values = _row_values(row)
    code = values.get(BasicProperty.CODE, "")
    name = values.get(BasicProperty.NAME, "")
    symbol = code if "." in code else f"{market}.{code}"
    return symbol, name


def _base_request(market: str = MARKET, page_count: int = 30):
    from moomoo import StockScreenRequest
    from moomoo.quote.stock_screen_const import BasicProperty, ScrMarket, SimpleField, SimpleProperty

    scr_market = getattr(ScrMarket, market, ScrMarket.US)
    req = StockScreenRequest()
    req.page_count = page_count
    req.add_simple_field(field=SimpleField.MARKET, values=[scr_market])
    req.add_simple_property(name=SimpleProperty.MARKET_CAP, lower=LARGE_CAP_MIN_USD)
    req.add_retrieve_basic(name=BasicProperty.CODE)
    req.add_retrieve_basic(name=BasicProperty.NAME)
    req.add_retrieve_simple(name=SimpleProperty.PRICE)
    return req


def _rule_ma_golden_cross():
    """Technical: MA5 has just crossed above MA20 on the daily chart."""
    from moomoo.quote.stock_screen_const import Indicator, Period, Position

    def build():
        req = _base_request()
        req.add_indicator_positional(
            first_indicator_name=Indicator.MA5,
            period_type=Period.DAY,
            position=Position.CROSS_UP,
            second_indicator=Indicator.MA20,
        )
        return req

    rows = _connect_and_screen(build)
    results = []
    for r in rows:
        symbol, name = _row_symbol(r, MARKET)
        results.append({"symbol": symbol, "name": name, "detail": "MA5 crossed above MA20 (daily)"})
    return results


def _rule_macd_gold_cross():
    """Technical: MACD gold cross on the daily chart."""
    from moomoo.quote.stock_screen_const import Pattern, Period

    def build():
        req = _base_request()
        req.add_indicator_pattern(name=Pattern.MACD_GOLD_CROSS, period_type=Period.DAY)
        return req

    rows = _connect_and_screen(build)
    results = []
    for r in rows:
        symbol, name = _row_symbol(r, MARKET)
        results.append({"symbol": symbol, "name": name, "detail": "MACD gold cross (daily)"})
    return results


def _rule_value_with_growth():
    """Fundamental: reasonable trailing P/E (0-25) combined with positive
    annual net profit growth -- cheap-ish and actually growing."""
    from moomoo.quote.stock_screen_const import FinancialProperty, SimpleProperty, Term

    def build():
        req = _base_request()
        req.add_simple_property(name=SimpleProperty.PE_TTM, lower=0.0, upper=25.0)
        req.add_financial_property(name=FinancialProperty.NET_PROFIT_GROWTH, term=Term.ANNUAL, lower=0.0)
        req.add_retrieve_simple(name=SimpleProperty.PE_TTM)
        req.add_retrieve_financial(name=FinancialProperty.NET_PROFIT_GROWTH, term=Term.ANNUAL)
        return req

    rows = _connect_and_screen(build)
    results = []
    for r in rows:
        symbol, name = _row_symbol(r, MARKET)
        values = _row_values(r)
        pe = values.get(SimpleProperty.PE_TTM, "?")
        growth = values.get(FinancialProperty.NET_PROFIT_GROWTH, "?")
        results.append(
            {"symbol": symbol, "name": name, "detail": f"P/E(TTM) {pe}, net profit growth {growth}%"}
        )
    return results


def _rule_momentum_breakout():
    """Momentum: 5-day price gain above 8% on above-average volume."""
    from moomoo.quote.stock_screen_const import CumulativeProperty, SimpleProperty

    def build():
        req = _base_request()
        req.add_cumulative_property(name=CumulativeProperty.PRICE_CHANGE_PCT, days=5, lower=8.0)
        req.add_simple_property(name=SimpleProperty.VOLUME_RATIO, lower=1.5)
        req.add_retrieve_simple(name=SimpleProperty.VOLUME_RATIO)
        return req

    rows = _connect_and_screen(build)
    results = []
    for r in rows:
        symbol, name = _row_symbol(r, MARKET)
        ratio = _row_values(r).get(SimpleProperty.VOLUME_RATIO, "?")
        results.append({"symbol": symbol, "name": name, "detail": f"+5d momentum, volume ratio {ratio}x"})
    return results


# Moomoo's screener only offers 5/10/20/30/60/120/250-day MA periods --
# there's no exact 50/100/200-day option. 60/120/250 are the closest
# available proxies (confirmed live via the SDK's Indicator enum), used
# for both MA-stack rules below. This is a real approximation, not a
# rounding error -- flagged in each rule's own result detail, not just
# here, so it's visible on the Screener page too.
MA_SLOPE_LOOKBACK_DAYS = 10
# The 50d (60d-proxy) MA can be down to this much over the lookback window
# and still count as "flattening" rather than still-clearly-declining --
# anything from here up through positive slope passes; further below it
# doesn't. Zero would be too strict (real "flat" isn't ever exactly 0%).
MA_SLOPE_FLAT_THRESHOLD = -0.002
NEAR_MA_PCT = 0.01  # price within 1% above a rising MA counts as "at" it


def _fetch_daily_closes(symbol: str, count: int, ctx=None) -> list[float]:
    """ctx: reuse an already-open OpenQuoteContext instead of opening (and
    closing) a fresh one -- see _connect_and_screen's docstring for why
    (a real OpenD-saturation incident caught live). Default (None) keeps
    every existing caller's behavior exactly as before."""
    from datetime import date, timedelta

    from moomoo import AuType, KLType, OpenQuoteContext, RET_OK

    # Calendar days, not trading days -- pad well past count so weekends/
    # holidays don't leave the window short (same padding factor as
    # gex.py's identical need).
    start = (date.today() - timedelta(days=int(count * 1.7) + 10)).isoformat()
    end = date.today().isoformat()

    def _query(c):
        # max_count=None, not a number -- real bug caught live: when the
        # [start, end] range holds more bars than max_count, the SDK's own
        # docstring confirms it silently returns only the FIRST (oldest)
        # page and hands back a page_req_key for the rest, which this
        # call never consumed. A tight max_count (count + 20) here was
        # silently dropping the most recent weeks/months of bars while
        # still returning ret == RET_OK, corrupting every MA/slope read
        # downstream. None is the SDK's own documented way to return
        # every bar in range with no pagination to get wrong.
        ret, data, _ = c.request_history_kline(
            symbol, start=start, end=end, ktype=KLType.K_DAY, autype=AuType.QFQ, max_count=None
        )
        if ret != RET_OK:
            raise ProviderError(f"kline fetch failed for {symbol}: {data}")
        return data["close"].astype(float).tolist()

    if ctx is not None:
        return _query(ctx)

    host = os.environ.get("MOOMOO_OPEND_HOST", "127.0.0.1")
    port = int(os.environ.get("MOOMOO_OPEND_PORT", "11111"))
    own_ctx = OpenQuoteContext(host=host, port=port, is_async_connect=True)
    try:
        return _query(own_ctx)
    finally:
        own_ctx.close()


def _ma60_slope_pct(symbol: str) -> float | None:
    """% change in the 60-day SMA (this app's 50d-MA proxy) from
    MA_SLOPE_LOOKBACK_DAYS sessions ago to today -- the screener's filter
    conditions only ever see a CURRENT snapshot, with no slope/trend
    primitive, so telling a still-falling 50d MA apart from one that's
    flattened or just turned up needs its own short kline fetch per
    candidate. Returns None on any data shortfall (not enough history,
    fetch failure) -- the caller treats that as "can't confirm, skip"
    rather than guessing."""
    try:
        closes = _fetch_daily_closes(symbol, 60 + MA_SLOPE_LOOKBACK_DAYS + 5)
    except Exception:  # noqa: BLE001 - one bad candidate shouldn't kill the rule
        return None
    if len(closes) < 60 + MA_SLOPE_LOOKBACK_DAYS:
        return None
    ma_today = sum(closes[-60:]) / 60
    ma_prior = sum(closes[-60 - MA_SLOPE_LOOKBACK_DAYS : -MA_SLOPE_LOOKBACK_DAYS]) / 60
    if ma_prior == 0:
        return None
    return (ma_today - ma_prior) / ma_prior


def _rule_ma_stack_bearish_reversal():
    """Technical: 50d MA below the 100d, below the 200d (a fully bearish
    stack) -- but the 50d MA itself has flattened out or just started
    turning up, a possible early-reversal setup. Large-cap and above
    only. The stack condition runs server-side (cheap, whole-market); the
    50d MA's own slope isn't expressible that way, so it's checked with
    one short kline fetch per candidate that already passed the stack
    filter (a small set, not the whole market)."""
    from moomoo.quote.stock_screen_const import Indicator, Period, Position

    def build():
        req = _base_request()
        req.add_indicator_positional(
            first_indicator_name=Indicator.MA60, period_type=Period.DAY, position=Position.BELOW, second_indicator=Indicator.MA120
        )
        req.add_indicator_positional(
            first_indicator_name=Indicator.MA120, period_type=Period.DAY, position=Position.BELOW, second_indicator=Indicator.MA250
        )
        return req

    rows = _connect_and_screen(build)
    results = []
    for r in rows:
        symbol, name = _row_symbol(r, MARKET)
        slope = _ma60_slope_pct(symbol)
        if slope is None or slope < MA_SLOPE_FLAT_THRESHOLD:
            continue  # still clearly declining (or couldn't confirm) -- not this rule's setup
        trend = "turning up" if slope > 0 else "flattening"
        results.append(
            {
                "symbol": symbol,
                "name": name,
                "detail": (
                    f"50d MA (60d proxy) < 100d MA (120d proxy) < 200d MA (250d proxy); "
                    f"50d MA {trend} ({slope * 100:+.2f}% over {MA_SLOPE_LOOKBACK_DAYS}d)"
                ),
            }
        )
    return results


def _rule_ma_stack_bullish_pullback():
    """Technical: 50d MA above the 100d, above the 200d (a fully bullish
    stack), with price currently within NEAR_MA_PCT above one of the
    three -- a pullback to a rising moving average inside an uptrend.
    Same MA-period proxying and market-cap floor as the bearish-reversal
    rule above. Unlike that rule, no follow-up fetch is needed: price and
    all three MA values come back in the same screener call."""
    from moomoo.quote.stock_screen_const import Indicator, Period, Position, SimpleProperty

    def build():
        req = _base_request()
        req.add_indicator_positional(
            first_indicator_name=Indicator.MA60, period_type=Period.DAY, position=Position.OVER, second_indicator=Indicator.MA120
        )
        req.add_indicator_positional(
            first_indicator_name=Indicator.MA120, period_type=Period.DAY, position=Position.OVER, second_indicator=Indicator.MA250
        )
        req.add_retrieve_indicator(name=Indicator.MA60, period=Period.DAY)
        req.add_retrieve_indicator(name=Indicator.MA120, period=Period.DAY)
        req.add_retrieve_indicator(name=Indicator.MA250, period=Period.DAY)
        return req

    rows = _connect_and_screen(build)
    results = []
    for r in rows:
        symbol, name = _row_symbol(r, MARKET)
        values = _row_values(r)
        price = values.get(SimpleProperty.PRICE)
        if not price:
            continue
        mas = {"50d": values.get(Indicator.MA60), "100d": values.get(Indicator.MA120), "200d": values.get(Indicator.MA250)}
        near = [label for label, ma in mas.items() if ma and 0 <= (price - ma) / ma <= NEAR_MA_PCT]
        if not near:
            continue
        results.append(
            {
                "symbol": symbol,
                "name": name,
                "detail": (
                    f"Bullish MA stack (50d/100d/200d via 60/120/250-day proxies), "
                    f"price within {NEAR_MA_PCT * 100:.0f}% above the {', '.join(near)} MA"
                ),
            }
        )
    return results


# Research-backed thresholds for "elevated volatility, genuinely worth
# selling premium on" -- not arbitrary round numbers:
# - IV Rank >= 50 is tastytrade's own published cutoff for favoring selling
#   over buying (>70 is their "rich" tier). A backtest across 595 symbols
#   found short iron condors opened only when BOTH IV rank and IV
#   percentile exceeded 50 won 56.8% of the time, vs. 48.2% with no IV
#   filter at all (Volatility Box, tastytrade-style methodology).
# - IV/HV ratio >= 1.2 is the commonly-cited threshold for "IV is genuinely
#   rich relative to what the stock has actually been doing" -- i.e. the
#   volatility risk premium a seller is being paid for is real, not just
#   noise in a low-vol name. A ratio above 2.5 usually means a specific
#   catalyst (earnings, FDA, M&A) is being priced in rather than a stable
#   statistical edge -- that's event risk, and IV can crush hard right
#   through a seller regardless of how "rich" it looked going in -- so it's
#   excluded via the upper bound rather than treated as even better.
# Both computed off Moomoo's native 30-day HV window, matching the ~30 DTE
# horizon this rule is meant for -- no per-ticker kline fetch needed, this
# whole rule runs as one whole-market conditional screen.
IV_RANK_MIN = float(os.environ.get("SCREENER_IV_RANK_MIN", "0.5"))
IV_HV_RATIO_MIN = float(os.environ.get("SCREENER_IV_HV_RATIO_MIN", "1.2"))
IV_HV_RATIO_MAX = float(os.environ.get("SCREENER_IV_HV_RATIO_MAX", "2.5"))


def _rule_elevated_iv_for_selling():
    """Volatility (bucketed as technical -- the schema has no 'volatility'
    category): large-cap+ names where 30-day IV Rank and the IV/30d-HV
    ratio both clear the research-backed thresholds above, via Moomoo's
    own native options-analytics fields (STOCK_IV_RANK, STOCK_IV_DIV_HV) --
    no client-side kline fetch or history math needed, confirmed live."""
    from moomoo.quote.stock_screen_const import OptionHVPeriod, OptionProperty

    def build():
        req = _base_request()
        req.add_option(
            name=OptionProperty.STOCK_IV_RANK,
            intervals=[{"filterMin": {"value": IV_RANK_MIN, "includes": True}}],
        )
        req.add_option(
            name=OptionProperty.STOCK_IV_DIV_HV,
            intervals=[{
                "filterMin": {"value": IV_HV_RATIO_MIN, "includes": True},
                "filterMax": {"value": IV_HV_RATIO_MAX, "includes": True},
            }],
            period=OptionHVPeriod.HV_30D,
        )
        req.add_retrieve_option(name=OptionProperty.STOCK_IV)
        req.add_retrieve_option(name=OptionProperty.STOCK_IV_RANK)
        req.add_retrieve_option(name=OptionProperty.STOCK_IV_PERCENTILE)
        req.add_retrieve_option(name=OptionProperty.STOCK_HV, period=OptionHVPeriod.HV_30D)
        req.add_retrieve_option(name=OptionProperty.STOCK_IV_DIV_HV, period=OptionHVPeriod.HV_30D)
        return req

    rows = _connect_and_screen(build)
    results = []
    for r in rows:
        symbol, name = _row_symbol(r, MARKET)
        values = _row_values(r)
        iv = values.get(OptionProperty.STOCK_IV)
        iv_rank = values.get(OptionProperty.STOCK_IV_RANK)
        iv_pctile = values.get(OptionProperty.STOCK_IV_PERCENTILE)
        hv = values.get(OptionProperty.STOCK_HV)
        ratio = values.get(OptionProperty.STOCK_IV_DIV_HV)
        if iv is None or iv_rank is None or ratio is None:
            continue  # a real screener match without the field data to explain it -- skip rather than show blanks
        pctile_str = f", pctile {iv_pctile * 100:.0f}" if iv_pctile is not None else ""
        results.append(
            {
                "symbol": symbol,
                "name": name,
                "detail": (
                    f"IV {iv * 100:.0f}% (rank {iv_rank * 100:.0f}{pctile_str}) vs 30d HV "
                    f"{hv * 100:.0f}% -- IV/HV {ratio:.2f}x"
                ),
            }
        )
    return results


def _rule_crypto_crowded_positioning():
    """Volatility/positioning (bucketed as technical -- the schema has no
    'crypto' or 'volatility' category): BTC/ETH perpetual funding
    sustained beyond the research-backed extreme threshold (see
    cryptoquant.py) in either direction -- crowded long or crowded short
    leveraged positioning, the standard contrarian signal for potential
    squeeze/reversal risk. Pure CryptoQuant data, no Moomoo screen
    involved -- the whole-market conditional-screen pattern the other
    rules use doesn't apply here, since crypto in this app is scoped to
    exactly two tickers (BTC/ETH), not a market-wide filter."""
    from . import cryptoquant
    from .crypto import CRYPTO_TICKERS

    results = []
    for ticker in sorted(CRYPTO_TICKERS):
        try:
            snap = cryptoquant.positioning_snapshot(ticker)
        except Exception:  # noqa: BLE001 - one coin's failure shouldn't block the other
            continue
        if not snap or snap.get("positioning_read") not in ("crowded_long", "crowded_short"):
            continue
        direction = "long" if snap["positioning_read"] == "crowded_long" else "short"
        results.append(
            {
                "symbol": ticker,
                "name": ticker,
                "detail": (
                    f"Perpetual funding averaged {snap['avg_funding']:.4f}%/day over "
                    f"{snap['funding_lookback_days']}d on {snap['exchange']} -- crowded {direction} "
                    f"positioning (potential squeeze/reversal risk)"
                ),
            }
        )
    return results


# Short-squeeze proxy thresholds. Moomoo's US-market screener has NO
# usable short-interest / days-to-cover / borrow-fee data -- confirmed
# live: FeaturedProperty.SHORT_POSITION, COVER_DAYS, and SHORT_FEE_RATE
# all come back 0/absent for every US ticker tested (dozens of small/mid
# caps across a broad scan), which is consistent with those fields being
# populated for CN/HK markets only on this feed, not US equities. So this
# rule is a published-methodology PROXY, not a true short-interest screen:
# small float + a real volume surge + a strong single-day move is the
# standard substitute low-float/momentum screeners use when direct short
# data isn't available (Scanz's and StocksToTrade's low-float screener
# writeups both use this combination). Concrete numbers below also come
# from that same published guidance: <20-50M float shares is the common
# "low float" cutoff, $300M-$2B market cap is cited as the sweet spot for
# violent-but-liquid small/mid-float moves, relative volume >=2x (ideally
# >=5x) confirms real participation rather than a thin/stale tick, and a
# >=10% single-day move is the cited momentum bar. Deliberately NOT run
# through _base_request()'s $10B+ large-cap floor -- a low float is
# structurally close to impossible at large-cap size, so this rule builds
# its own request instead.
SQUEEZE_MIN_MARKET_CAP_USD = float(os.environ.get("SCREENER_SQUEEZE_MIN_MARKET_CAP_USD", "300000000"))
SQUEEZE_MAX_MARKET_CAP_USD = float(os.environ.get("SCREENER_SQUEEZE_MAX_MARKET_CAP_USD", "2000000000"))
SQUEEZE_MAX_FLOAT_SHARES = float(os.environ.get("SCREENER_SQUEEZE_MAX_FLOAT_SHARES", "30000000"))
SQUEEZE_MIN_PRICE = float(os.environ.get("SCREENER_SQUEEZE_MIN_PRICE", "2.5"))
SQUEEZE_MAX_PRICE = float(os.environ.get("SCREENER_SQUEEZE_MAX_PRICE", "25"))
SQUEEZE_MIN_VOLUME_RATIO = float(os.environ.get("SCREENER_SQUEEZE_MIN_VOLUME_RATIO", "2.0"))
# CumulativeProperty.PRICE_CHANGE_PCT is a FRACTION (0.10 = 10%), not a
# 0-100 percentage -- confirmed live (same silent-unit trap as
# STOCK_IV_RANK's 0-1 scale caught earlier): an initial lower=10.0 (i.e.
# "require a >=1000% move") matched zero stocks; real single-day values
# sampled live were things like 0.183 (+18.3%) and -0.054 (-5.4%).
SQUEEZE_MIN_1D_CHANGE_PCT = float(os.environ.get("SCREENER_SQUEEZE_MIN_1D_CHANGE_PCT", "0.10"))


def _rule_short_squeeze_candidates():
    """Small float + a real volume surge + a strong single-day move --
    see the threshold block above for the research this is grounded in
    and why it's a proxy rather than a direct short-interest screen. Each
    hit is enriched (not filtered -- see short_interest.py's own docstring
    for why) with real FINRA short-interest/short-volume data when it's
    available for that name."""
    from moomoo import StockScreenRequest
    from moomoo.quote.stock_screen_const import BasicProperty, CumulativeProperty, FinancialProperty, ScrMarket, SimpleField, SimpleProperty

    def build():
        scr_market = getattr(ScrMarket, MARKET, ScrMarket.US)
        req = StockScreenRequest()
        req.page_count = 30
        req.add_simple_field(field=SimpleField.MARKET, values=[scr_market])
        req.add_simple_property(name=SimpleProperty.MARKET_CAP, lower=SQUEEZE_MIN_MARKET_CAP_USD, upper=SQUEEZE_MAX_MARKET_CAP_USD)
        req.add_simple_property(name=SimpleProperty.PRICE, lower=SQUEEZE_MIN_PRICE, upper=SQUEEZE_MAX_PRICE)
        req.add_simple_property(name=SimpleProperty.VOLUME_RATIO, lower=SQUEEZE_MIN_VOLUME_RATIO)
        req.add_financial_property(name=FinancialProperty.FLOAT_SHARE, upper=SQUEEZE_MAX_FLOAT_SHARES)
        req.add_cumulative_property(name=CumulativeProperty.PRICE_CHANGE_PCT, days=1, lower=SQUEEZE_MIN_1D_CHANGE_PCT)
        req.add_retrieve_basic(name=BasicProperty.CODE)
        req.add_retrieve_basic(name=BasicProperty.NAME)
        req.add_retrieve_simple(name=SimpleProperty.PRICE)
        req.add_retrieve_simple(name=SimpleProperty.VOLUME_RATIO)
        req.add_retrieve_financial(name=FinancialProperty.FLOAT_SHARE)
        req.add_retrieve_cumulative(name=CumulativeProperty.PRICE_CHANGE_PCT, days=1)
        return req

    rows = _connect_and_screen(build)
    results = []
    for r in rows:
        symbol, name = _row_symbol(r, MARKET)
        values = _row_values(r)
        float_shares = values.get(FinancialProperty.FLOAT_SHARE)
        vol_ratio = values.get(SimpleProperty.VOLUME_RATIO)
        chg = values.get(CumulativeProperty.PRICE_CHANGE_PCT)
        if float_shares is None or vol_ratio is None or chg is None:
            continue  # a real screener match without the field data to explain it -- skip rather than show blanks
        detail = (
            f"Float {float_shares / 1e6:.1f}M shares, volume {vol_ratio:.1f}x average, "
            f"{chg * 100:+.1f}% today -- low-float momentum squeeze proxy "
            f"(no direct short-interest data on Moomoo's feed)"
        )
        detail += _short_interest_suffix(symbol, float_shares)
        results.append({"symbol": symbol, "name": name, "detail": detail})
    return results


def _short_interest_suffix(symbol: str, float_shares: float) -> str:
    """Real FINRA confirmation appended to the proxy detail line when it's
    available (see short_interest.py) -- best-effort, never blocks a hit
    just because FINRA's lagged cycle hasn't reported this name yet."""
    from . import short_interest

    parts = []
    try:
        si = short_interest.get_short_interest(symbol)
    except Exception:  # noqa: BLE001 - enrichment failure shouldn't drop a real hit
        si = None
    if si:
        pct_of_float = si["shares_short"] / float_shares * 100 if float_shares else None
        bits = []
        if pct_of_float is not None:
            bits.append(f"{pct_of_float:.1f}% of float short")
        if si["days_to_cover"] is not None:
            bits.append(f"{si['days_to_cover']:.1f}d to cover")
        if si["change_pct"] is not None:
            bits.append(f"{si['change_pct']:+.1f}% vs prior cycle")
        if bits:
            parts.append(f"FINRA short interest as of {si['settlement_date']}: {', '.join(bits)}")

    try:
        vol = short_interest.get_daily_short_volume(symbol)
    except Exception:  # noqa: BLE001 - same as above
        vol = None
    if vol:
        parts.append(f"short vol {vol['trade_date']}: {vol['short_volume_pct'] * 100:.0f}% of volume")

    return f" | {'; '.join(parts)}" if parts else ""


# A stock that's spent most of the last ~6 months above its own 200d MA
# (250d proxy -- same MA-period substitution and rationale as the MA-stack
# rules above) and is now within BREAKDOWN_TOUCH_PCT of it, in EITHER
# direction -- "touching" the line, not just a clean break below it. The
# first real test of a long, largely-intact uptrend, generally a more
# significant technical signal than a stock that's been choppy around its
# 200d MA lately and dips again. Stage 1 (cheap-ish, whole-market): two
# server-side screens (price BELOW MA250, price OVER MA250) build the
# candidate shortlist -- verified live that Indicator.PRICE (enum value
# 1, "latest price" per the SDK's own docstring) is positional-comparable
# against another indicator exactly like the MA-vs-MA stack rules above
# (inspect.getsource confirmed add_indicator_positional takes any two
# Indicator values, not just MA-vs-MA). Together the two queries cover
# the WHOLE large-cap+ universe (every stock is either above or below its
# own MA), so they don't narrow anything by themselves -- the real touch-
# band and historical-uptrend filtering both happen in stage 2, off a
# single consistent source (today's actual close vs. a freshly-computed
# 250d SMA) rather than mixing that with the server's live intraday
# quote. Stage 2 (per candidate, on the two shortlists' union): a kline
# fetch to confirm the prior ~6-month uptrend, since the screener's
# snapshot-only filters have no way to express a historical "was above"
# condition -- same pattern as _ma60_slope_pct's slope check.
BREAKDOWN_MA_PERIOD = 250  # 200d MA proxy
BREAKDOWN_LOOKBACK_TRADING_DAYS = int(os.environ.get("SCREENER_BREAKDOWN_LOOKBACK_TRADING_DAYS", "126"))  # ~6 months
BREAKDOWN_MIN_ABOVE_FRACTION = float(os.environ.get("SCREENER_BREAKDOWN_MIN_ABOVE_FRACTION", "0.9"))
BREAKDOWN_TOUCH_PCT = float(os.environ.get("SCREENER_BREAKDOWN_TOUCH_PCT", "0.05"))  # "touching" = within 5% either side


def _confirms_breakdown_from_uptrend(symbol: str, ctx=None) -> tuple[bool, float | None]:
    """Recomputes a rolling 250d SMA from raw daily closes (the screener
    itself only ever sees a current snapshot, no history) and checks price
    was above it on at least BREAKDOWN_MIN_ABOVE_FRACTION of the trading
    days in the preceding BREAKDOWN_LOOKBACK_TRADING_DAYS -- a long,
    largely-intact uptrend, not just a single day that happened to be
    above. Returns (confirmed, pct_from_ma_today); pct_from_ma_today is
    None (confirmed always False) on any data shortfall -- can't confirm,
    skip rather than guess. ctx: see _fetch_daily_closes -- reused across
    the whole rule's shortlist to avoid opening one OpenD connection per
    candidate."""
    needed = BREAKDOWN_MA_PERIOD + BREAKDOWN_LOOKBACK_TRADING_DAYS + 5
    try:
        closes = _fetch_daily_closes(symbol, needed, ctx=ctx)
    except Exception:  # noqa: BLE001 - one bad candidate shouldn't kill the rule
        return False, None
    if len(closes) < needed:
        return False, None

    window_span = BREAKDOWN_LOOKBACK_TRADING_DAYS + 1  # + today
    mas = []
    for i in range(len(closes) - window_span, len(closes)):
        window = closes[i - BREAKDOWN_MA_PERIOD + 1 : i + 1]
        mas.append(sum(window) / BREAKDOWN_MA_PERIOD)

    today_close, today_ma = closes[-1], mas[-1]
    if not today_ma:
        return False, None
    pct_from_ma = (today_close - today_ma) / today_ma

    lookback_above = sum(1 for c, m in zip(closes[-window_span:-1], mas[:-1]) if m and c > m)
    was_in_uptrend = (lookback_above / (window_span - 1)) >= BREAKDOWN_MIN_ABOVE_FRACTION
    return was_in_uptrend, pct_from_ma


def _rule_200d_uptrend_breakdown():
    """Technical: see the constants block above. Runs both stage-1 screens
    and every stage-2 kline fetch on ONE shared OpenD connection -- real
    incident caught live: the first version of this rule opened a fresh
    connection per call (2 screens + up to ~60 per-candidate kline
    fetches), which was enough rapid connection churn to saturate the
    local OpenD gateway and time out the live dashboard's own requests."""
    from moomoo import OpenQuoteContext
    from moomoo.quote.stock_screen_const import Indicator, Period, Position

    def build(position):
        req = _base_request()
        req.add_indicator_positional(
            first_indicator_name=Indicator.PRICE, period_type=Period.DAY, position=position, second_indicator=Indicator.MA250
        )
        return req

    host = os.environ.get("MOOMOO_OPEND_HOST", "127.0.0.1")
    port = int(os.environ.get("MOOMOO_OPEND_PORT", "11111"))
    ctx = OpenQuoteContext(host=host, port=port, is_async_connect=True)
    ctx.set_sync_query_connect_timeout(10)

    seen: set[str] = set()
    results = []
    try:
        for position in (Position.BELOW, Position.OVER):
            rows = _connect_and_screen(lambda p=position: build(p), ctx=ctx)
            for r in rows:
                symbol, name = _row_symbol(r, MARKET)
                if symbol in seen:
                    continue
                seen.add(symbol)
                confirmed, pct_from_ma = _confirms_breakdown_from_uptrend(symbol, ctx=ctx)
                if not confirmed or pct_from_ma is None:
                    continue
                if abs(pct_from_ma) > BREAKDOWN_TOUCH_PCT:
                    continue  # server's live snapshot was within the band, but today's close isn't -- trust the close
                results.append(
                    {
                        "symbol": symbol,
                        "name": name,
                        "detail": (
                            f"{pct_from_ma * 100:+.1f}% vs 200d MA (250d proxy) today, after trading above it "
                            f"{BREAKDOWN_MIN_ABOVE_FRACTION * 100:.0f}%+ of the last ~6 months -- "
                            f"a long uptrend's first real test"
                        ),
                    }
                )
    finally:
        ctx.close()
    return results


# Trend-following setups from the user's written daily checklist: once the
# market trend is read (below the 50D MA for more than a week = bearish,
# see technicals.py), look for tickers whose own price action agrees --
# closed above the 20D EMA for at least EMA_TREND_MIN_DAYS consecutive
# sessions in a bullish market, below it for that long in a bearish one.
# Uses Moomoo's own continuous_period on the price-vs-EMA20 positional
# filter, verified live against independently computed EMA20 streaks (every
# sampled name had the streak the filter claimed; my EMA20 also matches
# Moomoo's server-side value to 3 decimals). That's a few hundred large-
# caps at any time, far too many to eyeball, so results are ranked by how
# close price sits to the 20D EMA (tightest first -- those are the ones
# sitting at the line the swing rules use as support/resistance) and capped
# at EMA_TREND_MAX_RESULTS, with the true match count in each detail line.
EMA_TREND_MIN_DAYS = int(os.environ.get("SCREENER_EMA_TREND_MIN_DAYS", "3"))
EMA_TREND_MAX_RESULTS = int(os.environ.get("SCREENER_EMA_TREND_MAX_RESULTS", "40"))
EMA_TREND_PAGE_SIZE = 200  # the SDK's own max page_count
EMA_TREND_MAX_PAGES = 5
EMA_TREND_MAX_ATTEMPTS = 70  # chart-data checks per run, bounded for the kline endpoint's rate limit


def _rule_ema20_trend_setups():
    from moomoo import OpenQuoteContext
    from moomoo.quote.stock_screen_const import Indicator, Period, Position, SimpleProperty

    from . import technicals

    host = os.environ.get("MOOMOO_OPEND_HOST", "127.0.0.1")
    port = int(os.environ.get("MOOMOO_OPEND_PORT", "11111"))
    ctx = OpenQuoteContext(host=host, port=port, is_async_connect=True)
    ctx.set_sync_query_connect_timeout(10)
    matches = []
    try:
        spy = technicals.summarize(technicals.etf_closes("US.SPY", ctx=ctx))
        if spy is None:
            raise ProviderError("couldn't read SPY's trend to set the long/short bias")
        long_bias = spy["bias"] == "long"

        def build(offset):
            req = _base_request(page_count=EMA_TREND_PAGE_SIZE)
            req.page_from = offset
            req.add_indicator_positional(
                first_indicator_name=Indicator.PRICE,
                period_type=Period.DAY,
                position=Position.OVER if long_bias else Position.BELOW,
                second_indicator=Indicator.EMA20,
                continuous_period=EMA_TREND_MIN_DAYS,
            )
            req.add_retrieve_indicator(name=Indicator.EMA20, period=Period.DAY)
            return req

        for page in range(EMA_TREND_MAX_PAGES):
            rows = _connect_and_screen(lambda o=page * EMA_TREND_PAGE_SIZE: build(o), ctx=ctx)
            for r in rows:
                symbol, name = _row_symbol(r, MARKET)
                values = _row_values(r)
                price, ema = values.get(SimpleProperty.PRICE), values.get(Indicator.EMA20)
                if price and ema:
                    matches.append(((price - ema) / ema, symbol, name))
            if len(rows) < EMA_TREND_PAGE_SIZE:
                break

        # The $10B+ screen still lets through OTC ADRs, preferreds and
        # funds -- (BPOPO, SABRP, MTLHY, ...) none of which the swing rules
        # can trade or Moomoo can chart. 5-letter alphabetic codes are
        # nearly all of those (real common stock at this size is 1-4
        # letters, or dotted like BRK.B), so drop them up front, then
        # confirm each remaining candidate actually has chart data before
        # accepting it -- an OTC quote fails that check outright. Kept
        # lightly throttled: the history-kline endpoint rate-limits.
        matches.sort(key=lambda m: abs(m[0]))
        picked = []
        attempts = 0
        for dist, symbol, name in matches:
            if len(picked) >= EMA_TREND_MAX_RESULTS or attempts >= EMA_TREND_MAX_ATTEMPTS:
                break
            code = symbol.split(".", 1)[1] if "." in symbol else symbol
            if len(code) >= 5 and code.isalpha():
                continue
            attempts += 1
            try:
                _fetch_daily_closes(symbol, 10, ctx=ctx)
            except Exception:  # noqa: BLE001 - no chart data (OTC etc.) = not a usable candidate
                continue
            picked.append((dist, symbol, name))
            time.sleep(0.05)
    finally:
        ctx.close()

    side = "above" if long_bias else "below"
    results = []
    for rank, (dist, symbol, name) in enumerate(picked, start=1):
        results.append(
            {
                "symbol": symbol,
                "name": name,
                "detail": (
                    f"{'LONG' if long_bias else 'SHORT'} bias setup: {dist * 100:+.1f}% vs 20D EMA after "
                    f"{EMA_TREND_MIN_DAYS}+ consecutive closes {side} it (#{rank} of {len(matches)} raw screen matches, "
                    f"closest to the line first) -- market {spy['trend']} per SPY"
                ),
            }
        )
    return results


RULES = [
    ("ema20_trend_setups", "technical", _rule_ema20_trend_setups),
    ("ma5_cross_ma20", "technical", _rule_ma_golden_cross),
    ("macd_gold_cross", "technical", _rule_macd_gold_cross),
    ("ma_stack_bearish_reversal", "technical", _rule_ma_stack_bearish_reversal),
    ("ma_stack_bullish_pullback", "technical", _rule_ma_stack_bullish_pullback),
    ("200d_uptrend_breakdown", "technical", _rule_200d_uptrend_breakdown),
    ("elevated_iv_for_selling", "technical", _rule_elevated_iv_for_selling),
    ("crypto_crowded_positioning", "technical", _rule_crypto_crowded_positioning),
    ("value_with_growth", "fundamental", _rule_value_with_growth),
    ("momentum_breakout", "momentum", _rule_momentum_breakout),
    ("short_squeeze_candidates", "momentum", _rule_short_squeeze_candidates),
]


def _already_hit_today(conn: sqlite3.Connection, symbol: str, rule_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM screener_hits WHERE symbol = ? AND rule_name = ? AND date(scanned_at) = date('now') LIMIT 1",
        (symbol, rule_name),
    ).fetchone()
    return row is not None


# Rules whose new hits, on any given scan, are worth an immediate Telegram
# nudge rather than waiting for the user to check the Screener page -- a
# squeeze setup is time-sensitive in a way the large-cap technical/
# fundamental rules generally aren't.
NOTIFY_ON_NEW_HITS = {"short_squeeze_candidates"}


def _notify_new_hits(conn: sqlite3.Connection, rule_name: str, hits: list[dict]) -> None:
    from . import notify

    today = datetime.now(timezone.utc).date().isoformat()
    symbols = sorted(h["symbol"] for h in hits)
    title = f"Short squeeze candidates: {', '.join(symbols)} ({today})"
    body = "\n".join(f"{h['symbol']} ({h.get('name', '')}): {h.get('detail', '')}" for h in hits)
    notify.create_alert(conn, "screener", None, title, body, severity="watch")


def run_scan(conn: sqlite3.Connection) -> dict:
    scanned_at = datetime.now(timezone.utc).isoformat()
    summary = {"hits": 0, "errors": {}}
    new_hits_by_rule: dict[str, list[dict]] = {}

    for rule_name, category, rule_fn in RULES:
        try:
            matches = _call_with_timeout(rule_fn)
        except Exception as exc:  # noqa: BLE001 - one bad rule shouldn't kill the scan
            summary["errors"][rule_name] = str(exc)
            continue

        for m in matches:
            if _already_hit_today(conn, m["symbol"], rule_name):
                continue
            conn.execute(
                "INSERT OR IGNORE INTO screener_hits (scanned_at, symbol, rule_name, rule_category, details) "
                "VALUES (?, ?, ?, ?, ?)",
                (scanned_at, m["symbol"], rule_name, category, f"{m.get('name', '')}: {m.get('detail', '')}"),
            )
            summary["hits"] += 1
            if rule_name in NOTIFY_ON_NEW_HITS:
                new_hits_by_rule.setdefault(rule_name, []).append(m)
    conn.commit()

    for rule_name, hits in new_hits_by_rule.items():
        try:
            _notify_new_hits(conn, rule_name, hits)
        except Exception:  # noqa: BLE001 - a notify failure shouldn't fail the scan itself
            pass

    return summary


def recent_hits(conn: sqlite3.Connection, limit: int = 100) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM screener_hits ORDER BY scanned_at DESC LIMIT ?", (limit,)
    ).fetchall()
