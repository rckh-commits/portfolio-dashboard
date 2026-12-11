"""Congressional trading scanner (STOCK Act Periodic Transaction Reports),
via Financial Modeling Prep's free-tier senate-latest/house-latest feeds.

Confirmed live and genuinely current (disclosure dates within days of
today) -- unlike every free alternative investigated earlier (Senate Stock
Watcher and House Stock Watcher are both dead; CongressInvests, a hobbyist
API, was confirmed 3+ months stale). The free tier only allows page=0 (the
~100 most recent disclosures per chamber, no date-range or ticker
filtering, no deeper pagination -- confirmed live) rather than a complete
day-by-day index like SEC's Form 4 feed. That's fine for a *daily* scan:
re-fetching the same "latest 100" window each day and deduping on the
source disclosure link only ever picks up what's genuinely new.

Amounts are disclosed as ranges under the STOCK Act ("$1,001 - $15,000"),
not exact dollars like Form 4 -- amount_mid (the range midpoint) is what
materiality and cluster detection are judged on.
"""

import os
import re
import sqlite3
from datetime import date, timedelta

import httpx

from . import notify

FMP_BASE = "https://financialmodelingprep.com/stable"

CLUSTER_LOOKBACK_DAYS = 30
CLUSTER_MIN_MEMBERS = 2
MATERIAL_TYPES = {"Purchase", "Sale"}  # skip "Exchange" -- not a clean buy/sell signal

_AMOUNT_RE = re.compile(r"\$([\d,]+)\s*-\s*\$([\d,]+)")


class CongressScannerError(Exception):
    pass


def _parse_amount(amount_str: str) -> tuple[float, float]:
    m = _AMOUNT_RE.search(amount_str or "")
    if not m:
        return 0.0, 0.0
    return float(m.group(1).replace(",", "")), float(m.group(2).replace(",", ""))


def fetch_latest(chamber: str) -> list[dict]:
    api_key = os.environ.get("FMP_API_KEY")
    if not api_key:
        raise CongressScannerError("FMP_API_KEY not configured")
    endpoint = "senate-latest" if chamber == "senate" else "house-latest"
    resp = httpx.get(f"{FMP_BASE}/{endpoint}", params={"page": 0, "apikey": api_key}, timeout=20)
    resp.raise_for_status()
    data = resp.json()
    if isinstance(data, dict):  # error responses come back as a dict, not a list
        raise CongressScannerError(str(data))
    return data


def is_material(amount_mid: float, txn_type: str) -> bool:
    if txn_type not in MATERIAL_TYPES:
        return False
    min_value = float(os.environ.get("CONGRESS_MIN_VALUE_USD", "50000"))
    return amount_mid >= min_value


def ingest(conn: sqlite3.Connection) -> dict:
    """Pulls the latest ~100 disclosures from each chamber and stores every
    material one for cluster detection."""
    scanned = 0
    material = 0
    errors = []
    for chamber in ("senate", "house"):
        try:
            rows = fetch_latest(chamber)
        except Exception as exc:  # noqa: BLE001 - one chamber's failure shouldn't stop the other
            errors.append(f"{chamber}: {exc}")
            continue

        for r in rows:
            scanned += 1
            low, high = _parse_amount(r.get("amount", ""))
            mid = (low + high) / 2
            txn_type = r.get("type") or ""
            if not is_material(mid, txn_type):
                continue

            member_name = f"{r.get('firstName', '')} {r.get('lastName', '')}".strip()
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO congress_transactions
                    (chamber, member_name, state_or_district, owner, ticker, asset_description, type,
                     amount_low, amount_high, amount_mid, transaction_date, disclosure_date, source_url)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    chamber, member_name, r.get("district") or "", r.get("owner") or "", r.get("symbol") or "",
                    r.get("assetDescription") or "", txn_type, low, high, mid,
                    r.get("transactionDate") or "", r.get("disclosureDate") or "", r.get("link") or "",
                ),
            )
            if cur.rowcount:
                material += 1
    conn.commit()
    return {"disclosures_scanned": scanned, "material_transactions": material, "errors": errors}


