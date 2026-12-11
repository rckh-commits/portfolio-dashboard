import json
import os
import re
import shutil
import tempfile
from datetime import date
from pathlib import Path
from urllib.parse import quote, urlencode

from dotenv import load_dotenv
from fastapi import FastAPI, Form, Request, UploadFile
from markupsafe import Markup
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from apscheduler.schedulers.background import BackgroundScheduler

# Must run before any of this app's own modules import -- several read env
# vars (e.g. GEMINI_MODEL) as a module-level constant at import time, not
# lazily per-call, so loading .env any later leaves them silently stuck on
# their hardcoded fallback regardless of what .env actually says.
load_dotenv()

from . import allocations, backup, congress, crypto, cryptoquant, daily_digest, daily_pnl, db, earnings_calls, expiry_digest, filings, fundamentals, gex, insiders, journal, leap, moomoo_history, moomoo_sync, news_scanner, notify, pricing, screener, stats, swing_scanner, tiger_sync, wheel_tracker

APP_DIR = Path(__file__).resolve().parent

app = FastAPI(title="Portfolio Dashboard")
app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")
templates = Jinja2Templates(directory=APP_DIR / "templates")
templates.env.filters["money"] = lambda v, d=2: f"{v:,.{d}f}"
templates.env.filters["pct"] = lambda v, d=0: f"{v * 100:,.{d}f}%"
templates.env.filters["from_json"] = json.loads
templates.env.filters["tojson"] = lambda v: Markup(json.dumps(v))
templates.env.filters["ticker"] = lambda s: s.split(".", 1)[1] if s and "." in s else s


def _gex_unit(v: float) -> str:
    av = abs(v)
    if av >= 1_000_000_000:
        return f"{v / 1_000_000_000:,.2f}B"
    if av >= 1_000_000:
        return f"{v / 1_000_000:,.2f}M"
    if av >= 1_000:
        return f"{v / 1_000:,.2f}K"
    return f"{v:,.2f}"


templates.env.filters["gexunit"] = _gex_unit


def _asset_version(rel_path: str) -> int:
    try:
        return int((APP_DIR / "static" / rel_path).stat().st_mtime)
    except OSError:
        return 0


templates.env.globals["asset_version"] = _asset_version

_scheduler = BackgroundScheduler()


def _scheduled_scan() -> None:
    conn = db.get_connection()
    try:
        screener.run_scan(conn)
    finally:
        conn.close()


def _scheduled_gex_check() -> None:
    conn = db.get_connection()
    try:
        gex.run_position_check(conn)
    finally:
        conn.close()


def _scheduled_insider_scan() -> None:
    conn = db.get_connection()
    try:
        insiders.scan(conn)
    finally:
        conn.close()


def _scheduled_news_scan() -> None:
    conn = db.get_connection()
    try:
        news_scanner.scan(conn)
    finally:
        conn.close()


def _scheduled_congress_scan() -> None:
    conn = db.get_connection()
    try:
        congress.scan(conn)
    finally:
        conn.close()


def _scheduled_daily_digest() -> None:
    conn = db.get_connection()
    try:
        daily_digest.send_daily_digest(conn)
    finally:
        conn.close()


def _scheduled_expiry_digest() -> None:
    conn = db.get_connection()
    try:
        expiry_digest.send_weekly_digest(conn)
    finally:
        conn.close()


def _scheduled_swing_scan() -> None:
    conn = db.get_connection()
    try:
        swing_scanner.send_swing_digest(conn)
    finally:
        conn.close()


def _scheduled_leap_scan() -> None:
    conn = db.get_connection()
    try:
        leap.send_leap_alerts(conn)
    finally:
        conn.close()


def _scheduled_position_sync() -> None:
    """Runs moomoo_sync.run_auto_sync and pushes one Telegram alert per
    change so opens/closes/updates surface on their own -- no more having
    to visit /sync/moomoo and tick rows by hand. Titles bake in the actual
    fill price/date (not just the symbol), so a position that's opened,
    closed, and reopened the same day gets a distinct alert for each real
    event rather than colliding on the alerts table's dedup key."""
    conn = db.get_connection()
    try:
        result = moomoo_sync.run_auto_sync(conn)
        today = date.today().isoformat()

        if result["skipped"]:
            notify.create_alert(
                conn, "trade_sync", None, f"Position sync skipped ({today})", result["reason"], severity="watch",
            )
            return

        for row in result["created"]:
            notify.create_alert(
                conn, "trade_sync", row["symbol"],
                f"Position opened: {row['symbol']} {row['quantity']:g}@{row['entry_price']:.2f} ({today})",
                f"{row.get('name', '')} -- {row['side']}, {row['asset_class']}",
                severity="watch",
            )
        for row in result["updated"]:
            notify.create_alert(
                conn, "trade_sync", row["symbol"],
                f"Position updated: {row['symbol']} now {row['quantity']:g}@{row['entry_price']:.2f} ({today})",
                f"Was {row['existing_quantity']:g}@{row['existing_entry_price']:.2f}",
                severity="watch",
            )
        for row in result["closed"]:
            notify.create_alert(
                conn, "trade_sync", row["symbol"],
                f"Position closed: {row['symbol']} exit {row['exit_price']:.2f} on {row['exit_date']}",
                f"{row.get('name', '')} -- {row['quantity']:g} @ entry {row['entry_price']:.2f}",
                severity="watch",
            )
        for row in result["needs_review"]:
            notify.create_alert(
                conn, "trade_sync", row["symbol"],
                f"Position may have closed: {row['symbol']} -- please review ({today})",
                "No confirmed closing fill turned up in recent deal history, so this wasn't auto-closed -- "
                "check /sync/moomoo to confirm and set the real exit price/date.",
                severity="watch",
            )
    finally:
        conn.close()


@app.on_event("startup")
def on_startup() -> None:
    db.init_db()
    interval = int(os.environ.get("SCREENER_INTERVAL_MINUTES", "60"))
    if not _scheduler.get_jobs():
        _scheduler.add_job(_scheduled_scan, "interval", minutes=interval, id="screener_scan")
        _scheduler.add_job(
            _scheduled_gex_check, "cron", day_of_week="mon-fri", hour=9, minute=35,
            timezone="America/New_York", id="gex_check_open",
        )
        _scheduler.add_job(
            _scheduled_gex_check, "cron", day_of_week="mon-fri", hour=16, minute=5,
            timezone="America/New_York", id="gex_check_close",
        )
        _scheduler.add_job(
            _scheduled_insider_scan, "cron", day_of_week="mon-fri", hour=7, minute=15,
            timezone="America/New_York", id="insider_scan",
        )
        _scheduler.add_job(
            _scheduled_news_scan, "cron", day_of_week="mon-fri", hour=7, minute=0,
            timezone="America/New_York", id="news_scan",
        )
        _scheduler.add_job(
            _scheduled_congress_scan, "cron", day_of_week="mon-fri", hour=7, minute=20,
            timezone="America/New_York", id="congress_scan",
        )
        _scheduler.add_job(
            _scheduled_expiry_digest, "cron", day_of_week="mon", hour=7, minute=5,
            timezone="America/New_York", id="expiry_digest",
        )
        _scheduler.add_job(
            _scheduled_daily_digest, "cron", day_of_week="mon-fri", hour=8, minute=30,
            timezone="America/New_York", id="daily_digest",
        )
        # 5 minutes after each hourly candle closes (10:30-16:00 ET) --
        # 9:35 is skipped since the 9:30 bar is only 5 minutes old by then
        # and the ema20_trend_setups shortlist it depends on is a daily scan
        # that may not have run yet that early.
        _scheduler.add_job(
            _scheduled_swing_scan, "cron", day_of_week="mon-fri", hour="10-16", minute=35,
            timezone="America/New_York", id="swing_scan",
        )
        # Weekly RSI moves with the week's closing price, so check once a day
        # after the close; the alert is once per ticker per ISO week.
        _scheduler.add_job(
            _scheduled_leap_scan, "cron", day_of_week="mon-fri", hour=16, minute=20,
            timezone="America/New_York", id="leap_scan",
        )
        _scheduler.add_job(
            _scheduled_position_sync, "cron", day_of_week="mon-fri", hour="9-16", minute="*/15",
            timezone="America/New_York", id="position_sync",
        )
        _scheduler.start()


@app.on_event("shutdown")
def on_shutdown() -> None:
    _scheduler.shutdown(wait=False)


def _get_trade_or_404(conn, trade_id: int):
    row = conn.execute("SELECT * FROM trades WHERE id = ?", (trade_id,)).fetchone()
    return row


def _sort_rows(rows: list, columns: dict, sort: str, direction: str) -> list:
    key_fn = columns.get(sort)
    if key_fn is None:
        return rows
    return sorted(
        rows,
        key=lambda r: ((key_fn(r) is None), key_fn(r) if key_fn(r) is not None else 0),
        reverse=(direction == "desc"),
    )


def _sort_helpers(request: Request, current_sort: str, current_dir: str):
    def link(col: str) -> str:
        new_dir = "desc" if (col == current_sort and current_dir == "asc") else "asc"
        params = dict(request.query_params)
        params["sort"] = col
        params["dir"] = new_dir
        return "?" + urlencode(params)

    def indicator(col: str) -> str:
        if col != current_sort:
            return ""
        return " ▲" if current_dir == "asc" else " ▼"

    return link, indicator


CURRENCY_BY_SYMBOL_PREFIX = {
    "US": "USD", "HK": "HKD", "SG": "SGD", "CN": "CNH", "SH": "CNH", "SZ": "CNH",
    "JP": "JPY", "AU": "AUD", "CA": "CAD", "MY": "MYR",
}

