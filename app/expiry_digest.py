"""Weekly digest of open option positions expiring within the current
calendar week. Unlike the event-triggered scanners (screener.py's squeeze
hits, insiders.py, etc.), which only alert on something new, this is a
scheduled check-in the user asked for explicitly -- it fires every Monday
via main.py's cron job regardless of whether anything's actually
expiring, same as any other standing weekly routine would.
"""

import sqlite3
from datetime import date, timedelta

from . import gex, notify


def _week_bounds(today: date) -> tuple[date, date]:
    monday = today - timedelta(days=today.weekday())
    return monday, monday + timedelta(days=6)


def expiring_this_week(conn: sqlite3.Connection, today: date | None = None) -> list[dict]:
    """Open option legs whose expiry falls within the current Mon-Sun
    calendar week (inclusive), sorted by expiry then underlying. Each
    item is the parsed OCC detail (underlying/expiry/type/strike, see
    gex.parse_option_details) plus the trade row itself."""
    today = today or date.today()
    monday, sunday = _week_bounds(today)

    rows = conn.execute("SELECT * FROM trades WHERE status = 'open' AND asset_class = 'option'").fetchall()
    hits = []
    for t in rows:
        detail = gex.parse_option_details(t["symbol"])
        if detail is None:
            continue
        expiry = date.fromisoformat(detail["expiry"])
        if monday <= expiry <= sunday:
            hits.append({"trade": t, "expiry_date": expiry, **detail})
    hits.sort(key=lambda h: (h["expiry_date"], h["underlying"]))
    return hits


def send_weekly_digest(conn: sqlite3.Connection, today: date | None = None) -> None:
    today = today or date.today()
    monday, sunday = _week_bounds(today)
    hits = expiring_this_week(conn, today)

    title = f"Options expiring this week ({monday.isoformat()} to {sunday.isoformat()})"
    if not hits:
        body = "Nothing expiring this week."
    else:
        lines = []
        for h in hits:
            t = h["trade"]
            dte = (h["expiry_date"] - today).days
            cp = "C" if h["type"] == "call" else "P"
            lines.append(
                f"{h['underlying']} {h['strike']:g}{cp} {t['side']} x{t['quantity']:g} -- "
                f"{h['expiry_date'].isoformat()} ({dte}d), group: {t['strategy_group'] or 'ungrouped'}"
            )
        body = "\n".join(lines)

    notify.create_alert(conn, "expiry", None, title, body, severity="watch")
