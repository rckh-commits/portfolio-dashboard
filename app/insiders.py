"""SEC Form 4 (insider trading) scanner -- whole market, not just held
tickers. Reuses filings.py's EDGAR client (headers, base URL) -- same free,
no-key official source.

Pulls every Form 4 filed on a given day from EDGAR's daily index (a
complete record of that day's filings, confirmed live at ~2,000 Form 4s/day
market-wide -- far too many to check one ticker at a time). Each filing's
complete-submission .txt file already has the Form 4 XML embedded inline
(confirmed live), so one request per filing gets everything needed --
no separate index.json + raw-XML round trip.

Material transactions are stored in insider_transactions (not just
raised as one-off alerts) so cluster detection can look for a pattern --
several DIFFERENT insiders at the same company buying or selling within a
rolling window -- which is a meaningfully stronger signal than any single
transaction on its own.
"""

import os
import re
import time
import sqlite3
import xml.etree.ElementTree as ET
from datetime import date, timedelta

import httpx

from . import filings, notify

# Open-market buy ('P') or sell ('S') only -- excludes routine transactions
# that don't reflect a discretionary trading decision: 'M' (option
# exercise), 'A' (award/grant), 'G' (gift), 'F' (tax withholding), etc.
MATERIAL_CODES = {"P", "S"}

CLUSTER_LOOKBACK_DAYS = 30
CLUSTER_MIN_INSIDERS = 2  # distinct insiders on the same side to count as a cluster

_DAILY_INDEX_LINE_RE = re.compile(r"^(\S+(?:/A)?)\s+(.*?)\s+(\d+)\s+(\d{8})\s+(\S+)\s*$")


def _text(el: ET.Element | None, path: str) -> str | None:
    if el is None:
        return None
    found = el.find(path)
    return found.text.strip() if found is not None and found.text else None


def parse_form4_xml(xml_text: str) -> list[dict]:
    """Extracts each non-derivative (direct stock) transaction. Derivative
    transactions (option grants, RSU vesting, etc.) are skipped -- those
    are compensation events, not a discretionary buy/sell signal."""
    root = ET.fromstring(xml_text)

    issuer = root.find("issuer")
    ticker = _text(issuer, "issuerTradingSymbol")

    owner = root.find("reportingOwner")
    owner_name = _text(owner, "reportingOwnerId/rptOwnerName")
    relationship = owner.find("reportingOwnerRelationship") if owner is not None else None
    is_officer = _text(relationship, "isOfficer") == "true"
    is_director = _text(relationship, "isDirector") == "true"
    officer_title = _text(relationship, "officerTitle")

    transactions = []
    for txn in root.findall("nonDerivativeTable/nonDerivativeTransaction"):
        code = _text(txn, "transactionCoding/transactionCode")
        shares_str = _text(txn, "transactionAmounts/transactionShares/value")
        price_str = _text(txn, "transactionAmounts/transactionPricePerShare/value")
        txn_date = _text(txn, "transactionDate/value")
        if not (code and shares_str and txn_date):
            continue
        transactions.append(
            {
                "ticker": ticker,
                "owner_name": owner_name,
                "is_officer": is_officer,
                "is_director": is_director,
                "officer_title": officer_title,
                "transaction_code": code,
                "shares": float(shares_str),
                "price": float(price_str) if price_str else None,
                "transaction_date": txn_date,
            }
        )
    return transactions


def is_material(txn: dict) -> bool:
    if txn["transaction_code"] not in MATERIAL_CODES:
        return False
    min_value = float(os.environ.get("INSIDER_MIN_VALUE_USD", "100000"))
    value = (txn["price"] or 0) * txn["shares"]
    return value >= min_value or txn["is_officer"] or txn["is_director"]


def _daily_index_url(day: date) -> str:
    quarter = (day.month - 1) // 3 + 1
    return f"{filings.SEC_BASE}/Archives/edgar/daily-index/{day.year}/QTR{quarter}/form.{day.strftime('%Y%m%d')}.idx"


