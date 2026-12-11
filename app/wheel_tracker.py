"""FIFO per-lot cost-basis tracking for a cash-secured-put / covered-call
wheel strategy on one underlying, built from Tiger's filled-order history
(tiger_sync.fetch_filled_orders). Answers the question this feature exists
for: "at what strike can I sell a covered call and be guaranteed to sell
above my real buy price if it gets exercised?"

How a lot's effective cost basis is computed:
  1. Every STOCK BUY fill opens a new lot at its raw fill price -- that's
     the cost basis whether the buy was a manual purchase or a put
     assignment (a share costs what it cost regardless of how it arrived).
  2. Every STOCK SELL fill closes lots FIFO (oldest first).
  3. A short option's own closing fill, if any, is the first signal: a
     fully-closed contract with NO real-price buy-to-close fill -- only a
     $0.00 one, or none at all -- is a resolved short (assignment/exercise
     or expiry); one with a genuine non-zero-price buy-to-close was a
     voluntary buyback and was never assigned, full stop, regardless of
     price. Confirmed live: Tiger marks assignment/exercise with a $0 BUY
     fill on the option, timestamped alongside the resulting stock fill --
     a far more reliable signal than the option's own expiry date, since
     American-style assignment can happen any time before expiry.
  4. For a resolved short PUT: look for a stock BUY of matching quantity
     at the strike, near the $0 fill's date (or the expiry date, if there
     was no closing fill at all):
       - found  -> assignment. The put's net premium (credit received,
         minus commission) is credited to that specific new lot.
       - not found, no $0 fill -> expired worthless. Its premium has no
         lot to attach to (no shares resulted), tracked separately as
         realized options income, not blended into any lot's basis.
       - not found as a single fill -> also tried as 2-4 same-strike fills
         over a few days that sum to the contract's shares (a split
         assignment, e.g. 500+100).
       - not found, but there WAS a $0 fill -> Tiger books a worthless
         expiry as a $0 close too, so it's settled by the underlying's
         close on expiry day (underlying_closes): out of the money =
         expired worthless, premium credited as income; in the money, or
         no price data = flagged for manual review, not guessed.
  5. A resolved short CALL follows the same pattern against a stock SELL:
     exercised (match found) adds the premium to the sale proceeds of the
     FIFO-matched lots that were called away; expired worthless (no match,
     no $0 fill) credits its net premium pro-rata, weighted by shares,
     across whichever lots were open at that moment.
  6. A lot's effective cost basis = (raw cost - premium credited) /
     original quantity. min_call_strike for an open lot is simply its
     effective cost basis: selling a call at or above it guarantees the
     assignment price (strike) clears the real cost of those shares,
     even after backing out every dollar of premium collected on them.

This is a best-effort reconstruction from fill history, not a brokerage
statement. Anything that can't be confidently matched -- partial closes,
mixed zero/real-price fills on the same contract, a $0 fill with no
matching stock trade -- is flagged in `unresolved` rather than guessed.
"""

import itertools
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

MULTIPLIER = 100  # US equity option contract size


def _as_date(ts) -> date:
    """trade_time's exact type isn't confirmed live yet (epoch ms is
    tigeropen's usual convention, but see tiger_sync.py's docstring) --
    handles both an epoch-ms number and an ISO-ish date string."""
    if isinstance(ts, (int, float)):
        # Heuristic: ms epoch is ~13 digits for 2020s dates, s epoch ~10.
        seconds = ts / 1000 if ts > 10_000_000_000 else ts
        return datetime.fromtimestamp(seconds).date()
    return datetime.fromisoformat(str(ts)[:10]).date()


def _as_opt_date(raw) -> date | None:
    if raw is None:
        return None
    from .tiger_sync import _parse_expiry

    try:
        return _parse_expiry(raw)
    except Exception:  # noqa: BLE001 - treated as "can't resolve", not a crash
        return None


