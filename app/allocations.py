"""Splitting a single trade's quantity across multiple strategy groups.

A stock/option position is one row in `trades` (kept that way so Moomoo sync,
which matches broker positions to trades 1:1 by symbol, keeps working). To
let a large position like 400 shares of META be tagged 100/100/100/100 into
four separate covered-call groups without multiplying the trade row itself,
allocations live in a side table and are expanded into "slices" at read time.
Any quantity not covered by an allocation is left as an ungrouped remainder
slice, so the total quantity shown always reconciles with the real position.
"""

import sqlite3


class AllocationError(Exception):
    pass


def list_allocations(conn: sqlite3.Connection, trade_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM trade_allocations WHERE trade_id = ? ORDER BY created_at", (trade_id,)
    ).fetchall()


def total_allocated(conn: sqlite3.Connection, trade_id: int) -> float:
    row = conn.execute(
        "SELECT COALESCE(SUM(quantity), 0) AS total FROM trade_allocations WHERE trade_id = ?", (trade_id,)
    ).fetchone()
    return row["total"]


def add_allocation(conn: sqlite3.Connection, trade_id: int, strategy_group: str, quantity: float) -> None:
    trade = conn.execute("SELECT * FROM trades WHERE id = ?", (trade_id,)).fetchone()
    if trade is None:
        raise AllocationError("Trade not found")
    if quantity <= 0:
        raise AllocationError("Quantity must be positive")

    remaining = trade["quantity"] - total_allocated(conn, trade_id)
    if quantity > remaining + 1e-9:
        raise AllocationError(f"Only {remaining:g} of {trade['quantity']:g} is unallocated")

    conn.execute(
        "INSERT INTO trade_allocations (trade_id, strategy_group, quantity) VALUES (?, ?, ?)",
        (trade_id, strategy_group, quantity),
    )
    conn.commit()


def add_allocations_bulk(conn: sqlite3.Connection, trade_id: int, items: list[tuple[str, float]]) -> None:
    """Adds several new splits in one go (e.g. carving a 400-share position
    into four groups without a page reload between each). Validates the
    whole batch against the trade's current remaining quantity up front and
    rejects all of it together on any problem, rather than applying rows one
    at a time and leaving a partial result if a later row doesn't fit."""
    trade = conn.execute("SELECT * FROM trades WHERE id = ?", (trade_id,)).fetchone()
    if trade is None:
        raise AllocationError("Trade not found")
    if not items:
        raise AllocationError("No splits to add")

    for group, qty in items:
        if not group.strip():
            raise AllocationError("Every split needs a strategy group name")
        if qty <= 0:
            raise AllocationError("Every split's quantity must be positive")

    remaining = trade["quantity"] - total_allocated(conn, trade_id)
    requested = sum(qty for _, qty in items)
    if requested > remaining + 1e-9:
        raise AllocationError(
            f"Those splits add up to {requested:g}, but only {remaining:g} of "
            f"{trade['quantity']:g} is unallocated"
        )

    for group, qty in items:
        conn.execute(
            "INSERT INTO trade_allocations (trade_id, strategy_group, quantity) VALUES (?, ?, ?)",
            (trade_id, group.strip(), qty),
        )
    conn.commit()


def delete_allocation(conn: sqlite3.Connection, allocation_id: int) -> None:
    conn.execute("DELETE FROM trade_allocations WHERE id = ?", (allocation_id,))
    conn.commit()


def ungroup_on_close(conn: sqlite3.Connection, closed_trade: sqlite3.Row) -> None:
    """When a trade that was part of a manually-tagged strategy group
    closes, the group's other still-open legs no longer represent the
    structure they were tagged as (a leg just came off) -- release them
    back to ungrouped rather than leaving a stale label pointing at only
    part of what it used to. The trade that just closed keeps its own
    strategy_group value untouched (a real historical record, still
    visible sorted by group at /realized); only OTHER trades/allocation
    slices sharing that same group name, and still open, are cleared.
    Covers both grouping mechanisms: the simple whole-trade
    trades.strategy_group column, and split trade_allocations rows."""
    groups = set()
    if closed_trade["strategy_group"]:
        groups.add(closed_trade["strategy_group"])
    alloc_groups = conn.execute(
        "SELECT DISTINCT strategy_group FROM trade_allocations WHERE trade_id = ?",
        (closed_trade["id"],),
    ).fetchall()
    groups.update(row["strategy_group"] for row in alloc_groups)
    if not groups:
        return

    for group in groups:
        conn.execute(
            "UPDATE trades SET strategy_group = NULL, updated_at = datetime('now') "
            "WHERE strategy_group = ? AND status = 'open' AND id != ?",
            (group, closed_trade["id"]),
        )
        conn.execute(
            "DELETE FROM trade_allocations WHERE strategy_group = ? AND trade_id IN "
            "(SELECT id FROM trades WHERE status = 'open')",
            (group,),
        )
    conn.commit()


