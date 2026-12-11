import os
import sqlite3
import time

import httpx

from . import hindsight

PROMPTS = [
    {"key": "thesis", "text": "What was your thesis for this trade?"},
    {"key": "plan_adherence", "text": "Did you follow your plan (entry, stop, target, size)? If not, why?"},
    {"key": "what_went_well", "text": "What went well?"},
    {"key": "what_to_change", "text": "What would you do differently next time?"},
    {"key": "emotional_state", "text": "How were you feeling before/during/after this trade?"},
]


def create_entry(
    conn: sqlite3.Connection,
    response_text: str,
    trade_id: int | None = None,
    entry_date: str | None = None,
    prompt_key: str | None = None,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO journal_entries (trade_id, entry_date, prompt_key, response_text)
        VALUES (?, COALESCE(?, datetime('now')), ?, ?)
        """,
        (trade_id, entry_date, prompt_key, response_text),
    )
    conn.commit()
    return cur.lastrowid


_LIST_ENTRIES_SELECT = """
    SELECT j.*, t.symbol AS trade_symbol, t.side AS trade_side, t.asset_class AS trade_asset_class,
           t.entry_date AS trade_entry_date, t.exit_date AS trade_exit_date,
           t.entry_price AS trade_entry_price, t.exit_price AS trade_exit_price,
           t.quantity AS trade_quantity, t.fees AS trade_fees, t.status AS trade_status
    FROM journal_entries j
    LEFT JOIN trades t ON t.id = j.trade_id
"""


def list_entries(conn: sqlite3.Connection, trade_id: int | None = None) -> list[sqlite3.Row]:
    if trade_id is not None:
        return conn.execute(
            _LIST_ENTRIES_SELECT + " WHERE j.trade_id = ? ORDER BY j.entry_date DESC",
            (trade_id,),
        ).fetchall()
    return conn.execute(_LIST_ENTRIES_SELECT + " ORDER BY j.entry_date DESC").fetchall()


class JournalError(Exception):
    pass


# ------------------------------------------------------- AI reflection

INSIGHTS_PROMPT = """You are a trading coach reviewing a trader's own journal
entries and, where a journal entry is tied to a specific trade, that trade's
tags and outcome. Your job is to reflect their own history back to them in a
way they can act on -- not generic trading advice.

Write:
1. RECURRING PATTERNS -- concrete behavioral or setup patterns visible across
   multiple entries (e.g. a specific mistake tag showing up repeatedly, a
   setup that keeps producing losers, a bias mentioned more than once).
2. LESSONS THE TRADER HAS ALREADY DRAWN -- what they themselves said they
   would do differently, and whether later entries suggest they actually did.
3. SUGGESTED SCREENER RULES -- specific, mechanical criteria (indicator
   conditions, valuation thresholds, IV/HV or IV-rank levels, market-cap
   floors, etc.) that would help this dashboard's screener surface or avoid
   the situations these entries describe. Be concrete enough that each one
   could become a real rule (e.g. "flag large-cap names with IV rank > 50
   after two failed breakout entries this quarter" rather than "watch
   volatility more").
4. SUGGESTED STRATEGY/PROCESS ADJUSTMENTS -- position sizing, entry timing,
   or exit-management changes implied by the pattern of wins/losses.

If the entries don't yet support a confident pattern (too few, too varied),
say so plainly in section 1 and keep 3-4 short rather than inventing
structure that isn't there.

JOURNAL ENTRIES (most recent first):
{entries_text}
"""

GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.6-flash")
GEMINI_MAX_INPUT_CHARS = 60000
GEMINI_OVERLOAD_RETRIES = 1
GEMINI_TIMEOUT_SECONDS = 150


def _call_gemini(api_key: str, prompt: str):
    return httpx.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent",
        headers={"x-goog-api-key": api_key, "content-type": "application/json"},
        json={
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"thinkingConfig": {"thinkingLevel": "low"}},
        },
        timeout=GEMINI_TIMEOUT_SECONDS,
    )


def _retry_delay_seconds(resp) -> float | None:
    try:
        for d in resp.json().get("error", {}).get("details", []):
            if "retryDelay" in d:
                return float(str(d["retryDelay"]).rstrip("s"))
    except Exception:  # noqa: BLE001 - fall through to the default backoff
        pass
    return None


def _generate(prompt: str) -> str:
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise JournalError("GEMINI_API_KEY not configured")

    resp = None
    last_timeout: Exception | None = None
    for attempt in range(GEMINI_OVERLOAD_RETRIES + 1):
        try:
            resp = _call_gemini(api_key, prompt)
            last_timeout = None
        except httpx.TimeoutException as exc:
            last_timeout = exc
            resp = None
        if resp is not None and resp.status_code not in (429, 503):
            break
        delay = _retry_delay_seconds(resp) if resp is not None else None
        time.sleep(delay if delay is not None else 2 * (attempt + 1))

    if resp is None:
        raise JournalError(
            f"Gemini didn't respond within {GEMINI_TIMEOUT_SECONDS}s (server may be overloaded): {last_timeout}"
        )

    if resp.status_code >= 400:
        try:
            detail = resp.json().get("error", {}).get("message", resp.text)
        except Exception:  # noqa: BLE001 - fall back to raw body if it isn't JSON
            detail = resp.text
        raise JournalError(f"Gemini API error ({resp.status_code}): {detail}")

    data = resp.json()
    candidates = data.get("candidates") or []
    if not candidates:
        block_reason = data.get("promptFeedback", {}).get("blockReason")
        raise JournalError(f"Gemini returned no candidates (blockReason={block_reason})")
    parts = candidates[0].get("content", {}).get("parts", [])
    return "".join(p.get("text", "") for p in parts)


def synthesize_insights(entries_text: str) -> str:
    return _generate(INSIGHTS_PROMPT.format(entries_text=entries_text[:GEMINI_MAX_INPUT_CHARS]))


INSIGHTS_ENTRY_LIMIT = 50


def _entries_context_text(conn: sqlite3.Connection, limit: int = INSIGHTS_ENTRY_LIMIT) -> tuple[str, int]:
    """Journal entries joined with their linked trade's tags/outcome where
    one exists -- that context (setup/mistake tag, R-multiple, open vs
    closed) is what turns a freeform note into something Gemini can tie to
    a concrete, screenable pattern rather than just prose."""
    rows = conn.execute(
        """
        SELECT j.entry_date, j.prompt_key, j.response_text,
               t.symbol, t.setup_tag, t.mistake_tag, t.strategy_group, t.r_multiple, t.status
        FROM journal_entries j
        LEFT JOIN trades t ON t.id = j.trade_id
        ORDER BY j.entry_date DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    lines = []
    for r in rows:
        header = f"[{r['entry_date']}]"
        if r["prompt_key"]:
            header += f" ({r['prompt_key']})"
        if r["symbol"]:
            tags = ", ".join(t for t in (r["setup_tag"], r["mistake_tag"], r["strategy_group"]) if t)
            rmult = f", R={r['r_multiple']:.2f}" if r["r_multiple"] is not None else ""
            header += f" -- trade {r['symbol']} [{r['status']}{', ' + tags if tags else ''}{rmult}]"
        lines.append(f"{header}\n{r['response_text']}")
    return "\n\n".join(lines), len(rows)


def run_insight_analysis(conn: sqlite3.Connection) -> tuple[str, int]:
    entries_text, count = _entries_context_text(conn)
    if count == 0:
        raise JournalError("No journal entries yet -- add some before reflecting on them.")
    content = synthesize_insights(entries_text)
    return content, count


def save_insight(conn: sqlite3.Connection, content: str, entry_count: int) -> None:
    conn.execute(
        "INSERT INTO journal_insights (content, entry_count) VALUES (?, ?)",
        (content, entry_count),
    )
    conn.commit()


def latest_insight(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM journal_insights ORDER BY generated_at DESC LIMIT 1"
    ).fetchone()


# ------------------------------------------------ Per-trade auto-reflection

TRADE_REFLECTION_PROMPT_KEY = "trade_reflection"

TRADE_REFLECTION_PROMPT = """You are an experienced trading coach evaluating
one trade in hindsight. Use ONLY the real data given below -- the trade's
own numbers and the historical price/trend/positioning data pulled for it.
Never invent specific news events, dates, or figures you weren't given. If
you have genuine general knowledge of a real, well-known market-moving
event for this specific asset around this date (an earnings surprise, a
Fed decision, major sector or crypto-market news), you may mention it as
color -- but say plainly when you're not certain rather than guessing, and
never state it as fact if you aren't.

Write, using these exact section headers:

1. PRE-TRADE CHECKLIST -- based on the real pre-entry trend/level and
   market-context data below, state what a disciplined trader would have
   been expected to check and have a view on before entering: was this
   trade with or against the prevailing trend on both the asset itself
   and the broader market/positioning context provided, how close was
   entry to a real support/resistance level, and does that line up with
   the setup tag given (if any)?
2. R:R / OUTCOME -- the realized R-multiple if given, otherwise percent
   return, and whether the trade honored its planned risk (stop distance)
   and reward (target distance).
3. EXECUTION IN HINDSIGHT -- using the max-favorable/max-adverse excursion
   during the hold, judge whether this was well executed: did the exit
   capture a fair share of the move price actually made, or was there
   meaningfully more on the table (or a worse drawdown survived) than the
   final numbers alone suggest?
4. WHAT SHOULD'VE BEEN DONE BETTER -- if (1) or (3) point to a real flaw,
   say specifically what should have been different (entry timing, stop
   placement relative to the real levels/volatility shown, taking partial
   profits, or avoiding the trade altogether against the prevailing
   trend). If it genuinely was well executed, say so plainly instead of
   inventing a criticism.

Keep the whole thing under 220 words -- concrete and specific to the
numbers given, not generic trading platitudes.

TRADE:
{trade_text}

PRE-ENTRY CONTEXT for {underlying} (~{lookback} calendar days before entry):
{pretrade_text}

{market_label}:
{market_text}

PRICE ACTION DURING THE HOLD:
{hold_text}
"""


def _trade_context_text(trade: sqlite3.Row) -> str:
    lines = [
        f"Symbol: {trade['symbol']} ({trade['asset_class']}, {trade['side']})",
        f"Quantity: {trade['quantity']}",
        f"Entry: {trade['entry_price']} on {trade['entry_date']}",
        f"Exit: {trade['exit_price']} on {trade['exit_date']}",
    ]
    if trade["stop_price"] is not None:
        lines.append(f"Planned stop: {trade['stop_price']}")
    if trade["target_price"] is not None:
        lines.append(f"Planned target: {trade['target_price']}")
    if trade["r_multiple"] is not None:
        lines.append(f"Realized R-multiple: {trade['r_multiple']:.2f}")
    else:
        lines.append("Realized R-multiple: not available (no stop price was recorded for this trade)")
    if trade["fees"]:
        lines.append(f"Fees: {trade['fees']}")
    if trade["setup_tag"]:
        lines.append(f"Setup tag: {trade['setup_tag']}")
    if trade["mistake_tag"]:
        lines.append(f"Mistake tag: {trade['mistake_tag']}")
    if trade["strategy_group"]:
        lines.append(f"Strategy group: {trade['strategy_group']}")
    if trade["notes"]:
        lines.append(f"Notes: {trade['notes']}")
    return "\n".join(lines)


def _format_trend(trend: dict | None) -> str:
    if not trend:
        return "not available"
    parts = [f"last close {trend['last_close']:.2f}"]
    if trend.get("sma20") is not None:
        rel = "above" if trend["above_sma20"] else "below"
        parts.append(f"{rel} its 20-day SMA ({trend['sma20']:.2f})")
    if trend.get("sma50") is not None:
        rel = "above" if trend["above_sma50"] else "below"
        parts.append(f"{rel} its 50-day SMA ({trend['sma50']:.2f})")
    if trend.get("change_pct") is not None:
        parts.append(f"{trend['change_pct']:+.1f}% over the prior {trend['change_days']} sessions")
    return ", ".join(parts)


def _format_levels(levels: list[dict]) -> str:
    if not levels:
        return "none identified"
    return "; ".join(
        f"{lv['type']} near {lv['price']:.2f} ({lv['touches']} touch{'es' if lv['touches'] != 1 else ''})"
        for lv in levels
    )


def _format_crypto_positioning(pos: dict | None) -> str:
    if not pos:
        return "Not available."
    parts = []
    if pos.get("avg_funding") is not None:
        read = {"crowded_long": "crowded long", "crowded_short": "crowded short", "neutral": "neutral"}.get(
            pos["positioning_read"], "unknown"
        )
        parts.append(
            f"Perpetual funding rate averaged {pos['avg_funding']:.4f}% over the prior "
            f"{pos['funding_lookback_days']} days on {pos['exchange']} (latest day {pos['latest_funding']:.4f}%) "
            f"-- read as {read} positioning"
        )
    if pos.get("open_interest_change_pct") is not None:
        parts.append(f"open interest {pos['open_interest_change_pct']:+.1f}% over the prior 14 days")
    if pos.get("liquidations_7d"):
        liq = pos["liquidations_7d"]
        parts.append(
            f"7-day liquidations: ${liq['long_usd']:,.0f} longs vs ${liq['short_usd']:,.0f} shorts liquidated"
        )
    if pos.get("coinbase_premium") is not None:
        parts.append(f"Coinbase premium index {pos['coinbase_premium']:+.3f}%")
    return (". ".join(parts) + ".") if parts else "Not available."


def _format_hindsight(context: dict, trade: sqlite3.Row) -> tuple[str, str, str, str]:
    pretrade = context.get("pretrade")
    if pretrade:
        pretrade_text = (
            f"Trend: {_format_trend(pretrade['trend'])}. "
            f"Nearby technical levels: {_format_levels(pretrade['nearby_levels'])}."
        )
    else:
        pretrade_text = "Historical price data not available."

    if context.get("is_crypto"):
        market_label = "PERPETUAL FUTURES POSITIONING AT ENTRY (funding rate, open interest, liquidations, Coinbase premium)"
        market_text = _format_crypto_positioning(context.get("crypto_positioning"))
    else:
        market_label = f"BROADER MARKET REGIME AT ENTRY ({hindsight.MARKET_PROXY})"
        market_regime = context.get("market_regime")
        market_text = f"Trend: {_format_trend(market_regime)}." if market_regime else "Not available."

    excursion = context.get("excursion")
    if excursion:
        hold_text = (
            f"Entry {trade['entry_price']:.2f}, exit {trade['exit_price']:.2f}. "
            f"Best price reached in the trade's favor during the hold: {excursion['max_favorable']:.2f}. "
            f"Worst price reached against it: {excursion['max_adverse']:.2f}."
        )
    else:
        hold_text = "Not available."

    return pretrade_text, market_label, market_text, hold_text


def synthesize_trade_reflection(trade: sqlite3.Row) -> str:
    try:
        context = hindsight.gather(trade)
    except Exception:  # noqa: BLE001 - a hindsight-gathering failure shouldn't block the reflection itself
        context = {}
    pretrade_text, market_label, market_text, hold_text = _format_hindsight(context, trade)
    prompt = TRADE_REFLECTION_PROMPT.format(
        trade_text=_trade_context_text(trade),
        underlying=context.get("underlying", trade["symbol"]),
        lookback=hindsight.PRETRADE_LOOKBACK_DAYS,
        market_label=market_label,
        pretrade_text=pretrade_text,
        market_text=market_text,
        hold_text=hold_text,
    )
    return _generate(prompt)


def has_trade_reflection(conn: sqlite3.Connection, trade_id: int) -> bool:
    row = conn.execute(
        "SELECT 1 FROM journal_entries WHERE trade_id = ? AND prompt_key = ? LIMIT 1",
        (trade_id, TRADE_REFLECTION_PROMPT_KEY),
    ).fetchone()
    return row is not None


def reflect_on_trade(conn: sqlite3.Connection, trade_id: int, force: bool = False) -> None:
    """Generate and save an auto-reflection journal entry for one closed
    trade -- the R:R outcome, what went well/didn't, and a learning point.
    Idempotent by default (skips if one already exists for this trade), so
    the periodic broker-sync job -- which calls this once per real
    open-to-closed transition -- doesn't need its own separate dedup logic.
    Never raises: a reflection failure (missing API key, quota, timeout)
    is written as the entry's own content instead, the same convention
    used for the filing/earnings-call analysis failures elsewhere, so it
    never breaks the caller (a scheduled sync job or the close-trade
    route)."""
    if not force and has_trade_reflection(conn, trade_id):
        return
    trade = conn.execute("SELECT * FROM trades WHERE id = ?", (trade_id,)).fetchone()
    if trade is None or trade["status"] != "closed":
        return
    try:
        content = synthesize_trade_reflection(trade)
    except Exception as exc:  # noqa: BLE001 - see docstring
        content = f"Auto-reflection failed: {exc}"
    create_entry(conn, content, trade_id=trade_id, prompt_key=TRADE_REFLECTION_PROMPT_KEY)