@dataclass
class Lot:
    lot_id: int
    open_date: date
    quantity: float
    shares_remaining: float
    raw_cost_per_share: float
    opened_via: str  # "buy" or "assignment"
    premium_allocated: float = 0.0
    close_date: date | None = None
    close_price: float | None = None
    notes: list[str] = field(default_factory=list)

    @property
    def is_open(self) -> bool:
        return self.shares_remaining > 1e-9

    @property
    def effective_cost_per_share(self) -> float:
        if self.quantity <= 0:
            return self.raw_cost_per_share
        return self.raw_cost_per_share - (self.premium_allocated / self.quantity)

    @property
    def min_call_strike(self) -> float:
        """Sell a covered call at or above this and, if assigned, the
        strike alone covers the real cost of these shares -- every dollar
        of premium ever collected on this lot already backed out."""
        return self.effective_cost_per_share


def _option_net_premium(fill: dict) -> float:
    """Signed cash flow of one option fill: + for a sale (credit
    received), - for a purchase (debit paid), net of commission."""
    sign = 1 if fill["action"] == "SELL" else -1
    return sign * fill["price"] * fill["quantity"] * MULTIPLIER - fill["commission"]


def build_lots(fills: list[dict], today: date | None = None, underlying_closes: dict[str, float] | None = None) -> dict:
    """fills: tiger_sync.fetch_filled_orders()'s combined output for the
    underlying's stock AND every option symbol on it, any order (this
    re-sorts by trade_time itself).

    underlying_closes: {"YYYY-MM-DD": unadjusted close} for the underlying
    (tiger_sync.cached_closes). Optional -- only used to settle contracts
    that were closed by a $0 fill with no matching stock trade: Tiger books
    a worthless expiry as a $0 close too, not only an assignment/exercise,
    so "was it in the money on expiry day" is what tells the two apart.
    Without it those stay flagged for review, as before.

    Returns {"lots": [Lot...] (open, oldest first), "closed_lots": [...],
    "unassigned_put_income": float, "unmatched_call_premium": float,
    "pending_puts": [...], "pending_calls": [...], "unresolved": [str...]}
    -- unresolved lists every fill-matching decision this function wasn't
    fully confident in, for manual review rather than silent guessing."""
    today = today or date.today()
    fills = sorted(fills, key=lambda f: _as_date(f["trade_time"]))

    stock_fills = [f for f in fills if f["asset_class"] == "stock"]
    option_fills = [f for f in fills if f["asset_class"] == "option"]

    # Group option fills by the specific contract (symbol already encodes
    # strike/expiry/right), oldest first, so each contract's own fill
    # history (open, any buybacks) is easy to resolve as one unit.
    by_contract: dict[str, list[dict]] = {}
    for f in option_fills:
        by_contract.setdefault(f["symbol"], []).append(f)

    stock_by_date: dict[date, list[dict]] = {}
    for f in stock_fills:
        stock_by_date.setdefault(_as_date(f["trade_time"]), []).append(dict(f, _used=False))

    def _find_stock_match(target_date: date, action: str, quantity: float, price: float, window_days: int = 3):
        """A same-day (or within window_days after, to absorb settlement/
        reporting lag) unused stock fill of matching action/qty/price."""
        for offset in range(window_days + 1):
            for f in stock_by_date.get(target_date + timedelta(days=offset), []):
                if f["_used"] or f["action"] != action:
                    continue
                if abs(f["quantity"] - quantity) > 1e-6:
                    continue
                if abs(f["price"] - price) / max(price, 1e-9) > 0.01:  # strike settles exactly; 1% is just float slop
                    continue
                return f
        return None

    def _find_split_match(target_date: date, action: str, quantity: float, price: float, back_days: int = 7, fwd_days: int = 3):
        """An assignment/exercise that arrived as several stock fills over
        a few days (real cases: 500+100 shares, 900+100 shares for one
        6/10-contract short put) -- 2-4 unused fills at the strike, within
        a window around the $0 close, whose quantities sum exactly to the
        contract's share count. Tried only after the single-fill match
        fails. Can't tell a split assignment apart from unrelated buys that
        happen to be at the exact strike and sum to the right size, so the
        exact-sum and ~strike-price requirements are the guard."""
        cands = []
        for offset in range(-back_days, fwd_days + 1):
            for f in stock_by_date.get(target_date + timedelta(days=offset), []):
                if f["_used"] or f["action"] != action:
                    continue
                if abs(f["price"] - price) / max(price, 1e-9) > 0.01:
                    continue
                cands.append(f)
        for n in range(2, min(len(cands), 4) + 1):
            for combo in itertools.combinations(cands, n):
                if abs(sum(f["quantity"] for f in combo) - quantity) <= 1e-6:
                    return list(combo)
        return None

    close_days = sorted(underlying_closes or {})

    def _worthless_at_expiry(is_put: bool, strike: float, expiry: date | None, anchor: date) -> bool | None:
        """True = out of the money on expiry day (so a $0 close with no
        stock trade is just a worthless expiry). False = in the money, so
        a stock trade SHOULD exist and its absence is a real gap. None =
        can't tell (no price data near expiry, or the $0 fill predates
        expiry, which could be an early assignment even if the contract
        later went out of the money) -- caller leaves it flagged."""
        if expiry is None or not close_days or anchor < expiry:
            return None
        prior = [d for d in close_days if d <= expiry.isoformat()]
        if not prior or (expiry - date.fromisoformat(prior[-1])).days > 5:
            return None
        px = underlying_closes[prior[-1]]
        return px >= strike if is_put else px <= strike

    # A $0.00 closing fill is Tiger's own marker for assignment/exercise --
    # confirmed live (a $0 BUY on a short put landed at the exact same
    # timestamp as the resulting stock BUY). A real voluntary buyback
    # almost never prices at exactly zero. Used as the PRIMARY signal
    # instead of the option's own expiry date, since American-style
    # assignment can happen any time before expiry, not just at it.
    ZERO_PRICE_TOL = 0.0005

    assignments: dict[date, dict] = {}  # stock-buy fill id -> {premium, put_symbol}
    exercises: dict[date, dict] = {}
    unattached_call_events: list[dict] = []  # {date, symbol, premium} -- expired/bought-back calls, resolved date
    unassigned_put_income = 0.0
    unmatched_call_premium = 0.0
    pending_puts, pending_calls, unresolved = [], [], []

    for symbol, contract_fills in by_contract.items():
        opens = [f for f in contract_fills if f["action"] == "SELL"]
        closes = [f for f in contract_fills if f["action"] == "BUY"]
        is_put = str(contract_fills[0]["put_call"] or "").upper().startswith("P")
        expiry = _as_opt_date(contract_fills[0]["expiry"])
        sold_qty = sum(f["quantity"] for f in opens)
        bought_qty = sum(f["quantity"] for f in closes)
        net_premium = sum(_option_net_premium(f) for f in contract_fills)

        if bought_qty > sold_qty + 1e-6:
            unresolved.append(f"{symbol}: bought back more than was sold ({bought_qty - sold_qty:g} contracts) -- check for a data gap")
            continue

        still_open = abs(sold_qty - bought_qty) > 1e-6
        if still_open:
            if expiry is None:
                unresolved.append(f"{symbol}: {sold_qty - bought_qty:g} contracts unresolved and couldn't parse its expiry date, skipped")
                continue
            if expiry >= today:
                (pending_puts if is_put else pending_calls).append(
                    {"symbol": symbol, "quantity": sold_qty - bought_qty, "expiry": expiry, "strike": float(contract_fills[0]["strike"])}
                )
                continue
            if bought_qty > 1e-6:
                unresolved.append(f"{symbol}: partially bought back ({bought_qty:g} of {sold_qty:g}), expiry has passed -- partial-close isn't handled, skipped")
                continue
            # bought_qty == 0, fully unresolved, expiry passed -- falls
            # through to the assignment/exercise/expiry check below.

        zero_closes = [f for f in closes if abs(f["price"]) <= ZERO_PRICE_TOL]
        nonzero_closes = [f for f in closes if abs(f["price"]) > ZERO_PRICE_TOL]

        if nonzero_closes and zero_closes:
            unresolved.append(f"{symbol}: closed via a mix of zero-price and real-price fills -- ambiguous, skipped")
            continue
        if nonzero_closes:
            # Clean real buyback, no zero-price marker at all -- never assigned/exercised.
            resolved_date = max(_as_date(f["trade_time"]) for f in closes)
            if is_put:
                unassigned_put_income += net_premium
            else:
                unmatched_call_premium += net_premium
                unattached_call_events.append({"date": resolved_date, "symbol": symbol, "premium": net_premium})
            continue

        # Remaining: no real-price close at all -- either a $0 close
        # (assignment/exercise candidate) or no close at all (fully
        # expired, resolve at the expiry date).
        anchor_date = max(_as_date(f["trade_time"]) for f in zero_closes) if zero_closes else expiry
        if anchor_date is None:
            unresolved.append(f"{symbol}: no $0 closing fill and no parseable expiry -- can't resolve")
            continue

        strike = float(contract_fills[0]["strike"])
        shares = sold_qty * MULTIPLIER
        if is_put:
            match = _find_stock_match(anchor_date, "BUY", shares, strike)
            split = None if match else _find_split_match(anchor_date, "BUY", shares, strike)
            if match:
                match["_used"] = True
                assignments[id(match)] = {"premium": net_premium, "put_symbol": symbol}
            elif split:
                for f in split:
                    f["_used"] = True
                    assignments[id(f)] = {"premium": net_premium * f["quantity"] / shares, "put_symbol": symbol}
            elif zero_closes:
                if _worthless_at_expiry(True, strike, expiry, anchor_date):
                    unassigned_put_income += net_premium  # $0 fill = Tiger's worthless-expiry booking, OTM on expiry day
                else:
                    unresolved.append(f"{symbol}: closed via a $0 fill (looks like assignment) near {anchor_date}, but no matching stock BUY found")
            else:
                unassigned_put_income += net_premium
        else:
            match = _find_stock_match(anchor_date, "SELL", shares, strike)
            split = None if match else _find_split_match(anchor_date, "SELL", shares, strike)
            if match:
                match["_used"] = True
                exercises[id(match)] = {"premium": net_premium, "call_symbol": symbol, "price": strike, "quantity": shares}
            elif split:
                for f in split:
                    f["_used"] = True
                    exercises[id(f)] = {
                        "premium": net_premium * f["quantity"] / shares, "call_symbol": symbol, "price": strike, "quantity": f["quantity"],
                    }
            elif zero_closes:
                if _worthless_at_expiry(False, strike, expiry, anchor_date):
                    unmatched_call_premium += net_premium
                    unattached_call_events.append({"date": anchor_date, "symbol": symbol, "premium": net_premium})
                else:
                    unresolved.append(f"{symbol}: closed via a $0 fill (looks like exercise) near {anchor_date}, but no matching stock SELL found")
            else:
                unmatched_call_premium += net_premium
                unattached_call_events.append({"date": anchor_date, "symbol": symbol, "premium": net_premium})

    # ---- one chronological replay: stock fills AND unattached-call-premium
    # events interleaved by date, so a worthless/bought-back call's premium
    # lands on whichever lots were ACTUALLY open on its own resolution
    # date -- not on whatever's left at the very end of the whole history.
    # Real bug caught in testing: an earlier version applied this premium
    # only to lots still open after the full replay, so a lot that was
    # later closed by a *subsequent* assignment/exercise silently missed
    # its share of an *earlier* call's premium. A single merged timeline
    # fixes it structurally rather than patching the symptom.
    lots: list[Lot] = []
    closed_lots: list[Lot] = []
    next_id = 1
    all_stock = sorted((f for day_fills in stock_by_date.values() for f in day_fills), key=lambda f: _as_date(f["trade_time"]))
    events = sorted(
        [{"date": _as_date(f["trade_time"]), "type": "stock", "fill": f} for f in all_stock]
        + [{"date": e["date"], "type": "call_premium", "data": e} for e in unattached_call_events],
        key=lambda e: e["date"],
    )

    for ev in events:
        if ev["type"] == "call_premium":
            open_lots = [l for l in lots if l.is_open]
            if not open_lots:
                continue  # no shares held when this call resolved -- premium has nothing to attach to
            total_shares = sum(l.shares_remaining for l in open_lots)
            for lot in open_lots:
                share = ev["data"]["premium"] * (lot.shares_remaining / total_shares)
                lot.premium_allocated += share
                lot.notes.append(f"+${share:.2f} from {ev['data']['symbol']} (expired/bought back) on {ev['date']}")
            continue

        f, d = ev["fill"], ev["date"]
        if f["action"] == "BUY":
            via = "assignment" if id(f) in assignments else "buy"
            lot = Lot(
                lot_id=next_id, open_date=d, quantity=f["quantity"], shares_remaining=f["quantity"],
                raw_cost_per_share=f["price"], opened_via=via,
            )
            next_id += 1
            if via == "assignment":
                lot.premium_allocated += assignments[id(f)]["premium"]
                lot.notes.append(f"opened via assignment of {assignments[id(f)]['put_symbol']}")
            lots.append(lot)
        elif f["action"] == "SELL":
            remaining_to_sell = f["quantity"]
            exercise_info = exercises.get(id(f))
            sale_price = f["price"]
            while remaining_to_sell > 1e-9 and lots:
                lot = lots[0]
                take = min(lot.shares_remaining, remaining_to_sell)
                lot.shares_remaining -= take
                remaining_to_sell -= take
                if exercise_info:
                    # The call's premium lands on the shares it actually took away.
                    lot.premium_allocated += exercise_info["premium"] * (take / exercise_info["quantity"])
                    lot.notes.append(f"{take:g} sh called away via {exercise_info['call_symbol']} @ {exercise_info['price']:g}")
                if not lot.is_open:
                    lot.close_date, lot.close_price = d, sale_price
                    closed_lots.append(lots.pop(0))
            if remaining_to_sell > 1e-9:
                unresolved.append(f"stock SELL on {d} of {f['quantity']:g} sh exceeds open lot quantity by {remaining_to_sell:g}")

    return {
        "lots": [l for l in lots if l.is_open],
        "closed_lots": closed_lots,
        "unassigned_put_income": unassigned_put_income,
        "unmatched_call_premium": unmatched_call_premium,
        "pending_puts": pending_puts,
        "pending_calls": pending_calls,
        "unresolved": unresolved,
    }