def fetch_daily_form4_index(day: date) -> list[dict]:
    """Every Form 4 (and 4/A amendment) filed on a given date, market-wide
    -- from EDGAR's daily index, a complete record of that day's filings,
    not scoped to any particular ticker. Returns [] on a day with no
    filings (weekend/holiday -- the index file itself 404s)."""
    resp = httpx.get(_daily_index_url(day), headers=filings._headers(), timeout=30)
    if resp.status_code == 404:
        return []
    resp.raise_for_status()
    lines = resp.text.splitlines()
    try:
        data_start = next(i for i, ln in enumerate(lines) if ln.startswith("---")) + 1
    except StopIteration:
        return []

    out = []
    for line in lines[data_start:]:
        m = _DAILY_INDEX_LINE_RE.match(line)
        if not m:
            continue
        form_type, company_name, cik, date_filed, file_path = m.groups()
        if form_type not in ("4", "4/A"):
            continue
        out.append({"company_name": company_name.strip(), "cik": cik, "date_filed": date_filed, "file_path": file_path})
    return out


def _fetch_and_parse_submission(file_path: str) -> list[dict]:
    """One request per filing: the complete-submission .txt file already
    has the Form 4 XML embedded inline (confirmed live), avoiding a second
    request to index.json and a third to the raw XML. Just slices out the
    <ownershipDocument>...</ownershipDocument> fragment before handing it
    to the same parser used everywhere else."""
    url = f"{filings.SEC_BASE}/Archives/{file_path}"
    resp = httpx.get(url, headers=filings._headers(), timeout=20)
    resp.raise_for_status()
    text = resp.text
    start = text.find("<ownershipDocument>")
    end = text.find("</ownershipDocument>")
    if start == -1 or end == -1:
        return []
    return parse_form4_xml(text[start : end + len("</ownershipDocument>")])


def _most_recent_available_index(max_lookback: int = 5) -> tuple[date, list[dict]]:
    """Walks backward from yesterday (not today -- confirmed live that
    today's index 403s until SEC finishes end-of-day processing, so even a
    7:15am ET scheduled run needs the prior day's completed index) until it
    finds one that actually has entries -- handles weekends/holidays and an
    unusually late publish without hardcoding a fixed offset."""
    day = date.today() - timedelta(days=1)
    for _ in range(max_lookback):
        entries = fetch_daily_form4_index(day)
        if entries:
            return day, entries
        day -= timedelta(days=1)
    return day, []


def ingest_market_wide(conn: sqlite3.Connection, day: date | None = None, max_filings: int | None = None) -> dict:
    """Pulls every Form 4 filed on `day` across the entire market and
    stores every material transaction for cluster detection -- not scoped
    to held tickers. day=None (the normal case) uses the most recent
    trading day with a published index, per _most_recent_available_index.
    This is a genuinely large daily volume (~2,000 filings/day
    market-wide, confirmed live), so it's meant to run as an unattended
    background job, not something to wait on synchronously. max_filings
    caps it for a quick manual/test run."""
    if day is None:
        day, todays_filings = _most_recent_available_index()
    else:
        todays_filings = fetch_daily_form4_index(day)
    if max_filings:
        todays_filings = todays_filings[:max_filings]

    scanned = 0
    material = 0
    errors = []
    for f in todays_filings:
        try:
            transactions = _fetch_and_parse_submission(f["file_path"])
        except Exception as exc:  # noqa: BLE001 - one bad filing shouldn't stop the run
            errors.append(f"{f['company_name']}: {exc}")
            continue
        finally:
            # SEC's fair-access policy caps at 10 req/sec -- a ~2,000-filing
            # unattended run with no pacing could blow well past that if
            # each request round-trips faster than 100ms. This keeps it
            # comfortably under (~6-7 req/sec) regardless of network speed.
            time.sleep(0.15)
        scanned += 1

        accession = f["file_path"].rsplit("/", 1)[-1][: -len(".txt")]
        for txn in transactions:
            if not is_material(txn):
                continue
            value = (txn["price"] or 0) * txn["shares"]
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO insider_transactions
                    (accession, cik, ticker, company_name, owner_name, is_officer, is_director,
                     officer_title, transaction_code, shares, price, value, transaction_date, filed_date)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    accession, f["cik"], txn["ticker"] or f["company_name"], f["company_name"], txn["owner_name"],
                    int(txn["is_officer"]), int(txn["is_director"]), txn["officer_title"], txn["transaction_code"],
                    txn["shares"], txn["price"], value, txn["transaction_date"], day.isoformat(),
                ),
            )
            if cur.rowcount:
                material += 1
    conn.commit()
    return {"day": day.isoformat(), "filings_scanned": scanned, "material_transactions": material, "errors": errors}


