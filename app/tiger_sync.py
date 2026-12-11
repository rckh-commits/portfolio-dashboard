"""Read-only sync of current Tiger Brokers positions into the local trade
log, for the KWEB wheel-strategy tracker. Mirrors moomoo_sync.py's shape
(same diff/create/update/close logic) but writes rows tagged broker='tiger'
(see db.py's broker column) so the two brokers' auto-reconciliation never
cross-contaminate -- Moomoo's own sync only ever looks at broker='moomoo'
rows, and this module's sync only ever looks at broker='tiger' rows.

Auth is Tiger's Open API RSA key pair, not a password: TIGER_PRIVATE_KEY_PATH
points at Tiger's own downloaded tiger_openapi_config.properties bundle
(tiger_id, account, license, env and the private key all together, loaded
via TigerOpenClientConfig's native props_path support -- NOT a raw PEM
file, a real bug this went through once already, see _client's comment).
TIGER_ID/TIGER_ACCOUNT are optional overrides if you want different values
than what's in the properties file.

Real API behavior confirmed live against the account (not guessed):
  - get_positions and get_filled_orders both reject sec_type=ALL outright,
    despite SecurityType.ALL existing as an enum value client-side.
    get_positions is queried as STK then OPT and merged; get_filled_orders
    is called with no sec_type at all (passing sec_type=OPT alone errors
    with "field 'strike' cannot be empty" -- it wants one exact contract
    then, not a broad underlying query), which does return both stock and
    every option fill for the symbol in one call.
  - get_filled_orders rejects any start/end gap over 90 days -- paginated
    in fetch_filled_orders as consecutive <=90-day windows.
  - A short option that's assigned or exercised DOES get its own closing
    fill in get_filled_orders -- a BUY at price 0.0, timestamped exactly
    alongside the resulting stock fill (confirmed live: a $0 BUY on a 28
    PUT landed at the identical timestamp as a 100-share stock BUY @ 28).
    wheel_tracker.py's matching uses this zero-price signal as the primary
    sign of assignment/exercise rather than relying on the option's own
    expiry date, since American-style assignment can happen before expiry.
  - Also seen live: a same-timestamp SELL+BUY pair of $0 fills at
    *different* strikes and mismatched quantities (11 sold, 6 bought) --
    doesn't fit assignment, a real buyback, or expiry. Almost certainly a
    broker-side position adjustment (e.g. after a corporate action), not
    a trade. wheel_tracker.py flags this kind of thing for manual review
    rather than forcing it into one of the normal categories.
"""

import os
import re
from datetime import date, datetime, timedelta

from . import allocations, journal, stats
from .pricing import ProviderError

_EXPIRY_FORMATS = ("%Y%m%d", "%Y-%m-%d", "%m/%d/%Y")


class TigerSyncError(ProviderError):
    pass


def _client():
    try:
        from tigeropen.tiger_open_config import TigerOpenClientConfig
        from tigeropen.trade.trade_client import TradeClient
    except ImportError as exc:
        raise TigerSyncError("tigeropen not installed") from exc

    private_key_path = os.environ.get("TIGER_PRIVATE_KEY_PATH")
    if not private_key_path:
        raise TigerSyncError("Tiger credentials not configured (TIGER_PRIVATE_KEY_PATH)")

    # TIGER_PRIVATE_KEY_PATH points at Tiger's own downloaded
    # tiger_openapi_config.properties bundle (tiger_id, account, license,
    # env, and the private key all together), not a raw PEM file -- see
    # the matching fix + full explanation in pricing.py's
    # _fetch_tiger_batch. props_path loads everything from that one file.
    config = TigerOpenClientConfig(props_path=private_key_path)
    tiger_id = os.environ.get("TIGER_ID")
    account = os.environ.get("TIGER_ACCOUNT")
    if tiger_id:
        config.tiger_id = tiger_id
    if account:
        config.account = account
    if not (config.tiger_id and config.account and config.private_key):
        raise TigerSyncError(
            f"Tiger config incomplete after loading {private_key_path} "
            f"(tiger_id={bool(config.tiger_id)}, account={bool(config.account)}, private_key={bool(config.private_key)})"
        )
    return TradeClient(config), config.account