def blended_cost_basis(lots: list[Lot]) -> float | None:
    """Single weighted-average number across all open lots -- the simpler
    view some wheel traders prefer over per-lot detail."""
    total_shares = sum(l.shares_remaining for l in lots)
    if total_shares <= 0:
        return None
    total_cost = sum(l.shares_remaining * l.effective_cost_per_share for l in lots)
    return total_cost / total_shares


def cheapest_first_allocation(lots: list[Lot], already_covered_shares: float) -> dict:
    """Maps the shares behind currently-open covered calls onto whichever
    open lots have the CHEAPEST raw entry price, filling upward -- not
    FIFO. This is a modeling choice, not something the broker tracks (an
    option isn't actually tied to a specific share lot) -- it answers "if
    I always want to keep my priciest shares uncapped the longest, which of
    my lots are effectively already spoken for by calls I've sold."

    A lot can be PARTIALLY encumbered (e.g. an open call covers 150 of a
    300-share lot) -- per_lot_encumbered gives shares, not a bool, so the
    next calculation (min_strike_for_more_calls) knows exactly how much of
    each lot is still free. `shortfall` is nonzero if open calls cover more
    shares than currently-open lots hold (data gap or a lot this
    reconstruction missed) -- flagged rather than silently clamped."""
    ordered = sorted((l for l in lots if l.is_open), key=lambda l: l.raw_cost_per_share)
    remaining = already_covered_shares
    per_lot = {}
    for lot in ordered:
        if remaining > 1e-9:
            encumbered = min(lot.shares_remaining, remaining)
            remaining -= encumbered
        else:
            encumbered = 0.0
        per_lot[lot.lot_id] = encumbered
    return {
        "per_lot_encumbered": per_lot,
        "ordered_lot_ids": [l.lot_id for l in ordered],
        "shortfall": remaining if remaining > 1e-9 else 0.0,
    }


