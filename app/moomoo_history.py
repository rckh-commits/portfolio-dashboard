"""Reconstruct closed trades from Moomoo's historical deal (fill) records.

history_deal_list_query caps each call at a 360-day window (confirmed by
testing -- a wider range errors), so pulling "all available history" means
walking backward in <=360-day chunks. Fills are aggregated into a simpler
"average-cost round trip" per symbol rather than true per-lot FIFO: a
position opens on the first fill, same-direction fills update the running
weighted-average entry price, and it closes (emitting one row) when the
running quantity returns to flat. This keeps output at one row per
round-trip instead of one row per fill (191+ fills/year on this account).
"""

import os
from datetime import date, timedelta

from .moomoo_sync import _is_option
from .pricing import ProviderError, _call_with_timeout

MAX_YEARS_BACK = int(os.environ.get("HISTORY_MAX_YEARS_BACK", "10"))
EMPTY_WINDOWS_TO_STOP = 2

OPEN_SIDES = {"BUY": 1, "SELL_SHORT": -1}
CLOSE_SIDES = {"SELL": -1, "BUY_BACK": 1}


def _query_window(start: str, end: str) -> list[dict]:
    from moomoo import RET_OK, OpenSecTradeContext, TrdEnv, TrdMarket

    host = os.environ.get("MOOMOO_OPEND_HOST", "127.0.0.1")
    port = int(os.environ.get("MOOMOO_OPEND_PORT", "11111"))
    ctx = OpenSecTradeContext(filter_trdmarket=TrdMarket.US, host=host, port=port)
    try:
        ret, data = ctx.history_deal_list_query(start=start, end=end, trd_env=TrdEnv.REAL)
        if ret != RET_OK:
            raise ProviderError(f"history_deal_list_query failed for {start}..{end}: {data}")
        return data.to_dict("records") if hasattr(data, "to_dict") else []
    finally:
        ctx.close()


def _query_order_fees(order_ids: list[str]) -> list[dict]:
    from moomoo import RET_OK, OpenSecTradeContext, TrdEnv, TrdMarket

    host = os.environ.get("MOOMOO_OPEND_HOST", "127.0.0.1")
    port = int(os.environ.get("MOOMOO_OPEND_PORT", "11111"))
    ctx = OpenSecTradeContext(filter_trdmarket=TrdMarket.US, host=host, port=port)
    try:
        ret, data = ctx.order_fee_query(order_id_list=order_ids, trd_env=TrdEnv.REAL)
        if ret != RET_OK:
            raise ProviderError(f"order_fee_query failed: {data}")
        return data.to_dict("records") if hasattr(data, "to_dict") else []
    finally:
        ctx.close()


def fetch_order_fees(deals: list[dict]) -> dict[str, float]:
    """order_id -> total commission/fee charged on that order, capped at 400 ids/call."""
    order_ids = sorted({d["order_id"] for d in deals})
    fees: dict[str, float] = {}
    for i in range(0, len(order_ids), 400):
        chunk = order_ids[i : i + 400]
        rows = _call_with_timeout(_query_order_fees, chunk, timeout=20)
        for r in rows:
            fees[r["order_id"]] = float(r["fee_amount"])
    return fees


def fetch_deal_history() -> list[dict]:
    all_deals: list[dict] = []
    window_end = date.today()
    empty_streak = 0
    earliest = date.today() - timedelta(days=365 * MAX_YEARS_BACK)

    while window_end > earliest and empty_streak < EMPTY_WINDOWS_TO_STOP:
        window_start = max(window_end - timedelta(days=359), earliest)
        deals = _call_with_timeout(
            _query_window, window_start.isoformat(), window_end.isoformat(), timeout=20
        )
        if deals:
            all_deals.extend(deals)
            empty_streak = 0
        else:
            empty_streak += 1
        window_end = window_start - timedelta(days=1)

    return all_deals


