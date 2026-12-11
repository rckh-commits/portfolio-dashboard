import csv
import sqlite3
from datetime import datetime
from pathlib import Path

BACKUP_DIR = Path(__file__).resolve().parent.parent / "backups"

TRADE_COLUMNS = [
    "id", "asset_class", "symbol", "side", "quantity", "entry_date", "entry_price",
    "stop_price", "target_price", "exit_date", "exit_price", "fees", "status",
    "setup_tag", "mistake_tag", "notes", "r_multiple", "created_at", "updated_at",
]
JOURNAL_COLUMNS = ["id", "trade_id", "entry_date", "prompt_key", "response_text", "created_at"]


def export_csv(conn: sqlite3.Connection) -> dict:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")

    trades_path = BACKUP_DIR / f"trades_{timestamp}.csv"
    journal_path = BACKUP_DIR / f"journal_entries_{timestamp}.csv"

    trades = conn.execute("SELECT * FROM trades ORDER BY id").fetchall()
    with open(trades_path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=TRADE_COLUMNS)
        writer.writeheader()
        for row in trades:
            writer.writerow({col: row[col] for col in TRADE_COLUMNS})

    entries = conn.execute("SELECT * FROM journal_entries ORDER BY id").fetchall()
    with open(journal_path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=JOURNAL_COLUMNS)
        writer.writeheader()
        for row in entries:
            writer.writerow({col: row[col] for col in JOURNAL_COLUMNS})

    return {"trades_file": str(trades_path), "journal_file": str(journal_path)}


def import_trades_csv(conn: sqlite3.Connection, file_path: str, replace: bool = False) -> int:
    if replace:
        conn.execute("DELETE FROM trades")

    count = 0
    with open(file_path, newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            values = {col: (row.get(col) or None) for col in TRADE_COLUMNS}
            conn.execute(
                f"""
                INSERT INTO trades ({", ".join(TRADE_COLUMNS)})
                VALUES ({", ".join("?" for _ in TRADE_COLUMNS)})
                ON CONFLICT(id) DO UPDATE SET
                {", ".join(f"{c} = excluded.{c}" for c in TRADE_COLUMNS if c != "id")}
                """,
                [values[col] for col in TRADE_COLUMNS],
            )
            count += 1
    conn.commit()
    return count


def import_journal_csv(conn: sqlite3.Connection, file_path: str, replace: bool = False) -> int:
    if replace:
        conn.execute("DELETE FROM journal_entries")

    count = 0
    with open(file_path, newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            values = {col: (row.get(col) or None) for col in JOURNAL_COLUMNS}
            conn.execute(
                f"""
                INSERT INTO journal_entries ({", ".join(JOURNAL_COLUMNS)})
                VALUES ({", ".join("?" for _ in JOURNAL_COLUMNS)})
                ON CONFLICT(id) DO UPDATE SET
                {", ".join(f"{c} = excluded.{c}" for c in JOURNAL_COLUMNS if c != "id")}
                """,
                [values[col] for col in JOURNAL_COLUMNS],
            )
            count += 1
    conn.commit()
    return count
