"""Live price lookups, routed by asset class, with a local cache.

Routing:
  stock / etf / option / future  -> Moomoo (primary) -> Tiger (fallback)
  crypto / forex                 -> Twelve Data

All symbols needing a refresh are fetched in as few provider calls as
possible (one Moomoo snapshot call for every broker-routed symbol, one
Twelve Data call for every aggregator-routed symbol) rather than one call
per symbol -- important once a portfolio has more than a handful of
positions. Any symbol that fails all live providers falls back to the last
cached price (which may itself have been entered manually via
set_manual_price). Provider SDKs are imported lazily so the app still runs
if a broker's gateway isn't running or its package isn't installed/configured.
"""

import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

import httpx

STALENESS_MINUTES = float(os.environ.get("PRICE_STALENESS_MINUTES", "15"))
PROVIDER_TIMEOUT_SECONDS = float(os.environ.get("PROVIDER_TIMEOUT_SECONDS", "6"))
MOOMOO_BATCH_CHUNK_SIZE = 200

# Broker SDKs (moomoo-api, tigeropen) can block far longer than their own configured
# timeouts when a local gateway is down or unreachable, so every provider call runs on
# this small pool and is abandoned (not awaited) past PROVIDER_TIMEOUT_SECONDS. The
# worker thread is left to finish/die on its own rather than being force-killed.
_provider_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="price-provider")


def _call_with_timeout(fn, *args, timeout: float = PROVIDER_TIMEOUT_SECONDS):
    future = _provider_pool.submit(fn, *args)
    try:
        return future.result(timeout=timeout)
    except FutureTimeoutError as exc:
        raise ProviderError(f"{fn.__name__} timed out after {timeout}s") from exc


BROKER_ASSET_CLASSES = {"stock", "etf", "option", "future"}
AGGREGATOR_ASSET_CLASSES = {"crypto", "forex"}


@dataclass
class Quote:
    symbol: str
    asset_class: str
    price: float
    source: str


class ProviderError(Exception):
    pass


def _normalize_moomoo_symbol(symbol: str) -> str:
    # Moomoo expects "MARKET.CODE", e.g. "US.AAPL", "HK.00700".
    return symbol if "." in symbol else f"US.{symbol}"


def _fetch_moomoo_batch(codes: list[str]) -> dict[str, float]:
    try:
        from moomoo import OpenQuoteContext, RET_OK
    except ImportError as exc:
        raise ProviderError("moomoo-api not installed") from exc

    host = os.environ.get("MOOMOO_OPEND_HOST", "127.0.0.1")
    port = int(os.environ.get("MOOMOO_OPEND_PORT", "11111"))

    # is_async_connect=True: the constructor otherwise blocks in an internal
    # retry loop (unbounded by any timeout) until OpenD accepts a connection.
    ctx = OpenQuoteContext(host=host, port=port, is_async_connect=True)
    try:
        ctx.set_sync_query_connect_timeout(PROVIDER_TIMEOUT_SECONDS)
        prices: dict[str, float] = {}
        for i in range(0, len(codes), MOOMOO_BATCH_CHUNK_SIZE):
            chunk = codes[i : i + MOOMOO_BATCH_CHUNK_SIZE]
            ret, data = ctx.get_market_snapshot(chunk)
            if ret == RET_OK and data is not None:
                for _, row in data.iterrows():
                    price = row.get("last_price")
                    if price is not None:
                        prices[row["code"]] = float(price)
                continue

            # A single symbol lacking quote permission (or otherwise invalid)
            # can reject the whole chunk with no partial results. Retry this
            # chunk one symbol at a time so a bad symbol only costs itself a
            # fresh quote instead of blanking out everyone else's too.
            for code in chunk:
                ret, data = ctx.get_market_snapshot([code])
                if ret == RET_OK and data is not None and len(data) > 0:
                    price = data.iloc[0].get("last_price")
                    if price is not None:
                        prices[code] = float(price)
        return prices
    finally:
        ctx.close()


