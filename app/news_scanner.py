"""Daily material-news scan via Alpha Vantage's NEWS_SENTIMENT endpoint,
covering both the specific tickers held and the sectors they're in.

Alpha Vantage's own relevance/sentiment scores are only a cost-control
pre-filter here, not the materiality decision -- they happily score routine
PR (a university donation, a minor app launch, "stock hits a 52-week high")
as "Bullish," which isn't the same as being decision-relevant to someone
holding the position. The real gate is a Gemini call per surviving
candidate that judges genuine materiality for a position holder and, in
the same call, writes the 2-3 sentence summary -- one call does both jobs
rather than doubling API cost.

The free tier is a hard 25 requests/day cap (reverify if this ever seems to
misbehave -- AV has changed tier limits before). This is designed to fit
comfortably inside it: one batched call for every held ticker, one batched
call for every sector represented, plus a throttled sector-cache backfill
so a fresh portfolio doesn't blow the daily budget in one run.
"""

import os
import sqlite3

import httpx

from . import gex, notify

AV_BASE = "https://www.alphavantage.co/query"


class NewsScannerError(Exception):
    pass


# AV's Sector (from OVERVIEW) and Topic (from NEWS_SENTIMENT) fields are two
# different taxonomies -- company classification vs. news category -- and
# don't line up 1:1. Only mapped where the correspondence is genuinely
# close; sectors with no good topic match just skip sector-level news and
# rely on the ticker-level query instead (more precise anyway).
SECTOR_TO_TOPIC = {
    "TECHNOLOGY": "technology",
    "ENERGY": "energy_transportation",
    "REAL ESTATE": "real_estate",
    "FINANCIAL SERVICES": "financial_markets",
    "HEALTHCARE": "life_sciences",
}

RELEVANCE_THRESHOLD = 0.3  # ticker-specific pre-filter: is this article really about this company
SECTOR_BACKFILL_PER_RUN = 3
MAX_GEMINI_CHECKS_PER_RUN = 20  # bounds runtime regardless of portfolio/feed size


def _call_gemini(prompt: str, timeout: float = 30) -> str | None:
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        return None
    model = os.environ.get("GEMINI_MODEL", "gemini-3.6-flash")
    try:
        resp = httpx.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            headers={"x-goog-api-key": api_key, "content-type": "application/json"},
            json={
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"thinkingConfig": {"thinkingLevel": "low"}},
            },
            timeout=timeout,
        )
        if resp.status_code != 200:
            return None
        candidates = resp.json().get("candidates") or []
        if not candidates:
            return None
        parts = candidates[0].get("content", {}).get("parts", [])
        return "".join(p.get("text", "") for p in parts).strip() or None
    except Exception:  # noqa: BLE001 - caller falls back to "let it through unfiltered"
        return None


def _evaluate_article(context: str, title: str, av_summary: str) -> str | None:
    """Judges whether an article is genuinely material for someone holding
    a position in `context` (a ticker or "the <sector> sector"), and if so
    returns a 2-3 sentence summary. Returns None if the article should be
    filtered out as noise, OR if Gemini isn't configured/failed -- there's
    no reliable materiality gate without it, so this errs toward not
    alerting rather than flooding the feed with everything AV returned."""
    prompt = (
        f"You are screening news for a retail investor who holds a position related to {context}. "
        "Judge whether this article is GENUINELY MATERIAL -- news that could reasonably move the "
        "position's thesis, price, or risk: earnings and guidance changes, M&A, major product news, "
        "regulatory or legal action, executive changes, credit/rating changes, or a macro event "
        "directly affecting the company or sector. Routine PR, minor partnerships, generic "
        "price-milestone headlines like \"stock hits a 52-week high,\" and unrelated corporate "
        "philanthropy or community news are NOT material -- reject those.\n\n"
        f"Title: {title}\n\nArticle summary: {av_summary}\n\n"
        "If NOT material, respond with exactly: NOT_MATERIAL\n"
        "If material, respond with ONLY a 2-3 sentence plain-prose summary -- no preamble, "
        "no label, no restating that it's material."
    )
    text = _call_gemini(prompt)
    if text is None:
        return None
    if text.strip().upper().startswith("NOT_MATERIAL"):
        return None
    return text


def _held_tickers(conn: sqlite3.Connection) -> set[str]:
    open_trades = conn.execute(
        "SELECT symbol, asset_class FROM trades WHERE status = 'open' AND symbol LIKE 'US.%'"
    ).fetchall()
    return {gex.parse_position_ticker(t["symbol"], t["asset_class"])[0] for t in open_trades}


def _av_symbol(ticker: str) -> str:
    """AV rejects any ticker containing a period (confirmed live: a batch
    with "BRK.B" in it fails the ENTIRE request, not just that ticker) --
    it wants the standard hyphenated share-class form instead ("BRK-B")."""
    return ticker.replace(".", "-")


def get_sector(conn: sqlite3.Connection, ticker: str) -> str | None:
    row = conn.execute("SELECT sector FROM symbol_sector WHERE symbol = ?", (ticker,)).fetchone()
    return row["sector"] if row else None


