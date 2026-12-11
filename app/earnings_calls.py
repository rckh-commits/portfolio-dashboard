"""Earnings call transcript retrieval (via fool.com's free archive) + forensic
LLM analysis using the "elite institutional hedge fund analyst" prompt.

fool.com is a commercial site, not an official public API like SEC EDGAR --
this scrapes its server-rendered HTML at low, single-user volume (a handful
of requests per "Analyze" click). No login/paywall stands in the way of the
free transcript archive itself.
"""

import html as html_lib
import os
import re
import sqlite3
import time
from functools import lru_cache

import httpx

FOOL_BASE = "https://www.fool.com"
_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
}
_EXCHANGES = ("nasdaq", "nyse", "amex")


class EarningsCallError(Exception):
    pass


def _bare_ticker(symbol: str) -> str:
    # Our symbols are "US.AAPL" style; fool.com only covers US-listed tickers.
    return symbol.split(".", 1)[1] if "." in symbol else symbol


@lru_cache(maxsize=256)
def _resolve_exchange(ticker: str) -> str:
    for exchange in _EXCHANGES:
        resp = httpx.head(
            f"{FOOL_BASE}/quote/{exchange}/{ticker.lower()}/", headers=_HEADERS, timeout=10
        )
        if resp.status_code == 200:
            return exchange
    raise EarningsCallError(f"Couldn't find a fool.com quote page for {ticker} on any exchange")


_QUARTER_RE = re.compile(r"q(\d)-(\d{4})", re.I)
_DATE_FROM_PATH_RE = re.compile(r"/call-transcripts/(\d{4})/(\d{2})/(\d{2})/")


def _parse_transcript_meta(path: str) -> dict:
    date_match = _DATE_FROM_PATH_RE.search(path)
    call_date = "-".join(date_match.groups()) if date_match else None
    quarter_match = _QUARTER_RE.search(path)
    quarter_label = f"Q{quarter_match.group(1)} {quarter_match.group(2)}" if quarter_match else None
    return {
        "path": path,
        "url": f"{FOOL_BASE}{path}",
        "call_date": call_date,
        "quarter_label": quarter_label,
    }


def list_transcripts(symbol: str, limit: int = 8) -> list[dict]:
    ticker = _bare_ticker(symbol)
    exchange = _resolve_exchange(ticker)
    resp = httpx.get(f"{FOOL_BASE}/quote/{exchange}/{ticker.lower()}/", headers=_HEADERS, timeout=15)
    resp.raise_for_status()

    # The quote page embeds a transcripts array as a JSON string nested
    # inside the page's server-rendered data blob, so every quote/brace is
    # backslash-escaped (`\"path\":\"...\"` rather than `"path":"..."`).
    marker = resp.text.find('\\"transcripts\\"')
    if marker == -1:
        raise EarningsCallError(f"No transcripts section found on fool.com for {symbol}")
    window = resp.text[marker : marker + 60000]

    seen = set()
    transcripts = []
    for chunk in window.split('\\"uuid\\":')[1:]:
        path_match = re.search(r'\\"path\\":\\"([^"\\]+)\\"', chunk)
        if not path_match:
            continue
        path = path_match.group(1)
        if "/call-transcripts/" not in path or path in seen:
            continue
        seen.add(path)
        transcripts.append(_parse_transcript_meta(path))
        if len(transcripts) >= limit:
            break

    if not transcripts:
        raise EarningsCallError(f"No earnings call transcripts found on fool.com for {symbol}")
    return transcripts


_TAG_RE = re.compile(r"<[^>]+>")
_BLOCK_BREAK_RE = re.compile(r"</p>|<br\s*/?>|</li>|</h\d>")
_WS_RE = re.compile(r"[ \t]+")
_BLANKLINES_RE = re.compile(r"\n{2,}")
_TRAILING_JUNK_RE = re.compile(r"Read Next|This article is a transcript of this conference call")


def fetch_transcript_text(path: str, max_chars: int = 110000) -> str:
    resp = httpx.get(f"{FOOL_BASE}{path}", headers=_HEADERS, timeout=20)
    resp.raise_for_status()
    page = resp.text

    heading = page.find('id="full-conference-call-transcript"')
    article_end = page.find("</article>", heading if heading != -1 else 0)
    if heading == -1 or article_end == -1:
        # Layout drift fallback: whole <article> body, tags stripped, is
        # still usable input even if it carries a bit of extra lead-in text.
        start = page.find("<article")
        body = page[start:] if start != -1 else page
    else:
        body_start = page.find("</h2>", heading) + len("</h2>")
        body = page[body_start:article_end]

    trailing = _TRAILING_JUNK_RE.search(body)
    if trailing:
        body = body[: trailing.start()]

    text = _BLOCK_BREAK_RE.sub("\n", body)
    text = _TAG_RE.sub("", text)
    text = html_lib.unescape(text)
    text = _WS_RE.sub(" ", text)
    text = _BLANKLINES_RE.sub("\n\n", text).strip()

    if len(text) < 500:
        raise EarningsCallError(f"Extracted transcript text looked too short ({len(text)} chars) for {path}")
    return text[:max_chars]


