"""Company fundamentals via the Moomoo OpenAPI (same OpenD connection used for
quotes) -- financial statements, shareholders/insiders, and earnings history.
Uses the same lazy-import + timeout pattern as pricing.py/moomoo_sync.py so a
down/missing OpenD degrades gracefully instead of hanging the page.
"""

import os

from .pricing import ProviderError, _call_with_timeout

STATEMENT_TYPES = {
    "income": 1,
    "balance_sheet": 2,
    "cash_flow": 3,
    "key_metrics": 4,
}


def _market_for(symbol: str) -> str:
    return symbol.split(".", 1)[0] if "." in symbol else "US"


def _connect():
    from moomoo import OpenQuoteContext

    host = os.environ.get("MOOMOO_OPEND_HOST", "127.0.0.1")
    port = int(os.environ.get("MOOMOO_OPEND_PORT", "11111"))
    ctx = OpenQuoteContext(host=host, port=port, is_async_connect=True)
    ctx.set_sync_query_connect_timeout(6)
    return ctx


def _query_basicinfo(symbol: str):
    from moomoo import RET_OK

    ctx = _connect()
    try:
        ret, data = ctx.get_stock_basicinfo(_market_for(symbol), code_list=[symbol])
        if ret != RET_OK or data is None or len(data) == 0:
            raise ProviderError(f"moomoo basicinfo failed for {symbol}: {data}")
        return data.iloc[0].to_dict()
    finally:
        ctx.close()


STATEMENT_PERIODS = 16  # ~3 years of quarters (plus interleaved FY summaries) -- enough
# history that every displayed quarter's year-ago comparison quarter is actually
# in the fetched set, not just its immediate neighbors.


def _query_statement(symbol: str, statement_type: int):
    from moomoo import RET_OK

    ctx = _connect()
    try:
        ret, data = ctx.get_financials_statements(
            symbol, statement_type=statement_type, financial_type="QUARTERLY_ANNUAL", num=STATEMENT_PERIODS
        )
        if ret != RET_OK:
            raise ProviderError(f"moomoo financials ({statement_type}) failed for {symbol}: {data}")
        return data
    finally:
        ctx.close()


def _query_shareholders(symbol: str):
    from moomoo import RET_OK

    ctx = _connect()
    try:
        ret, overview = ctx.get_shareholders_overview(symbol)
        overview = overview if ret == RET_OK else None
        ret, institutional = ctx.get_shareholders_institutional(symbol, num=10)
        institutional = institutional if ret == RET_OK else None
        ret, insiders = ctx.get_insider_trade_list(symbol, num=10)
        insiders = insiders if ret == RET_OK else None
        return {"overview": overview, "institutional": institutional, "insiders": insiders}
    finally:
        ctx.close()


def _query_dividends(symbol: str):
    from moomoo import RET_OK

    ctx = _connect()
    try:
        ret, data = ctx.get_corporate_actions_dividends(symbol)
        if ret != RET_OK:
            return None
        return data.get("dividend_list", []) if isinstance(data, dict) else data
    finally:
        ctx.close()


def _query_earnings_history(symbol: str):
    from moomoo import RET_OK

    ctx = _connect()
    try:
        ret, data = ctx.get_financials_earnings_price_history(symbol)
        if ret != RET_OK or data is None:
            return None
        # One row per earnings event (the day-of close), not the surrounding
        # +/-15 trading day price-move window the raw call returns.
        return data[data["schedule_delta"] == 0]
    finally:
        ctx.close()


def _query_valuation(symbol: str, valuation_type):
    from moomoo import RET_OK

    ctx = _connect()
    try:
        ret, data = ctx.get_valuation_detail(symbol, valuation_type=valuation_type)
        if ret != RET_OK:
            raise ProviderError(f"moomoo valuation_detail ({valuation_type}) failed for {symbol}: {data}")
        return data
    finally:
        ctx.close()


def _query_analyst_consensus(symbol: str):
    from moomoo import RET_OK

    ctx = _connect()
    try:
        ret, data = ctx.get_research_analyst_consensus(symbol)
        if ret != RET_OK:
            raise ProviderError(f"moomoo analyst_consensus failed for {symbol}: {data}")
        return data
    finally:
        ctx.close()