def expand_positions(conn: sqlite3.Connection, open_trades: list[sqlite3.Row]) -> list[dict]:
    """One slice per trade normally; a trade with allocations splits into one
    slice per allocation plus an ungrouped remainder slice for whatever's left
    over. Every slice carries `trade` (the original row, for links/pricing),
    `quantity`, `strategy_group`, `is_allocation`, `allocation_id`, and
    `has_allocations` (true for every slice of a trade that's been split,
    including its remainder -- distinguishes "simple, editable inline" from
    "split, manage on trade detail" in the UI)."""
    slices: list[dict] = []
    for t in open_trades:
        allocs = list_allocations(conn, t["id"])
        if not allocs:
            slices.append(
                {
                    "trade": t,
                    "quantity": t["quantity"],
                    "strategy_group": t["strategy_group"],
                    "is_allocation": False,
                    "allocation_id": None,
                    "has_allocations": False,
                    "all_allocations": [],
                    "remaining_qty": t["quantity"],
                }
            )
            continue

        allocated_total = 0.0
        for a in allocs:
            allocated_total += a["quantity"]
        remaining_qty = t["quantity"] - allocated_total

        for a in allocs:
            slices.append(
                {
                    "trade": t,
                    "quantity": a["quantity"],
                    "strategy_group": a["strategy_group"],
                    "is_allocation": True,
                    "allocation_id": a["id"],
                    "has_allocations": True,
                    "all_allocations": allocs,
                    "remaining_qty": remaining_qty,
                }
            )

        if remaining_qty > 1e-9:
            slices.append(
                {
                    "trade": t,
                    "quantity": remaining_qty,
                    "strategy_group": None,
                    "is_allocation": False,
                    "allocation_id": None,
                    "has_allocations": True,
                    "all_allocations": allocs,
                    "remaining_qty": remaining_qty,
                }
            )
    return slices


def _expiry_short(expiry_iso: str) -> str:
    from datetime import date

    d = date.fromisoformat(expiry_iso)
    return f"{d.month}/{d.day}"


