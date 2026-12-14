#!/usr/bin/env python3
"""Deterministic pump.fun paper-trading bot (agent-fun/replay/v2).

Strategy shape: dip-recovery on liquid coins. A coin must have real
reserves, have traded well above its first observed price, have pulled
back hard from its peak, and be bouncing off the trough with fresh
buy-side flow from several distinct wallets. One buy per coin, never
average down. Exits: take-profit, stop-loss, trailing stop once in
profit, and a hard time stop. Order sizes stay below the harness
1%-of-real-reserves cap so orders are not rejected whole; sells are
chunked to the same cap when a position has grown past it.

Fully deterministic: no randomness, no wall clock, no network, no
file access. Decisions depend only on the batch stream.
"""
import sys
import json
from collections import deque

# --- strategy parameters -------------------------------------------------
MIN_REAL_SOL = 8.0          # liquidity floor (real SOL reserves)
MAX_REAL_SOL = 85.0
MIN_MULT = 1.8              # price vs first observed price
MAX_DIP = 0.70              # price / peak must be at or below this
MIN_RECOVERY = 1.08         # price / trough-since-peak
MIN_TRADES = 15
RECENT_N = 40               # recent-trade window for flow checks
MIN_RECENT_VOL = 4.0        # SOL traded in recent window (flow must be live)
MIN_UNIQ_BUYERS = 10
BUY_SIZE_SOL = 0.10
CAP_FRAC = 0.0085           # stay under 1% of real reserves
MIN_ORDER_SOL = 0.02
TAKE_PROFIT = 0.28
STOP_LOSS = 0.16
TRAIL_ARM = 0.18
TRAIL_DROP = 0.10
TIMEOUT_SLOTS = 9000
MAX_POSITIONS = 5
FEE_FRAC = 0.0125           # approx protocol+creator fee per side
TX_FEE_SOL = 0.000105
# Secondary ("pace") tier: looser dip-recovery entries at small size,
# used only when distinct-coin round trips are behind the pace needed
# to clear the 20-coin guardrail inside a 6-hour final window
# (~50k slots). They are insurance for the guardrail, not the edge.
PACE_TARGET_COINS = 26
PACE_WINDOW_SLOTS = 50000
SECONDARY_SIZE_SOL = 0.03
SECONDARY_MAX_OPEN = 2


class Coin:
    __slots__ = ("first_price", "peak", "trough", "price", "real_sol",
                 "vsol", "vtok", "trades", "recent", "last_slot", "complete")

    def __init__(self, price, slot):
        self.first_price = price
        self.peak = price
        self.trough = price
        self.price = price
        self.real_sol = 0.0
        self.vsol = 0.0
        self.vtok = 0.0
        self.trades = 0
        self.recent = deque(maxlen=RECENT_N)
        self.last_slot = slot
        self.complete = False