ASSET_CLASS_LABELS = {
    "stock": "Stocks", "etf": "ETFs", "option": "Options",
    "future": "Futures", "crypto": "Crypto", "forex": "Forex",
}


def _position_currency(symbol: str) -> str:
    prefix = symbol.split(".", 1)[0] if "." in symbol else ""
    return CURRENCY_BY_SYMBOL_PREFIX.get(prefix, prefix or "Other")


def _sum_field(items: list[dict], field: str) -> float | None:
    values = [p[field] for p in items if p[field] is not None]
    return sum(values) if values else None


def _bucket_key(p: dict, structured_groups: set[str]) -> str:
    group = p["strategy_group"]
    if group in structured_groups:
        return "structured"
    return p["trade"]["asset_class"]


def _bucket_label(key: str) -> str:
    if key == "structured":
        return "Structured Trades"
    return ASSET_CLASS_LABELS.get(key, key.title())


def _subgroup_by_strategy(bucket_positions: list[dict]) -> list[dict]:
    """Within one type/currency bucket, clusters positions sharing a
    strategy_group into their own sub-header -- but only when that group has
    more than one member in this bucket, so a lone position with a group tag
    doesn't get a pointless one-row header of its own. Preserves order: a
    group's header sits wherever its first member appears."""
    counts: dict[str, int] = {}
    for p in bucket_positions:
        group = p["strategy_group"]
        if group:
            counts[group] = counts.get(group, 0) + 1

    items: list[dict] = []
    group_index: dict[str, dict] = {}
    for p in bucket_positions:
        group = p["strategy_group"]
        if group and counts[group] >= 2:
            item = group_index.get(group)
            if item is None:
                item = {"name": group, "positions": []}
                group_index[group] = item
                items.append(item)
            item["positions"].append(p)
        else:
            items.append({"name": None, "positions": [p]})

    for item in items:
        item["market_value"] = _sum_field(item["positions"], "market_value")
        item["unrealized_pnl"] = _sum_field(item["positions"], "unrealized_pnl")
        item["daily_pnl"] = _sum_field(item["positions"], "daily_pnl")
    return items


def _group_positions(positions: list[dict]) -> list[dict]:
    """Organizes positions into a Currency -> Type -> Strategy hierarchy
    (each level collapsible, each carrying its own combined market value /
    unrealized P/L). "Type" is normally the asset_class (Stocks, Options,
    ...), but a strategy_group whose legs span more than one asset_class --
    a covered call's stock + short call, a collar, etc. -- is pulled into
    its own "Structured Trades" bucket instead of being split across the
    per-type ones, since scattering a single structure's legs into separate
    sections would hide the fact that they're one position. Within every
    bucket (structured or not), positions sharing a strategy_group with
    another member of that same bucket get their own sub-header too -- a
    two-leg vertical spread or calendar spread in the Options bucket
    clusters together the same way a covered call's legs do in Structured
    Trades. A strategy_group with only one member in a bucket, or no
    strategy_group at all, stays a plain unheadered row."""
    group_classes: dict[str, set[str]] = {}
    for p in positions:
        group = p["strategy_group"]
        if group:
            group_classes.setdefault(group, set()).add(p["trade"]["asset_class"])
    structured_groups = {g for g, classes in group_classes.items() if len(classes) > 1}

    currency_order: list[str] = []
    by_currency: dict[str, list[dict]] = {}
    for p in positions:
        currency = _position_currency(p["trade"]["symbol"])
        if currency not in by_currency:
            by_currency[currency] = []
            currency_order.append(currency)
        by_currency[currency].append(p)

    blocks: list[dict] = []
    for currency in currency_order:
        currency_positions = by_currency[currency]

        type_order: list[str] = []
        by_type: dict[str, list[dict]] = {}
        for p in currency_positions:
            key = _bucket_key(p, structured_groups)
            if key not in by_type:
                by_type[key] = []
                type_order.append(key)
            by_type[key].append(p)

        type_blocks = []
        for key in type_order:
            type_positions = by_type[key]
            type_blocks.append(
                {
                    "key": f"{currency}::{key}",
                    "label": _bucket_label(key),
                    "positions": type_positions,
                    "subgroups": _subgroup_by_strategy(type_positions),
                    "market_value": _sum_field(type_positions, "market_value"),
                    "unrealized_pnl": _sum_field(type_positions, "unrealized_pnl"),
                    "daily_pnl": _sum_field(type_positions, "daily_pnl"),
                }
            )
        blocks.append(
            {
                "currency": currency,
                "types": type_blocks,
                "market_value": _sum_field(currency_positions, "market_value"),
                "unrealized_pnl": _sum_field(currency_positions, "unrealized_pnl"),
                "daily_pnl": _sum_field(currency_positions, "daily_pnl"),
            }
        )
    return blocks


POSITION_SORT_COLUMNS = {
    "symbol": lambda p: p["trade"]["symbol"],
    "strategy_group": lambda p: p["strategy_group"] or "",
    "asset_class": lambda p: p["trade"]["asset_class"],
    "side": lambda p: p["trade"]["side"],
    "quantity": lambda p: p["quantity"],
    "entry_price": lambda p: p["trade"]["entry_price"],
    "mark": lambda p: p["quote"]["price"],
    "source": lambda p: p["quote"]["source"] or "",
    "market_value": lambda p: p["market_value"],
    "unrealized_pnl": lambda p: p["unrealized_pnl"],
    "daily_pnl": lambda p: p["daily_pnl"],
}

TRADE_SORT_COLUMNS = {
    "symbol": lambda t: t["symbol"],
    "asset_class": lambda t: t["asset_class"],
    "side": lambda t: t["side"],
    "quantity": lambda t: t["quantity"],
    "entry_price": lambda t: t["entry_price"],
    "entry_date": lambda t: t["entry_date"],
    "exit_price": lambda t: t["exit_price"],
    "exit_date": lambda t: t["exit_date"],
    "status": lambda t: t["status"],
    "r_multiple": lambda t: t["r_multiple"],
    "setup_tag": lambda t: t["setup_tag"] or "",
    "mistake_tag": lambda t: t["mistake_tag"] or "",
}

REALIZED_SORT_COLUMNS = {
    "symbol": lambda r: r["trade"]["symbol"],
    "strategy_group": lambda r: r["trade"]["strategy_group"] or "",
    "asset_class": lambda r: r["trade"]["asset_class"],
    "side": lambda r: r["trade"]["side"],
    "quantity": lambda r: r["trade"]["quantity"],
    "entry_price": lambda r: r["trade"]["entry_price"],
    "exit_price": lambda r: r["trade"]["exit_price"],
    "entry_date": lambda r: r["trade"]["entry_date"],
    "exit_date": lambda r: r["trade"]["exit_date"],
    "fees": lambda r: r["trade"]["fees"],
    "realized_pnl": lambda r: r["realized_pnl"],
    "r_multiple": lambda r: r["trade"]["r_multiple"],
}

JOURNAL_SORT_COLUMNS = {
    "date": lambda e: e["display_date"],
    "pnl": lambda e: e["pnl"],
    "symbol": lambda e: e["trade_symbol"] or "",
}


# ---------------------------------------------------------------- Dashboard

@app.get("/")
def dashboard(request: Request):
    conn = db.get_connection()
    try:
        open_trades = conn.execute(
            "SELECT * FROM trades WHERE status = 'open' ORDER BY entry_date DESC"
        ).fetchall()

        positions = []
        total_value = 0.0
        total_cost = 0.0
        total_unrealized = 0.0
        has_priced_position = False
        allocation: dict[str, float] = {}

        pairs = [(t["symbol"], t["asset_class"]) for t in open_trades]
        quotes = pricing.get_prices(conn, pairs)
        daily = daily_pnl.daily_pnl_summary(conn, open_trades, quotes)
        slices = allocations.expand_positions(conn, open_trades)

        for s in slices:
            t = s["trade"]
            quote = quotes[(t["symbol"], t["asset_class"])]
            price = quote["price"]
            multiplier = stats.contract_multiplier(t["asset_class"])
            qty = s["quantity"]
            cost_basis = t["entry_price"] * qty * multiplier
            sign = 1 if t["side"] == "long" else -1
            market_value = price * qty * multiplier if price is not None else None
            unrealized_pnl = (
                sign * (price - t["entry_price"]) * qty * multiplier
                if price is not None
                else None
            )
            baseline_price = daily_pnl.get_baseline(conn, t["symbol"], t["asset_class"])
            position_daily_pnl = (
                sign * (price - baseline_price) * qty * multiplier
                if price is not None and baseline_price is not None
                else None
            )

            positions.append(
                {
                    "trade": t,
                    "quantity": qty,
                    "strategy_group": s["strategy_group"],
                    "is_allocation": s["is_allocation"],
                    "allocation_id": s["allocation_id"],
                    "has_allocations": s["has_allocations"],
                    "all_allocations": s["all_allocations"],
                    "remaining_qty": s["remaining_qty"],
                    "quote": quote,
                    "market_value": market_value,
                    "unrealized_pnl": unrealized_pnl,
                    "daily_pnl": position_daily_pnl,
                }
            )

            total_cost += cost_basis
            if market_value is not None:
                total_value += market_value
                allocation[t["asset_class"]] = allocation.get(t["asset_class"], 0) + market_value
            if unrealized_pnl is not None:
                total_unrealized += unrealized_pnl
                has_priced_position = True

        overview = stats.overview_stats(conn)

        sort = request.query_params.get("sort", "symbol")
        direction = request.query_params.get("dir", "asc")
        positions = _sort_rows(positions, POSITION_SORT_COLUMNS, sort, direction)
        sort_link, sort_indicator = _sort_helpers(request, sort, direction)
        position_blocks = _group_positions(positions)

        return templates.TemplateResponse(
            request,
            "dashboard.html",
            {
                "positions": positions,
                "position_blocks": position_blocks,
                "total_value": total_value,
                "total_cost": total_cost,
                "total_unrealized": total_unrealized if has_priced_position else None,
                "allocation": allocation,
                "overview": overview,
                "daily": daily,
                "sort_link": sort_link,
                "sort_indicator": sort_indicator,
                "alloc_error": request.query_params.get("alloc_error"),
            },
        )
    finally:
        conn.close()


