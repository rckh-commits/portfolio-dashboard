"""Read-only sync of current Moomoo positions into the local trade log.

Only pulls what Moomoo actually knows: symbol, side, quantity, average cost.
Stop price, target price, and setup tag are journaling decisions Moomoo has
no record of, so synced trades are created with those left blank for the
user to fill in.

Futures positions aren't covered here — Moomoo requires a separate
OpenFutureTradeContext for those, which isn't wired up.

Sync also runs in the other direction for closures: a trade this app still
shows as open, but that no longer appears in the broker's live position list
at all, was closed outside the app (manually in Moomoo, assignment, etc).
Those get flagged with a real closing fill pulled from recent deal history
where possible, so the exit price isn't just guessed.
"""

import os
import re
from datetime import date, timedelta

from . import allocations, journal, stats
from .pricing import ProviderError, _call_with_timeout

OPTION_SYMBOL_RE = re.compile(r"^[A-Z]+\.[A-Z.]+\d{6}[CP]\d+$")


def _is_option(code: str) -> bool:
    return bool(OPTION_SYMBOL_RE.match(code))


def _query_positions():
    from moomoo import RET_OK, OpenSecTradeContext, TrdEnv, TrdMarket

    host = os.environ.get("MOOMOO_OPEND_HOST", "127.0.0.1")
    port = int(os.environ.get("MOOMOO_OPEND_PORT", "11111"))

    # filter_trdmarket selects which account context to connect through, not a
    # results filter -- any market value here returns the full position list.
    ctx = OpenSecTradeContext(filter_trdmarket=TrdMarket.US, host=host, port=port)
    try:
        ret, data = ctx.position_list_query(trd_env=TrdEnv.REAL)
        if ret != RET_OK:
            raise ProviderError(f"moomoo position query failed: {data}")
        return data
    finally:
        ctx.close()


def fetch_moomoo_positions() -> list[dict]:
    data = _call_with_timeout(_query_positions, timeout=15)

    positions = []
    for _, row in data.iterrows():
        code = str(row["code"])
        qty = abs(float(row["qty"]))
        if qty == 0:
            continue
        positions.append(
            {
                "symbol": code,
                "name": row["stock_name"],
                "side": "short" if row["position_side"] == "SHORT" else "long",
                "quantity": qty,
                "entry_price": float(row["average_cost"]),
                "asset_class": "option" if _is_option(code) else "stock",
            }
        )
    return positions


def _find_closing_fill(symbol: str, quantity: float, lookback_days: int = 45) -> dict | None:
    """Best-effort: a position that vanished from the broker's live list was
    closed outside the app (manually in Moomoo, assignment, etc). Look up its
    real closing fill(s) in recent deal history so the sync can pre-fill an
    accurate exit price/date instead of guessing. Returns None if no closing
    fill turns up in the window -- the caller falls back to asking the user
    to confirm/edit an exit price themselves."""
    from .moomoo_history import CLOSE_SIDES, _query_window

    end = date.today()
    start = end - timedelta(days=lookback_days)
    deals = _call_with_timeout(_query_window, start.isoformat(), end.isoformat(), timeout=20)

    closing_fills = sorted(
        (d for d in deals if d["code"] == symbol and d["trd_side"] in CLOSE_SIDES),
        key=lambda d: d["create_time"],
    )
    if not closing_fills:
        return None

    total_qty = 0.0
    total_proceeds = 0.0
    exit_date = None
    for fill in closing_fills:
        qty = float(fill["qty"])
        total_qty += qty
        total_proceeds += qty * float(fill["price"])
        exit_date = fill["create_time"][:10]
        if total_qty >= quantity - 1e-6:
            break

    if total_qty <= 0:
        return None
    return {"exit_date": exit_date, "exit_price": round(total_proceeds / total_qty, 4)}


def diff_positions(conn, broker_positions: list[dict]) -> list[dict]:
    # Scoped to broker='moomoo' -- Tiger syncs into this same table now too
    # (see tiger_sync.py), each tagged by its own broker column, so this
    # reconciliation only ever touches rows Moomoo itself reported, never
    # flags a Tiger-sourced row as "closed outside the app" just because
    # Moomoo doesn't carry it.
    existing_by_symbol = {
        r["symbol"]: r
        for r in conn.execute("SELECT * FROM trades WHERE status = 'open' AND broker = 'moomoo'").fetchall()
    }

    diff = []
    seen_symbols = set()
    for p in broker_positions:
        seen_symbols.add(p["symbol"])
        match = existing_by_symbol.get(p["symbol"])
        if match is None:
            diff.append({**p, "action": "create"})
            continue

        changed = (
            abs(match["quantity"] - p["quantity"]) > 1e-9
            or abs(match["entry_price"] - p["entry_price"]) > 1e-6
            or match["side"] != p["side"]
        )
        diff.append(
            {
                **p,
                "action": "update" if changed else "unchanged",
                "existing_id": match["id"],
                "existing_quantity": match["quantity"],
                "existing_entry_price": match["entry_price"],
            }
        )

    # Trades the app still shows as open, but the broker no longer reports at
    # all -- closed outside the app. Try to find the real closing fill so the
    # exit price isn't just a guess; fall back to today/entry price if none
    # turns up, clearly flagged so the user knows to double-check it.
    for symbol, row in existing_by_symbol.items():
        if symbol in seen_symbols:
            continue
        try:
            fill = _find_closing_fill(symbol, row["quantity"])
        except Exception:  # noqa: BLE001 - a lookup failure shouldn't block flagging the closure
            fill = None
        diff.append(
            {
                "symbol": symbol,
                "name": symbol,
                "asset_class": row["asset_class"],
                "side": row["side"],
                "quantity": row["quantity"],
                "entry_price": row["entry_price"],
                "action": "close",
                "existing_id": row["id"],
                "exit_date": fill["exit_date"] if fill else date.today().isoformat(),
                "exit_price": fill["exit_price"] if fill else row["entry_price"],
                "exit_is_confirmed": fill is not None,
            }
        )
    return diff


