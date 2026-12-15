"""Pump.fun 6-hour paper sprint bot (agent-fun/replay/v2).

Deterministic momentum scalper for the replay harness. It reads
hello/batch/done JSON lines on stdin and answers every batch with
one reply line of orders on stdout. Paper money only: the bot
never touches a network, a wallet, or real funds.

Strategy, in one paragraph: most fresh pump.fun curves die, so
the bot waits for proof of life before spending anything. A mint
must trade at least eight times, with buy volume clearly ahead
of sell volume and price already up from its first print, before
it earns a small position. Positions are sized as a fraction of
the curve's real SOL reserve (well under the per-reply cap), at
most five are open at once, and every position has three exits:
take profit, stop loss, or a time stop. Small size plus many
distinct mints keeps the guardrails (20+ mints, drawdown) in
reach while the winners pay for the losers and the fees.
"""

import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000
MIN_TRADES = 25
MIN_BUY_RATIO = 3.0
MIN_PRICE_RISE = 1.35
MAX_PRICE_RISE = 2.4
MIN_REAL_SOL = 4.0
MAX_REAL_SOL = 45.0
POSITION_SOL = 0.03
RESERVE_FRACTION = 0.009
TAKE_PROFIT = 1.30
STOP_LOSS = 0.86
TIME_STOP_SLOTS = 650
MAX_BUYS = 32
COOLDOWN_SLOTS = 2500
RECENT = 24


class Mint:
    """Rolling state for one curve, built only from its events."""

    def __init__(self, slot):
        self.first_slot = slot
        self.first_price = None
        self.price = None
        self.real_sol = 0.0
        self.trades = 0
        self.recent = deque(maxlen=RECENT)  # (is_buy, sol_amount)
        self.peak = 0.0
        self.bought_slot = None
        self.entry_price = None
        self.cooldown_until = -1
        self.complete = False

    def on_trade(self, event):
        virtual_sol = int(event["virtual_sol_reserves"])
        virtual_token = int(event["virtual_token_reserves"])
        if virtual_token <= 0:
            return
        self.price = virtual_sol / virtual_token
        if self.first_price is None:
            self.first_price = self.price
        self.peak = max(self.peak, self.price)
        self.real_sol = int(event["real_sol_reserves"]) / LAMPORTS
        self.trades += 1
        sol = int(event["sol_amount"]) / LAMPORTS
        self.recent.append((bool(event["is_buy"]), sol))

    def buy_pressure(self):
        buys = sum(sol for is_buy, sol in self.recent if is_buy)
        sells = sum(sol for is_buy, sol in self.recent if not is_buy)
        return buys, sells

    def qualifies(self, slot):
        """Proof of life: traded, bought, rising, not yet vertical."""
        if self.complete or self.price is None or self.first_price is None:
            return False
        if slot < self.cooldown_until or self.trades < MIN_TRADES:
            return False
        if not (MIN_REAL_SOL <= self.real_sol <= MAX_REAL_SOL):
            return False
        rise = self.price / self.first_price
        if not (MIN_PRICE_RISE <= rise <= MAX_PRICE_RISE):
            return False
        buys, sells = self.buy_pressure()
        if buys < 2.5 or buys < MIN_BUY_RATIO * max(sells, 0.01):
            return False
        # Still near its peak: momentum has not already rolled over.
        return self.price >= 0.90 * self.peak


class Bot:
    def __init__(self):
        self.mints = {}
        self.pending = set()  # mints with an unresolved order
        self.counter = 0
        self.buys_sent = 0
        self.max_open = 5
        self.max_orders = 16

    def next_id(self, tag):
        self.counter += 1
        return f"{tag}-{self.counter}"

    def on_hello(self, hello):
        caps = hello.get("caps") or {}
        self.max_open = int(caps.get("max_open_positions") or 5)
        self.max_orders = int(caps.get("max_orders_per_batch") or 16)

    def on_fills(self, fills):
        for fill in fills:
            mint = self.mints.get(fill["mint"])
            self.pending.discard(fill["mint"])
            if mint is None or fill.get("status") != "filled":
                continue
            if fill.get("side") == "buy":
                tokens = int(fill["token_amount"])
                quote = int(fill["quote_lamports"])
                if tokens > 0:
                    mint.entry_price = quote / tokens
            elif fill.get("side") == "sell":
                mint.bought_slot = None
                mint.entry_price = None

    def exits(self, batch, held):
        """Sell anything that hit take-profit, stop, or time stop."""
        orders = []
        slot = batch["slot"]
        for position in held:
            mint = self.mints.get(position["mint"])
            if mint is None or mint.price is None:
                continue
            if position["mint"] in self.pending:
                continue
            entry = mint.entry_price or mint.price
            ratio = mint.price / entry if entry else 1.0
            aged = mint.bought_slot is not None and (
                slot - mint.bought_slot >= TIME_STOP_SLOTS
            )
            buys, sells = mint.buy_pressure()
            rolled = sells > 2.2 * max(buys, 0.01) and ratio < 1.05
            if ratio >= TAKE_PROFIT or ratio <= STOP_LOSS or aged or rolled:
                orders.append({
                    "side": "sell",
                    "client_id": self.next_id("sell"),
                    "mint": position["mint"],
                    "token_amount": str(position["token_amount"]),
                    "max_slippage_bps": 2500,
                })
                self.pending.add(position["mint"])
                mint.cooldown_until = slot + COOLDOWN_SLOTS
        return orders

    def entries(self, batch, held_mints, cash, slots_left):
        """Buy the strongest qualifying curves we do not already hold."""
        orders = []
        slot = batch["slot"]
        room = self.max_open - len(held_mints)
        if room <= 0 or slots_left <= 0 or self.buys_sent >= MAX_BUYS:
            return orders
        candidates = [
            (mint.price / mint.first_price, name, mint)
            for name, mint in self.mints.items()
            if name not in held_mints
            and name not in self.pending
            and mint.qualifies(slot)
        ]
        # Strongest rise first; mint name breaks ties deterministically.
        candidates.sort(key=lambda item: (-item[0], item[1]))
        for _rise, name, mint in candidates[:room]:
            size_sol = min(POSITION_SOL, RESERVE_FRACTION * mint.real_sol)
            size = int(size_sol * LAMPORTS)
            if size < 10_000_000 or size > cash:
                continue
            orders.append({
                "side": "buy",
                "client_id": self.next_id("buy"),
                "mint": name,
                "quote_lamports": str(size),
                "max_slippage_bps": 1500,
            })
            self.pending.add(name)
            self.buys_sent += 1
            mint.bought_slot = slot
            mint.entry_price = mint.price
            cash -= size
            if len(orders) >= slots_left:
                break
        return orders

    def on_batch(self, batch):
        slot = batch["slot"]
        for event in batch.get("events") or []:
            mint = self.mints.setdefault(event["mint"], Mint(slot))
            if event.get("event") == "TradeEvent":
                mint.on_trade(event)
            elif event.get("event") == "CompleteEvent":
                mint.complete = True
        self.on_fills(batch.get("fills") or [])
        account = batch.get("account") or {}
        held = account.get("positions") or []
        held_mints = {position["mint"] for position in held}
        cash = int(account.get("cash_lamports") or 0)
        orders = self.exits(batch, held)
        orders += self.entries(
            batch, held_mints, cash, self.max_orders - len(orders)
        )
        return {"type": "reply", "seq": batch["seq"],
                "orders": orders[: self.max_orders]}


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        kind = message.get("type")
        if kind == "hello":
            bot.on_hello(message)
        elif kind == "batch":
            reply = bot.on_batch(message)
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