def backfill_sectors(conn: sqlite3.Connection, tickers: set[str], api_key: str) -> int:
    """Fetches OVERVIEW for a few not-yet-cached tickers, throttled to stay
    inside the daily budget on a portfolio with many new symbols."""
    uncached = [
        t for t in tickers
        if conn.execute("SELECT 1 FROM symbol_sector WHERE symbol = ?", (t,)).fetchone() is None
    ]
    fetched = 0
    for ticker in uncached[:SECTOR_BACKFILL_PER_RUN]:
        try:
            resp = httpx.get(AV_BASE, params={"function": "OVERVIEW", "symbol": _av_symbol(ticker), "apikey": api_key}, timeout=20)
            resp.raise_for_status()
            data = resp.json()
            if "Note" in data or "Information" in data or "Error Message" in data:
                # Rate-limited or otherwise not a real answer -- skip without
                # caching, so this ticker gets retried on a later run instead
                # of being stuck at a permanent NULL that looks identical to
                # "no sector data exists for this symbol."
                continue
            sector = data.get("Sector")
            industry = data.get("Industry")
            conn.execute(
                """
                INSERT INTO symbol_sector (symbol, sector, industry, updated_at) VALUES (?, ?, ?, datetime('now'))
                ON CONFLICT (symbol) DO UPDATE SET sector = excluded.sector, industry = excluded.industry, updated_at = excluded.updated_at
                """,
                (ticker, sector, industry),
            )
            conn.commit()
            fetched += 1
        except Exception:  # noqa: BLE001 - one bad ticker shouldn't stop the backfill
            continue
    return fetched


def _fetch_news(api_key: str, *, tickers: str | None = None, topics: str | None = None) -> list[dict]:
    params = {"function": "NEWS_SENTIMENT", "apikey": api_key, "limit": 50, "sort": "LATEST"}
    if tickers:
        params["tickers"] = tickers
    if topics:
        params["topics"] = topics
    resp = httpx.get(AV_BASE, params=params, timeout=20)
    resp.raise_for_status()
    data = resp.json()
    if "Error Message" in data:
        # A real problem (bad ticker format, bad params, etc.) -- surface it
        # rather than silently returning an empty feed, which previously
        # made a single malformed ticker (a "." in a share-class symbol
        # like BRK.B) look identical to "no news today" on every future run.
        raise NewsScannerError(data["Error Message"])
    if "Note" in data or "Information" in data:
        # Rate-limit / plan-limit messages come back as a 200 with one of
        # these keys instead of "feed" -- treat as "nothing to scan", not
        # an error, since it's an expected steady-state once the daily
        # budget is used up.
        return []
    return data.get("feed", [])


def scan(conn: sqlite3.Connection) -> dict:
    api_key = os.environ.get("ALPHA_VANTAGE_API_KEY")
    if not api_key:
        return {"error": "ALPHA_VANTAGE_API_KEY not configured"}

    tickers = _held_tickers(conn)
    if not tickers:
        return {"tickers_scanned": 0, "alerts_raised": 0}

    backfilled = backfill_sectors(conn, tickers, api_key)

    errors = []

    # One batched call across every held ticker. AV's response uses its own
    # (hyphenated) symbol form, so map back to our internal dotted form to
    # key the alert consistently with how the rest of the app stores it.
    av_to_internal = {_av_symbol(t): t for t in tickers}
    try:
        ticker_feed = _fetch_news(api_key, tickers=",".join(sorted(av_to_internal)))
    except NewsScannerError as exc:
        ticker_feed = []
        errors.append(f"ticker batch: {exc}")

    # candidates: (alert_symbol | None, context_for_gemini, article, sentiment)
    candidates: list[tuple[str | None, str, dict, float]] = []
    for article in ticker_feed:
        for match in article.get("ticker_sentiment", []):
            ticker = av_to_internal.get(match["ticker"])
            if ticker is None:
                continue
            relevance = float(match["relevance_score"])
            sentiment = float(match["ticker_sentiment_score"])
            if relevance < RELEVANCE_THRESHOLD:
                continue
            candidates.append((f"US.{ticker}", ticker, article, sentiment))

    # One more batched call across every sector represented in the portfolio.
    sectors = {get_sector(conn, t) for t in tickers}
    topics = {SECTOR_TO_TOPIC[s] for s in sectors if s and s in SECTOR_TO_TOPIC}
    if topics:
        try:
            topic_feed = _fetch_news(api_key, topics=",".join(sorted(topics)))
        except NewsScannerError as exc:
            topic_feed = []
            errors.append(f"topic batch: {exc}")
        for article in topic_feed:
            sentiment = float(article.get("overall_sentiment_score", 0))
            sector_label = ", ".join(sorted(topics))
            candidates.append((None, f"the {sector_label} sector", article, sentiment))

    # Bound Gemini call volume/runtime regardless of feed size -- prioritize
    # whatever AV itself scored as furthest from neutral.
    candidates.sort(key=lambda c: abs(c[3]), reverse=True)
    candidates = candidates[:MAX_GEMINI_CHECKS_PER_RUN]

    alerts_raised = 0
    checked = 0
    for alert_symbol, context, article, sentiment in candidates:
        checked += 1
        summary = _evaluate_article(context, article["title"], article.get("summary", ""))
        if summary is None:
            continue
        label = "Bullish" if sentiment > 0 else "Bearish" if sentiment < 0 else "Neutral"
        prefix = f"{context}: " if alert_symbol else "Sector: "
        title = f"{prefix}{article['title']}"
        body = f"{label} ({sentiment:+.2f}) via {article['source']}. {summary}"
        alert_id = notify.create_alert(
            conn, "news", alert_symbol, title, body, severity="watch", source_url=article["url"],
        )
        if alert_id:
            alerts_raised += 1

    return {
        "tickers_scanned": len(tickers),
        "sectors_covered": len(topics),
        "sectors_backfilled": backfilled,
        "candidates_checked": checked,
        "alerts_raised": alerts_raised,
        "errors": errors,
    }