def analyst_snapshot(symbol: str) -> dict:
    """The standard analyst ratio toolkit -- P/E, P/B, P/S, each with its
    current value, historical percentile (where this sits in the stock's
    own valuation range -- same idea as IV rank, but for valuation), and a
    forward estimate where Moomoo's own valuation-trend analytics track
    one (confirmed live: real for P/E, not populated for P/B or P/S) --
    plus analyst price targets and buy/hold/sell consensus. Every field
    defaults to None on its own failure rather than failing the whole
    page; this is a supplementary panel, not core data.

    PEG is deliberately NOT computed here -- it needs a growth rate, which
    lives in the financial statements this function doesn't fetch. The
    caller (which already has both) computes it from trailing P/E over
    3-year net income CAGR, clearly labeled as such rather than a "true"
    forward-over-forward PEG, since Moomoo has no native PEG field and no
    forward growth-rate estimate to pair with the forward P/E it does have."""
    from moomoo import ValuationType

    result = {"pe": None, "pb": None, "ps": None, "consensus": None}
    for key, vtype in (("pe", ValuationType.PE), ("pb", ValuationType.PB), ("ps", ValuationType.PS)):
        try:
            data = _call_with_timeout(_query_valuation, symbol, vtype, timeout=10)
        except Exception:  # noqa: BLE001 - one ratio's failure shouldn't blank the other two
            continue
        trend = (data or {}).get("trend") or {}
        result[key] = {
            "current": trend.get("current_value"),
            "forward": trend.get("forward_value"),
            "percentile": trend.get("valuation_percentile"),
        }

    try:
        result["consensus"] = _call_with_timeout(_query_analyst_consensus, symbol, timeout=10)
    except Exception:  # noqa: BLE001
        result["consensus"] = None

    return result


def _to_records(data):
    if data is None:
        return []
    if hasattr(data, "to_dict"):
        return data.to_dict("records")
    return data


def get_fundamentals(symbol: str) -> dict:
    """Best-effort bundle of everything the stock detail page shows. Any
    individual call that fails is reported per-section rather than failing
    the whole page."""
    result: dict = {"symbol": symbol, "errors": {}}

    try:
        result["basicinfo"] = _call_with_timeout(_query_basicinfo, symbol, timeout=10)
    except Exception as exc:  # noqa: BLE001
        result["basicinfo"] = None
        result["errors"]["basicinfo"] = str(exc)

    result["statements"] = {}
    for name, code in STATEMENT_TYPES.items():
        try:
            data = _call_with_timeout(_query_statement, symbol, code, timeout=10)
            result["statements"][name] = data
        except Exception as exc:  # noqa: BLE001
            result["statements"][name] = None
            result["errors"][name] = str(exc)

    try:
        sh = _call_with_timeout(_query_shareholders, symbol, timeout=10)
        result["shareholders"] = {
            "overview": _to_records(sh["overview"]),
            "institutional": _to_records(sh["institutional"]),
            "insiders": _to_records(sh["insiders"]),
        }
    except Exception as exc:  # noqa: BLE001
        result["shareholders"] = None
        result["errors"]["shareholders"] = str(exc)

    try:
        result["dividends"] = _to_records(_call_with_timeout(_query_dividends, symbol, timeout=10))
    except Exception as exc:  # noqa: BLE001
        result["dividends"] = []
        result["errors"]["dividends"] = str(exc)

    try:
        result["earnings_history"] = _to_records(
            _call_with_timeout(_query_earnings_history, symbol, timeout=10)
        )
    except Exception as exc:  # noqa: BLE001
        result["earnings_history"] = []
        result["errors"]["earnings_history"] = str(exc)

    try:
        result["analyst"] = analyst_snapshot(symbol)
    except Exception as exc:  # noqa: BLE001 - analyst_snapshot already handles its own per-field failures; this is a last-resort guard
        result["analyst"] = {"pe": None, "pb": None, "ps": None, "consensus": None}
        result["errors"]["analyst"] = str(exc)

    return result