def detect_clusters(conn: sqlite3.Connection, lookback_days: int = CLUSTER_LOOKBACK_DAYS) -> list[dict]:
    """Tickers where 2+ DISTINCT insiders bought (or sold) within the
    lookback window -- a meaningfully stronger signal than any single
    transaction, since it reflects more than one person's decision.
    is_material() lets a tiny transaction in (any officer/director trade
    counts, regardless of size), which is fine for the underlying
    transaction log but too weak a bar for a "material and prominent"
    cluster alert -- so this also requires the cluster's COMBINED value to
    clear its own threshold, on top of the insider-count requirement."""
    cutoff = (date.today() - timedelta(days=lookback_days)).isoformat()
    min_total_value = float(os.environ.get("CLUSTER_MIN_TOTAL_VALUE_USD", "100000"))
    rows = conn.execute(
        """
        SELECT ticker, company_name,
               CASE WHEN transaction_code = 'P' THEN 'buy' ELSE 'sell' END AS direction,
               COUNT(DISTINCT owner_name) AS insiders,
               SUM(value) AS total_value,
               GROUP_CONCAT(DISTINCT owner_name) AS owners
        FROM insider_transactions
        WHERE filed_date >= ? AND transaction_code IN ('P','S')
          -- Filers with no listed ticker (private-credit funds, feeder
          -- vehicles) report issuerTradingSymbol as "NONE"/"N/A", or fall
          -- back to company_name at ingest -- grouping on that lumps
          -- unrelated, untradable issuers into one fake "stock" (real
          -- false alert: 25 "insiders" buying "NONE", actually 21 different
          -- funds' seed capital).
          AND ticker IS NOT NULL AND UPPER(TRIM(ticker)) NOT IN ('NONE', 'N/A', 'NA', '')
          AND ticker != company_name
        GROUP BY ticker, direction
        HAVING insiders >= ? AND total_value >= ?
        ORDER BY insiders DESC, total_value DESC
        """,
        (cutoff, CLUSTER_MIN_INSIDERS, min_total_value),
    ).fetchall()
    return [dict(r) for r in rows]


MAX_VERIFY_FILINGS = int(os.environ.get("INSIDER_VERIFY_MAX_FILINGS", "12"))
_PLAN_10B5_RE = re.compile(r"10b5-?1", re.IGNORECASE)
# Language insiders use when a reported "sale" is really tax withholding on
# vested RSUs (sell-to-cover, or shares withheld by the issuer) -- coded S on
# the form, but not a discretionary decision to sell.
_TAX_COVER_RE = re.compile(
    r"tax withhold|withholding (tax|obligation)|to cover (the )?(tax|withholding)|sell[- ]to[- ]cover|"
    r"withheld (upon|to cover|for)|tax (obligation|liabilit)",
    re.IGNORECASE,
)


def parse_form4_details(xml_text: str) -> dict:
    """Everything the filing itself says that the stored insider_transactions
    row doesn't: whether the trade was made under a Rule 10b5-1 plan (the
    form's checkbox, or plan language in the footnotes/remarks for filings
    that predate it), holdings after each trade, direct vs. indirect
    ownership, and whether the sale was an option exercise-and-sell.
    Separate from parse_form4_xml on purpose -- that one runs ~2,000 times
    a day on the hot ingest path and only needs the trade itself."""
    root = ET.fromstring(xml_text)
    issuer = root.find("issuer")
    notes = " ".join(
        (el.text or "") for el in list(root.findall("footnotes/footnote")) + list(root.findall("remarks"))
    )
    checkbox = (_text(root, "aff10b5One") or "").lower() in ("true", "1")
    footnote_text = {fn.get("id"): " ".join((fn.text or "").split()) for fn in root.findall("footnotes/footnote")}
    remarks = " ".join((root.findtext("remarks") or "").split())
    txns = []
    for t in root.findall("nonDerivativeTable/nonDerivativeTransaction"):
        # Footnotes cited by THIS transaction, plus the filing-wide remarks --
        # not every footnote in the filing, which may describe a different line.
        own_notes = " ".join(footnote_text.get(fn.get("id"), "") for fn in t.iter("footnoteId")) + " " + remarks
        shares, price = _text(t, "transactionAmounts/transactionShares/value"), _text(t, "transactionAmounts/transactionPricePerShare/value")
        owned = _text(t, "postTransactionAmounts/sharesOwnedFollowingTransaction/value")
        txns.append(
            {
                "code": _text(t, "transactionCoding/transactionCode"),
                "shares": float(shares) if shares else None,
                "price": float(price) if price else None,
                "date": _text(t, "transactionDate/value"),
                "owned_after": float(owned) if owned else None,
                "nature": _text(t, "ownershipNature/directOrIndirectOwnership/value") or "D",
                "tax_cover": bool(_TAX_COVER_RE.search(own_notes)),
            }
        )
    exercise_dates = {
        _text(t, "transactionDate/value")
        for t in root.findall("derivativeTable/derivativeTransaction")
        if _text(t, "transactionCoding/transactionCode") in ("M", "X", "C")
    }
    return {
        "form_type": _text(root, "documentType"),
        "issuer_ticker": _text(issuer, "issuerTradingSymbol"),
        "issuer_name": _text(issuer, "issuerName"),
        "owner_name": _text(root.find("reportingOwner"), "reportingOwnerId/rptOwnerName"),
        "plan_10b5_1": checkbox or bool(_PLAN_10B5_RE.search(notes)),
        "plan_source": "checkbox" if checkbox else ("text" if _PLAN_10B5_RE.search(notes) else None),
        "exercise_dates": exercise_dates,
        "transactions": txns,
    }


