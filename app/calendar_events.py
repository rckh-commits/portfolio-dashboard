"""Week-ahead calendar for the morning checklist (point 1): economic data
releases, Fed speakers, and earnings -- each layered over more than one
source so a single outage doesn't blank the section.

- Economic releases: Moomoo's get_economic_calendar (high-impact US
  events), falling back to ForexFactory's public weekly JSON.
- Fed speakers / FOMC items: ForexFactory's weekly JSON (Moomoo's calendar
  carried none of them; they're usually low-impact-tagged data-wise but
  they move markets, so they're pulled by title regardless of impact).
- Earnings: Moomoo's get_earnings_calendar (verified complete for every
  $10B+ name against Nasdaq's feed, and it adds IV / IV rank / EPS
  estimates), falling back to Nasdaq's public earnings API.

"Week" here means today through Sunday, so Monday shows the full week and
Friday just the day. Earnings are trimmed to what's actionable for this
dashboard: names you hold, names on the latest 20D-EMA shortlist, and
anything $10B+ (the same floor the screener uses).

All times are ET. Text is kept plain (no _ * ` [) for Telegram's legacy
Markdown parser.
"""

import json
import os
import re
import sqlite3
import time
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
BIG_CAP_USD = float(os.environ.get("CALENDAR_EARNINGS_MIN_CAP_USD", "10000000000"))
MAX_EARNINGS_LINES = int(os.environ.get("CALENDAR_MAX_EARNINGS_LINES", "30"))

FF_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
NASDAQ_EARNINGS_URL = "https://api.nasdaq.com/api/calendar/earnings?date={d}"
_FED_TITLE_RE = re.compile(r"FOMC|\bFed\b|Federal Reserve|Powell|Fed Chair", re.I)
_SPEAKER_RE = re.compile(r"^FOMC Member (.+?) Speaks$")
_UA = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}

_ff_cache: tuple[float, list] | None = None


def week_bounds(today: date) -> tuple[date, date]:
    return today, today + timedelta(days=6 - today.weekday())


def _http_json(url: str, timeout: int = 20):
    return json.load(urllib.request.urlopen(urllib.request.Request(url, headers=_UA), timeout=timeout))


FF_CACHE_PATH = Path(__file__).resolve().parent.parent / "data" / "ff_calendar_cache.json"
FF_FRESH_SECONDS = 3600
FF_STALE_OK_SECONDS = 36 * 3600