def _fetch_tiger_batch(symbols: list[str], asset_class: str) -> dict[str, float]:
    try:
        from tigeropen.quote.quote_client import QuoteClient
        from tigeropen.tiger_open_config import TigerOpenClientConfig
    except ImportError as exc:
        raise ProviderError("tigeropen not installed") from exc

    private_key_path = os.environ.get("TIGER_PRIVATE_KEY_PATH")
    if not private_key_path:
        raise ProviderError("Tiger credentials not configured")

    # TIGER_PRIVATE_KEY_PATH points at Tiger's own downloaded
    # tiger_openapi_config.properties bundle (tiger_id, account, license,
    # env, and the private key all together), not a raw PEM file -- real
    # bug caught live: this used to open() the path and feed its contents
    # straight in as config.private_key, which is wrong for that format.
    # TigerOpenClientConfig's own props_path loader (confirmed via its
    # source: _get_props_path accepts a path pointing directly at a file
    # literally named tiger_openapi_config.properties, which is what Tiger
    # ships) reads all of those fields correctly, including picking
    # private_key_pk8 over _pk1 when both are present.
    config = TigerOpenClientConfig(props_path=private_key_path)
    tiger_id = os.environ.get("TIGER_ID")
    account = os.environ.get("TIGER_ACCOUNT")
    if tiger_id:
        config.tiger_id = tiger_id
    if account:
        config.account = account
    if not (config.tiger_id and config.account and config.private_key):
        raise ProviderError(
            f"Tiger config incomplete after loading {private_key_path} "
            f"(tiger_id={bool(config.tiger_id)}, account={bool(config.account)}, private_key={bool(config.private_key)})"
        )

    client = QuoteClient(config)

    if asset_class in ("stock", "etf"):
        briefs = client.get_stock_briefs(symbols)
    elif asset_class == "option":
        briefs = client.get_option_briefs(symbols)
    elif asset_class == "future":
        briefs = client.get_future_brief(symbols)
    else:
        raise ProviderError(f"Tiger provider does not handle asset_class={asset_class}")

    if briefs is None or len(briefs) == 0:
        raise ProviderError(f"tiger returned no data for {symbols}")

    prices: dict[str, float] = {}
    for _, row in briefs.iterrows():
        symbol = row.get("symbol") if hasattr(row, "get") else None
        price = row.get("latest_price") if hasattr(row, "get") else None
        if symbol is not None and price is not None:
            prices[symbol] = float(price)
    return prices


def _twelvedata_symbol(symbol: str, asset_class: str) -> str:
    if asset_class == "forex" and "/" not in symbol:
        # Accept "EURUSD" and turn it into Twelve Data's "EUR/USD" form.
        return f"{symbol[:3]}/{symbol[3:]}" if len(symbol) == 6 else symbol
    if asset_class == "crypto" and "/" not in symbol:
        return f"{symbol}/USD"
    return symbol


def _fetch_twelvedata_batch(symbols: list[str]) -> dict[str, float]:
    api_key = os.environ.get("TWELVEDATA_API_KEY")
    if not api_key:
        raise ProviderError("TWELVEDATA_API_KEY not configured")

    resp = httpx.get(
        "https://api.twelvedata.com/price",
        params={"symbol": ",".join(symbols), "apikey": api_key},
        timeout=10,
    )
    resp.raise_for_status()
    data = resp.json()

    if len(symbols) == 1:
        # Single-symbol requests return a flat {"price": "..."} object.
        if "price" not in data:
            raise ProviderError(f"twelvedata error for {symbols[0]}: {data}")
        return {symbols[0]: float(data["price"])}

    prices: dict[str, float] = {}
    for symbol in symbols:
        entry = data.get(symbol)
        if isinstance(entry, dict) and "price" in entry:
            prices[symbol] = float(entry["price"])
    return prices


def _get_cached(conn: sqlite3.Connection, symbol: str, asset_class: str) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM price_cache WHERE symbol = ? AND asset_class = ?",
        (symbol, asset_class),
    ).fetchone()


def _store(conn: sqlite3.Connection, quote: Quote) -> None:
    conn.execute(
        """
        INSERT INTO price_cache (symbol, asset_class, price, source, updated_at)
        VALUES (?, ?, ?, ?, datetime('now'))
        ON CONFLICT(symbol, asset_class) DO UPDATE SET
            price = excluded.price, source = excluded.source, updated_at = excluded.updated_at
        """,
        (quote.symbol, quote.asset_class, quote.price, quote.source),
    )
    conn.commit()


def set_manual_price(conn: sqlite3.Connection, symbol: str, asset_class: str, price: float) -> None:
    _store(conn, Quote(symbol, asset_class, price, "manual"))