@app.post("/prices/refresh")
def refresh_prices(force: bool = False):
    conn = db.get_connection()
    try:
        pricing.refresh_open_position_prices(conn, force_refresh=force)
    finally:
        conn.close()
    return RedirectResponse("/", status_code=303)


@app.post("/prices/manual")
def manual_price(symbol: str = Form(...), asset_class: str = Form(...), price: float = Form(...)):
    conn = db.get_connection()
    try:
        pricing.set_manual_price(conn, symbol, asset_class, price)
    finally:
        conn.close()
    return RedirectResponse("/", status_code=303)


# ------------------------------------------------------------------ Trades

@app.get("/trades")
def list_trades(request: Request, status: str = "all"):
    conn = db.get_connection()
    try:
        if status in ("open", "closed"):
            trades = conn.execute(
                "SELECT * FROM trades WHERE status = ? ORDER BY entry_date DESC", (status,)
            ).fetchall()
        else:
            trades = conn.execute("SELECT * FROM trades ORDER BY entry_date DESC").fetchall()

        sort = request.query_params.get("sort", "entry_date")
        direction = request.query_params.get("dir", "desc")
        trades = _sort_rows(trades, TRADE_SORT_COLUMNS, sort, direction)
        sort_link, sort_indicator = _sort_helpers(request, sort, direction)

        open_trades = conn.execute("SELECT * FROM trades WHERE status = 'open'").fetchall()
        pairs = [(t["symbol"], t["asset_class"]) for t in open_trades]
        quotes = pricing.get_prices(conn, pairs)
        daily = daily_pnl.daily_pnl_summary(conn, open_trades, quotes)

        return templates.TemplateResponse(
            request,
            "trades.html",
            {
                "trades": trades,
                "status": status,
                "sort_link": sort_link,
                "sort_indicator": sort_indicator,
                "daily": daily,
            },
        )
    finally:
        conn.close()


@app.get("/trades/new")
def new_trade_form(request: Request):
    prefill = {k: v for k, v in request.query_params.items()}
    return templates.TemplateResponse(request, "trade_form.html", {"trade": None, "prefill": prefill})


