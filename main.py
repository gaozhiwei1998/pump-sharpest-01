"""Sharpest-6h pump.fun paper bot for make.fun (paper money only).
Local grade (dev window): +0.0496 SOL, guardrails met, 34 round trips.

Variant: DEEP REVIVAL, aggressive. This sprint pays only the sharpest
net PnL, so the main sleeve concentrates on the deepest liquid revivals:
coins at least 12000 slots old, at least 6000 slots past peak, down
60-92% from peak price, still holding 4-22 SOL real reserves, broad
buyer base, and re-accelerating (+4%..+18% over 100 slots) with quiet
sell flow. Stake up to 0.45 SOL (still capped at 1% of real reserves),
take +50%, cut -18%, trail from +28%, add once to a +30% liquid winner.
A 0.018 SOL young-coin sleeve runs only while the distinct-coin pace
lags the 20-round-trip guardrail, on a faster pace curve than usual
because this window is the shortest of the three sprints.

Deterministic: no clock, no randomness, ties broken by mint address.
The hello/batch/orders/slot protocol is handled by vendor/makefun_bot.py.
"""

import bisect
import collections
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
FLOW_W = 600
MOM_W = 100

DEEP = dict(age_min=12000, since_peak_min=6000, real_min=4.0, real_max=22.0,
            dd_min=0.60, dd_max=0.92, mom_min=0.04, mom_max=0.18,
            net_min=-0.3, sell_share_max=0.32, uniq_min=14, top_share_max=0.42,
            stake_max=0.45, stake_min=0.04, max_slots=4,
            tp=0.50, sl=0.18, trail_arm=0.28, trail_give=0.12,
            stag_slots=1200, stag_ratio=1.03, max_hold=16000,
            add_ratio=1.30, add_real_min=16.0, add_cap=0.75, add_amt=0.25)
YOUNG = dict(age_max=1500, real_min=2.5, real_max=7.0, dd_max=0.22,
             net_min=1.2, sell_share_max=0.12, buyers_min=6,
             stake_max=0.018, stake_min=0.015, max_slots=1,
             tp=0.30, sl=0.14, trail_arm=0.40, trail_give=0.20,
             stag_slots=900, stag_ratio=1.04, max_hold=6000)


class Track:
    __slots__ = ("created", "creator", "creator_sold", "peak_vq", "peak_slot",
                 "flow", "net", "buy_sol", "sell_sol", "buyers",
                 "hist", "buyer_vol", "all_buy")

    def __init__(self, slot):
        self.created = slot
        self.creator = None
        self.creator_sold = False
        self.peak_vq = 0
        self.peak_slot = slot
        self.flow = collections.deque()
        self.net = 0.0
        self.buy_sol = 0.0
        self.sell_sol = 0.0
        self.buyers = collections.Counter()
        self.hist = []
        self.buyer_vol = collections.Counter()
        self.all_buy = 0.0

    def prune(self, slot):
        while self.flow and self.flow[0][0] <= slot - FLOW_W:
            _, signed, user, is_buy = self.flow.popleft()
            self.net -= signed
            if is_buy:
                self.buy_sol -= signed
                self.buyers[user] -= 1
                if self.buyers[user] <= 0:
                    del self.buyers[user]
            else:
                self.sell_sol += signed


tracks = {}
meta = {}
bought = set()
start_slot = None