def run_auto_sync(conn) -> dict:
    """Scheduled counterpart to the manual /sync/moomoo review page: applies
    new positions and closures on its own, but only the subset that's
    genuinely safe to write without a human glancing at it first.

    Two guards, both because this feeds the permanent trade log (P&L,
    journaling) -- a false positive here is a lot more costly than a
    missed one:

    1. If the broker reports ZERO positions while trades are still open
       locally, that's far more likely a transient OpenD/API hiccup than
       every position actually closing at once -- treat it as "couldn't
       get a reliable read" and skip the whole run rather than closing
       everything on a guess.
    2. A closure only auto-applies when diff_positions found a REAL
       closing fill in deal history (exit_is_confirmed) -- one where the
       broker's position list simply doesn't say why it vanished (no
       fill turned up in the lookback window) is flagged for manual
       review via Telegram instead of writing a guessed exit price into
       the journal.

    "create" and "update" always auto-apply: a false positive there is
    cheap to fix (delete a stray row) and doesn't silently corrupt P&L on
    something already closed."""
    positions = fetch_moomoo_positions()

    existing_open = conn.execute(
        "SELECT COUNT(*) AS c FROM trades WHERE status = 'open' AND broker = 'moomoo'"
    ).fetchone()["c"]
    if not positions and existing_open > 0:
        return {
            "skipped": True,
            "reason": f"Broker reported zero positions while {existing_open} trade(s) are open locally -- "
            "treating that as a data glitch, not real closures. Skipped this run.",
        }

    diff = diff_positions(conn, positions)

    applied = [row for row in diff if row["action"] in ("create", "update")]
    applied += [row for row in diff if row["action"] == "close" and row.get("exit_is_confirmed")]
    needs_review = [row for row in diff if row["action"] == "close" and not row.get("exit_is_confirmed")]

    if applied:
        apply_sync(conn, applied)

    # Best-effort: fold any newly-created (or newly-ungrouped, from a leg
    # closing above) positions into a recognized strategy shape -- covered
    # call, spread, straddle/strangle -- rather than leaving them to show
    # up as unrelated single legs until the user tags them by hand.
    try:
        allocations.auto_classify_strategies(conn)
    except Exception:  # noqa: BLE001 - never let this block the sync itself
        pass

    return {
        "skipped": False,
        "created": [row for row in applied if row["action"] == "create"],
        "updated": [row for row in applied if row["action"] == "update"],
        "closed": [row for row in applied if row["action"] == "close"],
        "needs_review": needs_review,
    }


def apply_sync(conn, rows: list[dict]) -> dict:
    created = 0
    updated = 0
    closed = 0
    today = date.today().isoformat()

    for row in rows:
        if row["action"] == "create":
            conn.execute(
                """
                INSERT INTO trades (asset_class, symbol, side, quantity, entry_date, entry_price, broker)
                VALUES (?, ?, ?, ?, ?, ?, 'moomoo')
                """,
                (row["asset_class"], row["symbol"], row["side"], row["quantity"], today, row["entry_price"]),
            )
            created += 1
        elif row["action"] == "update":
            conn.execute(
                """
                UPDATE trades SET quantity = ?, entry_price = ?, side = ?, updated_at = datetime('now')
                WHERE id = ?
                """,
                (row["quantity"], row["entry_price"], row["side"], row["existing_id"]),
            )
            updated += 1
        elif row["action"] == "close":
            conn.execute(
                """
                UPDATE trades SET status = 'closed', exit_date = ?, exit_price = ?, updated_at = datetime('now')
                WHERE id = ?
                """,
                (row["exit_date"], row["exit_price"], row["existing_id"]),
            )
            closed_trade = conn.execute(
                "SELECT * FROM trades WHERE id = ?", (row["existing_id"],)
            ).fetchone()
            r_multiple = stats.compute_r_multiple(closed_trade)
            conn.execute("UPDATE trades SET r_multiple = ? WHERE id = ?", (r_multiple, row["existing_id"]))
            allocations.ungroup_on_close(conn, closed_trade)
            # Best-effort: never let a reflection failure (or a slow Gemini
            # call) block the sync itself -- reflect_on_trade already
            # swallows its own errors into the entry's content.
            journal.reflect_on_trade(conn, row["existing_id"])
            closed += 1

    conn.commit()
    return {"created": created, "updated": updated, "closed": closed}
