import sqlite3
from typing import Optional

# US equity options represent 100 shares per contract; every other asset
# class here is quoted and sized 1:1 against its own price.
CONTRACT_MULTIPLIERS = {"option": 100}


def contract_multiplier(asset_class: str) -> int:
    return CONTRACT_MULTIPLIERS.get(asset_class, 1)


def realized_pnl(row: sqlite3.Row) -> float:
    sign = 1 if row["side"] == "long" else -1
    gross = sign * (row["exit_price"] - row["entry_price"]) * row["quantity"] * contract_multiplier(row["asset_class"])
    return gross - row["fees"]


def theoretical_payoff_range(legs: list[dict]) -> Optional[dict]:
    """Exact max profit / max loss at expiration for a combo of option +
    stock/etf legs, found analytically rather than by sampling a price
    grid. The payoff-at-expiry function is piecewise LINEAR in the
    underlying price, with kinks only at option strikes (a stock/etf leg
    just adds a constant slope, no kink) -- so its true extremes can only
    occur at S=0 (the real price floor; every leg type has a finite value
    there) or at one of those strikes. Checking exactly those points is
    provably exact, not an approximation.

    Each leg dict needs: type ('call'/'put'/'stock'), side ('long'/
    'short'), quantity, entry_price, multiplier, and strike (options
    only). Fees are ignored -- this is a theoretical reference figure,
    not a P&L reconciliation.

    Returns None if the group's option legs span more than one distinct
    expiration (a calendar/diagonal): at the front leg's expiry the back
    leg still carries real time value, not just intrinsic value, so this
    same-expiration-only model would silently understate it rather than
    give a genuinely wrong number, this just declines to answer."""
    expiries = {leg["expiry"] for leg in legs if leg.get("expiry")}
    if len(expiries) > 1:
        return None

    def payoff_at(spot: float) -> float:
        total = 0.0
        for leg in legs:
            if leg["type"] == "call":
                value = max(spot - leg["strike"], 0.0)
            elif leg["type"] == "put":
                value = max(leg["strike"] - spot, 0.0)
            else:
                value = spot
            sign = 1 if leg["side"] == "long" else -1
            total += sign * (value - leg["entry_price"]) * leg["quantity"] * leg["multiplier"]
        return total

    # Net slope of the far-right tail (spot -> infinity): a call and a
    # stock/etf leg keep moving 1:1 with spot forever; a put's intrinsic
    # flattens to 0 for large spot, so it contributes nothing out there.
    slope_right = 0.0
    for leg in legs:
        if leg["type"] == "put":
            continue
        sign = 1 if leg["side"] == "long" else -1
        slope_right += sign * leg["quantity"] * leg["multiplier"]

    strikes = sorted({leg["strike"] for leg in legs if leg["type"] in ("call", "put")})
    candidates = [0.0] + strikes
    values = [payoff_at(s) for s in candidates]

    return {
        "max_profit": max(values) if slope_right <= 0 else None,
        "max_loss": min(values) if slope_right >= 0 else None,
    }


def closed_trades(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM trades WHERE status = 'closed' ORDER BY exit_date ASC, id ASC"
    ).fetchall()


def compute_r_multiple(row: sqlite3.Row) -> Optional[float]:
    if row["stop_price"] is None or row["entry_price"] == row["stop_price"]:
        return None
    sign = 1 if row["side"] == "long" else -1
    risk_per_unit = sign * (row["entry_price"] - row["stop_price"])
    if risk_per_unit == 0:
        return None
    reward_per_unit = sign * (row["exit_price"] - row["entry_price"])
    return reward_per_unit / abs(risk_per_unit)


def overview_stats(conn: sqlite3.Connection) -> dict:
    trades = closed_trades(conn)
    if not trades:
        return {
            "total_closed": 0,
            "win_rate": None,
            "avg_r": None,
            "expectancy_r": None,
            "max_drawdown": None,
            "total_pnl": 0,
            "equity_curve": [],
        }

    pnls = [realized_pnl(t) for t in trades]
    r_multiples = [r for r in (compute_r_multiple(t) for t in trades) if r is not None]

    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    win_rate = len(wins) / len(pnls) if pnls else None

    win_r = [compute_r_multiple(t) for t, p in zip(trades, pnls) if p > 0]
    win_r = [r for r in win_r if r is not None]
    loss_r = [compute_r_multiple(t) for t, p in zip(trades, pnls) if p <= 0]
    loss_r = [r for r in loss_r if r is not None]

    avg_win_r = sum(win_r) / len(win_r) if win_r else 0
    avg_loss_r = sum(loss_r) / len(loss_r) if loss_r else 0
    loss_rate = 1 - win_rate if win_rate is not None else None
    expectancy_r = (
        win_rate * avg_win_r + loss_rate * avg_loss_r
        if win_rate is not None and loss_rate is not None
        else None
    )

    equity_curve = []
    running = 0.0
    peak = 0.0
    max_dd = 0.0
    for t, pnl in zip(trades, pnls):
        running += pnl
        peak = max(peak, running)
        max_dd = min(max_dd, running - peak)
        equity_curve.append({"date": t["exit_date"], "equity": round(running, 2)})

    return {
        "total_closed": len(trades),
        "win_rate": win_rate,
        "avg_r": sum(r_multiples) / len(r_multiples) if r_multiples else None,
        "expectancy_r": expectancy_r,
        "max_drawdown": max_dd,
        "total_pnl": sum(pnls),
        "equity_curve": equity_curve,
    }


def tag_breakdown(conn: sqlite3.Connection, tag_column: str) -> list[dict]:
    assert tag_column in ("setup_tag", "mistake_tag")
    trades = [t for t in closed_trades(conn) if t[tag_column]]
    buckets: dict[str, list[sqlite3.Row]] = {}
    for t in trades:
        buckets.setdefault(t[tag_column], []).append(t)

    results = []
    for tag, rows in buckets.items():
        pnls = [realized_pnl(r) for r in rows]
        r_multiples = [r for r in (compute_r_multiple(r) for r in rows) if r is not None]
        wins = sum(1 for p in pnls if p > 0)
        results.append(
            {
                "tag": tag,
                "count": len(rows),
                "win_rate": wins / len(rows) if rows else None,
                "avg_r": sum(r_multiples) / len(r_multiples) if r_multiples else None,
                "total_pnl": sum(pnls),
            }
        )
    results.sort(key=lambda r: (r["avg_r"] if r["avg_r"] is not None else 0))
    return results


def recent_mistake_frequency(conn: sqlite3.Connection, lookback: int = 10) -> list[dict]:
    trades = closed_trades(conn)[-lookback:]
    losing = [t for t in trades if realized_pnl(t) <= 0]
    counts: dict[str, int] = {}
    for t in losing:
        if t["mistake_tag"]:
            counts[t["mistake_tag"]] = counts.get(t["mistake_tag"], 0) + 1
    return [
        {"tag": tag, "count": count, "of_last_losses": len(losing)}
        for tag, count in sorted(counts.items(), key=lambda kv: -kv[1])
    ]