def scan_ticker(conn: sqlite3.Connection, symbol: str) -> dict:
    """On-demand check for ONE ticker. FMP's free tier only exposes each
    chamber's latest ~100 disclosures (confirmed live -- page=1 returns a
    402), with no per-ticker or date-range history endpoint, so this can't
    reach further back than that rolling window -- it just re-pulls the
    current window right now instead of waiting for the 7:20am ET
    scheduled run, and reports how many of what it found are new for this
    ticker specifically."""
    ticker = symbol.split(".", 1)[1] if "." in symbol else symbol
    before = conn.execute(
        "SELECT COUNT(*) AS c FROM congress_transactions WHERE ticker = ?", (ticker,)
    ).fetchone()["c"]
    ingest_result = ingest(conn)
    after = conn.execute(
        "SELECT COUNT(*) AS c FROM congress_transactions WHERE ticker = ?", (ticker,)
    ).fetchone()["c"]
    return {**ingest_result, "new_for_ticker": after - before}


def detect_clusters(conn: sqlite3.Connection, lookback_days: int = CLUSTER_LOOKBACK_DAYS) -> list[dict]:
    """Tickers where 2+ DISTINCT members of Congress (either chamber)
    bought or sold within the lookback window."""
    cutoff = (date.today() - timedelta(days=lookback_days)).isoformat()
    rows = conn.execute(
        """
        SELECT ticker,
               CASE WHEN type = 'Purchase' THEN 'buy' ELSE 'sell' END AS direction,
               COUNT(DISTINCT member_name) AS members,
               SUM(amount_mid) AS total_value,
               GROUP_CONCAT(DISTINCT member_name) AS names
        FROM congress_transactions
        WHERE disclosure_date >= ? AND type IN ('Purchase', 'Sale') AND ticker != ''
        GROUP BY ticker, direction
        HAVING members >= ?
        ORDER BY members DESC, total_value DESC
        """,
        (cutoff, CLUSTER_MIN_MEMBERS),
    ).fetchall()
    return [dict(r) for r in rows]


def _generate_cluster_suggestion(cluster: dict) -> str | None:
    """A short, educational note -- framed as context to weigh alongside
    the user's own research, not a buy/sell instruction (personalized
    investment advice is out of scope for this app)."""
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        return None
    model = os.environ.get("GEMINI_MODEL", "gemini-3.6-flash")
    verb = "bought" if cluster["direction"] == "buy" else "sold"
    prompt = (
        f"{cluster['members']} different members of the US Congress have {verb} shares of {cluster['ticker']} "
        f"within the last {CLUSTER_LOOKBACK_DAYS} days (disclosed under the STOCK Act), totaling roughly "
        f"${cluster['total_value']:,.0f}. Members involved: {cluster['names']}.\n\n"
        "In 2-3 sentences: explain what a cluster like this typically suggests (or doesn't -- committee "
        "assignments and timing can matter more than the trade itself), and one concrete, non-prescriptive "
        "way a retail investor could use this as one input alongside their own research. Do not tell them "
        "to buy or sell."
    )
    try:
        resp = httpx.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            headers={"x-goog-api-key": api_key, "content-type": "application/json"},
            json={
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"thinkingConfig": {"thinkingLevel": "low"}},
            },
            timeout=30,
        )
        if resp.status_code != 200:
            return None
        candidates = resp.json().get("candidates") or []
        if not candidates:
            return None
        parts = candidates[0].get("content", {}).get("parts", [])
        return "".join(p.get("text", "") for p in parts).strip() or None
    except Exception:  # noqa: BLE001 - the cluster alert still fires without a blurb
        return None


def scan(conn: sqlite3.Connection) -> dict:
    """Full daily routine: ingest the latest disclosures from both
    chambers, then check for clusters and raise one alert per cluster."""
    ingest_result = ingest(conn)

    alerts_raised = 0
    for cluster in detect_clusters(conn):
        verb = "buying" if cluster["direction"] == "buy" else "selling"
        title = f"Congress cluster: {cluster['members']} members {verb} {cluster['ticker']} (last {CLUSTER_LOOKBACK_DAYS}d)"
        body = f"Members: {cluster['names']}. Combined value: ~${cluster['total_value']:,.0f} (disclosed range midpoints)."
        suggestion = _generate_cluster_suggestion(cluster)
        if suggestion:
            body += f"\n\n{suggestion}"
        alert_id = notify.create_alert(
            conn, "politician", f"US.{cluster['ticker']}" if cluster["ticker"] else None,
            title, body, severity="watch",
        )
        if alert_id:
            alerts_raised += 1

    return {**ingest_result, "clusters_found": len(detect_clusters(conn)), "cluster_alerts_raised": alerts_raised}