@app.post("/trades/new")
def create_trade(
    asset_class: str = Form(...),
    symbol: str = Form(...),
    side: str = Form(...),
    quantity: float = Form(...),
    entry_date: str = Form(...),
    entry_price: float = Form(...),
    stop_price: float | None = Form(None),
    target_price: float | None = Form(None),
    fees: float = Form(0),
    setup_tag: str | None = Form(None),
    strategy_group: str | None = Form(None),
    notes: str | None = Form(None),
):
    conn = db.get_connection()
    try:
        cur = conn.execute(
            """
            INSERT INTO trades
              (asset_class, symbol, side, quantity, entry_date, entry_price,
               stop_price, target_price, fees, setup_tag, strategy_group, notes)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                asset_class, symbol.upper(), side, quantity, entry_date, entry_price,
                stop_price, target_price, fees, setup_tag, strategy_group, notes,
            ),
        )
        conn.commit()
        trade_id = cur.lastrowid
    finally:
        conn.close()
    return RedirectResponse(f"/trades/{trade_id}", status_code=303)


@app.post("/trades/{trade_id}/group")
def set_trade_group(trade_id: int, strategy_group: str = Form(""), redirect_to: str = Form("/")):
    conn = db.get_connection()
    try:
        conn.execute(
            "UPDATE trades SET strategy_group = ?, updated_at = datetime('now') WHERE id = ?",
            (strategy_group or None, trade_id),
        )
        conn.commit()
    finally:
        conn.close()
    return RedirectResponse(redirect_to, status_code=303)


@app.post("/trades/bulk-update-groups")
def bulk_update_trade_groups(
    group_trade_ids: list[int] = Form(...),
    group_values: list[str] = Form(...),
    redirect_to: str = Form("/"),
):
    """One shared form spans every editable Group cell on the dashboard, so
    a single Save click (from any row) submits whatever's currently typed
    across all of them in one request -- edited or not, since writing back
    an unchanged value is a harmless no-op. Rows are matched up by position:
    group_trade_ids[i] goes with group_values[i], relying on the browser
    submitting same-named fields in DOM order (the two arrays are emitted
    from the same per-row loop, so they always line up).
    """
    conn = db.get_connection()
    try:
        for trade_id, value in zip(group_trade_ids, group_values):
            conn.execute(
                "UPDATE trades SET strategy_group = ?, updated_at = datetime('now') WHERE id = ?",
                (value.strip() or None, trade_id),
            )
        conn.commit()
    finally:
        conn.close()
    return RedirectResponse(redirect_to, status_code=303)


@app.get("/trades/{trade_id}")
def trade_detail(request: Request, trade_id: int):
    conn = db.get_connection()
    try:
        trade = _get_trade_or_404(conn, trade_id)
        entries = journal.list_entries(conn, trade_id=trade_id)

        gex_context = None
        if "SPX" in trade["symbol"].upper():
            entry_snapshot = gex.nearest_snapshot(conn, "SPX", trade["entry_date"])
            exit_snapshot = gex.nearest_snapshot(conn, "SPX", trade["exit_date"]) if trade["exit_date"] else None
            if entry_snapshot:
                gex_context = {"entry": entry_snapshot, "exit": exit_snapshot}

        trade_allocations = allocations.list_allocations(conn, trade_id)
        allocated_qty = sum(a["quantity"] for a in trade_allocations)
        remaining_qty = trade["quantity"] - allocated_qty

        return templates.TemplateResponse(
            request,
            "trade_detail.html",
            {
                "trade": trade,
                "entries": entries,
                "prompts": journal.PROMPTS,
                "gex_context": gex_context,
                "allocations": trade_allocations,
                "allocated_qty": allocated_qty,
                "remaining_qty": remaining_qty,
                "alloc_error": request.query_params.get("alloc_error"),
            },
        )
    finally:
        conn.close()


def _alloc_error_redirect(target: str, exc: Exception) -> RedirectResponse:
    base, _, frag = target.partition("#")
    sep = "&" if "?" in base else "?"
    frag = f"#{frag}" if frag else ""
    return RedirectResponse(f"{base}{sep}alloc_error={quote(str(exc))}{frag}", status_code=303)


@app.post("/trades/{trade_id}/allocations")
def add_trade_allocation(
    trade_id: int,
    strategy_group: str = Form(...),
    quantity: float = Form(...),
    redirect_to: str = Form(""),
):
    target = redirect_to or f"/trades/{trade_id}#allocations"
    conn = db.get_connection()
    try:
        try:
            allocations.add_allocation(conn, trade_id, strategy_group.strip(), quantity)
        except allocations.AllocationError as exc:
            return _alloc_error_redirect(target, exc)
    finally:
        conn.close()
    return RedirectResponse(target, status_code=303)


@app.post("/trades/{trade_id}/allocations/bulk")
def add_trade_allocations_bulk(
    trade_id: int,
    strategy_group: list[str] = Form(...),
    quantity: list[float] = Form(...),
    redirect_to: str = Form(""),
):
    target = redirect_to or f"/trades/{trade_id}#allocations"
    conn = db.get_connection()
    try:
        try:
            allocations.add_allocations_bulk(conn, trade_id, list(zip(strategy_group, quantity)))
        except allocations.AllocationError as exc:
            return _alloc_error_redirect(target, exc)
    finally:
        conn.close()
    return RedirectResponse(target, status_code=303)


@app.post("/trades/{trade_id}/allocations/{allocation_id}/delete")
def delete_trade_allocation(trade_id: int, allocation_id: int, redirect_to: str = Form("")):
    conn = db.get_connection()
    try:
        allocations.delete_allocation(conn, allocation_id)
    finally:
        conn.close()
    return RedirectResponse(redirect_to or f"/trades/{trade_id}#allocations", status_code=303)


@app.post("/trades/{trade_id}/update")
def update_trade(
    trade_id: int,
    quantity: float = Form(...),
    entry_price: float = Form(...),
    stop_price: float | None = Form(None),
    target_price: float | None = Form(None),
    setup_tag: str | None = Form(None),
    strategy_group: str | None = Form(None),
    notes: str | None = Form(None),
):
    conn = db.get_connection()
    try:
        conn.execute(
            """
            UPDATE trades SET quantity = ?, entry_price = ?, stop_price = ?, target_price = ?,
                   setup_tag = ?, strategy_group = ?, notes = ?, updated_at = datetime('now')
            WHERE id = ?
            """,
            (quantity, entry_price, stop_price, target_price, setup_tag, strategy_group, notes, trade_id),
        )
        conn.commit()
    finally:
        conn.close()
    return RedirectResponse(f"/trades/{trade_id}", status_code=303)


@app.post("/trades/{trade_id}/close")
def close_trade(
    trade_id: int,
    exit_date: str = Form(...),
    exit_price: float = Form(...),
    mistake_tag: str | None = Form(None),
    notes: str | None = Form(None),
):
    conn = db.get_connection()
    try:
        trade = _get_trade_or_404(conn, trade_id)
        merged_notes = notes if notes else trade["notes"]

        conn.execute(
            "UPDATE trades SET exit_date = ?, exit_price = ?, status = 'closed', "
            "mistake_tag = ?, notes = ?, updated_at = datetime('now') WHERE id = ?",
            (exit_date, exit_price, mistake_tag, merged_notes, trade_id),
        )
        conn.commit()

        updated = _get_trade_or_404(conn, trade_id)
        r_multiple = stats.compute_r_multiple(updated)
        conn.execute("UPDATE trades SET r_multiple = ? WHERE id = ?", (r_multiple, trade_id))
        conn.commit()
        allocations.ungroup_on_close(conn, updated)
        journal.reflect_on_trade(conn, trade_id)
    finally:
        conn.close()
    return RedirectResponse(f"/trades/{trade_id}", status_code=303)


@app.post("/trades/{trade_id}/reflect")
def trade_reflect(trade_id: int):
    conn = db.get_connection()
    try:
        journal.reflect_on_trade(conn, trade_id, force=True)
    finally:
        conn.close()
    return RedirectResponse(f"/trades/{trade_id}", status_code=303)


@app.post("/trades/{trade_id}/delete")
def delete_trade(trade_id: int):
    conn = db.get_connection()
    try:
        conn.execute("DELETE FROM trades WHERE id = ?", (trade_id,))
        conn.commit()
    finally:
        conn.close()
    return RedirectResponse("/trades", status_code=303)


# --------------------------------------------------------------- Positions

@app.get("/positions")
def positions_page(request: Request):
    """Visual options position map, per underlying ticker: every open leg
    plotted by expiry (x) and strike (y), so a multi-leg spread stops
    being a bare 'Legs: 3' count and becomes something you can actually
    see the shape of. Any accompanying stock/ETF leg on the same
    underlying (e.g. covered shares under a short call) is listed
    alongside, not plotted -- it has no strike/expiry to place on the
    map."""
    conn = db.get_connection()
    try:
        open_trades = conn.execute(
            "SELECT * FROM trades WHERE status = 'open' ORDER BY symbol, entry_date"
        ).fetchall()

        by_underlying: dict[str, dict] = {}
        for t in open_trades:
            underlying, _ = gex.parse_position_ticker(t["symbol"], t["asset_class"])
            bucket = by_underlying.setdefault(underlying, {"options": [], "other": []})
            detail = gex.parse_option_details(t["symbol"]) if t["asset_class"] == "option" else None
            if detail:
                bucket["options"].append(
                    {
                        "trade_id": t["id"],
                        "symbol": t["symbol"],
                        "expiry": detail["expiry"],
                        "strike": detail["strike"],
                        "type": detail["type"],
                        "side": t["side"],
                        "quantity": t["quantity"],
                        "entry_price": t["entry_price"],
                        "entry_date": t["entry_date"],
                        "strategy_group": t["strategy_group"],
                    }
                )
            else:
                bucket["other"].append(t)

        # Only underlyings with at least one option leg get a map -- a
        # plain stock/ETF-only holding has nothing to plot.
        underlyings = sorted(u for u, b in by_underlying.items() if b["options"])
        pairs = [(f"US.{u}", "stock") for u in underlyings]
        quotes = pricing.get_prices(conn, pairs) if pairs else {}

        tickers = []
        for underlying in underlyings:
            bucket = by_underlying[underlying]
            tickers.append(
                {
                    "underlying": underlying,
                    "options": sorted(bucket["options"], key=lambda o: (o["expiry"], o["strike"])),
                    "other": bucket["other"],
                    "spot": quotes.get((f"US.{underlying}", "stock"), {}).get("price"),
                }
            )

        return templates.TemplateResponse(request, "positions.html", {"tickers": tickers})
    finally:
        conn.close()


# ------------------------------------------------------------- Realized P/L

@app.get("/realized")
def realized_pnl_page(request: Request):
    conn = db.get_connection()
    try:
        overview = stats.overview_stats(conn)
        closed = stats.closed_trades(conn)
        rows = [{"trade": t, "realized_pnl": stats.realized_pnl(t)} for t in closed]

        sort = request.query_params.get("sort", "exit_date")
        direction = request.query_params.get("dir", "desc")
        rows = _sort_rows(rows, REALIZED_SORT_COLUMNS, sort, direction)
        sort_link, sort_indicator = _sort_helpers(request, sort, direction)

        return templates.TemplateResponse(
            request,
            "realized.html",
            {
                "rows": rows,
                "overview": overview,
                "sort_link": sort_link,
                "sort_indicator": sort_indicator,
            },
        )
    finally:
        conn.close()


# --------------------------------------------------------------- Strategies

@app.get("/strategies")
def strategies(request: Request):
    conn = db.get_connection()
    try:
        # Closed trades group by their own strategy_group field directly (they
        # aren't split-allocatable). Open trades go through the same
        # allocation expansion the dashboard uses, so a position split across
        # several groups (e.g. 100 of 400 META shares per covered call) shows
        # up correctly in each group it was allocated to.
        closed_rows = conn.execute(
            "SELECT * FROM trades WHERE status = 'closed' AND strategy_group IS NOT NULL AND strategy_group != '' "
            "ORDER BY strategy_group, entry_date"
        ).fetchall()
        open_trades = conn.execute(
            "SELECT * FROM trades WHERE status = 'open' ORDER BY entry_date"
        ).fetchall()
        open_slices = [s for s in allocations.expand_positions(conn, open_trades) if s["strategy_group"]]

        groups: dict[str, list] = {}
        for t in closed_rows:
            groups.setdefault(t["strategy_group"], []).append({"trade": t, "quantity": t["quantity"]})
        for s in open_slices:
            groups.setdefault(s["strategy_group"], []).append({"trade": s["trade"], "quantity": s["quantity"]})

        open_pairs = list({
            (item["trade"]["symbol"], item["trade"]["asset_class"])
            for legs in groups.values()
            for item in legs
            if item["trade"]["status"] == "open"
        })
        quotes = pricing.get_prices(conn, open_pairs) if open_pairs else {}

        strategy_list = []
        for name, legs in groups.items():
            total_pnl = 0.0
            leg_rows = []
            payoff_legs = []
            for item in legs:
                t = item["trade"]
                qty = item["quantity"]
                multiplier = stats.contract_multiplier(t["asset_class"])
                sign = 1 if t["side"] == "long" else -1
                if t["status"] == "closed":
                    pnl = sign * (t["exit_price"] - t["entry_price"]) * qty * multiplier - t["fees"]
                    mark = t["exit_price"]
                else:
                    quote = quotes.get((t["symbol"], t["asset_class"]), {})
                    price = quote.get("price")
                    pnl = (
                        sign * (price - t["entry_price"]) * qty * multiplier
                        if price is not None
                        else None
                    )
                    mark = price
                    # Theoretical max profit/loss reflects the position as
                    # it stands now -- only still-open legs project forward;
                    # a closed leg already realized its own P&L above.
                    detail = gex.parse_option_details(t["symbol"]) if t["asset_class"] == "option" else None
                    payoff_legs.append(
                        {
                            "type": detail["type"] if detail else "stock",
                            "strike": detail["strike"] if detail else None,
                            "expiry": detail["expiry"] if detail else None,
                            "side": t["side"],
                            "quantity": qty,
                            "entry_price": t["entry_price"],
                            "multiplier": multiplier,
                        }
                    )
                if pnl is not None:
                    total_pnl += pnl
                leg_rows.append({"trade": t, "quantity": qty, "pnl": pnl, "mark": mark})
            payoff = stats.theoretical_payoff_range(payoff_legs) if payoff_legs else None
            strategy_list.append({"name": name, "legs": leg_rows, "total_pnl": total_pnl, "payoff": payoff})

        # Once every leg in a strategy is closed, it's realized (tracked at
        # /realized) rather than a live position -- drop it here so this
        # page only ever shows what's still actually on. A strategy with a
        # mix of open/closed legs (a partial close) still counts as "on".
        strategy_list = [s for s in strategy_list if any(leg["trade"]["status"] == "open" for leg in s["legs"])]

        strategy_list.sort(key=lambda s: s["name"])
        return templates.TemplateResponse(request, "strategies.html", {"strategies": strategy_list})
    finally:
        conn.close()


@app.post("/strategies/auto-classify")
def strategies_auto_classify():
    conn = db.get_connection()
    try:
        allocations.auto_classify_strategies(conn)
    finally:
        conn.close()
    return RedirectResponse("/strategies", status_code=303)


# ------------------------------------------------------------- SPX Calendar

FAVORITE_TICKERS = ["SPX", "SPY", "QQQ", "IWM"]

# The dealer-positioning assumption behind GEX holds up best for deep,
# mostly-institutional index/ETF flow and a handful of mega-caps with huge
# options markets; it's not reliable for thinner single names. Any ticker
# outside this set still works, just with a caveat shown on the page.
GEX_RELIABLE_TICKERS = set(FAVORITE_TICKERS) | {
    "AAPL", "MSFT", "NVDA", "AMZN", "META", "GOOG", "GOOGL", "TSLA",
}

_TICKER_RE = re.compile(r"^[A-Z][A-Z.]{0,9}$")


@app.get("/spx-calendar")
def spx_calendar(request: Request, ticker: str = "SPX", strike: float | None = None, force_refresh: bool = False):
    ticker = ticker.upper().strip()
    if not _TICKER_RE.match(ticker):
        ticker = "SPX"

    is_crypto = ticker in crypto.CRYPTO_TICKERS

    conn = db.get_connection()
    try:
        result = None
        error = None
        vol_stats = None
        key_levels = []
        open_positions = []
        recent_snapshots = []

        positioning = None
        if is_crypto:
            try:
                result = crypto.analyze(ticker, force_refresh=force_refresh)
                vol_stats = crypto.volatility_stats(ticker)
                key_levels = crypto.key_price_levels(ticker)
            except crypto.CryptoError as exc:
                error = str(exc)
            try:
                positioning = cryptoquant.positioning_snapshot(ticker)
            except Exception:  # noqa: BLE001 - supplementary panel, not worth failing the page over
                positioning = None
        else:
            try:
                result = gex.analyze(ticker, strike, force_refresh=force_refresh)
                gex.save_snapshot(conn, result)
                vol_stats = gex.underlying_volatility_stats(ticker)
                key_levels = gex.key_price_levels(ticker, target_spot=result["spot"])
            except gex.GexError as exc:
                error = str(exc)

            if result is not None:
                rows = conn.execute(
                    "SELECT * FROM trades WHERE status = 'open' AND symbol LIKE ? "
                    "ORDER BY strategy_group, entry_date",
                    (f"%{ticker}%",),
                ).fetchall()
                groups: dict[str, list] = {}
                for t in rows:
                    groups.setdefault(t["strategy_group"] or t["symbol"], []).append(t)
                for name, legs in groups.items():
                    earliest_entry = min(t["entry_date"] for t in legs)
                    entry_snapshot = gex.nearest_snapshot(conn, ticker, earliest_entry)
                    open_positions.append(
                        {
                            "name": name,
                            "legs": legs,
                            "entry_snapshot": entry_snapshot,
                            "regime_changed": bool(entry_snapshot) and entry_snapshot["regime"] != result["regime"],
                        }
                    )

            recent_snapshots = conn.execute(
                "SELECT * FROM gex_snapshots WHERE ticker = ? ORDER BY captured_at DESC LIMIT 10",
                (ticker,),
            ).fetchall()

        return templates.TemplateResponse(
            request,
            "spx_calendar.html",
            {
                "ticker": ticker,
                "strike": strike,
                "tickers": FAVORITE_TICKERS,
                "crypto_tickers": sorted(crypto.CRYPTO_TICKERS),
                "is_crypto": is_crypto,
                "gex_reliable": ticker in GEX_RELIABLE_TICKERS,
                "result": result,
                "error": error,
                "vol_stats": vol_stats,
                "key_levels": key_levels,
                "positioning": positioning,
                "open_positions": open_positions,
                "recent_snapshots": recent_snapshots,
                "short_range": gex.SHORT_DTE_RANGE,
                "long_range": gex.LONG_DTE_RANGE,
            },
        )
    finally:
        conn.close()


@app.post("/spx-calendar/structure")
def spx_calendar_structure(ticker: str = Form(...), goal: str = Form(...)):
    """Backs the "What are you trying to achieve?" box: maps free-text
    goal -> one of the Strategy Builder's six real strategy types, using
    this ticker's live spot/GEX/vol/key-levels/market-maker-range as
    context. Crypto tickers don't reach this route -- that input is
    inside the same template block already gated to not-is_crypto, since
    there's no Strategy Builder to load a result into there."""
    ticker = ticker.upper().strip()
    if not _TICKER_RE.match(ticker):
        return JSONResponse({"error": "Invalid ticker."}, status_code=400)
    if not goal.strip():
        return JSONResponse({"error": "Describe what you're trying to achieve first."}, status_code=400)

    try:
        result = gex.analyze(ticker)
        vol_stats = gex.underlying_volatility_stats(ticker)
        key_levels = gex.key_price_levels(ticker, target_spot=result["spot"])
    except gex.GexError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    context = {
        "spot": result["spot"],
        "regime": result["regime"],
        "verdict": result["verdict"],
        "flip_level": result["flip_level"],
        "iv": vol_stats["iv"] if vol_stats else None,
        "iv_rank": vol_stats["iv_rank"] if vol_stats else None,
        "hv": vol_stats["hv_windows"][0]["value"] if vol_stats else None,
        "key_levels": key_levels,
        "mm_range": result["market_maker_ranges"][0] if result["market_maker_ranges"] else None,
    }

    suggestion = gex.suggest_strategy(ticker, goal, context)
    if suggestion is None:
        return JSONResponse({"error": "GEMINI_API_KEY not configured."}, status_code=400)
    if suggestion.get("error"):
        return JSONResponse({"error": suggestion["error"]}, status_code=502)
    return JSONResponse(suggestion)


# --------------------------------------------------------------- Calculator

@app.get("/calculator")
def calculator(request: Request):
    conn = db.get_connection()
    try:
        stock_trades = conn.execute(
            "SELECT * FROM trades WHERE status = 'open' AND asset_class IN ('stock','etf') "
            "ORDER BY symbol"
        ).fetchall()
        pairs = [(t["symbol"], t["asset_class"]) for t in stock_trades]
        quotes = pricing.get_prices(conn, pairs) if pairs else {}

        positions = [
            {
                "symbol": t["symbol"],
                "quantity": t["quantity"],
                "entry_price": t["entry_price"],
                "mark": quotes.get((t["symbol"], t["asset_class"]), {}).get("price"),
            }
            for t in stock_trades
        ]

        return templates.TemplateResponse(
            request, "calculator.html", {"positions_json": json.dumps(positions)}
        )
    finally:
        conn.close()


# ------------------------------------------------------------------- Stock

# Moomoo's report_list interleaves quarterly periods with an annual "FY"
# summary (confirmed live: e.g. "2026/Q3", "2026/Q2", "2026/Q1", "2025/FY",
# "2025/Q4", ...) -- NOT a clean quarterly sequence. QoQ/YoY comparisons
# below match periods by parsed (year, quarter) label rather than by list
# position, since a positional "4 back" would silently land on the wrong
# period (or an FY row) as soon as one of these summaries is in the way.
_PERIOD_RE = re.compile(r"^(\d{4})/(Q[1-4]|FY)$")


def _qoq_label(label: str) -> str | None:
    m = _PERIOD_RE.match(label or "")
    if not m:
        return None
    year, q = int(m.group(1)), m.group(2)
    if q == "FY":
        return None  # no "prior quarter" for an annual summary
    if q == "Q1":
        return f"{year - 1}/Q4"
    return f"{year}/Q{int(q[1]) - 1}"


def _yoy_label(label: str) -> str | None:
    m = _PERIOD_RE.match(label or "")
    if not m:
        return None
    year, q = int(m.group(1)), m.group(2)
    return f"{year - 1}/{q}"


def _pct_change(current, prior) -> float | None:
    if not isinstance(current, (int, float)) or not isinstance(prior, (int, float)) or prior == 0:
        return None
    return (current - prior) / abs(prior)


def _pivot_statement(statement: dict | None, max_periods: int = 8) -> dict | None:
    if not statement or not statement.get("report_list"):
        return None

    all_periods = statement["report_list"]
    all_labels = [p["period_text"] for p in all_periods]
    label_index = {label: i for i, label in enumerate(all_labels)}
    period_labels = all_labels[:max_periods]

    display_names = {}
    for item in statement.get("structure_list", []):
        display_names[item["field_id"]] = item["display_name"]

    # Collected over the FULL fetched history (not just the displayed
    # window) so a comparison target -- especially YoY, always a full year
    # back -- is available even when it falls outside what's shown.
    values_by_field: dict[int, list] = {}
    for period in all_periods:
        seen = set()
        for item in period.get("item_list", []):
            values_by_field.setdefault(item["field_id"], []).append(item.get("data"))
            seen.add(item["field_id"])
        for field_id in display_names:
            if field_id not in seen:
                values_by_field.setdefault(field_id, []).append(None)

    rows = []
    for field_id, all_values in values_by_field.items():
        display_values = all_values[:max_periods]
        if not any(v is not None for v in display_values):
            continue
        changes = []
        for label, value in zip(period_labels, display_values):
            qoq_target = _qoq_label(label)
            yoy_target = _yoy_label(label)
            qoq = _pct_change(value, all_values[label_index[qoq_target]]) if qoq_target in label_index else None
            yoy = _pct_change(value, all_values[label_index[yoy_target]]) if yoy_target in label_index else None
            changes.append({"qoq": qoq, "yoy": yoy})
        rows.append({"label": display_names.get(field_id, str(field_id)), "values": display_values, "changes": changes})

    return {"period_labels": period_labels, "rows": rows}


PEG_GROWTH_METRIC = "Net Income CAGR (3Y)"


def _latest_metric(pivoted_statement: dict | None, label: str) -> float | None:
    """Most recent non-None value for `label`, scanning across periods --
    not just the latest one. A CAGR-type metric is inherently annual
    cadence and (confirmed live) only actually gets reported on the FY
    summary period, coming back blank on the quarters around it -- taking
    only period[0] would silently miss it whenever the single latest
    period happens to be a quarter, not the FY row."""
    if not pivoted_statement:
        return None
    for row in pivoted_statement["rows"]:
        if row["label"] == label:
            return next((v for v in row["values"] if v is not None), None)
    return None


def _compute_peg(pe_current: float | None, growth_pct: float | None) -> dict | None:
    """PEG = trailing P/E over trailing earnings growth. Deliberately the
    trailing/trailing version, not the textbook forward-P/E-over-forward-
    growth one -- Moomoo has a forward P/E but no forward growth-rate
    estimate to pair it with (see fundamentals.analyst_snapshot), so this
    uses PEG_GROWTH_METRIC (a real reported figure, not a guess) instead
    of quietly mixing a forward numerator with a trailing denominator.
    None if either input is missing, or growth is zero/negative -- PEG
    isn't meaningful for a shrinking or breakeven earnings base."""
    if pe_current is None or growth_pct is None or growth_pct <= 0:
        return None
    return {"value": pe_current / growth_pct, "growth_pct": growth_pct}


def _normalize_ticker(raw: str) -> str:
    """User-typed tickers may or may not carry a market prefix ('AAPL' vs
    'US.AAPL') -- default to US, matching how every other scanner/quote
    lookup in this app addresses Moomoo."""
    raw = (raw or "").strip().upper()
    if not raw:
        return raw
    return raw if "." in raw else f"US.{raw}"


@app.get("/analyze")
def analyze_ticker(ticker: str = ""):
    symbol = _normalize_ticker(ticker)
    if not symbol:
        return RedirectResponse("/", status_code=303)
    return RedirectResponse(f"/stock/{symbol}", status_code=303)


@app.get("/stock/{symbol}")
def stock_detail(request: Request, symbol: str):
    symbol = _normalize_ticker(symbol)
    bare_ticker = symbol.split(".", 1)[1] if "." in symbol else symbol
    conn = db.get_connection()
    try:
        data = fundamentals.get_fundamentals(symbol)
        pivoted = {
            name: _pivot_statement(statement) for name, statement in data["statements"].items()
        }
        analysis = filings.latest_analysis(conn, symbol)
        earnings_analysis = earnings_calls.latest_analysis(conn, symbol)
        insider_history = conn.execute(
            "SELECT * FROM insider_transactions WHERE ticker = ? ORDER BY filed_date DESC LIMIT 25",
            (bare_ticker,),
        ).fetchall()
        congress_history = conn.execute(
            "SELECT * FROM congress_transactions WHERE ticker = ? ORDER BY disclosure_date DESC LIMIT 25",
            (bare_ticker,),
        ).fetchall()
        pe = data["analyst"]["pe"]
        growth = _latest_metric(pivoted.get("key_metrics"), PEG_GROWTH_METRIC)
        peg = _compute_peg(pe["current"] if pe else None, growth)
        return templates.TemplateResponse(
            request,
            "stock_detail.html",
            {
                "symbol": symbol,
                "bare_ticker": bare_ticker,
                "data": data,
                "statements": pivoted,
                "analysis": analysis,
                "earnings_analysis": earnings_analysis,
                "insider_history": insider_history,
                "congress_history": congress_history,
                "peg": peg,
                "scan_result": request.query_params.get("scan_result"),
            },
        )
    finally:
        conn.close()


@app.post("/stock/{symbol}/scan-insiders")
def stock_scan_insiders(symbol: str):
    conn = db.get_connection()
    try:
        result = insiders.scan_ticker_history(conn, symbol)
        if result.get("error"):
            msg = result["error"]
        else:
            msg = f"Scanned {result['scanned']} SEC Form 4 filings from this issuer's history — {result['material']} new material transaction(s) found."
    except Exception as exc:  # noqa: BLE001 - show any failure on the page, never a raw 500
        msg = f"Insider history scan failed: {exc}"
    finally:
        conn.close()
    return RedirectResponse(f"/stock/{symbol}?scan_result={quote(msg)}", status_code=303)


@app.post("/stock/{symbol}/scan-congress")
def stock_scan_congress(symbol: str):
    conn = db.get_connection()
    try:
        result = congress.scan_ticker(conn, symbol)
        msg = (
            f"Checked latest congressional disclosures ({result['disclosures_scanned']} scanned market-wide) "
            f"— {result['new_for_ticker']} new for this ticker. Free-tier data only covers each chamber's "
            "latest ~100 disclosures, not deep history."
        )
    except Exception as exc:  # noqa: BLE001 - show any failure on the page, never a raw 500
        msg = f"Congress scan failed: {exc}"
    finally:
        conn.close()
    return RedirectResponse(f"/stock/{symbol}?scan_result={quote(msg)}", status_code=303)


@app.post("/stock/{symbol}/analyze")
def stock_analyze(symbol: str):
    conn = db.get_connection()
    try:
        content, used_filings = filings.run_analysis(symbol)
        filings.save_analysis(conn, symbol, content, used_filings)
    except Exception as exc:  # noqa: BLE001 - show any failure on the page, never a raw 500
        filings.save_analysis(conn, symbol, f"Analysis failed: {exc}", [])
    finally:
        conn.close()
    return RedirectResponse(f"/stock/{symbol}", status_code=303)


@app.post("/stock/{symbol}/analyze-earnings-call")
def stock_analyze_earnings_call(symbol: str):
    conn = db.get_connection()
    try:
        content, sources = earnings_calls.run_analysis(symbol)
        earnings_calls.save_analysis(conn, symbol, content, sources)
    except Exception as exc:  # noqa: BLE001 - show any failure on the page, never a raw 500
        earnings_calls.save_analysis(conn, symbol, f"Analysis failed: {exc}", {})
    finally:
        conn.close()
    return RedirectResponse(f"/stock/{symbol}", status_code=303)


@app.get("/compare")
def compare_tickers(request: Request, a: str = "", b: str = ""):
    symbol_a = _normalize_ticker(a)
    symbol_b = _normalize_ticker(b)

    conn = db.get_connection()
    try:
        def load(symbol: str) -> dict | None:
            if not symbol:
                return None
            bare = symbol.split(".", 1)[1] if "." in symbol else symbol
            data = fundamentals.get_fundamentals(symbol)
            income = _pivot_statement(data["statements"].get("income"), max_periods=1)
            # PEG_GROWTH_METRIC is annual-cadence and (confirmed live) only
            # actually reports on the FY summary period, not the quarters
            # around it -- fetch enough periods for _latest_metric to reach
            # one, even though the comparison table below still only shows
            # the single latest period (values[0] either way).
            key_metrics = _pivot_statement(data["statements"].get("key_metrics"), max_periods=8)
            key_metrics_latest = {row["label"]: row["values"][0] for row in key_metrics["rows"]} if key_metrics else {}
            closes = gex.historical_closes(bare, lookback_days=180)
            pe = data["analyst"]["pe"]
            return {
                "symbol": symbol,
                "bare_ticker": bare,
                "data": data,
                "income_latest": {row["label"]: row["values"][0] for row in income["rows"]} if income else {},
                "key_metrics_latest": key_metrics_latest,
                "vol_stats": gex.underlying_volatility_stats(bare),
                "key_levels": gex.key_price_levels(bare, target_spot=closes[-1] if closes else None),
                "closes": closes,
                "price": closes[-1] if closes else None,
                "analysis": filings.latest_analysis(conn, symbol),
                "earnings_analysis": earnings_calls.latest_analysis(conn, symbol),
                "peg": _compute_peg(pe["current"] if pe else None, _latest_metric(key_metrics, PEG_GROWTH_METRIC)),
            }

        side_a = load(symbol_a)
        side_b = load(symbol_b)
    finally:
        conn.close()

    # Union of metric labels across both sides, in first-seen order -- so the
    # comparison table shows every line either company actually reported,
    # rather than hardcoding a fixed metric list that might not exist for
    # both (or either) ticker.
    def metric_labels(key: str) -> list[str]:
        labels = []
        for side in (side_a, side_b):
            if not side:
                continue
            for label in side[key]:
                if label not in labels:
                    labels.append(label)
        return labels

    return templates.TemplateResponse(
        request,
        "compare.html",
        {
            "a": a, "b": b,
            "side_a": side_a, "side_b": side_b,
            "income_labels": metric_labels("income_latest"),
            "key_metrics_labels": metric_labels("key_metrics_latest"),
        },
    )


@app.post("/compare/analyze")
def compare_analyze(symbol: str = Form(...), a: str = Form(...), b: str = Form(...)):
    conn = db.get_connection()
    try:
        content, used_filings = filings.run_analysis(symbol)
        filings.save_analysis(conn, symbol, content, used_filings)
    except Exception as exc:  # noqa: BLE001 - show any failure on the page, never a raw 500
        filings.save_analysis(conn, symbol, f"Analysis failed: {exc}", [])
    finally:
        conn.close()
    return RedirectResponse(f"/compare?a={quote(a)}&b={quote(b)}", status_code=303)


@app.post("/compare/analyze-earnings-call")
def compare_analyze_earnings_call(symbol: str = Form(...), a: str = Form(...), b: str = Form(...)):
    conn = db.get_connection()
    try:
        content, sources = earnings_calls.run_analysis(symbol)
        earnings_calls.save_analysis(conn, symbol, content, sources)
    except Exception as exc:  # noqa: BLE001 - show any failure on the page, never a raw 500
        earnings_calls.save_analysis(conn, symbol, f"Analysis failed: {exc}", {})
    finally:
        conn.close()
    return RedirectResponse(f"/compare?a={quote(a)}&b={quote(b)}", status_code=303)


# --------------------------------------------------------------- Screener

@app.get("/screener")
def screener_page(request: Request, rule: str = ""):
    conn = db.get_connection()
    try:
        hits = screener.recent_hits(conn)
        if rule:
            hits = [h for h in hits if h["rule_name"] == rule]
        by_rule: dict[str, list] = {}
        rule_categories: dict[str, str] = {}
        for h in hits:
            by_rule.setdefault(h["rule_name"], []).append(h)
            rule_categories[h["rule_name"]] = h["rule_category"]
        # Every registered rule gets a filter pill (even with zero hits today)
        # so the list of available setups is discoverable, not just whatever
        # happened to fire recently.
        all_rules = [{"name": name, "category": category} for name, category, _ in screener.RULES]
        return templates.TemplateResponse(
            request,
            "screener.html",
            {
                "by_rule": by_rule,
                "rule_categories": rule_categories,
                "all_rules": all_rules,
                "selected_rule": rule,
                "hits": hits,
                "interval_minutes": os.environ.get("SCREENER_INTERVAL_MINUTES", "60"),
                "crypto_tickers": crypto.CRYPTO_TICKERS,
            },
        )
    finally:
        conn.close()


@app.post("/screener/scan")
def screener_scan():
    conn = db.get_connection()
    try:
        screener.run_scan(conn)
    finally:
        conn.close()
    return RedirectResponse("/screener", status_code=303)


# ------------------------------------------------------- LEAP + call income

@app.get("/leap")
def leap_page(request: Request, ticker: str = "", refresh: int = 0, alerted: str = ""):
    """Weekly-RSI watchlist for the LEAP + 20-delta call setup (leap.py). A
    ticker in the band gets its LEAP and short call laid out automatically;
    any other ticker can be looked up by name."""
    ticker = ticker.upper().strip()
    tickers = list(leap.WATCHLIST)
    if ticker and ticker not in tickers:
        tickers.append(ticker)
    rows = leap.scan(tickers, force=bool(refresh))
    wanted = [ticker] if ticker else [r["ticker"] for r in rows if r.get("in_band")]
    structures = {t: leap.build_structure(t) for t in wanted[:8]}
    return templates.TemplateResponse(
        request,
        "leap.html",
        {
            "rows": rows,
            "structures": structures,
            "selected": ticker,
            "alerted": alerted,
            "rsi_low": leap.RSI_LOW,
            "rsi_high": leap.RSI_HIGH,
            "leap_delta": leap.LEAP_TARGET_DELTA,
            "leap_min_dte": leap.LEAP_MIN_DTE,
            "short_delta": leap.SHORT_TARGET_DELTA,
            "short_dte": leap.SHORT_TARGET_DTE,
            "target": leap.TARGET_MONTHLY_PREMIUM,
        },
    )


@app.post("/leap/scan")
def leap_scan_now():
    conn = db.get_connection()
    try:
        result = leap.send_leap_alerts(conn)
    finally:
        conn.close()
    return RedirectResponse(f"/leap?alerted={','.join(result['alerts_raised']) or 'none'}", status_code=303)


# --------------------------------------------------------------- Alerts

@app.get("/alerts")
def alerts_page(request: Request):
    conn = db.get_connection()
    try:
        alert_rows = notify.list_alerts(conn)
        by_category: dict[str, list] = {}
        for a in alert_rows:
            by_category.setdefault(a["category"], []).append(a)
        return templates.TemplateResponse(
            request,
            "alerts.html",
            {
                "by_category": by_category,
                "alerts": alert_rows,
                "telegram_configured": bool(os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID")),
                "test_result": request.query_params.get("test_result"),
            },
        )
    finally:
        conn.close()


@app.post("/alerts/test-telegram")
def alerts_test_telegram():
    ok = notify.send_telegram("Test message from Portfolio Dashboard — if you see this, Telegram delivery is wired up correctly.")
    return RedirectResponse(f"/alerts?test_result={'ok' if ok else 'failed'}", status_code=303)


@app.post("/alerts/gex-check")
def alerts_run_gex_check():
    conn = db.get_connection()
    try:
        gex.run_position_check(conn)
    finally:
        conn.close()
    return RedirectResponse("/alerts", status_code=303)


@app.post("/alerts/insider-scan")
def alerts_run_insider_scan():
    # Capped for a manual click -- the full market-wide scan (~2,000
    # Form 4 filings/day) takes several minutes and is meant to run
    # unattended via the scheduler, not block this request that long.
    conn = db.get_connection()
    try:
        insiders.scan(conn, max_filings=300)
    finally:
        conn.close()
    return RedirectResponse("/alerts", status_code=303)


@app.post("/alerts/news-scan")
def alerts_run_news_scan():
    conn = db.get_connection()
    try:
        news_scanner.scan(conn)
    finally:
        conn.close()
    return RedirectResponse("/alerts", status_code=303)


@app.post("/alerts/congress-scan")
def alerts_run_congress_scan():
    conn = db.get_connection()
    try:
        congress.scan(conn)
    finally:
        conn.close()
    return RedirectResponse("/alerts", status_code=303)


@app.post("/alerts/position-sync")
def alerts_run_position_sync():
    _scheduled_position_sync()
    return RedirectResponse("/alerts", status_code=303)


@app.post("/alerts/x-signal")
def record_x_signal(account: str = Form(...), post_url: str = Form(...), summary: str = Form(...)):
    """Logged by Claude after reading x.com/<account> under the user's own
    logged-in browser session (via claude-in-chrome) and finding a
    recommended trade -- there's no backend automation for this, see the
    static note on the Alerts page."""
    conn = db.get_connection()
    try:
        notify.create_alert(
            conn, "x_signal", None, f"{account}: {post_url}", summary,
            severity="watch", source_url=post_url,
        )
    finally:
        conn.close()
    return RedirectResponse("/alerts", status_code=303)


@app.post("/alerts/congress-signal")
def record_congress_signal(
    symbol: str = Form(""),
    politician: str = Form(...),
    source_url: str = Form(...),
    summary: str = Form(...),
):
    """Logged by Claude after checking the Senate eFD / House Clerk site
    (or Capitol Trades) under the user's own logged-in browser session --
    same on-demand pattern as record_x_signal, since the government sites
    block simple automated requests and no reliable free API exists."""
    conn = db.get_connection()
    try:
        notify.create_alert(
            conn, "politician", symbol or None, f"{politician}: {source_url}", summary,
            severity="watch", source_url=source_url,
        )
    finally:
        conn.close()
    return RedirectResponse("/alerts", status_code=303)


# ---------------------------------------------------- Moomoo history import

@app.get("/sync/moomoo/history")
def sync_moomoo_history_preview(request: Request):
    conn = db.get_connection()
    try:
        error = None
        diff = []
        orphans = []
        try:
            deals = moomoo_history.fetch_deal_history()
            order_fees = moomoo_history.fetch_order_fees(deals)
            reconstructed, orphans = moomoo_history.reconstruct_trades(deals, order_fees)
            diff = moomoo_history.diff_history(conn, reconstructed)
            for row in diff:
                row["row_json"] = json.dumps(row)
        except Exception as exc:  # noqa: BLE001 - surface any provider failure in the UI
            error = str(exc)
        return templates.TemplateResponse(
            request, "sync_moomoo_history.html", {"diff": diff, "error": error, "orphans": orphans}
        )
    finally:
        conn.close()


@app.post("/sync/moomoo/history/apply")
def sync_moomoo_history_apply(rows: list[str] = Form(default=[])):
    parsed = [json.loads(r) for r in rows]
    conn = db.get_connection()
    try:
        moomoo_history.apply_history(conn, parsed)
    finally:
        conn.close()
    return RedirectResponse("/trades", status_code=303)


# ------------------------------------------------------------------ Review

@app.get("/review")
def review(request: Request):
    conn = db.get_connection()
    try:
        overview = stats.overview_stats(conn)
        setup_breakdown = stats.tag_breakdown(conn, "setup_tag")
        mistake_breakdown = stats.tag_breakdown(conn, "mistake_tag")
        recent_mistakes = stats.recent_mistake_frequency(conn)
        return templates.TemplateResponse(
            request,
            "review.html",
            {
                "overview": overview,
                "equity_curve_json": json.dumps(overview["equity_curve"]),
                "setup_breakdown": setup_breakdown,
                "mistake_breakdown": mistake_breakdown,
                "recent_mistakes": recent_mistakes,
            },
        )
    finally:
        conn.close()


# ----------------------------------------------------------------- Journal

def _journal_display_row(e) -> dict:
    """Augment a joined journal_entries+trades row with the trade's own
    date (exit date if closed, else entry date) -- not the journal entry's
    log timestamp, which for backfilled/auto reflections is just whenever
    that entry happened to be generated -- and realized P/L where the
    linked trade is closed, so the journal page can sort by either."""
    row = dict(e)
    if e["trade_id"]:
        row["display_date"] = e["trade_exit_date"] or e["trade_entry_date"]
        if e["trade_status"] == "closed" and e["trade_exit_price"] is not None:
            row["pnl"] = stats.realized_pnl(
                {
                    "side": e["trade_side"],
                    "exit_price": e["trade_exit_price"],
                    "entry_price": e["trade_entry_price"],
                    "quantity": e["trade_quantity"],
                    "asset_class": e["trade_asset_class"],
                    "fees": e["trade_fees"],
                }
            )
        else:
            row["pnl"] = None
    else:
        row["display_date"] = e["entry_date"]
        row["pnl"] = None
    return row


@app.get("/journal")
def journal_page(request: Request):
    conn = db.get_connection()
    try:
        entries = [_journal_display_row(e) for e in journal.list_entries(conn)]
        sort = request.query_params.get("sort", "date")
        direction = request.query_params.get("dir", "desc")
        entries = _sort_rows(entries, JOURNAL_SORT_COLUMNS, sort, direction)
        sort_link, sort_indicator = _sort_helpers(request, sort, direction)

        insight = journal.latest_insight(conn)
        return templates.TemplateResponse(
            request,
            "journal.html",
            {
                "entries": entries,
                "prompts": journal.PROMPTS,
                "insight": insight,
                "sort": sort,
                "sort_link": sort_link,
                "sort_indicator": sort_indicator,
            },
        )
    finally:
        conn.close()


@app.post("/journal/analyze")
def analyze_journal():
    conn = db.get_connection()
    try:
        try:
            content, count = journal.run_insight_analysis(conn)
            journal.save_insight(conn, content, count)
        except Exception as exc:  # noqa: BLE001 - show any failure on the page, never a raw 500
            journal.save_insight(conn, f"Analysis failed: {exc}", 0)
    finally:
        conn.close()
    return RedirectResponse("/journal", status_code=303)


@app.post("/journal/new")
def create_journal_entry(
    response_text: str = Form(...),
    prompt_key: str | None = Form(None),
    trade_id: int | None = Form(None),
    entry_date: str | None = Form(None),
):
    conn = db.get_connection()
    try:
        journal.create_entry(
            conn, response_text, trade_id=trade_id, entry_date=entry_date, prompt_key=prompt_key
        )
    finally:
        conn.close()
    redirect_to = f"/trades/{trade_id}" if trade_id else "/journal"
    return RedirectResponse(redirect_to, status_code=303)


# ------------------------------------------------------------------ Backup

@app.get("/backup")
def backup_page(request: Request):
    files = []
    if backup.BACKUP_DIR.exists():
        files = sorted(backup.BACKUP_DIR.glob("*.csv"), reverse=True)
    return templates.TemplateResponse(request, "backup.html", {"files": files})


@app.post("/backup/export")
def backup_export():
    conn = db.get_connection()
    try:
        backup.export_csv(conn)
    finally:
        conn.close()
    return RedirectResponse("/backup", status_code=303)


@app.post("/backup/import")
async def backup_import(trades_file: UploadFile | None = None, journal_file: UploadFile | None = None):
    conn = db.get_connection()
    try:
        if trades_file is not None and trades_file.filename:
            with tempfile.NamedTemporaryFile(delete=False, suffix=".csv") as tmp:
                shutil.copyfileobj(trades_file.file, tmp)
                tmp_path = tmp.name
            backup.import_trades_csv(conn, tmp_path)
            Path(tmp_path).unlink(missing_ok=True)

        if journal_file is not None and journal_file.filename:
            with tempfile.NamedTemporaryFile(delete=False, suffix=".csv") as tmp:
                shutil.copyfileobj(journal_file.file, tmp)
                tmp_path = tmp.name
            backup.import_journal_csv(conn, tmp_path)
            Path(tmp_path).unlink(missing_ok=True)
    finally:
        conn.close()
    return RedirectResponse("/backup", status_code=303)


# ------------------------------------------------------------- Moomoo sync

@app.get("/sync/moomoo")
def sync_moomoo_preview(request: Request):
    conn = db.get_connection()
    try:
        error = None
        diff = []
        try:
            positions = moomoo_sync.fetch_moomoo_positions()
            diff = moomoo_sync.diff_positions(conn, positions)
            for row in diff:
                row["row_json"] = json.dumps(row)
        except Exception as exc:  # noqa: BLE001 - surface any provider failure in the UI
            error = str(exc)
        return templates.TemplateResponse(
            request, "sync_moomoo.html", {"diff": diff, "error": error}
        )
    finally:
        conn.close()


@app.post("/sync/moomoo/apply")
def sync_moomoo_apply(rows: list[str] = Form(default=[])):
    parsed = [json.loads(r) for r in rows]
    conn = db.get_connection()
    try:
        moomoo_sync.apply_sync(conn, parsed)
    finally:
        conn.close()
    return RedirectResponse("/trades", status_code=303)


# ------------------------------------------------------------- Wheel (Tiger)

@app.get("/wheel/{symbol}")
def wheel_page(request: Request, symbol: str, sync_error: str | None = None, sync_result: str | None = None):
    """Per-underlying wheel-strategy tracker (cash-secured puts / covered
    calls) against the Tiger account -- see wheel_tracker.py for the FIFO
    per-lot cost-basis logic this renders. Credentials-not-configured is a
    real, expected state here (not every install runs this), shown as a
    plain setup notice rather than a stack trace."""
    symbol = symbol.upper().strip()
    conn = db.get_connection()
    try:
        # TIGER_ID/TIGER_ACCOUNT are optional overrides -- the properties
        # bundle TIGER_PRIVATE_KEY_PATH points at (see tiger_sync._client)
        # already carries both, so only the path is actually required.
        credentials_configured = bool(os.environ.get("TIGER_PRIVATE_KEY_PATH"))
        result = None
        error = None
        live_shares = None
        last_synced = None
        if credentials_configured:
            # Fill history comes from the local cache (tiger_fills), not a
            # live fetch -- a GET here used to re-run the full 10-year
            # fetch_filled_orders pull (paginated in <=90-day windows)
            # EVERY page view, and two reloads a few seconds apart really
            # did trip Tiger's 120-calls/min rate limit on that endpoint.
            # The cache is only refreshed by an explicit "Sync from Tiger"
            # (see tiger_sync.run_sync / store_fills).
            last_synced = tiger_sync.last_synced_at(conn, symbol)
            fills = tiger_sync.cached_fills(conn, symbol)
            if fills:
                result = wheel_tracker.build_lots(fills, underlying_closes=tiger_sync.cached_closes(conn, symbol))
            try:
                # A real live position check, not just trusting the fill-
                # history reconstruction -- real bug caught in testing: an
                # earlier (too-short) lookback silently reconstructed
                # hundreds of shares short of the truth, which would have
                # looked completely fine without something to check it
                # against. Any gap here is worth noticing, not just an
                # internal self-consistency check. This call alone (current
                # positions, not paginated fill history) is cheap enough to
                # stay live on every page view.
                live_positions = tiger_sync.fetch_tiger_positions(symbol_filter=symbol)
                live_shares = sum(p["quantity"] for p in live_positions if p["asset_class"] == "stock" and p["side"] == "long")
            except Exception as exc:  # noqa: BLE001 - surfaced in the UI, not a 500
                error = str(exc)

        blended = wheel_tracker.blended_cost_basis(result["lots"]) if result else None
        total_shares = sum(l.shares_remaining for l in result["lots"]) if result else 0
        share_gap = (live_shares - total_shares) if live_shares is not None else None

        # Cheapest-first view: which open lots are effectively "used up" by
        # covered calls already sold against this position (pending_calls),
        # filling the cheapest raw-entry-price shares first -- separate
        # from min_covered_call_strike's FIFO + premium-netted view above,
        # see wheel_tracker.cheapest_first_allocation's docstring for why
        # both exist.
        shares_covered_by_calls = (sum(c["quantity"] for c in result["pending_calls"]) * wheel_tracker.MULTIPLIER) if result else 0
        allocation = wheel_tracker.cheapest_first_allocation(result["lots"], shares_covered_by_calls) if result else None
        call_map = wheel_tracker.assign_calls_to_lots(result["lots"], allocation, result["pending_calls"]) if result else {}

        return templates.TemplateResponse(
            request,
            "wheel.html",
            {
                "symbol": symbol,
                "credentials_configured": credentials_configured,
                "result": result,
                "error": error,
                "blended": blended,
                "total_shares": total_shares,
                "live_shares": live_shares,
                "share_gap": share_gap,
                "shares_covered_by_calls": shares_covered_by_calls,
                "allocation": allocation,
                "call_map": call_map,
                "last_synced": last_synced,
                "sync_error": sync_error,
                "sync_result": sync_result,
            },
        )
    finally:
        conn.close()


@app.post("/wheel/{symbol}/sync")
def wheel_sync(symbol: str):
    symbol = symbol.upper().strip()
    conn = db.get_connection()
    try:
        try:
            result = tiger_sync.run_sync(conn, symbol_filter=symbol)
            msg = f"synced -- {len(result['created'])} new, {len(result['updated'])} updated, {len(result['needs_review'])} need review"
            return RedirectResponse(f"/wheel/{symbol}?sync_result={msg}", status_code=303)
        except Exception as exc:  # noqa: BLE001 - surfaced in the UI, not a 500
            return RedirectResponse(f"/wheel/{symbol}?sync_error={exc}", status_code=303)
    finally:
        conn.close()


@app.post("/wheel/{symbol}/min-strike")
def wheel_min_strike(symbol: str, shares: float = Form(...)):
    symbol = symbol.upper().strip()
    conn = db.get_connection()
    try:
        fills = tiger_sync.cached_fills(conn, symbol)
        result = wheel_tracker.build_lots(fills, underlying_closes=tiger_sync.cached_closes(conn, symbol))
        rec = wheel_tracker.min_covered_call_strike(result["lots"], shares)
        if rec is None:
            return JSONResponse({"error": f"Not enough open shares ({sum(l.shares_remaining for l in result['lots']):g} available)."}, status_code=400)
        return JSONResponse(
            {
                "min_strike": rec["min_strike"],
                "lots_used": rec["lots_used"],
                "per_lot_basis": rec["per_lot_basis"],
            }
        )
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": str(exc)}, status_code=400)
    finally:
        conn.close()


@app.post("/wheel/{symbol}/next-call-strike")
def wheel_next_call_strike(symbol: str, shares: float = Form(...)):
    """Cheapest-first companion to /min-strike: assumes covered calls
    already sold (pending_calls) are backed by the cheapest open lots
    first, then asks where the NEXT `shares` of coverage would come from
    and what strike keeps strike-minus-raw-entry-price non-negative -- see
    wheel_tracker.cheapest_first_allocation / min_strike_for_more_calls."""
    symbol = symbol.upper().strip()
    conn = db.get_connection()
    try:
        fills = tiger_sync.cached_fills(conn, symbol)
        result = wheel_tracker.build_lots(fills, underlying_closes=tiger_sync.cached_closes(conn, symbol))
        shares_covered_by_calls = sum(c["quantity"] for c in result["pending_calls"]) * wheel_tracker.MULTIPLIER
        allocation = wheel_tracker.cheapest_first_allocation(result["lots"], shares_covered_by_calls)
        rec = wheel_tracker.min_strike_for_more_calls(result["lots"], allocation, shares)
        if rec is None:
            free_shares = sum(l.shares_remaining for l in result["lots"]) - shares_covered_by_calls + allocation["shortfall"]
            return JSONResponse({"error": f"Not enough uncovered open shares ({max(free_shares, 0):g} available)."}, status_code=400)
        return JSONResponse({"min_strike": rec["min_strike"], "lots_used": rec["lots_used"]})
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": str(exc)}, status_code=400)
    finally:
        conn.close()