def reconstruct_trades(
    deals: list[dict], order_fees: dict[str, float] | None = None
) -> tuple[list[dict], list[dict]]:
    """Returns (closed_trades, orphaned_closes).

    Emits one closed-trade row per *closing fill*, not per full round trip --
    a partial close (sell 100 of 400 shares held, keep 300 open) realizes P&L
    on the 100 sold right then, using the weighted-average entry price of
    whatever was open at that moment, and leaves the remaining 300 tracked
    forward as still-open. The earlier version only ever emitted a row when
    the position returned fully to flat, which silently discarded the
    realized P&L from any partial close on a position that's still open
    today -- a real gap, not just an approximation.

    order_fees (order_id -> total commission on that order, from
    fetch_order_fees) is optional so callers that don't need fee accuracy can
    skip the extra API round trip. When given, each order's fee is split
    across its fills by quantity, opening-side fees ride along with the open
    lot and get amortized across whatever closes eventually liquidate it
    (proportional to how much of the lot each close accounts for), and
    closing-side fees attach directly to their own row -- so a row's "fees"
    is the full realized cost of that specific close, not just its own
    order's commission.
    """
    order_fees = order_fees or {}
    order_qty: dict[str, float] = {}
    for d in deals:
        order_qty[d["order_id"]] = order_qty.get(d["order_id"], 0.0) + float(d["qty"])

    def deal_fee(d: dict) -> float:
        oid = d["order_id"]
        total_qty = order_qty.get(oid, 0.0)
        if total_qty <= 0:
            return 0.0
        return order_fees.get(oid, 0.0) * (float(d["qty"]) / total_qty)

    by_symbol: dict[str, list[dict]] = {}
    for d in deals:
        by_symbol.setdefault(d["code"], []).append(d)

    trades = []
    orphans = []
    for symbol, fills in by_symbol.items():
        fills.sort(key=lambda d: d["create_time"])

        open_qty = 0.0  # currently-open quantity for this symbol, running forward
        open_cost = 0.0  # total cost basis of that open quantity
        open_fee = 0.0  # unamortized opening-side fees for that open quantity
        entry_date = None
        side = None

        for fill in fills:
            trd_side = fill["trd_side"]
            qty = float(fill["qty"])
            price = float(fill["price"])

            if trd_side in OPEN_SIDES:
                if open_qty <= 1e-9:
                    # Starting a fresh position (or flat between positions).
                    entry_date = fill["create_time"][:10]
                    side = "long" if OPEN_SIDES[trd_side] == 1 else "short"
                    open_qty = 0.0
                    open_cost = 0.0
                    open_fee = 0.0
                open_cost += price * qty
                open_qty += qty
                open_fee += deal_fee(fill)
            elif trd_side in CLOSE_SIDES:
                if open_qty <= 1e-9:
                    orphans.append(
                        {
                            "symbol": symbol,
                            "inferred_side": "long" if trd_side == "SELL" else "short",
                            "closing_trd_side": trd_side,
                            "quantity": qty,
                            "exit_date": fill["create_time"][:10],
                            "exit_price": price,
                            "proceeds": round(qty * price, 2),
                        }
                    )
                    continue
                # A close larger than what's still open would be a same-fill
                # reversal into a new position -- not modeled here; the
                # excess is simply not counted.
                avg_entry = open_cost / open_qty
                close_qty = min(qty, open_qty)
                proportion = close_qty / open_qty
                allocated_open_fee = open_fee * proportion
                close_fee = deal_fee(fill) * (close_qty / qty if qty > 0 else 0)
                trades.append(
                    {
                        "symbol": symbol,
                        "side": side,
                        "quantity": round(close_qty, 6),
                        "entry_date": entry_date,
                        "entry_price": round(avg_entry, 4),
                        "exit_date": fill["create_time"][:10],
                        "exit_price": round(price, 4),
                        "fees": round(allocated_open_fee + close_fee, 4),
                    }
                )
                open_cost -= avg_entry * close_qty
                open_fee -= allocated_open_fee
                open_qty -= close_qty
                if open_qty <= 1e-9:
                    open_qty = 0.0
                    open_cost = 0.0
                    open_fee = 0.0
                    entry_date = None
                    side = None

    trades.sort(key=lambda t: (t["symbol"], t["exit_date"]))
    orphans.sort(key=lambda o: o["exit_date"])
    return trades, orphans


def diff_history(conn, reconstructed: list[dict]) -> list[dict]:
    existing = conn.execute(
        "SELECT id, symbol, entry_date, exit_date, quantity, entry_price, exit_price "
        "FROM trades WHERE status = 'closed'"
    ).fetchall()
    existing_by_key: dict[tuple, list] = {}
    for r in existing:
        existing_by_key.setdefault((r["symbol"], r["entry_date"], r["exit_date"]), []).append(r)

    diff = []
    for t in reconstructed:
        key = (t["symbol"], t["entry_date"], t["exit_date"])
        matches = existing_by_key.get(key, [])
        exact = next((m for m in matches if abs(m["quantity"] - t["quantity"]) < 1e-6), None)

        if exact:
            diff.append({**t, "action": "skip (already logged)"})
        elif matches:
            # Same symbol/entry/exit date already logged, but a different
            # quantity -- almost always a legacy row from before this import
            # correctly split partial closes into separate realized events
            # (it would have lumped the whole position into one oversized,
            # blended-price row). Flagged for a human decision rather than
            # auto-replaced, since it deletes an existing record.
            m = matches[0]
            diff.append(
                {
                    **t,
                    "action": "conflict",
                    "conflicting_id": m["id"],
                    "conflicting_quantity": m["quantity"],
                    "conflicting_entry_price": m["entry_price"],
                    "conflicting_exit_price": m["exit_price"],
                }
            )
        else:
            diff.append({**t, "action": "import"})
    return diff


def apply_history(conn, rows: list[dict]) -> int:
    applied = 0
    for row in rows:
        asset_class = "option" if _is_option(row["symbol"]) else "stock"
        if row.get("conflicting_id"):
            conn.execute("DELETE FROM trades WHERE id = ?", (row["conflicting_id"],))
        conn.execute(
            """
            INSERT INTO trades (asset_class, symbol, side, quantity, entry_date, entry_price,
                                 exit_date, exit_price, fees, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'closed')
            """,
            (
                asset_class, row["symbol"], row["side"], row["quantity"], row["entry_date"],
                row["entry_price"], row["exit_date"], row["exit_price"], row.get("fees", 0.0),
            ),
        )
        applied += 1
    conn.commit()
    return applied
