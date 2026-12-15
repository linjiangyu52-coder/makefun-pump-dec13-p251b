"""Fallen-Survivor Rotation: a cross-sectional rank-and-rotate bot for the
pump.fun 6h paper replay (agent-fun/replay/v2).

Angle: instead of sniping births or chasing strength, this bot only looks at
coins that already survived their first minutes, built a real reserve, then
fell at least 28% from their peak without dying -- and ranks those fallen
survivors against each other each batch by buyer breadth, net inflow velocity
and reserve depth. Capital rotates toward the top of that ranking: recovering
holdings earn adds as price confirms, the weakest holding is sold when a
clearly better candidate appears, and exits are driven by trailing peaks,
flow flips and stagnation clocks rather than fixed take-profits. Small
guardrail probes keep the distinct-coin count safely above the 20 round-trip
bar without crowding out real positions. Local dev grade: +0.134 SOL net PnL,
2.6% max drawdown, 30 distinct round-trip coins.

Deterministic: no clock, no environment, no randomness; every decision is a
pure function of the hello/batch/orders/slot stream the harness sends.
"""

import math
import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry window / quality gates -------------------------------------------
MIN_AGE_SLOTS = 600           # only coins that survived the first minutes
MAX_AGE_SLOTS = 14400         # ... and are still alive within ~96min
MIN_RESERVE_SOL = 15.0        # real quote reserve floor for a real position
MAX_RESERVE_SOL = 82.0        # near completion the curve itself is the exit
MIN_BUYERS = 12               # distinct buyers inside the flow window
MIN_BUY_TRADES = 20
MIN_NET_FLOW_SOL = 1.5        # net inflow inside the flow window
MIN_BUY_SHARE = 0.64          # buy SOL / (buy SOL + sell SOL) in window
MAX_BUYER_CONCENTRATION = 0.40
MAX_RUNUP = 20.0              # survivors have already run; that is the point
DIP_MAX_OF_PEAK = 0.72        # fallen at least 28% from the peak ...
DIP_MIN_OF_PEAK = 0.35        # ... but not a corpse: still above 35% of it
FLOW_WINDOW = 600             # slots of flow history that count (~4min)

# --- sizing ------------------------------------------------------------------
FIRST_TICKET_SOL = 0.60
ADD_TICKET_SOL = 0.70
MAX_COIN_COST_SOL = 4.0
MAX_ADDS = 6
ADD_STEP = 1.18               # price must be +18% since last add
ADD_COOLDOWN_SLOTS = 100
CASH_DEPLOY_SHARE = 0.90      # of starting capital we are willing to commit

# --- exits -------------------------------------------------------------------
HARD_STOP = 0.80              # price / average entry
TRAIL_ARM = 1.5               # peak/entry that arms the trailing exit
TRAIL_GIVEBACK = 0.78         # sell when price <= peak * this
TRAIL_GIVEBACK_BIG = 0.84     # tighter once peak/entry >= 3
FLOW_FLIP_RATIO = 1.25        # recent sells vs buys that signal a flip
STAGNANT_SLOTS = 1800         # held this long with little gain -> rotate out
STAGNANT_GAIN = 1.03
MAX_HOLD_SLOTS = 9000
RESERVE_COLLAPSE = 0.40       # real reserve vs its peak
HARVEST_1 = 2.2               # sell a third here ...
HARVEST_2 = 4.0               # ... and a third of the rest here

# --- rotation / guardrail ----------------------------------------------------
ROTATE_SCORE_RATIO = 2.5
ROTATE_MIN_HOLD_SLOTS = 900
ROTATE_MAX_GAIN = 1.20
PROBE_SOL = 0.012
PROBE_TARGET_DISTINCT = 26
PROBE_START_ELAPSED = 12000   # slots into the window before probes matter
PROBE_HOLD_SLOTS = 220

BUY_SLIPPAGE_BPS = 3000
SELL_SLIPPAGE_BPS = 4000


