"""SEC EDGAR filing retrieval + LLM synthesis of headwinds/tailwinds and
cross-company/sector implications.

SEC EDGAR is free, official, and requires no API key -- only a descriptive
User-Agent header and staying under its 10 req/sec fair-access limit (we're
nowhere near that: a handful of requests per "Analyze" click).
"""

import os
import re
import sqlite3
import time
from functools import lru_cache

import httpx

SEC_BASE = "https://www.sec.gov"
DATA_BASE = "https://data.sec.gov"


class FilingsError(Exception):
    pass


def _headers() -> dict:
    contact = os.environ.get("SEC_EDGAR_CONTACT_EMAIL", "")
    return {"User-Agent": f"portfolio-dashboard (personal use) {contact}".strip()}


@lru_cache(maxsize=1)
def _ticker_to_cik() -> dict:
    resp = httpx.get(f"{SEC_BASE}/files/company_tickers.json", headers=_headers(), timeout=15)
    resp.raise_for_status()
    data = resp.json()
    return {row["ticker"].upper(): str(row["cik_str"]).zfill(10) for row in data.values()}


def _bare_ticker(symbol: str) -> str:
    # Our symbols are "US.AAPL" / "SG.D05" style; SEC only covers US filers.
    return symbol.split(".", 1)[1] if "." in symbol else symbol


def resolve_cik(symbol: str) -> str | None:
    return _ticker_to_cik().get(_bare_ticker(symbol).upper())


def fetch_recent_filings(cik: str, forms: tuple[str, ...] = ("10-K", "10-Q", "8-K"), count: int = 5) -> list[dict]:
    resp = httpx.get(f"{DATA_BASE}/submissions/CIK{cik}.json", headers=_headers(), timeout=15)
    resp.raise_for_status()
    recent = resp.json()["filings"]["recent"]

    filings = []
    for i, form in enumerate(recent["form"]):
        if form in forms:
            filings.append(
                {
                    "form": form,
                    "accession": recent["accessionNumber"][i],
                    "filing_date": recent["filingDate"][i],
                    "primary_document": recent["primaryDocument"][i],
                }
            )
        if len(filings) >= count:
            break
    return filings


def _document_url(cik: str, accession: str, document: str) -> str:
    accession_nodash = accession.replace("-", "")
    return f"{SEC_BASE}/Archives/edgar/data/{int(cik)}/{accession_nodash}/{document}"


_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def _strip_html(html: str) -> str:
    text = _TAG_RE.sub(" ", html)
    return _WS_RE.sub(" ", text).strip()


def _section_span(text_lower: str, start: int, end_markers: list[str]) -> int:
    end = len(text_lower)
    for marker in end_markers:
        idx = text_lower.find(marker.lower(), start + 100)
        if idx != -1:
            end = min(end, idx)
    return end - start


def _extract_section(text: str, start_markers: list[str], end_markers: list[str], max_chars: int) -> str:
    # 10-Ks/10-Qs repeat "Item 1A." etc. in the table of contents, which is a
    # false match right at the top of the document with almost no content
    # before the next TOC line. The real section is much longer, so try every
    # occurrence of every marker and keep whichever yields the most text.
    lower = text.lower()
    candidates = []
    for marker in start_markers:
        search_from = 0
        while True:
            idx = lower.find(marker.lower(), search_from)
            if idx == -1:
                break
            candidates.append(idx)
            search_from = idx + 1

    if not candidates:
        return ""

    # Prefer the LAST occurrence long enough to plausibly be the real section
    # body (a few hundred chars) rather than a short cross-reference mention
    # -- the table of contents and "see Item 1A" asides are both short and
    # near the top; the actual section is long and, for 10-Qs particularly,
    # tends to appear later (Part II repeats Part I's item numbering).
    MIN_SECTION_CHARS = 500
    substantial = [idx for idx in candidates if _section_span(lower, idx, end_markers) >= MIN_SECTION_CHARS]
    pool = substantial or candidates
    start = max(pool)
    end = start + _section_span(lower, start, end_markers)

    return text[start:end][:max_chars]


def extract_filing_text(cik: str, filing: dict, max_chars: int = 12000) -> str:
    url = _document_url(cik, filing["accession"], filing["primary_document"])
    resp = httpx.get(url, headers=_headers(), timeout=20)
    resp.raise_for_status()
    text = _strip_html(resp.text)

    if filing["form"] in ("10-K", "10-Q"):
        risk_factors = _extract_section(
            text, ["Item 1A.", "Item 1A "], ["Item 1B.", "Item 2."], max_chars // 2
        )
        mdna = _extract_section(
            text, ["Item 7.", "Item 2. Management"], ["Item 7A.", "Item 8."], max_chars // 2
        )
        combined = f"[Risk Factors]\n{risk_factors}\n\n[MD&A]\n{mdna}".strip()
        return combined if len(combined) > 50 else text[:max_chars]

    # 8-K: usually short, take it as-is.
    return text[:max_chars]