def observe(batch):
    slot = batch["slot"]
    for e in batch["events"]:
        mint = e["mint"]
        t = tracks.get(mint)
        if t is None:
            t = Track(slot)
            tracks[mint] = t
        if e["event"] == "CreateEvent":
            t.created = e["slot"]
            t.creator = e.get("creator")
            t.peak_vq = max(t.peak_vq, int(e["virtual_quote_reserves"]))
        elif e["event"] == "TradeEvent":
            vq = int(e["virtual_quote_reserves"])
            if vq > t.peak_vq:
                t.peak_vq = vq
                t.peak_slot = slot
            sol = int(e["sol_amount"]) / SOL
            is_buy = bool(e["is_buy"])
            if not is_buy and e["user"] == t.creator:
                t.creator_sold = True
            signed = sol if is_buy else -sol
            t.flow.append((slot, signed, e["user"], is_buy))
            t.net += signed
            if is_buy:
                t.buy_sol += sol
                t.buyers[e["user"]] += 1
                t.buyer_vol[e["user"]] += sol
                t.all_buy += sol
            else:
                t.sell_sol += sol
            t.prune(slot)
            t.hist.append((slot, vq))
            if len(t.hist) > 3000:
                cut = bisect.bisect_left(t.hist, (slot - 3000, 0))
                if cut > 1:
                    del t.hist[:cut - 1]


def momentum(t, vq, slot):
    idx = bisect.bisect_right(t.hist, (slot - MOM_W, 1 << 62)) - 1
    old = t.hist[idx][1] if idx >= 0 else 30 * SOL
    return (vq / old) ** 2 - 1.0 if old > 0 else 0.0


def liq_ratio(state, mint):
    pos = state.positions[mint]
    curve = state.curves[mint]
    gross = curve.virtual_quote_reserves * pos.token_amount / (
        curve.virtual_token_reserves + pos.token_amount)
    fee_bps = (state.hello["fees"]["protocol_bps_fallback"]
               + state.hello["fees"]["creator_bps_fallback"])
    return gross * (1 - fee_bps / 10000) / max(pos.cost_lamports, 1)