def _forexfactory() -> list[dict]:
    """ForexFactory's public weekly feed. It answers 429 after only a few
    requests (caught live), so the response is cached on disk -- shared
    across processes, unlike an in-memory cache -- for an hour, and if a
    refetch fails a copy up to 36h old is still served (it covers the whole
    week, so a day-old copy is still right). Older than that raises instead:
    stale data from a past week would show a false "nothing scheduled"."""
    global _ff_cache
    if _ff_cache and time.time() - _ff_cache[0] < FF_FRESH_SECONDS:
        return _ff_cache[1]

    disk = None
    try:
        disk = json.loads(FF_CACHE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    if disk and time.time() - disk["fetched_at"] < FF_FRESH_SECONDS:
        _ff_cache = (disk["fetched_at"], disk["events"])
        return disk["events"]

    try:
        data = _http_json(FF_URL)
    except Exception:
        if disk and time.time() - disk["fetched_at"] < FF_STALE_OK_SECONDS:
            return disk["events"]
        raise
    _ff_cache = (time.time(), data)
    try:
        FF_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        FF_CACHE_PATH.write_text(json.dumps({"fetched_at": time.time(), "events": data}), encoding="utf-8")
    except OSError:
        pass
    return data


def _ff_events(begin: date, end: date) -> list[dict]:
    out = []
    for e in _forexfactory():
        if e.get("country") != "USD":
            continue
        when = datetime.fromisoformat(e["date"]).astimezone(ET)
        if begin <= when.date() <= end:
            out.append({"when": when, "title": e["title"], "impact": (e.get("impact") or "").upper(),
                        "consensus": e.get("forecast") or None, "previous": e.get("previous") or None})
    return out


# ---------------------------------------------------------------- economic

def _moomoo_economic(begin: date, end: date, ctx) -> list[dict]:
    from moomoo import RET_OK, EconomicImportance, Market

    rows, nxt = [], None
    while True:
        ret, df, nxt, more = ctx.get_economic_calendar(
            begin.isoformat(), end.isoformat(), market_list=[Market.US],
            importance=EconomicImportance.HIGH, count=100, next_page=nxt,
        )
        if ret != RET_OK:
            raise RuntimeError(f"moomoo economic calendar failed: {df}")
        rows += df.to_dict("records")
        if not more:
            break
    return [
        {
            "when": datetime.fromtimestamp(r["timestamp"], ET),
            "title": r["title"],
            "impact": "HIGH",
            "consensus": (r.get("consensus") or "").strip() or None,
            "previous": (r.get("previous") or "").strip() or None,
        }
        for r in rows
    ]


def economic_releases(begin: date, end: date, ctx=None) -> tuple[list[dict], str]:
    """High-impact US releases, soonest first, plus which source served
    them. Moomoo first; ForexFactory (High impact) if that fails."""
    if ctx is not None:
        try:
            return sorted(_moomoo_economic(begin, end, ctx), key=lambda e: e["when"]), "Moomoo"
        except Exception:  # noqa: BLE001 - fall through to the second source
            pass
    events = [e for e in _ff_events(begin, end) if e["impact"] == "HIGH" and not _FED_TITLE_RE.search(e["title"])]
    return sorted(events, key=lambda e: e["when"]), "ForexFactory"


def fed_events(begin: date, end: date) -> list[dict]:
    return sorted((e for e in _ff_events(begin, end) if _FED_TITLE_RE.search(e["title"])), key=lambda e: e["when"])


# ---------------------------------------------------------------- earnings

def _num(x):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v


def _moomoo_earnings(begin: date, end: date, ctx) -> list[dict]:
    from moomoo import RET_OK, EarningsCalendarSortType, Market

    ret, df = ctx.get_earnings_calendar(
        Market.US, sort_type=EarningsCalendarSortType.MARKET_CAP,
        begin_date=begin.isoformat(), end_date=end.isoformat(),
    )
    if ret != RET_OK:
        raise RuntimeError(f"moomoo earnings calendar failed: {df}")
    timing = {"BEFORE": "BMO", "AFTER": "AMC"}
    out = []
    for r in df.to_dict("records"):
        iv = _num(r.get("iv"))
        out.append(
            {
                "symbol": str(r["security"]).split(".", 1)[-1],
                "name": r["name"],
                "date": date.fromisoformat(str(r["earnings_date"])[:10]),
                "timing": timing.get(str(r.get("pub_type")).upper(), "TBD"),
                "eps_est": _num(r.get("eps_predict")),
                "iv": iv if iv else None,
                "iv_rank": _num(r.get("iv_rank")) if iv else None,
                "market_cap": _num(r.get("market_cap")) or 0.0,
            }
        )
    return out


def _nasdaq_earnings(begin: date, end: date) -> list[dict]:
    timing = {"time-pre-market": "BMO", "time-after-hours": "AMC"}
    out, d = [], begin
    while d <= end:
        if d.weekday() < 5:
            for r in (_http_json(NASDAQ_EARNINGS_URL.format(d=d.isoformat()))["data"].get("rows") or []):
                out.append(
                    {
                        "symbol": r["symbol"],
                        "name": r["name"],
                        "date": d,
                        "timing": timing.get(r.get("time"), "TBD"),
                        "eps_est": _num(str(r.get("epsForecast", "")).replace("$", "").replace(",", "")),
                        "iv": None,
                        "iv_rank": None,
                        "market_cap": _num(str(r.get("marketCap", "")).replace("$", "").replace(",", "")) or 0.0,
                    }
                )
        d += timedelta(days=1)
    return out


def earnings_this_week(begin: date, end: date, ctx=None) -> tuple[list[dict], str]:
    if ctx is not None:
        try:
            return _moomoo_earnings(begin, end, ctx), "Moomoo"
        except Exception:  # noqa: BLE001 - fall through to Nasdaq
            pass
    return _nasdaq_earnings(begin, end), "Nasdaq"


# ------------------------------------------------- what's worth flagging here

def held_underlyings(conn: sqlite3.Connection) -> set[str]:
    from . import gex

    held = set()
    for t in conn.execute("SELECT symbol, asset_class FROM trades WHERE status = 'open'").fetchall():
        if t["asset_class"] in ("stock", "etf", "option"):
            held.add(gex.parse_position_ticker(t["symbol"], t["asset_class"])[0])
    return held


def shortlist_symbols(conn: sqlite3.Connection, rule_name: str = "ema20_trend_setups") -> set[str]:
    """Bare symbols from the most recent scan day of the trend-setup rule."""
    rows = conn.execute(
        "SELECT symbol FROM screener_hits WHERE rule_name = ? AND date(scanned_at) = "
        "(SELECT MAX(date(scanned_at)) FROM screener_hits WHERE rule_name = ?)",
        (rule_name, rule_name),
    ).fetchall()
    return {r["symbol"].split(".", 1)[-1] for r in rows}


# --------------------------------------------------------------- formatting

def _day(d) -> str:
    return d.strftime("%a %m-%d")


def _release_line(e: dict) -> str:
    bits = []
    if e["consensus"]:
        bits.append(f"cons {e['consensus']}")
    if e["previous"]:
        bits.append(f"prev {e['previous']}")
    return f"{e['when'].strftime('%H:%M')} {e['title']}" + (f" ({', '.join(bits)})" if bits else "")


def _earnings_line(e: dict, tags: list[str]) -> str:
    bits = []
    if e["market_cap"]:
        bits.append(f"${e['market_cap'] / 1e9:.1f}B")
    if e["eps_est"] is not None:
        bits.append(f"EPS est {e['eps_est']:.2f}")
    if e["iv"]:
        bits.append(f"IV {e['iv']:.0f}" + (f" (rank {e['iv_rank']:.0f})" if e["iv_rank"] is not None else ""))
    tag = f" ({'/'.join(tags)})" if tags else ""
    return f"{e['timing']} {e['symbol']} ({e['name']}){tag} -- " + ", ".join(bits)


def build_calendar(conn: sqlite3.Connection, today: date | None = None) -> dict:
    """{"title", "body"} for the week-ahead calendar message."""
    from moomoo import OpenQuoteContext

    today = today or date.today()
    begin, end = week_bounds(today)

    ctx = None
    try:
        ctx = OpenQuoteContext(
            host=os.environ.get("MOOMOO_OPEND_HOST", "127.0.0.1"),
            port=int(os.environ.get("MOOMOO_OPEND_PORT", "11111")),
            is_async_connect=True,
        )
        ctx.set_sync_query_connect_timeout(10)
    except Exception:  # noqa: BLE001 - the public fallbacks below still work without OpenD
        ctx = None

    lines = [f"Week ahead: {_day(begin)} to {_day(end)} (times ET)", ""]
    try:
        try:
            releases, src = economic_releases(begin, end, ctx)
            lines.append(f"ECONOMIC RELEASES -- high impact (source: {src})")
            if not releases:
                lines.append("  none this week")
            for day in sorted({e["when"].date() for e in releases}):
                lines.append(f"  {_day(day)}" + (" (TODAY)" if day == today else ""))
                lines += [f"    {_release_line(e)}" for e in releases if e["when"].date() == day]
        except Exception:  # noqa: BLE001
            lines.append("ECONOMIC RELEASES: unavailable (Moomoo and ForexFactory both failed)")

        try:
            fed = fed_events(begin, end)
            lines += ["", "FED / FOMC"]
            # Individual speakers are a wall of text in a phone message, so
            # they're folded into one line per day; anything that isn't a
            # plain "FOMC Member X Speaks" (minutes, the statement, the
            # Chair) keeps its own line.
            speakers: dict[date, list[str]] = {}
            other = []
            for e in fed:
                m = _SPEAKER_RE.match(e["title"])
                if m:
                    speakers.setdefault(e["when"].date(), []).append(f"{m.group(1)} {e['when'].strftime('%H:%M')}")
                else:
                    other.append(e)
            for e in other:
                lines.append(f"  {_day(e['when'])} {_release_line(e)}")
            for day, names in speakers.items():
                lines.append(f"  {_day(day)} speakers: " + ", ".join(names))
            if not fed:
                lines.append("  nothing scheduled")
        except Exception:  # noqa: BLE001
            lines += ["", "FED / FOMC: unavailable"]

        lines += ["", f"EARNINGS -- your positions, EMA shortlist, and ${BIG_CAP_USD / 1e9:.0f}B+"]
        try:
            events, src = earnings_this_week(begin, end, ctx)
            held, short = held_underlyings(conn), shortlist_symbols(conn)
            picked = []
            for e in events:
                if e["symbol"].endswith(".V"):
                    continue  # voting-share duplicate of the same company (MKC.V next to MKC)
                tags =(["HELD"] if e["symbol"] in held else []) + (["SHORTLIST"] if e["symbol"] in short else [])
                if tags or e["market_cap"] >= BIG_CAP_USD:
                    picked.append((e, tags))
            picked.sort(key=lambda p: (p[0]["date"], -p[0]["market_cap"]))
            total = len(picked)
            lines[-1] += f" (source: {src})"
            for day in sorted({p[0]["date"] for p in picked[:MAX_EARNINGS_LINES]}):
                lines.append(f"  {_day(day)}" + (" (TODAY)" if day == today else ""))
                lines += [f"    {_earnings_line(e, t)}" for e, t in picked[:MAX_EARNINGS_LINES] if e["date"] == day]
            if not picked:
                lines.append("  none this week")
            elif total > MAX_EARNINGS_LINES:
                lines.append(f"  ...and {total - MAX_EARNINGS_LINES} more")
        except Exception:  # noqa: BLE001
            lines.append("  unavailable (Moomoo and Nasdaq both failed)")
    finally:
        if ctx is not None:
            ctx.close()

    return {"title": f"Week ahead {today.isoformat()}", "body": "\n".join(lines)}