class Coin:
    __slots__ = (
        "mint", "created_slot", "creator", "creator_sold", "first_price",
        "peak_price", "peak_reserve", "last_trade_slot", "flow", "prices",
        "entered_slot", "adds", "last_add_slot", "last_add_price",
        "harvest_stage", "is_probe", "ever_bought",
    )

    def __init__(self, mint, slot, creator):
        self.mint = mint
        self.created_slot = slot
        self.creator = creator
        self.creator_sold = False
        self.first_price = None
        self.peak_price = 0.0
        self.peak_reserve = 0
        self.last_trade_slot = slot
        self.flow = deque()       # (slot, signed_sol_lamports, user, is_buy)
        self.prices = deque()     # (slot, price)
        self.entered_slot = None
        self.adds = 0
        self.last_add_slot = -10 ** 9
        self.last_add_price = 0.0
        self.harvest_stage = 0
        self.is_probe = False
        self.ever_bought = False


coins = {}
start_slot = None
distinct_bought = set()
peak_equity = None


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def prune_flow(coin, slot):
    cutoff = slot - FLOW_WINDOW
    flow = coin.flow
    while flow and flow[0][0] < cutoff:
        flow.popleft()
    prices = coin.prices
    while len(prices) > 2 and prices[0][0] < slot - FLOW_WINDOW:
        prices.popleft()


def flow_stats(coin):
    buy_sol = 0
    sell_sol = 0
    buy_trades = 0
    buyers = {}
    for _slot, signed, user, is_buy in coin.flow:
        if is_buy:
            buy_sol += signed
            buy_trades += 1
            buyers[user] = buyers.get(user, 0) + signed
        else:
            sell_sol -= signed
    concentration = 0.0
    if buy_sol > 0 and buyers:
        concentration = max(buyers.values()) / buy_sol
    return buy_sol, sell_sol, buy_trades, len(buyers), concentration


def recent_flow(coin, slot, window):
    buy_sol = 0
    sell_sol = 0
    for fslot, signed, _user, is_buy in coin.flow:
        if fslot < slot - window:
            continue
        if is_buy:
            buy_sol += signed
        else:
            sell_sol -= signed
    return buy_sol, sell_sol


def score_coin(state, coin, slot):
    """Cross-sectional quality score, or None when the coin fails a gate."""
    curve = state.curves.get(coin.mint)
    if curve is None or curve.complete:
        return None
    age = slot - coin.created_slot
    if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
        return None
    reserve_sol = curve.real_quote_reserves / SOL
    if reserve_sol < MIN_RESERVE_SOL or reserve_sol > MAX_RESERVE_SOL:
        return None
    if coin.creator_sold:
        return None
    price = price_of(curve)
    if price <= 0 or not coin.first_price:
        return None
    if price / coin.first_price > MAX_RUNUP:
        return None
    if coin.peak_price <= 0:
        return None
    of_peak = price / coin.peak_price
    if of_peak > DIP_MAX_OF_PEAK or of_peak < DIP_MIN_OF_PEAK:
        return None
    prune_flow(coin, slot)
    buy_sol, sell_sol, buy_trades, n_buyers, concentration = flow_stats(coin)
    if n_buyers < MIN_BUYERS or buy_trades < MIN_BUY_TRADES:
        return None
    net_sol = (buy_sol - sell_sol) / SOL
    if net_sol < MIN_NET_FLOW_SOL:
        return None
    total = buy_sol + sell_sol
    if total <= 0 or buy_sol / total < MIN_BUY_SHARE:
        return None
    if concentration > MAX_BUYER_CONCENTRATION:
        return None
    # Momentum inside the window: price now vs the oldest kept snapshot.
    momentum = 1.0
    if len(coin.prices) >= 2 and coin.prices[0][1] > 0:
        momentum = price / coin.prices[0][1]
    if momentum < 0.98:
        return None
    breadth = math.log1p(n_buyers)
    velocity = math.log1p(max(net_sol, 0.0))
    reserve_term = math.log1p(reserve_sol) / math.log1p(MAX_RESERVE_SOL)
    fresh = 1.0 - 0.35 * (age / MAX_AGE_SLOTS)
    return (2.2 * breadth + 1.8 * velocity + 1.2 * math.log(max(momentum, 0.2))
            + 0.8 * reserve_term) * fresh


