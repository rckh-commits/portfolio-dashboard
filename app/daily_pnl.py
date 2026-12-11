"""Today's P/L -- how much the account has made or lost since this session
started, as opposed to the all-time realized/unrealized totals shown
elsewhere. Unrealized daily P/L is measured against a same-day baseline
price (see daily_baseline in db.py for why it's the first price observed
today, not an official prior close) rather than entry price. Realized
daily P/L is exact: it's just today's closed trades.
"""

import sqlite3
from datetime import date

from . import stats


def _multiplier(asset_class: str) -> float:
    return stats.contract_multiplier(asset_class)


def ensure_baselines(conn: sqlite3.Connection, quotes: dict[tuple[str, str], dict]) -> None:
    """Stamps today's baseline price for any (symbol, asset_class) that
    doesn't have one yet today. Call this once per page load after prices
    are fetched, before computing daily P/L."""
    today = date.today().isoformat()
    for (symbol, asset_class), quote in quotes.items():
        price = quote.get("price")
        if price is None:
            continue
        row = conn.execute(
            "SELECT baseline_date FROM daily_baseline WHERE symbol = ? AND asset_class = ?",
            (symbol, asset_class),
        ).fetchone()
        if row is None or row["baseline_date"] != today:
            conn.execute(
                """
                INSERT INTO daily_baseline (symbol, asset_class, price, baseline_date)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (symbol, asset_class) DO UPDATE SET price = excluded.price, baseline_date = excluded.baseline_date
                """,
                (symbol, asset_class, price, today),
            )
    conn.commit()


def get_baseline(conn: sqlite3.Connection, symbol: str, asset_class: str) -> float | None:
    """Today's baseline price for one symbol, for computing a single
    position's own daily P/L (e.g. a per-row dashboard column) without
    re-deriving the whole-portfolio total in daily_unrealized_pnl."""
    row = conn.execute(
        "SELECT price FROM daily_baseline WHERE symbol = ? AND asset_class = ?",
        (symbol, asset_class),
    ).fetchone()
    return row["price"] if row else None


def daily_unrealized_pnl(conn: sqlite3.Connection, open_trades: list[sqlite3.Row], quotes: dict[tuple[str, str], dict]) -> float | None:
    """Sum of (current - today's baseline) across open positions. A
    position with no baseline yet today (first check of the day, baseline
    just got stamped to the current price) contributes 0 -- there's nothing
    to compare against until a later check that same day."""
    total = 0.0
    have_any = False
    for t in open_trades:
        quote = quotes.get((t["symbol"], t["asset_class"]))
        price = quote.get("price") if quote else None
        if price is None:
            continue
        baseline = conn.execute(
            "SELECT price FROM daily_baseline WHERE symbol = ? AND asset_class = ?",
            (t["symbol"], t["asset_class"]),
        ).fetchone()
        if baseline is None:
            continue
        have_any = True
        sign = 1 if t["side"] == "long" else -1
        total += sign * (price - baseline["price"]) * t["quantity"] * _multiplier(t["asset_class"])
    return total if have_any else None


def daily_realized_pnl(conn: sqlite3.Connection) -> float:
    """Sum of P/L from trades closed today."""
    today = date.today().isoformat()
    rows = conn.execute(
        "SELECT * FROM trades WHERE status = 'closed' AND exit_date = ?", (today,)
    ).fetchall()
    total = 0.0
    for t in rows:
        sign = 1 if t["side"] == "long" else -1
        total += sign * (t["exit_price"] - t["entry_price"]) * t["quantity"] * _multiplier(t["asset_class"]) - (t["fees"] or 0)
    return total


def daily_pnl_summary(conn: sqlite3.Connection, open_trades: list[sqlite3.Row], quotes: dict[tuple[str, str], dict]) -> dict:
    ensure_baselines(conn, quotes)
    unrealized = daily_unrealized_pnl(conn, open_trades, quotes)
    realized = daily_realized_pnl(conn)
    total = (unrealized or 0.0) + realized
    return {"unrealized": unrealized, "realized": realized, "total": total if unrealized is not None else None}