def main():
    coins = {}
    traded = set()          # mints we have ever bought (one buy per coin)
    pending_buy = set()
    pending_sell = set()
    entry_slot = {}         # mint -> slot of buy fill
    entry_price = {}        # mint -> approx price at buy fill
    peak_since_entry = {}
    order_seq = 0
    watch = set()           # qualified coins waiting for a free slot
    filler = set()          # secondary-tier mints (for the open cap)
    start_slot = None

    def next_id(tag):
        nonlocal order_seq
        order_seq += 1
        return "%s-%d" % (tag, order_seq)

    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        mtype = msg.get("type")
        if mtype == "hello":
            continue
        if mtype == "done":
            break
        if mtype != "batch":
            continue
        seq = msg.get("seq", 0)
        slot = msg.get("slot", 0)
        if start_slot is None:
            start_slot = slot
        orders = []
        touched = set()

        # --- fills: update pending / entry bookkeeping -------------------
        for fill in msg.get("fills", []):
            mint = fill.get("mint")
            if fill.get("side") == "buy":
                pending_buy.discard(mint)
                if fill.get("status") == "filled":
                    entry_slot[mint] = fill.get("slot", slot)
                    c = coins.get(mint)
                    if c is not None:
                        entry_price[mint] = c.price
                        peak_since_entry[mint] = c.price
            elif fill.get("side") == "sell":
                pending_sell.discard(mint)

        # --- events: update coin state -----------------------------------
        for ev in msg.get("events", []):
            kind = ev.get("event")
            mint = ev.get("mint")
            if not mint:
                continue
            if kind == "TradeEvent":
                vsol = int(ev.get("virtual_sol_reserves", "0")) / 1e9
                vtok = int(ev.get("virtual_token_reserves", "0"))
                if vsol <= 0 or vtok <= 0:
                    continue
                price = vsol * 1e9 / vtok
                c = coins.get(mint)
                if c is None:
                    c = coins[mint] = Coin(price, slot)
                c.price = price
                c.vsol = vsol
                c.vtok = float(vtok)
                c.real_sol = int(ev.get("real_sol_reserves", "0")) / 1e9
                c.trades += 1
                touched.add(mint)
                c.last_slot = slot
                if price > c.peak:
                    c.peak = price
                    c.trough = price
                elif price < c.trough:
                    c.trough = price
                c.recent.append((int(ev.get("sol_amount", "0")) / 1e9,
                                 bool(ev.get("is_buy")), ev.get("user", "")))
                if mint in peak_since_entry and price > peak_since_entry[mint]:
                    peak_since_entry[mint] = price
            elif kind == "CreateEvent":
                vsol = int(ev.get("virtual_sol_reserves", "0")) / 1e9
                vtok = int(ev.get("virtual_token_reserves", "0"))
                if vsol > 0 and vtok > 0 and mint not in coins:
                    coins[mint] = Coin(vsol * 1e9 / vtok, slot)
            elif kind == "CompleteEvent":
                c = coins.get(mint)
                if c is not None:
                    c.complete = True

        account = msg.get("account", {})
        cash = int(account.get("cash_lamports", "0")) / 1e9
        positions = {}
        for pos in account.get("positions", []):
            positions[pos["mint"]] = (int(pos["token_amount"]),
                                      int(pos["cost_lamports"]) / 1e9)

        # --- exits ---------------------------------------------------------
        for mint in sorted(positions):
            if mint in pending_sell:
                continue
            tokens, cost = positions[mint]
            c = coins.get(mint)
            if c is None or cost <= 0 or tokens <= 0:
                continue
            # estimated proceeds of selling everything into the curve
            gross = c.vsol * tokens / (c.vtok + tokens) if c.vtok > 0 else 0.0
            proceeds = gross * (1.0 - FEE_FRAC) - TX_FEE_SOL
            ret = proceeds / cost - 1.0
            age = slot - entry_slot.get(mint, slot)
            ep = entry_price.get(mint, c.price)
            pk = peak_since_entry.get(mint, c.price)
            sell = False
            if ret >= TAKE_PROFIT:
                sell = True
            elif ret <= -STOP_LOSS:
                sell = True
            elif ep > 0 and pk / ep >= 1.0 + TRAIL_ARM and c.price <= pk * (1.0 - TRAIL_DROP):
                sell = True
            elif age >= TIMEOUT_SLOTS:
                sell = True
            elif c.complete:
                sell = True
            if not sell:
                continue
            # chunk the sell to stay under the real-reserve order cap
            cap_sol = CAP_FRAC * c.real_sol
            amount = tokens
            if gross > cap_sol > 0:
                amount = int(tokens * (cap_sol / gross) * 0.98)
                if amount <= 0:
                    amount = tokens
            orders.append({
                "side": "sell",
                "client_id": next_id("s"),
                "mint": mint,
                "token_amount": str(amount),
                "max_slippage_bps": 1500,
            })
            pending_sell.add(mint)

        # --- entries -------------------------------------------------------
        open_count = len(positions) + len(pending_buy)
        if len(orders) < 16:
            # Only coins that traded this batch (state changed) or are
            # already qualified and waiting can newly qualify.
            watch = {m for m in watch
                     if m not in traded and m in coins
                     and slot - coins[m].last_slot <= 200}
            candidates = []
            elapsed = slot - start_slot
            pace_target = PACE_TARGET_COINS * min(
                1.0, elapsed / PACE_WINDOW_SLOTS)
            behind_pace = len(traded) < pace_target
            for mint in touched | watch:
                c = coins[mint]
                if mint in traded or mint in positions or mint in pending_buy:
                    continue
                if c.complete or c.trades < MIN_TRADES:
                    continue
                if slot - c.last_slot > 200:
                    continue
                if c.first_price <= 0 or c.peak <= 0 or c.trough <= 0:
                    continue
                vol = 0.0
                buy_vol = 0.0
                sell_vol = 0.0
                buyers = set()
                for v, is_buy, user in c.recent:
                    vol += v
                    if is_buy:
                        buy_vol += v
                        buyers.add(user)
                    else:
                        sell_vol += v
                if buy_vol <= sell_vol:
                    continue
                mult = c.price / c.first_price
                dip = c.price / c.peak
                recovery = c.price / c.trough
                primary = (
                    MIN_REAL_SOL <= c.real_sol <= MAX_REAL_SOL
                    and mult >= MIN_MULT and dip <= MAX_DIP
                    and recovery >= MIN_RECOVERY
                    and vol >= MIN_RECENT_VOL
                    and len(buyers) >= MIN_UNIQ_BUYERS)
                secondary = (
                    behind_pace
                    and 5.0 <= c.real_sol <= MAX_REAL_SOL
                    and mult >= 1.4 and dip <= 0.80
                    and recovery >= 1.03
                    and vol >= 1.0 and len(buyers) >= 4)
                if not primary and not secondary:
                    continue
                # score: deeper dip + stronger recovery + more flow first
                score = (1.0 - dip) + (recovery - 1.0) \
                    + min(vol, 10.0) / 50.0
                candidates.append((0 if primary else 1, -score, mint))
            candidates.sort()
            filler_open = sum(1 for m in filler
                              if m in positions or m in pending_buy)
            for tier, _neg_score, mint in candidates:
                if open_count >= MAX_POSITIONS or len(orders) >= 16:
                    if tier == 0:
                        watch.add(mint)  # qualified; retry when slot frees
                    continue
                if tier == 1 and (filler_open >= SECONDARY_MAX_OPEN
                                  or open_count >= MAX_POSITIONS - 1):
                    continue
                c = coins[mint]
                target = BUY_SIZE_SOL if tier == 0 else SECONDARY_SIZE_SOL
                size = min(target, CAP_FRAC * c.real_sol)
                if size < MIN_ORDER_SOL or cash < size + 0.01:
                    continue
                orders.append({
                    "side": "buy",
                    "client_id": next_id("b"),
                    "mint": mint,
                    "quote_lamports": str(int(size * 1e9)),
                    "max_slippage_bps": 1000,
                })
                traded.add(mint)
                watch.discard(mint)
                if tier == 1:
                    filler.add(mint)
                    filler_open += 1
                pending_buy.add(mint)
                cash -= size
                open_count += 1

        out.write(json.dumps({"type": "reply", "seq": seq, "orders": orders}) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