def _fetch_form4_source(cik: str, accession: str) -> str | None:
    url = filings._document_url(cik, accession, f"{accession}.txt")
    try:
        resp = httpx.get(url, headers=filings._headers(), timeout=20, follow_redirects=True)
        resp.raise_for_status()
    except Exception:  # noqa: BLE001 - reported as "unavailable", not a crash
        return None
    finally:
        time.sleep(0.15)  # same SEC fair-access pacing as the ingest scan
    text = resp.text
    start, end = text.find("<ownershipDocument>"), text.find("</ownershipDocument>")
    return text[start : end + len("</ownershipDocument>")] if start != -1 and end != -1 else None


def verify_cluster(conn: sqlite3.Connection, cluster: dict, lookback_days: int = CLUSTER_LOOKBACK_DAYS) -> dict:
    """Re-reads every Form 4 behind a cluster straight from EDGAR and checks
    it against what was stored -- the stored rows come from a bulk daily
    scan, so this confirms the cluster is real (the filing exists, names
    this issuer, and shows the same insider, code, shares, price and date)
    and pulls the context the scan doesn't keep: 10b5-1 plan, exercise-and-
    sell, how much of their holdings it was, direct vs. indirect.
    Returns {"verdict", "confirmed", "checked", "skipped", "filings": [...]}
    -- never raises; a filing that can't be fetched is reported as such."""
    cutoff = (date.today() - timedelta(days=lookback_days)).isoformat()
    code = "P" if cluster["direction"] == "buy" else "S"
    rows = conn.execute(
        "SELECT * FROM insider_transactions WHERE ticker = ? AND filed_date >= ? AND transaction_code = ? ORDER BY value DESC",
        (cluster["ticker"], cutoff, code),
    ).fetchall()
    by_filing: dict[str, list] = {}
    for r in rows:
        by_filing.setdefault(r["accession"], []).append(r)

    accessions = list(by_filing)[:MAX_VERIFY_FILINGS]
    out = []
    for acc in accessions:
        stored = by_filing[acc]
        role = stored[0]["officer_title"] or ("director" if stored[0]["is_director"] else None)
        entry = {"accession": acc, "owner": stored[0]["owner_name"], "title": role, "issues": [], "status": "confirmed"}
        xml_text = _fetch_form4_source(stored[0]["cik"], acc)
        if not xml_text:
            entry.update(status="unavailable", issues=["couldn't retrieve the filing from EDGAR"])
            out.append(entry)
            continue
        try:
            d = parse_form4_details(xml_text)
        except Exception as exc:  # noqa: BLE001
            entry.update(status="unavailable", issues=[f"couldn't parse the filing ({exc})"])
            out.append(entry)
            continue

        if (d["issuer_ticker"] or "").upper() != str(cluster["ticker"]).upper():
            entry["issues"].append(f"filing's issuer symbol is {d['issuer_ticker']!r}, not {cluster['ticker']}")
        if (d["form_type"] or "").upper().startswith("4/A"):
            entry["issues"].append("this is an amendment (4/A) -- check whether it replaces an earlier filing")

        matched = []
        for row in stored:
            hit = next(
                (
                    t for t in d["transactions"]
                    if t["code"] == row["transaction_code"] and t["date"] == row["transaction_date"]
                    and t["shares"] is not None and abs(t["shares"] - row["shares"]) < 1e-6
                    and (row["price"] is None or (t["price"] is not None and abs(t["price"] - row["price"]) < 1e-4))
                ),
                None,
            )
            if hit:
                matched.append(hit)
            else:
                entry["issues"].append(f"{row['transaction_code']} {row['shares']:,.0f} sh on {row['transaction_date']} isn't in the filing as stored")
        if entry["issues"] and any("isn't in the filing" in i or "issuer symbol" in i for i in entry["issues"]):
            entry["status"] = "mismatch"

        total_shares = sum(t["shares"] for t in matched)
        entry.update(
            total_shares=total_shares,
            value=sum(r["value"] for r in stored),
            avg_price=(sum(t["shares"] * (t["price"] or 0) for t in matched) / total_shares) if total_shares else None,
            date=stored[0]["transaction_date"],
            plan_10b5_1=d["plan_10b5_1"],
            exercise_and_sell=bool(d["exercise_dates"] & {t["date"] for t in matched}),
            indirect=any(t["nature"] == "I" for t in matched),
            tax_cover=bool(matched) and all(t["tax_cover"] for t in matched),
            issuer_name=d["issuer_name"],
        )
        entry["discretionary"] = not entry["plan_10b5_1"] and not entry["tax_cover"]
        # Share of holdings: sells compare against holdings BEFORE the sale
        # (after + sold); buys against holdings after (a position that
        # started at zero reads as "new position"). Last matching trade of
        # the filing's own running tally is the final holding.
        if matched and matched[-1]["owned_after"] is not None:
            after = matched[-1]["owned_after"]
            if code == "S":
                entry["pct_of_holdings"] = total_shares / (after + total_shares) * 100 if (after + total_shares) else None
            elif after > total_shares:
                entry["pct_of_holdings"] = total_shares / (after - total_shares) * 100
            else:
                entry["new_position"] = True
        out.append(entry)

    confirmed = sum(1 for e in out if e["status"] == "confirmed")
    checked = len(out)
    if checked == 0:
        verdict = "NOT VERIFIED"
    elif confirmed == checked:
        verdict = "CONFIRMED"
    elif confirmed == 0:
        verdict = "NOT CONFIRMED"
    else:
        verdict = "PARTIALLY CONFIRMED"
    issuer_name = next((e["issuer_name"] for e in out if e.get("issuer_name")), None)
    return {
        "verdict": verdict, "confirmed": confirmed, "checked": checked,
        "skipped": max(len(by_filing) - len(accessions), 0), "filings": out, "issuer_name": issuer_name,
    }