def gather_call_texts(symbol: str) -> dict:
    transcripts = list_transcripts(symbol)
    current_meta = transcripts[0]
    current_text = fetch_transcript_text(current_meta["path"])

    prior_meta = transcripts[1] if len(transcripts) > 1 else None
    prior_text = fetch_transcript_text(prior_meta["path"]) if prior_meta else None

    return {
        "current_meta": current_meta,
        "current_text": current_text,
        "prior_meta": prior_meta,
        "prior_text": prior_text,
    }


FORENSIC_PROMPT = """\
SYSTEM PERSONA: You are a team of elite institutional hedge fund analysts specialising in \
forensic corporate communications, public equity risk management, and asymmetric growth setups. \
Your task is to ruthlessly analyze the provided corporate earnings call transcript and strip away \
all corporate PR fluff, forward-guidance hype, and generic executive platitudes.

VERIFICATION STANDARD
* Quote proof tag: a verbatim excerpt copied exactly from the supplied transcript (or supplied \
prior-quarter source), attributed to the specific speaker by name and title. Do not paraphrase and \
present it as a direct quote.
* If a claim cannot be supported by a verbatim excerpt, do not attach a quote tag to it -- flag the \
claim as unsupported instead.
* If the transcript (or supplied prior-quarter source) does not contain a specific figure, \
comparison, or data point requested below, state "Not disclosed in transcript" rather than \
estimating, inferring, or approximating a number.

OUTPUT OPENING
Before Section 1, open with a single line -- "Signal of the quarter: [Section X] -- [one clause on \
why]" -- naming which of the five sections below carries the most decision-relevant finding this \
quarter. Then proceed through all five sections in order.

###1. Management's capital allocation priorities

* identify the top 3 core strategic areas where management is actively deploying cash (eg. specific \
R&D, debt repayment, share buybacks, supply chain infrastructure updates).
* explicitly pull out hard data points, capital metrics, or budget shifts compared to the previous \
quarter, using the supplied prior-quarter transcript. If no prior-quarter source was supplied, \
state "Not disclosed -- no prior-quarter source provided" for this comparison.
* include direct quote proof tags for accuracy checking (per the Verification Standard above)

Key point of this is to watch which segment capital is moving towards. If it's a segment that no \
analyst raises or questions during this call's own Q&A, that is a candidate for the growth story \
forming early -- flag it as such, scoped to this call only, not to the company's full question \
history across prior calls.

###2. the 3 biggest raw risks and counter-winds

* surface the 3 most severe operational frictions, macroeconomic risks, or supply chain \
vulnerabilities explicitly mentioned by management or aggressively questioned by analysts
* highlight any concrete defence mechanisms or guidance floors management plans to use to minimize \
these threats. include direct quote verification tags.

the point of this is to sieve out any risk question that hasn't been addressed -- if multiple \
analysts have asked the same question, then it means that it hasn't been addressed meaningfully.

###3. asymmetric growth catalysts and capex

* extract any data showing structural market tailwinds or major capacity expansions (eg. data \
center spending, new production line roll outs, massive hardware vendor orders) that hint at an \
explosive revenue runway over the next 12-24 months, include quote verification tags (per the \
Verification Standard above)

The point is whether capex expansion is justified, and if it's growing faster than revenue \
guidance, whether management is building for demand it sees that isn't yet public. Label this \
specific conclusion explicitly as "Interpretation" -- distinct from the quote-sourced facts above \
it -- since it is the analyst team's inference, not a stated fact.

###4. the "analyst grilling summary"

* isolate the single most contentious, awkward, or revealing questions asked by an institutional \
analyst during the Q&A segment.
* summarise the questions and critically evaluate whether the executive team answered directly or \
avoided the questions with vague corporate phrasing. Include direct quote verification snippets for \
both the question and answer

point of this is to ascertain the executive team's direction and their level of certainty of what's \
working and whether they truly know what they are doing

###5. forensic linguistic audit (fluff and redirection detector)

* **repetitive language and buzzword index** identify the top 3 non financial phrases, narrative \
buzzwords or filler concepts management repeatedly used throughout the call to pad their answers \
(heavily overusing words like "synergy", "inflection point", "macro headwinds" or "disciplined \
growth") note approximately how frequent and concentrated these patterns are
* **the deflection and redirection anchor** isolate instances where management explicitly \
attempted to pivot away from a current segment weakness by dragging the conversation toward an \
unrelated, hyped division or macro-narrative (eg redirecting a question about declining hardware \
margins by launching into an abstract pitch about long-term AI software vision). provide direct \
quote text tags.
* **evasive pivot phrases** flag if the executive team used classic stalling or pivoting phrases to \
deflect analyst scrutiny (eg. "look, let me look at it this way...", "that's a great question, let \
me zoom out..." or "we'll provide more colour on that next quarter").

if there's been an over-reliance on buzzwords to gloss over multiple issues and answers, that \
should signal the firm and quarter's shortfalls.

===

COMPANY: {symbol}
CURRENT QUARTER TRANSCRIPT ({current_label}, sourced {current_url}):
{current_text}

PRIOR QUARTER SOURCE ({prior_label}):
{prior_block}
"""


GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.6-flash")
# Transcripts run ~10-25k words each; two of them plus the prompt is still a
# small fraction of a flash-tier context window, so the budget is generous.
GEMINI_MAX_INPUT_CHARS = 220000
GEMINI_OVERLOAD_RETRIES = 1
GEMINI_TIMEOUT_SECONDS = 180


def _build_prompt(symbol: str, gathered: dict) -> str:
    current_meta = gathered["current_meta"]
    prior_meta = gathered["prior_meta"]
    prior_text = gathered["prior_text"]

    if prior_meta and prior_text:
        prior_label = prior_meta["quarter_label"] or prior_meta["call_date"] or "prior quarter"
        prior_block = prior_text
    else:
        prior_label = "not supplied"
        prior_block = "None supplied -- apply the Not-Disclosed Standard for any comparison that depends on it."

    prompt = FORENSIC_PROMPT.format(
        symbol=symbol,
        current_label=current_meta["quarter_label"] or current_meta["call_date"] or "latest quarter",
        current_url=current_meta["url"],
        current_text=gathered["current_text"],
        prior_label=prior_label,
        prior_block=prior_block,
    )
    return prompt[:GEMINI_MAX_INPUT_CHARS]


def _call_gemini(api_key: str, prompt: str):
    return httpx.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent",
        headers={"x-goog-api-key": api_key, "content-type": "application/json"},
        json={
            "contents": [{"parts": [{"text": prompt}]}],
            # Unlike the filing summarizer, this is a multi-section forensic
            # task with strict quote-fidelity and labeling rules -- worth
            # the extra latency for higher thinking effort.
            "generationConfig": {"thinkingConfig": {"thinkingLevel": "high"}},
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


def synthesize_analysis(symbol: str, gathered: dict) -> str:
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise EarningsCallError("GEMINI_API_KEY not configured")

    prompt = _build_prompt(symbol, gathered)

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
        time.sleep(delay if delay is not None else 2 * (attempt + 1))

    if resp is None:
        raise EarningsCallError(
            f"Gemini didn't respond within {GEMINI_TIMEOUT_SECONDS}s (server may be overloaded): {last_timeout}"
        )

    if resp.status_code >= 400:
        try:
            detail = resp.json().get("error", {}).get("message", resp.text)
        except Exception:  # noqa: BLE001 - fall back to raw body if it isn't JSON
            detail = resp.text
        raise EarningsCallError(f"Gemini API error ({resp.status_code}): {detail}")

    data = resp.json()
    candidates = data.get("candidates") or []
    if not candidates:
        block_reason = data.get("promptFeedback", {}).get("blockReason")
        raise EarningsCallError(f"Gemini returned no candidates (blockReason={block_reason})")
    parts = candidates[0].get("content", {}).get("parts", [])
    return "".join(p.get("text", "") for p in parts)


def run_analysis(symbol: str) -> tuple[str, dict]:
    gathered = gather_call_texts(symbol)
    content = synthesize_analysis(symbol, gathered)
    sources = {
        "current": gathered["current_meta"],
        "prior": gathered["prior_meta"],
    }
    return content, sources


def save_analysis(conn: sqlite3.Connection, symbol: str, content: str, sources: dict) -> None:
    import json

    conn.execute(
        "INSERT INTO earnings_call_analysis (symbol, content, sources) VALUES (?, ?, ?)",
        (symbol, content, json.dumps(sources)),
    )
    conn.commit()


def latest_analysis(conn: sqlite3.Connection, symbol: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM earnings_call_analysis WHERE symbol = ? ORDER BY generated_at DESC LIMIT 1",
        (symbol,),
    ).fetchone()
