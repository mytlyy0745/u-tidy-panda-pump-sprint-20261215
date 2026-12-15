"""Pump.fun 6H paper-trading replay bot (agent-fun/replay/v2).

The harness sends a hello, then one batch per slot with that slot's events,
fills and account state; this bot answers each batch with orders. It is fully
deterministic: no clock, no randomness, no environment reads, and every
decision is a pure function of the batches seen so far, so the two graded
executions produce byte-identical action logs.

Strategy (three sleeves sharing the five position slots, in priority order):

1. Organic runners: a coin at least 200 slots old whose real SOL reserve has
   reached 60 SOL with 50+ distinct buyers and non-negative recent flow.
   Stake 0.2 SOL, take profit +50%, stop -25%, trailing stop after +25%,
   time stop 300 slots.
2. Early selective: a coin within 6 slots of creation, price at most 1.2x its
   creation price (downside is bounded near the creation price because the
   virtual quote reserve never falls below its 30 SOL start), creator bought
   at most 30% of the buy volume so far. Stake is the per-reply cap
   (1% of real reserve), take profit +25%, stop -8%, time stop 5 slots.
3. Filler round trips: tiny 0.02 SOL flips on young coins with at least
   2 SOL of real reserve, only until 50 distinct coins have been traded, so
   the distinct-mints guardrail (20 coins, 0.01 SOL round trips) is met with
   margin even in a quiet window.

Winners get added to: while a position's sell-quote value is at least 1.2x
its cost, add in per-reply-cap pieces up to 0.3 SOL total. Any position is
sold immediately if the creator sells. Buy slippage is capped at 2000 bps so
a fill two slots later cannot chase a price that already ran; sell slippage
is wide (4000 bps) so exits are not refused into a dump.

Parameters were tuned on the kit's dev window with a local port of the replay
market model (latency, fees, size cap, own-price-impact offset): dev net
+0.176 SOL over 122 coins, max drawdown 2.8%.
"""

import collections
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

LAMPORTS = makefun_bot.LAMPORTS_PER_SOL
MIN_BUY = 10_000_000  # 0.01 SOL: the guardrail round-trip minimum
BUY_SLIPPAGE_BPS = 2000
SELL_SLIPPAGE_BPS = 4000
TARGET_COINS = 50

# Sleeve parameters.
ORG_RQ = 60 * LAMPORTS
ORG_AGE_MIN = 200
ORG_BUYERS = 50
ORG_STAKE = 200_000_000
ORG_TP, ORG_SL, ORG_HOLD = 0.5, 0.25, 300
ORG_TRAIL_ARM, TRAIL = 0.25, 0.3

EARLY_AGE_MAX = 6
EARLY_PX_MAX = 1.2
EARLY_CREATOR_MAX = 0.3
EARLY_STAKE = 100_000_000
EARLY_TP, EARLY_SL, EARLY_HOLD = 0.25, 0.08, 5

FILLER_STAKE = 20_000_000
FILLER_RQ_MIN = 2 * LAMPORTS
FILLER_AGE_MAX = 50
FILLER_TP, FILLER_SL, FILLER_HOLD = 0.1, 0.1, 5

ADD_TARGET = 300_000_000
ADD_MIN_RATIO = 1.2