def get_prices(
    conn: sqlite3.Connection, pairs: list[tuple[str, str]], force_refresh: bool = False
) -> dict[tuple[str, str], dict]:
    """Resolve current prices for many (symbol, asset_class) pairs at once,
    batching each provider into a single call rather than one call per symbol."""
    results: dict[tuple[str, str], dict] = {}
    to_fetch: list[tuple[str, str]] = []

    for symbol, asset_class in pairs:
        cached = _get_cached(conn, symbol, asset_class)
        if cached and not force_refresh:
            updated_at = datetime.fromisoformat(cached["updated_at"])
            if datetime.utcnow() - updated_at < timedelta(minutes=STALENESS_MINUTES):
                results[(symbol, asset_class)] = dict(cached) | {"stale": False, "error": None}
                continue
        to_fetch.append((symbol, asset_class))

    if not to_fetch:
        return results

    broker_pairs = [p for p in to_fetch if p[1] in BROKER_ASSET_CLASSES]
    agg_pairs = [p for p in to_fetch if p[1] in AGGREGATOR_ASSET_CLASSES]

    moomoo_prices: dict[str, float] = {}
    moomoo_error = None
    if broker_pairs:
        codes = [_normalize_moomoo_symbol(s) for s, _ in broker_pairs]
        try:
            moomoo_prices = _call_with_timeout(_fetch_moomoo_batch, codes)
        except Exception as exc:  # noqa: BLE001 - fall through to Tiger
            moomoo_error = str(exc)

    tiger_prices: dict[str, float] = {}
    tiger_error = None
    remaining_broker = [
        (s, a) for s, a in broker_pairs if _normalize_moomoo_symbol(s) not in moomoo_prices
    ]
    if remaining_broker:
        by_class: dict[str, list[str]] = {}
        for s, a in remaining_broker:
            by_class.setdefault(a, []).append(s)
        for asset_class, symbols in by_class.items():
            try:
                tiger_prices.update(_call_with_timeout(_fetch_tiger_batch, symbols, asset_class))
            except Exception as exc:  # noqa: BLE001 - fall through to cache/manual
                tiger_error = str(exc)

    twelvedata_prices: dict[str, float] = {}
    twelvedata_error = None
    if agg_pairs:
        td_symbols = [_twelvedata_symbol(s, a) for s, a in agg_pairs]
        try:
            twelvedata_prices = _call_with_timeout(_fetch_twelvedata_batch, td_symbols)
        except Exception as exc:  # noqa: BLE001 - fall through to cache/manual
            twelvedata_error = str(exc)

    for symbol, asset_class in to_fetch:
        quote = None
        error = None
        if asset_class in BROKER_ASSET_CLASSES:
            code = _normalize_moomoo_symbol(symbol)
            if code in moomoo_prices:
                quote = Quote(symbol, asset_class, moomoo_prices[code], "moomoo")
            elif symbol in tiger_prices:
                quote = Quote(symbol, asset_class, tiger_prices[symbol], "tiger")
            else:
                error = "; ".join(filter(None, [f"moomoo: {moomoo_error}" if moomoo_error else None,
                                                  f"tiger: {tiger_error}" if tiger_error else None]))
        else:
            td_symbol = _twelvedata_symbol(symbol, asset_class)
            if td_symbol in twelvedata_prices:
                quote = Quote(symbol, asset_class, twelvedata_prices[td_symbol], "twelvedata")
            else:
                error = twelvedata_error

        if quote:
            _store(conn, quote)
            results[(symbol, asset_class)] = {
                "symbol": quote.symbol,
                "asset_class": quote.asset_class,
                "price": quote.price,
                "source": quote.source,
                "updated_at": datetime.utcnow().isoformat(),
                "stale": False,
                "error": None,
            }
        else:
            cached = _get_cached(conn, symbol, asset_class)
            if cached:
                results[(symbol, asset_class)] = dict(cached) | {"stale": True, "error": error}
            else:
                results[(symbol, asset_class)] = {
                    "symbol": symbol,
                    "asset_class": asset_class,
                    "price": None,
                    "source": None,
                    "updated_at": None,
                    "stale": True,
                    "error": error,
                }

    return results


def refresh_open_position_prices(conn: sqlite3.Connection, force_refresh: bool = False) -> list[dict]:
    rows = conn.execute(
        "SELECT DISTINCT symbol, asset_class FROM trades WHERE status = 'open'"
    ).fetchall()
    pairs = [(row["symbol"], row["asset_class"]) for row in rows]
    return list(get_prices(conn, pairs, force_refresh).values())