def _trade_value(e: dict) -> float:
    return (e.get("total_shares") or 0) * (e.get("avg_price") or 0)


def _by_owner(entries: list[dict]) -> list[dict]:
    """Collapses several filings by the same insider into one line's worth of
    numbers (one person often files a Form 4 per sale day)."""
    out: dict[str, dict] = {}
    for e in entries:
        o = out.setdefault(
            e["owner"], {"owner": e["owner"], "role": e.get("title"), "shares": 0.0, "value": 0.0, "pct": None, "dates": set(), "flags": set()}
        )
        o["shares"] += e.get("total_shares") or 0
        o["value"] += _trade_value(e)
        o["dates"].add(e.get("date"))
        if e.get("pct_of_holdings") is not None:
            o["pct"] = max(o["pct"] or 0, e["pct_of_holdings"])
        if e.get("new_position"):
            o["flags"].add("new position")
        if e.get("exercise_and_sell"):
            o["flags"].add("same-day option exercise")
        if e.get("indirect"):
            o["flags"].add("held indirectly")
        if e.get("plan_10b5_1") and not e.get("tax_cover"):
            o["flags"].add("10b5-1 plan")
    return sorted(out.values(), key=lambda o: -o["value"])


def _owner_line(o: dict, verb: str, with_flags: bool = True) -> str:
    who = o["owner"] + (f" ({o['role']})" if o["role"] else "")
    when = f"{len(o['dates'])} dates" if len(o["dates"]) > 1 else next(iter(o["dates"]))
    bits = [f"{verb} {o['shares']:,.0f} sh = ${o['value']:,.0f} ({when})"]
    if o["pct"] is not None:
        bits.append(f"{o['pct']:.0f}% of holdings")
    if with_flags:
        bits.extend(sorted(o["flags"]))
    return f" - {who}: " + ", ".join(bits)


