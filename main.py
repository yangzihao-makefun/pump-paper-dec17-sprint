#!/usr/bin/env python3
"""Dec 17 pump.fun paper sprint: harbour-light scalper.

Yesterday's crowd-chaser bought strength and paid
the crowd's markup. This edition waits at the
harbour mouth: a mint must first prove a crowd
exists (many wallets, buyers ahead), then pull
back at least eight percent from its local high
while the crowd is still there. Buying the dip
inside witnessed momentum, not the spike itself.

Six small berths, quick turnover, because the
guardrail wants round trips across twenty-plus
mints. Exits: bank eighteen percent, cut twelve,
gone after 420 slots, gone at graduation, gone
early if sellers take over while we are under
water. Late in the run, if the mint count lags,
the dip requirement relaxes so the guardrail is
met by trading rather than by hoping.
"""

import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000
WINDOW = 160
BERTHS = 6
TICKET_SOL = 0.12
TAKE = 1.18
CUT = 0.88
MAX_AGE = 420


class Mint:
    __slots__ = ("tape", "price", "peak", "curve", "done")

    def __init__(self):
        self.tape = deque()
        self.price = 0.0
        self.peak = 0.0
        self.curve = 0.0
        self.done = False

    def record(self, slot, is_buy, sol, wallet):
        self.tape.append((slot, is_buy, sol, wallet))
        while self.tape and self.tape[0][0] < slot - WINDOW:
            self.tape.popleft()

    def crowd(self):
        wallets, bought, sold = set(), 0.0, 0.0
        for _s, is_buy, sol, wallet in self.tape:
            if is_buy:
                wallets.add(wallet)
                bought += sol
            else:
                sold += sol
        return len(self.tape), len(wallets), bought, sold


def price_of(sol_side, token_side):
    return sol_side / token_side if token_side else 0.0


class Harbour:
    def __init__(self):
        self.mints = {}
        self.basis = {}
        self.born = {}
        self.pending_buy = set()
        self.pending_sell = set()
        self.visited = set()
        self.serial = 0

    def mint(self, name):
        return self.mints.setdefault(name, Mint())

    def absorb(self, batch):
        slot = batch["slot"]
        for ev in batch.get("events", []):
            name = ev.get("mint")
            if not name:
                continue
            m = self.mint(name)
            if ev.get("event") == "CompleteEvent":
                m.done = True
            elif ev.get("event") == "TradeEvent":
                m.record(slot, bool(ev["is_buy"]),
                         int(ev["sol_amount"]) / LAMPORTS, ev.get("user", ""))
                m.price = price_of(int(ev["virtual_sol_reserves"]),
                                   int(ev["virtual_token_reserves"]))
                m.curve = int(ev["real_sol_reserves"]) / LAMPORTS
                m.peak = max(m.peak, m.price)
        for mark in batch.get("marks", []):
            m = self.mint(mark["mint"])
            fresh = price_of(int(mark["virtual_quote_reserves"]),
                             int(mark["virtual_token_reserves"]))
            if fresh > 0:
                m.price = fresh
                m.peak = max(m.peak, fresh)
            m.curve = int(mark["real_quote_reserves"]) / LAMPORTS
        for fill in batch.get("fills", []):
            self.absorb_fill(fill)

    def absorb_fill(self, fill):
        name, filled = fill["mint"], fill["status"] == "filled"
        if fill["side"] == "buy":
            self.pending_buy.discard(name)
            if filled:
                self.visited.add(name)
            else:
                self.basis.pop(name, None)
                self.born.pop(name, None)
        else:
            self.pending_sell.discard(name)
            if filled:
                self.basis.pop(name, None)
                self.born.pop(name, None)

    def exit_due(self, name, slot):
        m = self.mints.get(name)
        age = slot - self.born.get(name, slot)
        if age >= MAX_AGE or (m and m.done):
            return True
        basis = self.basis.get(name, 0.0)
        if not m or basis <= 0 or m.price <= 0:
            return False
        move = m.price / basis
        if move >= TAKE or move <= CUT:
            return True
        if age > 110 and move < 1.0:
            _t, _w, bought, sold = m.crowd()
            return sold > bought * 1.25
        return False

    def shortlist(self, held, seq):
        lagging = seq > 10000 and len(self.visited) < 16
        dip_needed = 0.97 if lagging else 0.92
        ranked = []
        for name, m in self.mints.items():
            if m.done or name in held or name in self.pending_buy:
                continue
            if not 4.0 <= m.curve <= 55.0 or m.peak <= 0 or m.price <= 0:
                continue
            if m.price > m.peak * dip_needed:
                continue
            trades, wallets, bought, sold = m.crowd()
            if trades < 9 or wallets < 6:
                continue
            if bought < 1.8 * max(sold, 0.05):
                continue
            ranked.append((wallets * bought / max(sold, 0.05), name, m))
        ranked.sort(key=lambda item: -item[0])
        return ranked

    def decide(self, batch):
        slot, seq = batch["slot"], batch["seq"]
        account = batch.get("account", {})
        cash = int(account.get("cash_lamports", "0")) / LAMPORTS
        held = {p["mint"]: p for p in account.get("positions", [])}
        orders = []
        for name, pos in held.items():
            if name in self.pending_sell or int(pos["token_amount"]) <= 0:
                continue
            if self.exit_due(name, slot):
                self.serial += 1
                orders.append({"side": "sell", "client_id": f"s{self.serial}",
                               "mint": name, "token_amount": pos["token_amount"],
                               "max_slippage_bps": 1000})
                self.pending_sell.add(name)
        berths = BERTHS - len(held) - len(self.pending_buy)
        for _score, name, m in self.shortlist(held, seq):
            if berths <= 0 or len(orders) >= 16:
                break
            ticket = min(TICKET_SOL, m.curve * 0.005, cash * 0.08)
            if ticket < 0.025:
                continue
            self.serial += 1
            orders.append({"side": "buy", "client_id": f"b{self.serial}",
                           "mint": name,
                           "quote_lamports": str(int(ticket * LAMPORTS)),
                           "max_slippage_bps": 700})
            self.pending_buy.add(name)
            self.basis[name] = m.price
            self.born[name] = slot
            cash -= ticket
            berths -= 1
        return {"type": "reply", "seq": seq, "orders": orders[:16]}


def main():
    harbour = Harbour()
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except ValueError:
            continue
        if msg.get("type") == "batch":
            harbour.absorb(msg)
            sys.stdout.write(json.dumps(harbour.decide(msg)) + "\n")
            sys.stdout.flush()
        elif msg.get("type") == "done":
            break


if __name__ == "__main__":
    main()

# Revision pass: output unchanged.