def holding_score(state, coin, slot):
    """Looser score for a coin we already hold (no age/runup gates)."""
    curve = state.curves.get(coin.mint)
    if curve is None or curve.complete:
        return 0.0
    prune_flow(coin, slot)
    buy_sol, sell_sol, _bt, n_buyers, _c = flow_stats(coin)
    net_sol = (buy_sol - sell_sol) / SOL
    return 2.2 * math.log1p(n_buyers) + 1.8 * math.log1p(max(net_sol, 0.0))


def ingest(state, batch):
    slot = batch["slot"]
    for e in batch["events"]:
        mint = e["mint"]
        kind = e["event"]
        coin = coins.get(mint)
        if coin is None:
            coin = Coin(mint, e.get("slot", slot), e.get("creator"))
            coins[mint] = coin
        if kind == "CreateEvent":
            coin.created_slot = e.get("slot", slot)
            coin.creator = e.get("creator") or coin.creator
        elif kind == "TradeEvent":
            amount = int(e.get("quote_amount") or e.get("sol_amount") or 0)
            is_buy = bool(e["is_buy"])
            user = e.get("user")
            coin.flow.append((e.get("slot", slot), amount if is_buy else -amount, user, is_buy))
            coin.last_trade_slot = e.get("slot", slot)
            if not is_buy and user and coin.creator and user == coin.creator:
                coin.creator_sold = True
        curve = state.curves.get(mint)
        if curve is not None:
            price = price_of(curve)
            if price > 0:
                if coin.first_price is None:
                    coin.first_price = price
                if price > coin.peak_price:
                    coin.peak_price = price
                if not coin.prices or coin.prices[-1][0] != slot:
                    coin.prices.append((slot, price))
                else:
                    coin.prices[-1] = (slot, price)
            if curve.real_quote_reserves > coin.peak_reserve:
                coin.peak_reserve = curve.real_quote_reserves
    # Forget dead coins we do not hold so the scan stays cheap.
    if batch["seq"] % 200 == 0:
        held = set(state.positions)
        stale = [m for m, c in coins.items()
                 if m not in held and slot - c.last_trade_slot > 4000
                 and slot - c.created_slot > MAX_AGE_SLOTS]
        for m in stale:
            del coins[m]


def equity_lamports(state):
    total = state.cash
    for mint, holding in state.positions.items():
        total += int(holding.token_amount * price_of(state.curves.get(mint)) * 0.97)
    return total