def auto_classify_strategies(conn: sqlite3.Connection) -> list[str]:
    """Best-effort auto-grouping for open legs that don't have a
    strategy_group yet: recognizes the common option structures --
    covered call, protective put, vertical/calendar/diagonal spread,
    straddle/strangle -- from an underlying's own combination of
    ungrouped legs and tags them accordingly. Uses trade_allocations to
    carve out just the stock quantity a covered call/protective put
    actually needs (100 shares per contract), rather than tagging the
    whole stock position.

    Deliberately only touches option legs with NO strategy_group and NO
    existing allocation already -- this fills gaps, it never re-tags or
    re-splits anything the user (or a prior run of this) already set up.
    Stock/ETF legs are the one exception: a stock trade that already has
    SOME allocations (e.g. 300 of 400 META shares already manually split
    across other covered calls) still has its remaining, unallocated
    quantity considered for a new covered call/protective put -- only a
    stock trade's own bare strategy_group tag (meaningless once it has
    any allocation; expand_positions() ignores it) blocks it, never the
    mere presence of other allocations. A leg that doesn't fit a
    recognized shape (a naked single leg, or leftover stock after
    covering what it can) is left ungrouped, not forced into a guess.
    Returns the list of newly created group names."""
    from . import gex

    rows = conn.execute(
        "SELECT * FROM trades WHERE status = 'open' AND (strategy_group IS NULL OR strategy_group = '')"
    ).fetchall()
    allocated_trade_ids = {
        r["trade_id"] for r in conn.execute("SELECT DISTINCT trade_id FROM trade_allocations").fetchall()
    }
    # Options with an existing allocation would be an unexpected/invalid
    # state in this app (allocations are a stock-splitting mechanism) --
    # excluded defensively. Stock/ETF legs are handled below instead,
    # by their REMAINING unallocated quantity, not blanket-excluded.
    rows = [r for r in rows if r["asset_class"] in ("stock", "etf") or r["id"] not in allocated_trade_ids]

    by_underlying: dict[str, dict] = {}
    for t in rows:
        underlying, _ = gex.parse_position_ticker(t["symbol"], t["asset_class"])
        bucket = by_underlying.setdefault(underlying, {"stock": [], "calls": [], "puts": []})
        if t["asset_class"] == "option":
            detail = gex.parse_option_details(t["symbol"])
            if detail is None:
                continue
            (bucket["calls"] if detail["type"] == "call" else bucket["puts"]).append({"trade": t, **detail})
        elif t["asset_class"] in ("stock", "etf"):
            bucket["stock"].append(t)

    created: list[str] = []

    for underlying, bucket in by_underlying.items():
        calls, puts = bucket["calls"], bucket["puts"]
        used_call_ids: set = set()
        used_put_ids: set = set()

        # 1. Straddle/strangle: one call + one put, same expiry, same side.
        for c in calls:
            if c["trade"]["id"] in used_call_ids:
                continue
            for p in puts:
                if p["trade"]["id"] in used_put_ids:
                    continue
                if c["expiry"] != p["expiry"] or c["trade"]["side"] != p["trade"]["side"]:
                    continue
                kind = "Straddle" if c["strike"] == p["strike"] else "Strangle"
                group = f"{underlying} {kind} {_expiry_short(c['expiry'])}"
                conn.execute(
                    "UPDATE trades SET strategy_group = ? WHERE id IN (?, ?)",
                    (group, c["trade"]["id"], p["trade"]["id"]),
                )
                used_call_ids.add(c["trade"]["id"])
                used_put_ids.add(p["trade"]["id"])
                created.append(group)
                break

        # 2. Vertical/calendar/diagonal: two same-type legs, opposite sides.
        for legs, used_ids in ((calls, used_call_ids), (puts, used_put_ids)):
            remaining = [l for l in legs if l["trade"]["id"] not in used_ids]
            remaining.sort(key=lambda l: (l["expiry"], l["strike"]))
            consumed: set = set()
            for i, a in enumerate(remaining):
                if a["trade"]["id"] in consumed:
                    continue
                for b in remaining[i + 1 :]:
                    if b["trade"]["id"] in consumed or a["trade"]["side"] == b["trade"]["side"]:
                        continue
                    same_strike, same_expiry = a["strike"] == b["strike"], a["expiry"] == b["expiry"]
                    if same_strike and same_expiry:
                        continue  # identical legs -- not a real spread
                    if same_expiry:
                        group = f"{underlying} Vertical Spread {_expiry_short(a['expiry'])}"
                    else:
                        front, back = sorted((a["expiry"], b["expiry"]))
                        kind = "Calendar Spread" if same_strike else "Diagonal Spread"
                        group = f"{underlying} {kind} ({_expiry_short(front)}, {_expiry_short(back)})"
                    conn.execute(
                        "UPDATE trades SET strategy_group = ? WHERE id IN (?, ?)",
                        (group, a["trade"]["id"], b["trade"]["id"]),
                    )
                    consumed.add(a["trade"]["id"])
                    consumed.add(b["trade"]["id"])
                    created.append(group)
                    break
            used_ids.update(consumed)

        # 3. Covered call: remaining short calls draw 100 shares/contract
        # from available long stock via an allocation.
        available_stock = [
            {"trade": t, "remaining": t["quantity"] - total_allocated(conn, t["id"])}
            for t in bucket["stock"]
            if t["side"] == "long"
        ]
        available_stock = [s for s in available_stock if s["remaining"] > 1e-9]
        for c in calls:
            if c["trade"]["id"] in used_call_ids or c["trade"]["side"] != "short":
                continue
            need = c["trade"]["quantity"] * 100
            for s in available_stock:
                if s["remaining"] + 1e-9 < need:
                    continue
                group = f"{underlying} Covered Call {_expiry_short(c['expiry'])}"
                try:
                    add_allocation(conn, s["trade"]["id"], group, need)
                except AllocationError:
                    continue
                conn.execute("UPDATE trades SET strategy_group = ? WHERE id = ?", (group, c["trade"]["id"]))
                s["remaining"] -= need
                used_call_ids.add(c["trade"]["id"])
                created.append(group)
                break

        # 4. Protective put: remaining long puts draw 100 shares/contract
        # from whatever long stock is still available after covered calls.
        for p in puts:
            if p["trade"]["id"] in used_put_ids or p["trade"]["side"] != "long":
                continue
            need = p["trade"]["quantity"] * 100
            for s in available_stock:
                if s["remaining"] + 1e-9 < need:
                    continue
                group = f"{underlying} Protective Put {_expiry_short(p['expiry'])}"
                try:
                    add_allocation(conn, s["trade"]["id"], group, need)
                except AllocationError:
                    continue
                conn.execute("UPDATE trades SET strategy_group = ? WHERE id = ?", (group, p["trade"]["id"]))
                s["remaining"] -= need
                used_put_ids.add(p["trade"]["id"])
                created.append(group)
                break

    conn.commit()
    return created