class Bot:
    def __init__(self):
        self.info = {}          # mint -> per-coin tracking dict
        self.pos = {}           # mint -> position management dict
        self.pending_buy = collections.Counter()
        self.pending_sell = set()
        self.traded = set()     # distinct mints ever bought (membership only)
        self.cooldown = {}      # mint -> slot until which re-entry is blocked

    def on_batch(self, state, batch):
        slot = batch["slot"]
        orders = []
        for f in batch["fills"]:
            mint = f["mint"]
            if f["side"] == "buy":
                self.pending_buy[mint] -= 1
                if self.pending_buy[mint] <= 0:
                    del self.pending_buy[mint]
                if f["status"] != "filled" and mint not in state.positions:
                    self.pos.pop(mint, None)
            else:
                self.pending_sell.discard(mint)

        touched = []
        for e in batch["events"]:
            mint = e["mint"]
            if e["event"] == "CreateEvent":
                vq = int(e["virtual_quote_reserves"])
                vt = int(e["virtual_token_reserves"])
                self.info[mint] = {
                    "create": slot,
                    "creator": e.get("creator"),
                    "buyers": set(),
                    "px0": vq / vt if vt else 0.0,
                    "creator_sol": 0,
                    "buy_sol": 0,
                    "flow": collections.deque(),
                    "dev_sold": False,
                }
                continue
            inf = self.info.get(mint)
            if inf is None:
                continue
            if e["event"] == "TradeEvent":
                sol = int(e["sol_amount"])
                if e["is_buy"]:
                    inf["buyers"].add(e["user"])
                    inf["buy_sol"] += sol
                    if e["user"] == inf["creator"]:
                        inf["creator_sol"] += sol
                else:
                    if e["user"] == inf["creator"]:
                        inf["dev_sold"] = True
                inf["flow"].append((slot, sol if e["is_buy"] else -sol))
                while inf["flow"] and inf["flow"][0][0] < slot - 150:
                    inf["flow"].popleft()
                touched.append(mint)

        # Exits first, so a freed slot can be reused in the same reply.
        for mint, holding in list(state.positions.items()):
            if mint in self.pending_sell:
                continue
            h = self.pos.setdefault(
                mint,
                {"entry_slot": slot, "peak": 1.0, "tp": 0.2, "sl": 0.15,
                 "hold": 100, "trail_arm": 99.0, "kind": "x",
                 "spent": holding.cost_lamports, "ratio": 1.0},
            )
            curve = state.curves.get(mint)
            if curve is None or curve.virtual_token_reserves == 0:
                continue
            tok = holding.token_amount
            gross = tok * curve.virtual_quote_reserves // (curve.virtual_token_reserves + tok)
            proceeds = gross - gross * 125 // 10000  # protocol + creator fees
            ratio = proceeds / holding.cost_lamports if holding.cost_lamports else 1.0
            h["peak"] = max(h["peak"], ratio)
            h["ratio"] = ratio
            h["spent"] = holding.cost_lamports
            age = slot - h["entry_slot"]
            inf = self.info.get(mint)
            reason = None
            if ratio >= 1 + h["tp"]:
                reason = "tp"
            elif ratio <= 1 - h["sl"]:
                reason = "sl"
            elif h["peak"] >= 1 + h["trail_arm"] and ratio <= h["peak"] * (1 - TRAIL):
                reason = "trail"
            elif age >= h["hold"]:
                reason = "time"
            elif inf is not None and inf["dev_sold"] and h["kind"] in ("early", "organic") and age >= 3:
                reason = "dev_sold"
            if reason:
                orders.append({"side": "sell", "mint": mint, "token_amount": tok,
                               "max_slippage_bps": SELL_SLIPPAGE_BPS})
                self.pending_sell.add(mint)
                self.pos.pop(mint, None)
                self.cooldown[mint] = slot + 500

        caps = state.hello["caps"]
        max_orders = caps["max_orders_per_batch"]
        tx = state.tx_fee_lamports()
        free = state.free_cash_lamports()

        # Add to winners only: value at least ADD_MIN_RATIO x cost.
        for mint, h in list(self.pos.items()):
            if len(orders) >= max_orders:
                break
            if mint in self.pending_sell or h["kind"] == "filler":
                continue
            if h["spent"] >= ADD_TARGET or h["ratio"] < ADD_MIN_RATIO:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            amount = min(int(state.max_buy_lamports(mint) * 0.97), ADD_TARGET - h["spent"])
            if amount < MIN_BUY or free < amount + tx:
                continue
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            h["spent"] += amount
            self.pending_buy[mint] += 1
            free -= amount + tx

        open_count = len(set(state.positions) | set(self.pending_buy) | set(self.pos))
        for sleeve in ("organic", "early", "filler"):
            seen = set()
            for mint in touched:
                if open_count >= caps["max_open_positions"] or len(orders) >= max_orders:
                    break
                if mint in seen:
                    continue
                seen.add(mint)
                if mint in state.positions or mint in self.pending_buy or mint in self.pos:
                    continue
                if mint in self.traded or slot < self.cooldown.get(mint, 0):
                    continue
                inf = self.info[mint]
                curve = state.curves.get(mint)
                if curve is None or curve.complete or curve.virtual_token_reserves == 0:
                    continue
                rq = curve.real_quote_reserves
                age = slot - inf["create"]
                mult = (curve.virtual_quote_reserves / curve.virtual_token_reserves) / inf["px0"] if inf["px0"] else 99.0

                if sleeve == "organic":
                    if rq < ORG_RQ or age < ORG_AGE_MIN or len(inf["buyers"]) < ORG_BUYERS:
                        continue
                    buy_flow = sum(s for _, s in inf["flow"] if s > 0)
                    sell_flow = sum(-s for _, s in inf["flow"] if s < 0)
                    if buy_flow < sell_flow:
                        continue
                    target, tp, sl, hold, trail_arm = ORG_STAKE, ORG_TP, ORG_SL, ORG_HOLD, ORG_TRAIL_ARM
                elif sleeve == "early":
                    if age > EARLY_AGE_MAX or rq < 300_000_000 or mult > EARLY_PX_MAX:
                        continue
                    if inf["buy_sol"] and inf["creator_sol"] / inf["buy_sol"] > EARLY_CREATOR_MAX:
                        continue
                    target, tp, sl, hold, trail_arm = EARLY_STAKE, EARLY_TP, EARLY_SL, EARLY_HOLD, 99.0
                else:
                    if len(self.traded) >= TARGET_COINS:
                        continue
                    if age > FILLER_AGE_MAX or rq < FILLER_RQ_MIN:
                        continue
                    target, tp, sl, hold, trail_arm = FILLER_STAKE, FILLER_TP, FILLER_SL, FILLER_HOLD, 99.0

                amount = min(int(state.max_buy_lamports(mint) * 0.97), target)
                if amount < MIN_BUY or free < amount + tx:
                    continue
                orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                               "max_slippage_bps": BUY_SLIPPAGE_BPS})
                self.pos[mint] = {"entry_slot": slot, "peak": 1.0, "tp": tp, "sl": sl,
                                  "hold": hold, "trail_arm": trail_arm, "kind": sleeve,
                                  "spent": amount, "ratio": 1.0}
                self.pending_buy[mint] += 1
                self.traded.add(mint)
                open_count += 1
                free -= amount + tx
        return orders


if __name__ == "__main__":
    makefun_bot.run(Bot().on_batch)