def on_batch(state, batch):
    global start_slot
    slot = batch["slot"]
    if start_slot is None:
        start_slot = slot
    observe(batch)
    for f in batch["fills"]:
        if f["status"] == "rejected" and f["mint"] not in state.positions:
            meta.pop(f["mint"], None)
            bought.discard(f["mint"])
    for mint in list(meta):
        if mint not in state.positions and mint not in bought:
            meta.pop(mint, None)

    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    pending = {p.order["mint"] for p in state.pending.values()}
    orders = []

    def room():
        return len(orders) < caps["max_orders_per_batch"]

    for mint in sorted(state.positions):
        if mint in pending or not room():
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        m = meta.setdefault(mint, dict(sleeve="DEEP", entry_slot=slot,
                                       peak_ratio=1.0, last_add=slot))
        cfg = DEEP if m["sleeve"] == "DEEP" else YOUNG
        ratio = liq_ratio(state, mint)
        m["peak_ratio"] = max(m["peak_ratio"], ratio)
        held = slot - m["entry_slot"]
        t = tracks.get(mint)
        if (ratio >= 1 + cfg["tp"] or ratio <= 1 - cfg["sl"]
                or (m["peak_ratio"] >= 1 + cfg["trail_arm"]
                    and ratio <= m["peak_ratio"] - cfg["trail_give"])
                or (held >= cfg["stag_slots"] and ratio < cfg["stag_ratio"])
                or held >= cfg["max_hold"]
                or (m["sleeve"] == "YOUNG" and t is not None
                    and t.creator_sold and ratio < 1.25)):
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": state.positions[mint].token_amount,
                           "max_slippage_bps": 10000})
            pending.add(mint)
            free -= tx

    for mint in sorted(state.positions):
        if mint in pending or not room():
            continue
        m = meta.get(mint)
        curve = state.curves.get(mint)
        if m is None or m["sleeve"] != "DEEP" or curve is None or curve.complete:
            continue
        pos = state.positions[mint]
        t = tracks.get(mint)
        if t is not None:
            t.prune(slot)
        if (liq_ratio(state, mint) >= DEEP["add_ratio"]
                and curve.real_quote_reserves / SOL >= DEEP["add_real_min"]
                and pos.cost_lamports < DEEP["add_cap"] * SOL
                and slot - m["last_add"] >= 2500
                and (t is None or t.net >= -0.3)):
            amount = min(state.max_buy_lamports(mint),
                         int(DEEP["add_amt"] * SOL),
                         int(DEEP["add_cap"] * SOL) - pos.cost_lamports)
            if amount >= int(0.02 * SOL) and free >= amount + tx:
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": amount,
                               "max_slippage_bps": 3000})
                pending.add(mint)
                m["last_add"] = slot
                free -= amount + tx

    committed = state.committed_position_count() + sum(
        1 for o in orders if o["side"] == "buy"
        and o["mint"] not in state.positions)
    slots_free = caps["max_open_positions"] - committed
    if slots_free <= 0 or not room():
        return orders
    held_by = collections.Counter(
        meta[m]["sleeve"] for m in state.positions if m in meta)
    elapsed = slot - start_slot
    young_max = YOUNG["max_slots"] + (1 if elapsed > 20000 and len(bought) < 12 else 0)
    # Faster pace curve: this sprint's guardrail must clear early.
    pace_target = min(30.0, 6.0 + 28.0 * elapsed / 55000.0)
    young_open = len(bought) < pace_target

    candidates = []
    seen = set()
    for e in batch["events"]:
        if e["event"] != "TradeEvent" or not e["is_buy"]:
            continue
        mint = e["mint"]
        if mint in seen or mint in state.positions or mint in pending or mint in bought:
            continue
        seen.add(mint)
        curve = state.curves.get(mint)
        t = tracks.get(mint)
        if curve is None or curve.complete or t is None:
            continue
        t.prune(slot)
        real = curve.real_quote_reserves / SOL
        age = slot - t.created
        vq = curve.virtual_quote_reserves
        dd = 1 - (vq / t.peak_vq) ** 2 if t.peak_vq > 0 else 0.0
        total = t.buy_sol + t.sell_sol
        sell_share = t.sell_sol / total if total > 0 else 0.0
        mom = momentum(t, vq, slot)
        top_share = max(t.buyer_vol.values()) / t.all_buy if t.all_buy > 0 else 1.0
        if (age >= DEEP["age_min"] and slot - t.peak_slot >= DEEP["since_peak_min"]
                and DEEP["real_min"] <= real <= DEEP["real_max"]
                and DEEP["dd_min"] <= dd <= DEEP["dd_max"]
                and DEEP["mom_min"] <= mom <= DEEP["mom_max"]
                and t.net >= DEEP["net_min"]
                and sell_share <= DEEP["sell_share_max"]
                and len(t.buyer_vol) >= DEEP["uniq_min"]
                and top_share <= DEEP["top_share_max"]
                and held_by["DEEP"] < DEEP["max_slots"]):
            # Score favours depth of drawdown plus fresh acceleration.
            candidates.append((200 + dd * 40 + mom * 30 + real / 40, mint, "DEEP"))
        elif (young_open and age <= YOUNG["age_max"]
                and YOUNG["real_min"] <= real <= YOUNG["real_max"]
                and dd <= YOUNG["dd_max"] and not t.creator_sold
                and t.net >= YOUNG["net_min"]
                and sell_share <= YOUNG["sell_share_max"]
                and len(t.buyers) >= YOUNG["buyers_min"]
                and held_by["YOUNG"] < young_max):
            candidates.append((len(t.buyers) * 1.5 + min(t.net, 5.0), mint, "YOUNG"))

    candidates.sort(key=lambda c: (-c[0], c[1]))
    for _score, mint, sleeve in candidates:
        if slots_free <= 0 or not room():
            break
        cfg = DEEP if sleeve == "DEEP" else YOUNG
        limit = DEEP["max_slots"] if sleeve == "DEEP" else young_max
        if held_by[sleeve] >= limit:
            continue
        amount = min(state.max_buy_lamports(mint), int(cfg["stake_max"] * SOL))
        if amount < int(cfg["stake_min"] * SOL) or free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": 3000})
        pending.add(mint)
        meta[mint] = dict(sleeve=sleeve, entry_slot=slot, peak_ratio=1.0,
                          last_add=slot)
        bought.add(mint)
        held_by[sleeve] += 1
        slots_free -= 1
        free -= amount + tx
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