def assign_calls_to_lots(lots: list[Lot], allocation: dict, pending_calls: list[dict]) -> dict[int, list[dict]]:
    """Which actual open call contracts sit on which lot, for display.
    cheapest_first_allocation only says HOW MANY shares of each lot are
    covered; this walks the open calls lowest-strike first against the
    covered lots cheapest-first, so the cheapest entries carry the lowest
    strikes (and the strike-minus-entry margin reads naturally). Which call
    "belongs" to which lot is a modeling choice, same as the allocation
    itself -- the broker doesn't tie a call to specific shares.
    Returns {lot_id: [{symbol, strike, expiry, shares}, ...]}."""
    calls = sorted(
        ({"symbol": c["symbol"], "strike": c["strike"], "expiry": c["expiry"], "remaining": c["quantity"] * MULTIPLIER} for c in pending_calls),
        key=lambda c: (c["strike"], c["expiry"]),
    )
    out: dict[int, list[dict]] = {}
    ci = 0
    for lot_id in allocation["ordered_lot_ids"]:
        need = allocation["per_lot_encumbered"].get(lot_id, 0.0)
        while need > 1e-9 and ci < len(calls):
            take = min(need, calls[ci]["remaining"])
            out.setdefault(lot_id, []).append(
                {"symbol": calls[ci]["symbol"], "strike": calls[ci]["strike"], "expiry": calls[ci]["expiry"], "shares": take}
            )
            calls[ci]["remaining"] -= take
            need -= take
            if calls[ci]["remaining"] <= 1e-9:
                ci += 1
    return out