def gather_filing_texts(symbol: str, count: int = 4) -> tuple[str, list[dict]]:
    cik = resolve_cik(symbol)
    if not cik:
        raise FilingsError(f"Couldn't resolve a SEC CIK for {symbol} (SEC only covers US filers)")

    filings = fetch_recent_filings(cik, count=count)
    if not filings:
        raise FilingsError(f"No recent 10-K/10-Q/8-K filings found for {symbol}")

    excerpts = []
    used_filings = []
    for filing in filings:
        try:
            text = extract_filing_text(cik, filing)
        except Exception as exc:  # noqa: BLE001 - skip a single bad document, keep the rest
            continue
        if not text:
            continue
        excerpts.append(f"=== {filing['form']} filed {filing['filing_date']} ===\n{text}")
        used_filings.append(
            {**filing, "url": _document_url(cik, filing["accession"], filing["primary_document"])}
        )

    if not excerpts:
        raise FilingsError(f"Couldn't extract usable text from any recent filing for {symbol}")

    return "\n\n".join(excerpts), used_filings


ANALYSIS_PROMPT = """You are helping a retail trader think through a position. Based ONLY on the \
SEC filing excerpts below for {symbol}, write a concise analysis with two sections:

1. **Headwinds & Tailwinds** — the concrete positive and negative factors the company itself \
disclosed (competitive pressure, cost trends, demand signals, litigation, supply constraints, etc).

2. **Cross-Company & Sector Implications** — any named suppliers, customers, competitors, or \
partners mentioned, and what the filing implies for their businesses (e.g. a chip customer's \
capex plans imply demand for their chip supplier).

Be specific and cite which filing (10-K/10-Q/8-K, date) each point comes from. If the filings \
don't support a claim, say so rather than speculating. Keep it under 400 words.

FILING EXCERPTS:
{filings_text}
"""


GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.6-flash")
GEMINI_MAX_INPUT_CHARS = 60000
GEMINI_OVERLOAD_RETRIES = 1
# The free tier's real-world latency is highly variable under load (seen
# anywhere from ~20s to 90s+ for this prompt size), so this needs real
# headroom rather than a typical API timeout.
GEMINI_TIMEOUT_SECONDS = 150


def _call_gemini(api_key: str, prompt: str):
    return httpx.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent",
        headers={"x-goog-api-key": api_key, "content-type": "application/json"},
        json={
            "contents": [{"parts": [{"text": prompt}]}],
            # This is a straightforward summarization task, not multi-step
            # reasoning -- keep thinking effort low so it stays fast and
            # puts less load on an (evidently oversubscribed) free-tier model.
            "generationConfig": {"thinkingConfig": {"thinkingLevel": "low"}},
        },
        timeout=GEMINI_TIMEOUT_SECONDS,
    )


def _retry_delay_seconds(resp) -> float | None:
    """A 429 (rate limit) response carries Google's own suggested wait in
    error.details[].retryDelay (e.g. "30s") -- honor that instead of
    guessing, since retrying too soon just burns another request against
    the same still-exhausted quota window."""
    try:
        for d in resp.json().get("error", {}).get("details", []):
            if "retryDelay" in d:
                return float(str(d["retryDelay"]).rstrip("s"))
    except Exception:  # noqa: BLE001 - fall through to the default backoff
        pass
    return None


def synthesize_analysis(symbol: str, filings_text: str) -> str:
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise FilingsError("GEMINI_API_KEY not configured")

    prompt = ANALYSIS_PROMPT.format(symbol=symbol, filings_text=filings_text[:GEMINI_MAX_INPUT_CHARS])

    resp = None
    last_timeout: Exception | None = None
    for attempt in range(GEMINI_OVERLOAD_RETRIES + 1):
        try:
            resp = _call_gemini(api_key, prompt)
            last_timeout = None
        except httpx.TimeoutException as exc:
            last_timeout = exc
            resp = None
        # 503 = server overloaded, 429 = rate limited -- both worth one retry.
        if resp is not None and resp.status_code not in (429, 503):
            break
        delay = _retry_delay_seconds(resp) if resp is not None else None
        time.sleep(delay if delay is not None else 2 * (attempt + 1))  # Google's own 503 message says to just retry shortly

    if resp is None:
        raise FilingsError(
            f"Gemini didn't respond within {GEMINI_TIMEOUT_SECONDS}s (server may be overloaded): {last_timeout}"
        )

    if resp.status_code >= 400:
        try:
            detail = resp.json().get("error", {}).get("message", resp.text)
        except Exception:  # noqa: BLE001 - fall back to raw body if it isn't JSON
            detail = resp.text
        raise FilingsError(f"Gemini API error ({resp.status_code}): {detail}")

    data = resp.json()
    candidates = data.get("candidates") or []
    if not candidates:
        block_reason = data.get("promptFeedback", {}).get("blockReason")
        raise FilingsError(f"Gemini returned no candidates (blockReason={block_reason})")
    parts = candidates[0].get("content", {}).get("parts", [])
    return "".join(p.get("text", "") for p in parts)


def run_analysis(symbol: str) -> tuple[str, list[dict]]:
    filings_text, used_filings = gather_filing_texts(symbol)
    content = synthesize_analysis(symbol, filings_text)
    return content, used_filings


def save_analysis(conn: sqlite3.Connection, symbol: str, content: str, source_filings: list[dict]) -> None:
    import json

    conn.execute(
        "INSERT INTO ai_analysis (symbol, content, source_filings) VALUES (?, ?, ?)",
        (symbol, content, json.dumps(source_filings)),
    )
    conn.commit()


def latest_analysis(conn: sqlite3.Connection, symbol: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM ai_analysis WHERE symbol = ? ORDER BY generated_at DESC LIMIT 1",
        (symbol,),
    ).fetchone()