def format_filing_check(check: dict, direction: str) -> str:
    """The alert's summary of what the SEC filings actually say: verdict, a
    plan / tax-withholding / discretionary breakdown, then only the trades
    that matter -- not one line per filing."""
    verb = "bought" if direction == "buy" else "sold"
    good = [e for e in check["filings"] if e["status"] != "unavailable"]
    head = f"Filing check (Form 4s re-read from SEC EDGAR): {check['verdict']} - {check['confirmed']} of {check['checked']} match"
    if check["skipped"]:
        head += f", {check['skipped']} more not re-read"
    lines = [head + "."]
    if not good:
        return "\n".join(lines)

    tax = [e for e in good if e.get("tax_cover")]
    planned = [e for e in good if e.get("plan_10b5_1") and not e.get("tax_cover")]
    disc = [e for e in good if e.get("discretionary")]
    total = sum(_trade_value(e) for e in good)
    lines.append(
        f"Of {len(good)}: {len(planned)} under a 10b5-1 plan, {len(tax)} tax-withholding sell-to-cover, "
        f"{len(disc)} discretionary (no plan, not tax-related) = ${sum(_trade_value(e) for e in disc):,.0f} of ${total:,.0f}."
    )

    if disc:
        lines.append(f"Discretionary ({verb} with no plan and no tax reason):")
        top = _by_owner(disc)
        lines.extend(_owner_line(o, verb) for o in top[:4])
        if len(top) > 4:
            lines.append(f" - ...and {len(top) - 4} more")
    else:
        lines.append("No discretionary trades: all of it was prearranged or tax-related.")

    shown = {o["owner"] for o in _by_owner(disc)[:4]}
    big_planned = [o for o in _by_owner([e for e in good if not e.get("discretionary")]) if (o["pct"] or 0) >= 25 and o["owner"] not in shown]
    if big_planned:
        lines.append("Large vs. their holdings, but prearranged or tax-related:")
        lines.extend(_owner_line(o, verb) for o in big_planned[:3])

    problems = [(e["owner"], i) for e in check["filings"] for i in e["issues"]]
    if problems:
        lines.append("Check: " + "; ".join(f"{who}: {issue}" for who, issue in problems[:3]))
    return "\n".join(lines)


