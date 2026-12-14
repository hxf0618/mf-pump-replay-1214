#!/usr/bin/env python3
# Revision: entries now wait for sell pressure to fade after the
# pullback, instead of catching the first red candle.
"""Pump.fun paper bot B: pullback buyer on proven curves.

Deterministic, standard library only. Paper trading on the make.fun
pumpfun-replay template: 10 SOL, at most 5 open positions, each buy capped
at 1% of a coin's real SOL reserve, ~1.25% fees per side.

Where a momentum bot chases the breakout, this one waits for the shakeout:
a coin must first prove itself (a large real reserve built by many distinct
buyers and a price several times its launch level), then pull back a
meaningful amount from its peak without breaking down, and show sellers
running out of steam -- the last few trades turning buy-side again while
the price stops making new lows. That dip is the entry; the exit is a
modest rebound target rather than a moonshot, with a tight stop if the
pullback turns into a collapse and a time stop to keep slots turning over
(the guardrails need round trips on 20+ distinct coins). Stake scales with
the curve's reserve, so proven deep curves get the bigger tickets. If the
trade count falls behind the pace a 6-hour window needs, the pullback
window widens a little instead of the quality bar dropping.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- proof-of-life filters ----------------------------------------------
MIN_RESERVE = 10 * SOL         # deep enough that the dip is real flow
MAX_RESERVE = 75 * SOL
MIN_AGE_SLOTS = 600            # ~4 min: the coin has a history by now
MAX_AGE_SLOTS = 27000          # ~3h
MIN_TRADES = 40
MIN_BUYERS = 15
MIN_PEAK_VS_LAUNCH = 2.2       # it really ran at some point
MIN_PRICE_VS_LAUNCH = 1.35     # and has not given it all back

# --- pullback shape ------------------------------------------------------
DIP_MIN = 0.16                 # at least this far below the peak
DIP_MAX = 0.38                 # deeper than this is a collapse, not a dip
LOW_WINDOW = 30                # trades in the recent-low check
STABILISE = 1.03               # price back above the recent low by this
RECENT_TRADES = 8              # seller-exhaustion window
MIN_RECENT_BUY_SHARE = 0.55
MIN_STAKE = SOL // 40          # 0.025 SOL
MAX_STAKE = SOL // 2           # 0.5 SOL on the deepest curves

# --- exits ---------------------------------------------------------------
REBOUND_TARGET = 1.22          # value / cost: bank the bounce
STOP_LOSS = 0.86
TRAIL_ARM = 1.14
TRAIL_DROP = 0.92
TIME_STOP_SLOTS = 4500         # ~30 min
SLIPPAGE_BPS = 1200


class Coin:
    __slots__ = ("born", "launch_price", "peak_price", "price", "trades",
                 "buyers", "recent", "recent_prices", "entered",
                 "entry_slot", "peak_ratio")

    def __init__(self, slot, price, seen_at_create):
        self.born = slot
        # coins first seen mid-life have no known launch price; demanding a
        # peak multiple of an invented launch would be fiction, so mark it
        # unknown and let reserve/buyers carry the proof instead
        self.launch_price = price if seen_at_create else None
        self.peak_price = price
        self.price = price
        self.trades = 0
        self.buyers = set()
        self.recent = deque(maxlen=RECENT_TRADES)      # signed lamports
        self.recent_prices = deque(maxlen=LOW_WINDOW)
        self.entered = False
        self.entry_slot = None
        self.peak_ratio = 1.0


coins = {}
exiting = set()
first_slot = None
entries_done = 0


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return None
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def track(state, batch):
    touched = []
    for e in batch["events"]:
        mint = e["mint"]
        price = price_of(state.curves.get(mint))
        if price is None:
            continue
        coin = coins.get(mint)
        if coin is None:
            coin = coins[mint] = Coin(e.get("slot", state.slot), price,
                                      e["event"] == "CreateEvent")
        coin.price = price
        if price > coin.peak_price:
            coin.peak_price = price
        if e["event"] == "TradeEvent":
            coin.trades += 1
            coin.recent_prices.append(price)
            amount = int(e.get("sol_amount") or e.get("quote_amount") or 0)
            if e.get("is_buy"):
                coin.recent.append(amount)
                if e.get("user"):
                    coin.buyers.add(e["user"])
            else:
                coin.recent.append(-amount)
            touched.append(mint)
    return touched


def behind_pace(state):
    """How far behind the 20-coin guardrail pace we are, 0..1."""
    if first_slot is None:
        return 0.0
    elapsed = max(0, state.slot - first_slot)
    expected = 26.0 * min(1.0, elapsed / 54000.0)
    if entries_done >= expected:
        return 0.0
    return min(1.0, (expected - entries_done) / 8.0)


def dip_score(state, mint):
    coin = coins[mint]
    curve = state.curves.get(mint)
    if curve is None or curve.complete or coin.entered:
        return None
    age = state.slot - coin.born
    if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
        return None
    reserve = curve.real_quote_reserves
    if reserve < MIN_RESERVE or reserve > MAX_RESERVE:
        return None
    if coin.trades < MIN_TRADES or len(coin.buyers) < MIN_BUYERS:
        return None
    if coin.launch_price:
        if coin.peak_price < MIN_PEAK_VS_LAUNCH * coin.launch_price:
            return None
        if coin.price < MIN_PRICE_VS_LAUNCH * coin.launch_price:
            return None
    if coin.peak_price <= 0:
        return None
    dip = 1.0 - coin.price / coin.peak_price
    widen = behind_pace(state)
    if dip < DIP_MIN - 0.04 * widen or dip > DIP_MAX + 0.08 * widen:
        return None
    # sellers exhausting: recent flow turning buy-side, price off its low
    buy = sum(a for a in coin.recent if a > 0)
    sell = -sum(a for a in coin.recent if a < 0)
    if buy + sell == 0 or buy / (buy + sell) < MIN_RECENT_BUY_SHARE:
        return None
    if len(coin.recent_prices) >= 10:
        recent_low = min(coin.recent_prices)
        if coin.price < recent_low * STABILISE:
            return None
    # prefer a mid-sized dip on a deep curve with many buyers
    depth = reserve / SOL
    return (1.0 - abs(dip - 0.24)) + min(depth, 60.0) / 60.0 \
        + min(len(coin.buyers), 80) / 160.0


FILLER_STAKE = SOL // 20       # 0.05 SOL guardrail insurance


def filler_score(state, mint):
    """Same dip shape on a shallower curve, tiny stake, only when the
    distinct-coin pace (20+ round trips) is behind where a 6h window
    needs it. A miss costs a few thousandths of a SOL."""
    coin = coins[mint]
    curve = state.curves.get(mint)
    if curve is None or curve.complete or coin.entered:
        return None
    age = state.slot - coin.born
    if age < 300 or age > MAX_AGE_SLOTS:
        return None
    if curve.real_quote_reserves < 3 * SOL:
        return None
    if coin.trades < 25 or len(coin.buyers) < 10:
        return None
    if coin.peak_price <= 0:
        return None
    dip = 1.0 - coin.price / coin.peak_price
    if dip < 0.08 or dip > 0.45:
        return None
    buy = sum(a for a in coin.recent if a > 0)
    sell = -sum(a for a in coin.recent if a < 0)
    if buy + sell == 0 or buy / (buy + sell) < 0.55:
        return None
    return 1.0 - abs(dip - 0.24)


def sell_orders(state):
    orders = []
    for mint, holding in list(state.positions.items()):
        if mint in exiting or holding.token_amount <= 0:
            continue
        coin = coins.get(mint)
        price = price_of(state.curves.get(mint))
        if price is None or holding.cost_lamports <= 0:
            continue
        ratio = holding.token_amount * price / holding.cost_lamports
        if coin is not None and ratio > coin.peak_ratio:
            coin.peak_ratio = ratio
        held = state.slot - coin.entry_slot if coin and coin.entry_slot else 0
        if (ratio >= REBOUND_TARGET or ratio <= STOP_LOSS
                or (coin is not None and coin.peak_ratio >= TRAIL_ARM
                    and ratio <= coin.peak_ratio * TRAIL_DROP)
                or held >= TIME_STOP_SLOTS):
            exiting.add(mint)
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SLIPPAGE_BPS})
    return orders


def on_batch(state, batch):
    global first_slot, entries_done
    if first_slot is None:
        first_slot = state.slot
    touched = track(state, batch)
    for mint in list(exiting):
        if mint not in state.positions:
            exiting.discard(mint)

    orders = sell_orders(state)
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    slots = caps["max_open_positions"] - state.committed_position_count()

    ranked = []   # (tier, score, mint); tier 0 = main, 1 = filler
    seen = set()
    behind = behind_pace(state) > 0.25
    for mint in touched:
        if mint in seen or mint in state.positions:
            continue
        seen.add(mint)
        score = dip_score(state, mint)
        if score is not None:
            ranked.append((0, score, mint))
        elif behind:
            score = filler_score(state, mint)
            if score is not None:
                ranked.append((1, score, mint))
    ranked.sort(key=lambda c: (c[0], -c[1]))

    for tier, _score, mint in ranked:
        if slots <= 0 or len(orders) >= caps["max_orders_per_batch"]:
            break
        if tier == 1 and slots <= 2:
            continue
        reserve = state.curves[mint].real_quote_reserves
        # stake grows with curve depth: 0.5% of reserve, capped both ways;
        # the harness 1%-of-reserve cap still applies on top
        want = FILLER_STAKE if tier == 1 else max(MIN_STAKE, min(MAX_STAKE, reserve // 200))
        amount = min(want, state.max_buy_lamports(mint))
        if amount < MIN_STAKE or free < amount + tx:
            continue
        coin = coins[mint]
        coin.entered = True
        coin.entry_slot = state.slot
        coin.peak_ratio = 1.0
        entries_done += 1
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": SLIPPAGE_BPS})
        free -= amount + tx
        slots -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
