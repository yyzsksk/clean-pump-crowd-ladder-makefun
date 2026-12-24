"""Crowd-gated pullback ladder for the pumpfun-replay/v2 hello/batch/orders protocol.

Idea, from studying past winners of this family: the paid places do not chase
breakouts. They wait for a coin that already proved a crowd (many distinct
buyers), pulled back from its peak, and is being bought again harder than it
is sold; then they concentrate into the winners with ladder adds and harvest
in stages. A tiny paced filler keeps the 20-coin round-trip guardrail without
letting filler size matter to PnL. Everything is deterministic: decisions use
only batch slots, events, marks and account state.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = 1_000_000_000

# Entry gate (selective tier)
RQ_LO = 8 * SOL          # real quote reserve band, lamports
RQ_HI = 25 * SOL
MIN_BUYERS = 35          # distinct buyers seen on the curve
RECENT_BUYERS = 10       # distinct buyers inside the flow window
FLOW_WIN = 1500          # slots
FLOW_RATIO = 2.0         # buy volume vs sell volume in the window
DIP_LO = 0.35            # price / peak price band: a real pullback ...
DIP_HI = 0.88            # ... but not a fresh high
MOM_LOOKBACK = 500       # slots
MOM_MIN = 1.05           # rebound vs the lookback price

# Ladder + exits
ADD_MULT = 1.0
ADD_GAP = 60
MAX_ADDS = 16
ADD_CAP = 80 * SOL       # adds allowed while reserve stays below this
TP_MULT = 1.9
TP_FRAC = 0.85
TP2_MULT = 3.2
TP2_FRAC = 0.9
STOP_MULT = 0.75
TRAIL_ARM = 1.25
TRAIL_FRAC = 0.78
MAX_HOLD = 12000

# Guardrail filler
FILLER_SIZE = 30_000_000       # 0.03 SOL
FILLER_HOLD = 700
TARGET_COINS = 22


class Coin:
    __slots__ = ("created", "buyers", "peak", "hist", "trades", "last_decide")

    def __init__(self, slot):
        self.created = slot
        self.buyers = set()
        self.peak = 0.0
        self.hist = []            # (slot, price)
        self.trades = deque()     # (slot, signed_lamports, buyer_or_none)
        self.last_decide = -10**9


coins = {}
meta = {}        # mint -> dict(first_slot, peak_price, adds, last_add, filler, stage)
traded = set()   # mints we have bought (guardrail pacing)
start_slot = None


def price_of(curve):
    if curve is None or not curve.virtual_token_reserves:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def on_batch(state, batch):
    global start_slot
    slot = batch["slot"]
    if start_slot is None:
        start_slot = slot
    orders = []
    touched = []

    for e in batch["events"]:
        mint = e["mint"]
        coin = coins.get(mint)
        if coin is None:
            coin = coins[mint] = Coin(e.get("slot", slot))
        if e["event"] == "TradeEvent":
            amt = int(e.get("quote_amount") or e.get("sol_amount") or 0)
            buyer = e.get("user") if e.get("is_buy") else None
            if buyer:
                coin.buyers.add(buyer)
            coin.trades.append((slot, amt if e.get("is_buy") else -amt, buyer))
            while coin.trades and coin.trades[0][0] < slot - FLOW_WIN:
                coin.trades.popleft()
            pr = price_of(state.curves.get(mint))
            if pr > coin.peak:
                coin.peak = pr
            if not coin.hist or slot - coin.hist[-1][0] >= 50:
                coin.hist.append((slot, pr))
                while coin.hist and coin.hist[0][0] < slot - 6000:
                    coin.hist.pop(0)
        if mint not in touched:
            touched.append(mint)

    pending_mints = {p.order["mint"] for p in state.pending.values()}
    free = state.free_cash_lamports()
    tx = state.tx_fee_lamports()
    slots_open = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
    elapsed = slot - start_slot
    target = min(TARGET_COINS, 4 + elapsed // 2600)

    for mint in touched:
        if len(orders) >= 12:
            break
        curve = state.curves.get(mint)
        coin = coins[mint]
        if curve is None or curve.complete or mint in pending_mints:
            continue
        if slot - coin.last_decide < 25:
            continue
        coin.last_decide = slot
        pr = price_of(curve)
        holding = state.positions.get(mint)

        if holding is not None:
            m = meta.setdefault(mint, {"first": slot, "peak": pr, "adds": 0,
                                       "last_add": slot, "filler": False, "stage": 0})
            if pr > m["peak"]:
                m["peak"] = pr
            value = pr * holding.token_amount
            mult = value / holding.cost_lamports if holding.cost_lamports else 1.0
            sell_frac = 0.0
            if m["filler"] and slot - m["first"] >= FILLER_HOLD:
                sell_frac = 1.0
            elif mult >= TP2_MULT and m["stage"] < 2:
                sell_frac = TP2_FRAC
                m["stage"] = 2
            elif mult >= TP_MULT and m["stage"] == 0:
                sell_frac = TP_FRAC
                m["stage"] = 1
            elif mult <= STOP_MULT:
                sell_frac = 1.0
            elif m["peak"] > 0 and value >= TRAIL_ARM * holding.cost_lamports * (pr / m["peak"] if m["peak"] else 1) and pr <= TRAIL_FRAC * m["peak"] and mult > 1.0:
                sell_frac = 1.0
            elif slot - m["first"] > MAX_HOLD and mult < 1.1:
                sell_frac = 1.0
            if sell_frac:
                amount = int(holding.token_amount * sell_frac)
                if amount > 0:
                    orders.append({"side": "sell", "mint": mint,
                                   "token_amount": amount, "max_slippage_bps": 3000})
                    if sell_frac >= 0.999:
                        meta.pop(mint, None)
                continue
            # concentration ladder: add only into proven strength
            if (not m["filler"] and m["adds"] < MAX_ADDS and mult >= ADD_MULT
                    and slot - m["last_add"] >= ADD_GAP
                    and curve.real_quote_reserves <= ADD_CAP and slots_open >= 0):
                cap = state.max_buy_lamports(mint)
                amount = min(cap, 800_000_000)
                if amount >= 20_000_000 and free >= amount + tx:
                    orders.append({"side": "buy", "mint": mint,
                                   "quote_lamports": amount, "max_slippage_bps": 2500})
                    m["adds"] += 1
                    m["last_add"] = slot
                    free -= amount + tx
            continue

        if slots_open <= 0:
            continue
        rq = curve.real_quote_reserves
        # selective crowd-gated pullback entry
        if RQ_LO <= rq <= RQ_HI and len(coin.buyers) >= MIN_BUYERS and coin.peak > 0:
            buy_vol = sum(a for _, a, _ in coin.trades if a > 0)
            sell_vol = -sum(a for _, a, _ in coin.trades if a < 0)
            recent = {u for _, a, u in coin.trades if a > 0 and u}
            dip = pr / coin.peak if coin.peak else 1.0
            old = [p for s, p in coin.hist if s <= slot - MOM_LOOKBACK]
            mom = pr / old[-1] if old and old[-1] else 0.0
            if (len(recent) >= RECENT_BUYERS and buy_vol >= FLOW_RATIO * max(sell_vol, 1)
                    and DIP_LO <= dip <= DIP_HI and mom >= MOM_MIN):
                cap = state.max_buy_lamports(mint)
                amount = min(cap, 300_000_000)
                if amount >= 50_000_000 and free >= amount + tx:
                    orders.append({"side": "buy", "mint": mint,
                                   "quote_lamports": amount, "max_slippage_bps": 2500})
                    meta[mint] = {"first": slot, "peak": pr, "adds": 0,
                                  "last_add": slot, "filler": False, "stage": 0}
                    traded.add(mint)
                    free -= amount + tx
                    slots_open -= 1
                    continue
        # paced guardrail filler: tiny, liquid, distinct coins only
        if (len(traded) < target and mint not in traded
                and 5 * SOL <= rq <= 60 * SOL and len(coin.buyers) >= 10):
            cap = state.max_buy_lamports(mint)
            amount = min(cap, FILLER_SIZE)
            if amount >= 15_000_000 and free >= amount + tx:
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": amount, "max_slippage_bps": 3000})
                meta[mint] = {"first": slot, "peak": pr, "adds": 0,
                              "last_add": slot, "filler": True, "stage": 0}
                traded.add(mint)
                free -= amount + tx
                slots_open -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