def min_strike_for_more_calls(lots: list[Lot], allocation: dict, shares_to_sell: float) -> dict | None:
    """Continuing cheapest_first_allocation's cheapest-first fill, where
    would the NEXT `shares_to_sell` shares of covered-call coverage come
    from, and what strike keeps strike minus RAW entry price (not the
    premium-netted effective cost -- deliberately the simpler "am I selling
    above what I paid" question, not min_covered_call_strike's fuller one)
    non-negative for every lot touched? Returns None if there aren't enough
    unencumbered shares left."""
    by_id = {l.lot_id: l for l in lots if l.is_open}
    remaining = shares_to_sell
    touched = []
    for lot_id in allocation["ordered_lot_ids"]:
        if remaining <= 1e-9:
            break
        lot = by_id[lot_id]
        free = lot.shares_remaining - allocation["per_lot_encumbered"].get(lot_id, 0.0)
        if free <= 1e-9:
            continue
        take = min(free, remaining)
        touched.append({"lot_id": lot_id, "shares": take, "raw_cost_per_share": lot.raw_cost_per_share})
        remaining -= take
    if remaining > 1e-9 or not touched:
        return None
    return {
        "min_strike": max(t["raw_cost_per_share"] for t in touched),
        "lots_used": touched,
    }


def min_covered_call_strike(lots: list[Lot], shares_to_sell: float) -> dict | None:
    """Which strike guarantees profit if assigned, selling `shares_to_sell`
    FIFO from the open lots (oldest shares first, the natural choice since
    they're the ones sitting longest and likeliest to be closer to a
    strike worth selling above). Returns None if there aren't enough open
    shares. The honest number is the HIGHEST of the lots actually being
    sold -- any strike below that would under-cover at least one of them."""
    remaining = shares_to_sell
    touched: list[Lot] = []
    for lot in lots:
        if remaining <= 1e-9:
            break
        if not lot.is_open:
            continue
        touched.append(lot)
        remaining -= lot.shares_remaining
    if remaining > 1e-9 or not touched:
        return None
    return {
        "min_strike": max(l.effective_cost_per_share for l in touched),
        "lots_used": [l.lot_id for l in touched],
        "per_lot_basis": {l.lot_id: l.effective_cost_per_share for l in touched},
    }
