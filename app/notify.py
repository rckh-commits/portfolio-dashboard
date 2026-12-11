"""Single choke point every scanner writes alerts through: dedup via the
alerts table's UNIQUE constraint, and a push to Telegram for anything
material (severity != 'info'). Mirrors screener.py's role as the only
writer of screener_hits.
"""

import logging
import os
import sqlite3

import httpx

logger = logging.getLogger(__name__)


def send_telegram(text: str) -> bool:
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not (token and chat_id):
        logger.warning("Telegram not configured (TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID missing) -- alert not pushed")
        return False
    # Telegram rejects anything over 4096 characters outright, which would
    # leave an alert saved on the Alerts page but never pushed.
    if len(text) > 4000:
        text = text[:3950].rstrip() + "\n...(truncated -- full text on the Alerts page)"
    try:
        resp = httpx.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text, "parse_mode": "Markdown"},
            timeout=10,
        )
        if resp.status_code != 200:
            logger.warning("Telegram send failed: %s %s", resp.status_code, resp.text)
            return False
        return True
    except Exception as exc:  # noqa: BLE001 - never let a notify failure break a scanner
        logger.warning("Telegram send failed: %s", exc)
        return False


def create_alert(
    conn: sqlite3.Connection,
    category: str,
    symbol: str | None,
    title: str,
    body: str | None = None,
    severity: str = "info",
    source_url: str | None = None,
) -> int | None:
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO alerts (category, symbol, title, body, severity, source_url)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (category, symbol, title, body, severity, source_url),
    )
    conn.commit()
    if cur.rowcount == 0:
        return None  # deduped -- already alerted on this exact event

    alert_id = cur.lastrowid
    if severity != "info":
        header = f"*[{severity.upper()}] {category}*" + (f" · {symbol}" if symbol else "")
        text = f"{header}\n{title}" + (f"\n\n{body}" if body else "")
        if send_telegram(text):
            conn.execute("UPDATE alerts SET sent_at = datetime('now') WHERE id = ?", (alert_id,))
            conn.commit()
    return alert_id


def list_alerts(conn: sqlite3.Connection, limit: int = 200) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM alerts ORDER BY created_at DESC LIMIT ?", (limit,)
    ).fetchall()