def _parse_expiry(raw) -> date:
    """Contract.expiry's exact format isn't confirmed live yet (see module
    docstring) -- tries the formats Tiger's docs/SDK use elsewhere before
    giving up, rather than silently assuming one and parsing garbage."""
    s = str(raw).strip()
    for fmt in _EXPIRY_FORMATS:
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    digits = re.sub(r"\D", "", s)
    if len(digits) == 8:
        return date(int(digits[:4]), int(digits[4:6]), int(digits[6:8]))
    raise TigerSyncError(f"Couldn't parse option expiry {raw!r} in any known format")


def to_symbol(contract) -> str:
    """Builds this app's US.<SYMBOL>YYMMDD<C|P><strike*1000> option symbol
    (see gex.parse_option_details) from a Tiger Contract, or US.<SYMBOL> for
    stock -- matching the Moomoo-sourced symbol shape everywhere else in
    this app so every downstream feature (strategy grouping, GEX lookup,
    the options position map) works on Tiger-sourced trades unchanged."""
    market = (contract.market or "US").upper()
    if contract.sec_type == "OPT":
        return _option_symbol(market, contract.symbol, contract.expiry, contract.put_call, contract.strike)
    return f"{market}.{contract.symbol}"


def _option_symbol(market: str, underlying: str, expiry_raw, put_call, strike) -> str:
    expiry = _parse_expiry(expiry_raw)
    cp = "C" if str(put_call or "").upper().startswith("C") else "P"
    strike_thousandths = int(round(float(strike) * 1000))
    return f"{market}.{underlying}{expiry.strftime('%y%m%d')}{cp}{strike_thousandths}"


def fetch_tiger_positions(symbol_filter: str | None = None) -> list[dict]:
    from tigeropen.common.consts import SecurityType

    client, account = _client()
    # SecurityType.ALL exists as an enum value but the real endpoint
    # rejects it (confirmed live: "biz param error (sec_type unsupported
    # value: ALL.)") -- the enum existing client-side doesn't mean the
    # server accepts it for this call. STK and OPT cover everything a
    # wheel strategy needs; queried separately and merged.
    positions = []
    try:
        for sec_type in (SecurityType.STK, SecurityType.OPT):
            positions += client.get_positions(account=account, sec_type=sec_type) or []
    except Exception as exc:  # noqa: BLE001 - surfaced as a provider error, not a crash
        raise TigerSyncError(f"Tiger position query failed: {exc}") from exc

    out = []
    for p in positions or []:
        qty = p.quantity or 0
        if not qty:
            continue
        c = p.contract
        if symbol_filter and c.symbol.upper() != symbol_filter.upper():
            continue
        out.append(
            {
                "symbol": to_symbol(c),
                "name": c.name or c.symbol,
                "side": "long" if qty > 0 else "short",
                "quantity": abs(qty),
                "entry_price": p.average_cost,
                "asset_class": "option" if c.sec_type == "OPT" else "stock",
            }
        )
    return out


FILLED_ORDERS_MAX_WINDOW_DAYS = 90  # confirmed live: the API rejects a wider start/end gap outright


# Real bug caught live: the original 365-day default badly truncated this
# account's actual history (it goes back to October 2021), which showed up
# as a reconstructed share count hundreds of shares short of the real
# synced position and a pile of "stock SELL exceeds open lot quantity"
# errors -- every one of those was just the window cutting off lots that
# genuinely existed before it. Widening to 10 years (confirmed live: a
# single fetch_filled_orders call over that span took ~4s, no rate-limit
# issue) closed nearly the entire gap -- the reconstruction landed within
# 0.6% of the real position, the remainder traced to specific, individually
# flagged partial-close cases (see build_lots' "partially bought back"
# note), not a lookback problem.
WHEEL_LOOKBACK_DAYS = int(os.environ.get("WHEEL_LOOKBACK_DAYS", "3650"))  # ~10y