def _generate_cluster_suggestion(cluster: dict) -> str | None:
    """A short, educational note on what an insider cluster might mean and
    one non-prescriptive way to use it -- framed as context to weigh
    alongside the user's own research, not a buy/sell instruction (that
    would cross into personalized investment advice)."""
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        return None
    model = os.environ.get("GEMINI_MODEL", "gemini-3.6-flash")
    verb = "bought" if cluster["direction"] == "buy" else "sold"
    facts = cluster.get("filing_check")
    prompt = (
        f"{cluster['insiders']} different company insiders at {cluster['company_name']} ({cluster['ticker']}) "
        f"have {verb} shares in the open market within the last {CLUSTER_LOOKBACK_DAYS} days, totaling "
        f"roughly ${cluster['total_value']:,.0f}. Owners involved: {cluster['owners']}.\n\n"
        + (
            f"The SEC filings behind this have already been re-read directly. Treat these findings as established "
            f"fact and build on them (e.g. don't suggest checking whether trades were prearranged under a 10b5-1 "
            f"plan if it says so below):\n{facts}\n\n"
            if facts else ""
        )
        + "In 2-3 sentences: explain what a cluster like this typically suggests (or doesn't -- insider selling "
        "is often just diversification or tax planning, not necessarily bearish), and one concrete, "
        "non-prescriptive way a retail investor could use this as one input alongside their own research "
        "(e.g. what to watch for next). Do not tell them to buy or sell."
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


def scan_ticker_history(conn: sqlite3.Connection, symbol: str, count: int = 60) -> dict:
    """On-demand deep insider history for ONE ticker the user is looking up
    ad-hoc -- unlike ingest_market_wide (one day at a time, going forward
    from whenever the daily scan started running), this pulls straight from
    the issuer's own SEC filing history, which includes every Form 4 ever
    filed against it (confirmed live: Apple's issuer CIK submissions list
    is ~59% Form 4s). count caps how many of the most recent ones to fetch
    and parse -- each is one HTTP request, paced same as the whole-market
    scan."""
    bare = filings._bare_ticker(symbol)
    cik = filings.resolve_cik(symbol)
    if not cik:
        return {"error": f"Could not resolve a SEC CIK for {bare} -- not a US-listed filer.", "scanned": 0, "material": 0}

    entries = filings.fetch_recent_filings(cik, forms=("4", "4/A"), count=count)
    scanned = 0
    material = 0
    errors = []
    for e in entries:
        try:
            url = filings._document_url(cik, e["accession"], f"{e['accession']}.txt")
            resp = httpx.get(url, headers=filings._headers(), timeout=20)
            resp.raise_for_status()
            text = resp.text
            start = text.find("<ownershipDocument>")
            end = text.find("</ownershipDocument>")
            transactions = parse_form4_xml(text[start : end + len("</ownershipDocument>")]) if start != -1 and end != -1 else []
        except Exception as exc:  # noqa: BLE001 - one bad filing shouldn't stop the scan
            errors.append(f"{e['accession']}: {exc}")
            continue
        finally:
            time.sleep(0.15)  # same SEC fair-access pacing as the whole-market scan
        scanned += 1

        for txn in transactions:
            if not is_material(txn):
                continue
            value = (txn["price"] or 0) * txn["shares"]
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO insider_transactions
                    (accession, cik, ticker, company_name, owner_name, is_officer, is_director,
                     officer_title, transaction_code, shares, price, value, transaction_date, filed_date)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    e["accession"], cik, txn["ticker"] or bare, None, txn["owner_name"],
                    int(txn["is_officer"]), int(txn["is_director"]), txn["officer_title"], txn["transaction_code"],
                    txn["shares"], txn["price"], value, txn["transaction_date"], e["filing_date"],
                ),
            )
            if cur.rowcount:
                material += 1
    conn.commit()
    return {"scanned": scanned, "material": material, "errors": errors}


def scan(conn: sqlite3.Connection, max_filings: int | None = None) -> dict:
    """Full daily routine: ingest today's market-wide Form 4 filings, then
    check for insider clusters (2+ distinct insiders, same ticker, same
    direction, within CLUSTER_LOOKBACK_DAYS) and raise one alert per
    cluster -- clusters persist across days in insider_transactions, so a
    cluster that's already been alerted on only re-alerts if it grows
    (title embeds the insider count, so the UNIQUE constraint naturally
    lets a 2-insider cluster and the same ticker/direction growing to 3
    alert separately, but not re-alert daily while unchanged)."""
    ingest_result = ingest_market_wide(conn, max_filings=max_filings)

    alerts_raised = 0
    for cluster in detect_clusters(conn):
        verb = "buying" if cluster["direction"] == "buy" else "selling"
        title = f"Insider cluster: {cluster['insiders']} insiders {verb} {cluster['ticker']} (last {CLUSTER_LOOKBACK_DAYS}d)"
        symbol = f"US.{cluster['ticker']}" if cluster["ticker"] else None
        # Clusters persist for CLUSTER_LOOKBACK_DAYS, so most of today's are
        # ones already alerted on -- skip them BEFORE the EDGAR re-read and
        # the Gemini call (both used to run for every cluster, every day,
        # only for create_alert to discard the result as a duplicate).
        if conn.execute("SELECT 1 FROM alerts WHERE category = 'insider' AND symbol IS ? AND title = ?", (symbol, title)).fetchone():
            continue
        body = f"Owners: {cluster['owners']}. Combined value: ~${cluster['total_value']:,.0f}."
        try:
            check = verify_cluster(conn, cluster)
            if check.get("issuer_name"):
                cluster["company_name"] = check["issuer_name"]  # the stored name can be a reporting owner's, not the issuer's
            cluster["filing_check"] = format_filing_check(check, cluster["direction"])
            body += f"\n\n{cluster['filing_check']}"
        except Exception:  # noqa: BLE001 - the alert still fires, just without the filing check
            pass
        suggestion = _generate_cluster_suggestion(cluster)
        if suggestion:
            body += f"\n\n{suggestion}"
        alert_id = notify.create_alert(conn, "insider", symbol, title, body, severity="watch")
        if alert_id:
            alerts_raised += 1

    return {**ingest_result, "clusters_found": len(detect_clusters(conn)), "cluster_alerts_raised": alerts_raised}