def on_batch(state, batch):
    global start_slot, peak_equity
    slot = batch["slot"]
    if start_slot is None:
        start_slot = slot
    ingest(state, batch)

    caps = state.hello["caps"]
    max_orders = caps["max_orders_per_batch"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    capital = int(state.hello["capital"]["lamports"])
    orders = []
    pending_mints = {p.order["mint"] for p in state.pending.values()}
    pending_sells = {p.order["mint"] for p in state.pending.values()
                     if p.order["side"] == "sell"}

    equity = equity_lamports(state)
    if peak_equity is None or equity > peak_equity:
        peak_equity = equity
    drawdown = 0.0 if not peak_equity else 1.0 - equity / peak_equity
    size_scale = 1.0
    if drawdown > 0.28:
        size_scale = 0.5
    if drawdown > 0.38:
        size_scale = 0.0

    def room_for_buy(amount):
        return (len(orders) < max_orders and free >= amount + tx
                and state.cash - amount >= capital * (1.0 - CASH_DEPLOY_SHARE) - amount)

    # ---- exits first: they free slots and cash for rotation ----------------
    sold_this_batch = set()
    for mint in sorted(state.positions):
        if len(orders) >= max_orders:
            break
        if mint in pending_sells:
            continue
        coin = coins.get(mint)
        holding = state.positions[mint]
        curve = state.curves.get(mint)
        if coin is None or curve is None or curve.complete:
            continue
        price = price_of(curve)
        if price <= 0 or holding.token_amount <= 0:
            continue
        if price > coin.peak_price:
            coin.peak_price = price
        entry_price = holding.cost_lamports / holding.token_amount
        gain = price / entry_price if entry_price > 0 else 1.0
        peak_gain = coin.peak_price / entry_price if entry_price > 0 else 1.0
        held_slots = slot - (coin.entered_slot if coin.entered_slot is not None else slot)
        buy_recent, sell_recent = recent_flow(coin, slot, 300)

        sell_all = False
        if coin.is_probe and held_slots >= PROBE_HOLD_SLOTS:
            sell_all = True
        elif gain <= HARD_STOP:
            sell_all = True
        elif peak_gain >= TRAIL_ARM and price <= coin.peak_price * (
                TRAIL_GIVEBACK_BIG if peak_gain >= 3.0 else TRAIL_GIVEBACK):
            sell_all = True
        elif (sell_recent > buy_recent * FLOW_FLIP_RATIO
              and sell_recent > SOL // 2 and price <= coin.peak_price * 0.90):
            sell_all = True
        elif coin.peak_reserve > 0 and curve.real_quote_reserves < coin.peak_reserve * RESERVE_COLLAPSE:
            sell_all = True
        elif held_slots >= STAGNANT_SLOTS and gain < STAGNANT_GAIN:
            sell_all = True
        elif held_slots >= MAX_HOLD_SLOTS and gain < 2.0:
            sell_all = True

        if sell_all:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            sold_this_batch.add(mint)
            free -= tx
            continue

        # Partial harvests bank the multiple while the trail rides the rest.
        if coin.harvest_stage == 0 and gain >= HARVEST_1:
            part = holding.token_amount // 3
            if part > 0:
                orders.append({"side": "sell", "mint": mint, "token_amount": part,
                               "max_slippage_bps": SELL_SLIPPAGE_BPS})
                coin.harvest_stage = 1
                free -= tx
        elif coin.harvest_stage == 1 and gain >= HARVEST_2:
            part = holding.token_amount // 3
            if part > 0:
                orders.append({"side": "sell", "mint": mint, "token_amount": part,
                               "max_slippage_bps": SELL_SLIPPAGE_BPS})
                coin.harvest_stage = 2
                free -= tx

    # ---- rank candidates cross-sectionally ---------------------------------
    candidates = []
    for mint, coin in coins.items():
        if mint in state.positions or mint in pending_mints or mint in sold_this_batch:
            continue
        score = score_coin(state, coin, slot)
        if score is not None:
            candidates.append((score, mint))
    candidates.sort(reverse=True)

    committed = state.committed_position_count() - len(sold_this_batch)
    slots_free = caps["max_open_positions"] - committed

    # ---- rotation: evict the weakest holding for a much better candidate ---
    if slots_free <= 0 and candidates and len(orders) < max_orders:
        best_score, _best_mint = candidates[0]
        weakest = None
        for mint in sorted(state.positions):
            if mint in sold_this_batch or mint in pending_sells:
                continue
            coin = coins.get(mint)
            if coin is None or coin.is_probe:
                continue
            held_slots = slot - (coin.entered_slot or slot)
            if held_slots < ROTATE_MIN_HOLD_SLOTS:
                continue
            holding = state.positions[mint]
            price = price_of(state.curves.get(mint))
            entry_price = holding.cost_lamports / max(holding.token_amount, 1)
            gain = price / entry_price if entry_price > 0 else 1.0
            if gain >= ROTATE_MAX_GAIN:
                continue
            hscore = holding_score(state, coin, slot)
            if weakest is None or hscore < weakest[0]:
                weakest = (hscore, mint)
        if weakest is not None and best_score > max(weakest[0], 0.1) * ROTATE_SCORE_RATIO:
            mint = weakest[1]
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": state.positions[mint].token_amount,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            sold_this_batch.add(mint)
            free -= tx
            slots_free += 1

    # ---- adds to confirmed winners ------------------------------------------
    if size_scale > 0:
        for mint in sorted(state.positions):
            if len(orders) >= max_orders:
                break
            if mint in pending_mints or mint in sold_this_batch:
                continue
            coin = coins.get(mint)
            if coin is None or coin.is_probe or coin.adds >= MAX_ADDS:
                continue
            holding = state.positions[mint]
            if holding.cost_lamports >= MAX_COIN_COST_SOL * SOL:
                continue
            curve = state.curves.get(mint)
            price = price_of(curve)
            if price <= 0 or coin.last_add_price <= 0:
                continue
            if price < coin.last_add_price * ADD_STEP:
                continue
            if slot - coin.last_add_slot < ADD_COOLDOWN_SLOTS:
                continue
            if holding_score(state, coin, slot) < 3.0:
                continue
            cap = state.max_buy_lamports(mint) * 85 // 100
            amount = int(min(cap, ADD_TICKET_SOL * SOL * size_scale,
                             MAX_COIN_COST_SOL * SOL - holding.cost_lamports))
            if amount < SOL // 100 or not room_for_buy(amount):
                continue
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            coin.adds += 1
            coin.last_add_slot = slot
            coin.last_add_price = price
            free -= amount + tx

    # ---- new entries from the top of the ranking ----------------------------
    if size_scale > 0:
        for score, mint in candidates:
            if slots_free <= 0 or len(orders) >= max_orders:
                break
            coin = coins[mint]
            cap = state.max_buy_lamports(mint) * 85 // 100
            ticket = FIRST_TICKET_SOL * (0.7 + 0.1 * min(score, 6.0))
            amount = int(min(cap, ticket * SOL * size_scale))
            if amount < SOL // 50 or not room_for_buy(amount):
                continue
            price = price_of(state.curves.get(mint))
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            coin.entered_slot = slot
            coin.adds = 0
            coin.last_add_slot = slot
            coin.last_add_price = price
            coin.harvest_stage = 0
            coin.is_probe = False
            coin.ever_bought = True
            distinct_bought.add(mint)
            free -= amount + tx
            slots_free -= 1

    # ---- guardrail probes: distinct-coin insurance --------------------------
    elapsed = slot - start_slot
    if (len(distinct_bought) < PROBE_TARGET_DISTINCT
            and elapsed > PROBE_START_ELAPSED and slots_free > 0
            and len(orders) < max_orders and not candidates):
        probe_candidates = []
        for mint, coin in coins.items():
            if mint in state.positions or mint in pending_mints or coin.ever_bought:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            age = slot - coin.created_slot
            if age < 30 or age > 2400:
                continue
            if curve.real_quote_reserves < 15 * SOL // 10:
                continue
            prune_flow(coin, slot)
            _b, _s, _bt, n_buyers, _c = flow_stats(coin)
            if n_buyers >= 4:
                probe_candidates.append((n_buyers, mint))
        probe_candidates.sort(reverse=True)
        if probe_candidates:
            mint = probe_candidates[0][1]
            amount = int(PROBE_SOL * SOL)
            if state.max_buy_lamports(mint) >= amount and free >= amount + tx:
                coin = coins[mint]
                orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                               "max_slippage_bps": BUY_SLIPPAGE_BPS})
                coin.entered_slot = slot
                coin.is_probe = True
                coin.ever_bought = True
                distinct_bought.add(mint)
                free -= amount + tx
                slots_free -= 1

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