def fetch_filled_orders(symbol: str, lookback_days: int = WHEEL_LOOKBACK_DAYS) -> list[dict]:
    """Every filled stock/option order for `symbol` over the lookback
    window, oldest first -- the raw material wheel_tracker.py's FIFO lot
    builder works from. Returns this app's own flat shape, not the raw SDK
    Order object, so wheel_tracker.py doesn't need to know Tiger's field
    names.

    Two real API constraints found live, both handled here: get_filled_
    orders errors if sec_type=OPT is passed without an exact strike
    ("field 'strike' cannot be empty" -- it wants one specific contract,
    not a broad query then) and rejects sec_type=ALL outright (same as
    get_positions) -- omitting sec_type entirely works and returns both
    stock and every option fill for the symbol in one call. It also
    rejects any start/end gap over 90 days, so a real lookback (this
    strategy runs "over time") is paginated as consecutive <=90-day
    windows, oldest first, de-duplicated by order id in case a boundary
    order appears in two adjacent windows."""
    client, account = _client()
    window = timedelta(days=FILLED_ORDERS_MAX_WINDOW_DAYS)
    end = datetime.now()
    start = datetime.combine(date.today() - timedelta(days=lookback_days), datetime.min.time())

    seen_ids: set = set()
    out = []
    window_end = end
    while window_end > start:
        window_start = max(start, window_end - window)
        try:
            orders = client.get_filled_orders(
                account=account, symbol=symbol,
                start_time=int(window_start.timestamp() * 1000), end_time=int(window_end.timestamp() * 1000),
            )
        except Exception as exc:  # noqa: BLE001
            raise TigerSyncError(f"Tiger filled-orders query failed for {window_start.date()}-{window_end.date()}: {exc}") from exc

        for o in orders or []:
            oid = o.id or o.order_id
            if oid in seen_ids:
                continue
            seen_ids.add(oid)
            c = o.contract
            filled_qty = o.filled or 0
            if not filled_qty:
                continue
            if str(c.sec_type) == "MLEG":
                # A roll/calendar/diagonal/vertical comes back as ONE order
                # whose avg_fill_price is the NET of its legs (e.g. buy a
                # put @2.95, sell another @2.73 -> "price" 0.22) and whose
                # contract is sec_type MLEG, not OPT. Real bug: this used
                # to fall through to the stock branch below, so each roll
                # became a phantom 1-10 share stock "lot" at a near-zero or
                # negative cost, and the actual option legs (the closes
                # and opens wheel_tracker needs) never existed at all.
                # Expanded here into one fill per leg at its own price,
                # with the combo's commission split by leg quantity.
                legs = o.contract_legs or []
                total_leg_qty = sum((lg.filled_quantity or 0) for lg in legs) or 1
                for i, lg in enumerate(legs):
                    leg_qty = lg.filled_quantity or 0
                    if not leg_qty:
                        continue
                    is_opt = str(lg.sec_type) == "OPT"
                    market = (lg.market or "US").upper()
                    out.append(
                        {
                            "symbol": _option_symbol(market, lg.symbol, lg.expiry, lg.put_call, lg.strike) if is_opt else f"{market}.{lg.symbol}",
                            "underlying": lg.symbol,
                            "asset_class": "option" if is_opt else "stock",
                            "action": (lg.action or "").upper(),
                            "quantity": leg_qty,
                            "price": lg.avg_filled_price,
                            "commission": (o.commission or 0.0) * leg_qty / total_leg_qty,
                            "trade_time": o.trade_time,
                            "put_call": lg.put_call if is_opt else None,
                            "strike": float(lg.strike) if is_opt else None,
                            "expiry": lg.expiry if is_opt else None,
                            "order_id": f"{oid}:{i}",
                        }
                    )
                continue
            out.append(
                {
                    "symbol": to_symbol(c),
                    "underlying": c.symbol,
                    "asset_class": "option" if c.sec_type == "OPT" else "stock",
                    "action": (o.action or "").upper(),  # 'BUY' / 'SELL'
                    "quantity": filled_qty,
                    "price": o.avg_fill_price,
                    "commission": o.commission or 0.0,
                    "trade_time": o.trade_time,
                    "put_call": c.put_call,
                    "strike": c.strike,
                    "expiry": c.expiry,
                    "order_id": oid,
                }
            )
        window_end = window_start

    out.sort(key=lambda r: r["trade_time"] or 0)
    return out


def store_fills(conn, symbol: str, fills: list[dict]) -> None:
    """Caches a freshly-fetched fill history into tiger_fills, replacing
    whatever was stored for this underlying before. A plain
    delete-then-insert (not an upsert) -- the fetch is always a full
    WHEEL_LOOKBACK_DAYS re-pull, so a stale row left behind by, say, a
    cancelled/corrected order id would otherwise linger forever."""
    conn.execute("DELETE FROM tiger_fills WHERE underlying = ?", (symbol.upper(),))
    conn.executemany(
        """
        INSERT INTO tiger_fills
            (order_id, underlying, symbol, asset_class, action, quantity, price, commission, trade_time, put_call, strike, expiry)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                str(f["order_id"]), symbol.upper(), f["symbol"], f["asset_class"], f["action"],
                f["quantity"], f["price"], f["commission"], f["trade_time"], f["put_call"], f["strike"], f["expiry"],
            )
            for f in fills
        ],
    )
    conn.commit()


def cached_fills(conn, symbol: str) -> list[dict]:
    """Reads the last-synced fill history back out in the exact shape
    fetch_filled_orders returns, so wheel_tracker.build_lots doesn't care
    whether its input came live or from cache. See store_fills/run_sync for
    why this table exists -- a live fetch on every page view was hitting
    Tiger's own rate limit."""
    rows = conn.execute(
        "SELECT * FROM tiger_fills WHERE underlying = ? ORDER BY trade_time ASC",
        (symbol.upper(),),
    ).fetchall()
    return [
        {
            "symbol": r["symbol"],
            "underlying": r["underlying"],
            "asset_class": r["asset_class"],
            "action": r["action"],
            "quantity": r["quantity"],
            "price": r["price"],
            "commission": r["commission"],
            "trade_time": r["trade_time"],
            "put_call": r["put_call"],
            "strike": r["strike"],
            "expiry": r["expiry"],
            "order_id": r["order_id"],
        }
        for r in rows
    ]


def fetch_daily_closes(symbol: str, lookback_days: int = WHEEL_LOOKBACK_DAYS) -> dict[str, float]:
    """Unadjusted daily closes for the underlying, from Moomoo (OpenD) --
    unadjusted on purpose, since option strikes are in actual price terms,
    not split/dividend-adjusted ones. {"YYYY-MM-DD": close}."""
    from moomoo import AuType, KLType, OpenQuoteContext, RET_OK

    host = os.environ.get("MOOMOO_OPEND_HOST", "127.0.0.1")
    port = int(os.environ.get("MOOMOO_OPEND_PORT", "11111"))
    ctx = OpenQuoteContext(host=host, port=port, is_async_connect=True)
    ctx.set_sync_query_connect_timeout(10)
    try:
        start = (date.today() - timedelta(days=lookback_days)).isoformat()
        ret, data, _ = ctx.request_history_kline(
            f"US.{symbol.upper()}", start=start, end=date.today().isoformat(),
            ktype=KLType.K_DAY, autype=AuType.NONE, max_count=None,
        )
        if ret != RET_OK:
            raise TigerSyncError(f"daily close fetch failed for {symbol}: {data}")
        return {row.time_key[:10]: float(row.close) for row in data.itertuples()}
    finally:
        ctx.close()


def store_closes(conn, symbol: str, closes: dict[str, float]) -> None:
    conn.execute("DELETE FROM underlying_closes WHERE symbol = ?", (symbol.upper(),))
    conn.executemany(
        "INSERT INTO underlying_closes (symbol, day, close) VALUES (?, ?, ?)",
        [(symbol.upper(), d, c) for d, c in closes.items()],
    )
    conn.commit()


def cached_closes(conn, symbol: str) -> dict[str, float]:
    return {
        r["day"]: r["close"]
        for r in conn.execute("SELECT day, close FROM underlying_closes WHERE symbol = ?", (symbol.upper(),)).fetchall()
    }


def last_synced_at(conn, symbol: str) -> str | None:
    row = conn.execute(
        "SELECT MAX(synced_at) AS t FROM tiger_fills WHERE underlying = ?", (symbol.upper(),)
    ).fetchone()
    return row["t"] if row else None


def diff_positions(conn, broker_positions: list[dict]) -> list[dict]:
    """Same create/update/close diff moomoo_sync.diff_positions does,
    scoped to broker='tiger' rows only (see module docstring)."""
    existing_by_symbol = {
        r["symbol"]: r
        for r in conn.execute("SELECT * FROM trades WHERE status = 'open' AND broker = 'tiger'").fetchall()
    }

    diff = []
    seen_symbols = set()
    for p in broker_positions:
        seen_symbols.add(p["symbol"])
        match = existing_by_symbol.get(p["symbol"])
        if match is None:
            diff.append({**p, "action": "create"})
            continue
        changed = (
            abs(match["quantity"] - p["quantity"]) > 1e-9
            or abs(match["entry_price"] - p["entry_price"]) > 1e-6
            or match["side"] != p["side"]
        )
        diff.append(
            {
                **p,
                "action": "update" if changed else "unchanged",
                "existing_id": match["id"],
                "existing_quantity": match["quantity"],
                "existing_entry_price": match["entry_price"],
            }
        )

    for symbol, row in existing_by_symbol.items():
        if symbol in seen_symbols:
            continue
        diff.append(
            {
                "symbol": symbol,
                "name": symbol,
                "asset_class": row["asset_class"],
                "side": row["side"],
                "quantity": row["quantity"],
                "entry_price": row["entry_price"],
                "action": "close",
                "existing_id": row["id"],
                # Tiger assignment/exercise fills are reconciled via
                # wheel_tracker.py's own fill-history read, not this diff's
                # closing-price guess -- always flagged for review rather
                # than auto-applying a guessed exit price (same caution as
                # moomoo_sync's unconfirmed-closure path).
                "exit_date": date.today().isoformat(),
                "exit_price": row["entry_price"],
                "exit_is_confirmed": False,
            }
        )
    return diff


def apply_sync(conn, rows: list[dict]) -> dict:
    created = updated = closed = 0
    today = date.today().isoformat()

    for row in rows:
        if row["action"] == "create":
            conn.execute(
                """
                INSERT INTO trades (asset_class, symbol, side, quantity, entry_date, entry_price, broker)
                VALUES (?, ?, ?, ?, ?, ?, 'tiger')
                """,
                (row["asset_class"], row["symbol"], row["side"], row["quantity"], today, row["entry_price"]),
            )
            created += 1
        elif row["action"] == "update":
            conn.execute(
                "UPDATE trades SET quantity = ?, entry_price = ?, side = ?, updated_at = datetime('now') WHERE id = ?",
                (row["quantity"], row["entry_price"], row["side"], row["existing_id"]),
            )
            updated += 1
        elif row["action"] == "close":
            conn.execute(
                "UPDATE trades SET status = 'closed', exit_date = ?, exit_price = ?, updated_at = datetime('now') WHERE id = ?",
                (row["exit_date"], row["exit_price"], row["existing_id"]),
            )
            closed_trade = conn.execute("SELECT * FROM trades WHERE id = ?", (row["existing_id"],)).fetchone()
            conn.execute(
                "UPDATE trades SET r_multiple = ? WHERE id = ?",
                (stats.compute_r_multiple(closed_trade), row["existing_id"]),
            )
            allocations.ungroup_on_close(conn, closed_trade)
            journal.reflect_on_trade(conn, row["existing_id"])
            closed += 1

    conn.commit()
    return {"created": created, "updated": updated, "closed": closed}


def run_sync(conn, symbol_filter: str | None = None) -> dict:
    """Manual/scheduled sync entry point -- same shape as moomoo_sync's,
    minus the "zero positions = treat as a glitch" guard (this app only
    tracks one Tiger ticker today, so a real zero-KWEB-position account
    isn't the suspicious case that guard was written for).

    Also refreshes tiger_fills for symbol_filter (the wheel tracker's whole
    fill-history cache -- see store_fills) when one is given, so a single
    "Sync from Tiger" click updates both the position diff and the cached
    history the wheel page reads from. Skipped when symbol_filter is None
    (a bare position sync with no specific underlying to fetch history
    for)."""
    positions = fetch_tiger_positions(symbol_filter=symbol_filter)
    diff = diff_positions(conn, positions)
    applied = [row for row in diff if row["action"] in ("create", "update")]
    needs_review = [row for row in diff if row["action"] == "close"]

    if applied:
        apply_sync(conn, applied)

    if symbol_filter:
        fills = fetch_filled_orders(symbol_filter)
        store_fills(conn, symbol_filter, fills)
        try:
            store_closes(conn, symbol_filter, fetch_daily_closes(symbol_filter))
        except Exception:  # noqa: BLE001 - OpenD being down shouldn't fail the Tiger sync; worthless-expiry contracts just stay flagged
            pass

    try:
        allocations.auto_classify_strategies(conn)
    except Exception:  # noqa: BLE001 - never let this block the sync itself
        pass

    return {
        "created": [row for row in applied if row["action"] == "create"],
        "updated": [row for row in applied if row["action"] == "update"],
        "needs_review": needs_review,
    }
