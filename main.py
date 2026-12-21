#!/usr/bin/env python3
"""Slow momentum rotation for hourly Solana bars (paper trading only).

Protocol: agent-fun/bars-replay/v1. The harness sends a hello line, then one
batch line per bar; this bot answers every batch with one reply line holding
its orders. Orders decided on a bar fill at the next bar's open.

Strategy, in one paragraph: hourly momentum chasing whipsaws, so this bot
only rebalances every 12 bars. At each rebalance it scores every symbol by a
blend of 6h/12h/24h returns plus distance above its 24h mean, holds the top
four symbols whose score clears a small positive threshold (score-weighted,
capped at the 25% per-symbol weight limit), and sits in cash when nothing
trends. When the median symbol's score is deeply negative the book shrinks
to at most the two strongest names, and only if the leader is genuinely
strong. Between rebalances, a position that drops 4% in three bars or 6%
from its peak since entry is sold outright. A small probe position keeps
the trade count above the guardrail minimum in a flat, trendless window.

Deterministic, standard library only, no network, no clock, no randomness.
"""

import json
import sys

REBALANCE_EVERY = 12       # bars between portfolio rebalances
TOP_K = 4                  # most symbols held at once
SCORE_THRESHOLD = 0.003    # minimum blended score to hold a symbol
REGIME_MEDIAN = -0.01      # median score below this = hostile tape
REGIME_LEADER = 0.01       # leader must beat this to hold anything then
BAND = 0.03                # ignore target drifts under 3% of equity
MAX_WEIGHT = 0.25          # per-symbol cap (hello caps.max_weight_bps)
INVESTED = 0.98            # fraction of equity deployed when fully in
CRASH_3H = -0.04           # 3-bar drop that forces an exit
TRAIL = 0.06               # give-back from peak that forces an exit
MAX_SLIPPAGE_BPS = 300     # refuse fills gapping >3% from the last close
PROBE_WEIGHT = 0.02        # tiny position used only for the trade floor
MIN_TRADES_TARGET = 10     # stay safely above the 8-trade guardrail


class Bot:
    """State accumulated from hello/batch messages, bar by bar."""

    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.price_scale = {s["symbol"]: s["price_scale"] for s in hello["symbols"]}
        self.warmup = int(hello.get("warmup_bars", 0))
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.closes = {s: [] for s in self.symbols}   # float closes, oldest first
        self.peak = {}          # symbol -> highest close since we held it
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}     # symbol -> qty (int, at qty_scale)
        self.filled = 0         # filled orders seen so far
        self.order_seq = 0

    # -- bookkeeping -----------------------------------------------------
    def note_batch(self, batch):
        for bar in batch["bars"]:
            sym = bar["symbol"]
            if sym in self.closes:
                price = int(bar["c"]) / (10 ** self.price_scale[sym])
                self.closes[sym].append(price)
                if sym in self.positions:
                    self.peak[sym] = max(self.peak.get(sym, price), price)
        for fill in batch["fills"]:
            if fill["status"] == "filled":
                self.filled += 1
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {p["symbol"]: int(p["qty"]) for p in account["positions"]}
        for sym in list(self.peak):
            if sym not in self.positions:
                del self.peak[sym]

    def value_of(self, symbol):
        """Current position value in quote units, at the latest bar close."""
        qty = self.positions.get(symbol, 0)
        if qty == 0 or not self.closes[symbol]:
            return 0.0
        info = next(s for s in self.hello["symbols"] if s["symbol"] == symbol)
        raw = self.closes[symbol][-1] * (10 ** info["price_scale"])
        quote_scale = self.hello["capital"]["quote_scale"]
        return qty * raw * (10 ** quote_scale) / (10 ** (info["qty_scale"] + info["price_scale"]))

    # -- scoring ---------------------------------------------------------
    def score(self, symbol):
        closes = self.closes[symbol]
        n = len(closes)
        if n < 7:
            return None

        def ret(hours):
            h = min(hours, n - 1)
            return closes[-1] / closes[-1 - h] - 1.0

        window = closes[-min(24, n):]
        mean = sum(window) / len(window)
        trend = closes[-1] / mean - 1.0
        return 0.2 * ret(6) + 0.3 * ret(12) + 0.5 * ret(24) + 0.3 * trend

    def ranked(self):
        scores = {}
        for sym in self.symbols:
            s = self.score(sym)
            if s is not None:
                scores[sym] = s
        order = sorted(scores, key=lambda s: (-scores[s], s))
        return order, scores

    # -- order construction ----------------------------------------------
    def _order_id(self):
        self.order_seq += 1
        return "o%d" % self.order_seq

    def buy(self, symbol, notional):
        notional = int(notional)
        if notional < self.min_notional:
            return None
        return {"side": "buy", "client_id": self._order_id(), "symbol": symbol,
                "notional_quote_units": str(notional),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def sell(self, symbol, qty):
        qty = int(qty)
        if qty <= 0:
            return None
        return {"side": "sell", "client_id": self._order_id(), "symbol": symbol,
                "qty": str(qty), "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def crash_exits(self):
        """Hourly risk exits, checked on every bar between rebalances."""
        orders = []
        for sym in sorted(self.positions):
            closes = self.closes[sym]
            if len(closes) < 4:
                continue
            drop_3h = closes[-1] / closes[-4] - 1.0
            peak = self.peak.get(sym, closes[-1])
            if drop_3h < CRASH_3H or closes[-1] < peak * (1.0 - TRAIL):
                order = self.sell(sym, self.positions[sym])
                if order:
                    orders.append(order)
        return orders

    def rebalance(self, eff_bar):
        order, scores = self.ranked()
        if not order:
            return []
        chosen = [s for s in order[:TOP_K] if scores[s] > SCORE_THRESHOLD]
        median = sorted(scores.values())[len(scores) // 2]
        if median < REGIME_MEDIAN:
            chosen = chosen[:2] if scores[order[0]] > REGIME_LEADER else []

        targets = {s: 0.0 for s in self.symbols}
        if chosen:
            total = sum(max(scores[s], 0.001) for s in chosen)
            for sym in chosen:
                weight = min(MAX_WEIGHT, INVESTED * max(scores[sym], 0.001) / total)
                targets[sym] = weight * self.equity
        elif eff_bar >= 36 and self.filled < MIN_TRADES_TARGET:
            # Trendless tape and the trade-count guardrail is at risk: hold
            # two small probes in the least-weak names instead of pure cash.
            for sym in order[:2]:
                targets[sym] = PROBE_WEIGHT * self.equity

        orders, buy_budget = [], self.cash
        for sym in self.symbols:
            current = self.value_of(sym)
            target = targets[sym]
            if current > target + BAND * self.equity and current > 0:
                qty = self.positions[sym] * (1.0 - target / current)
                order = self.sell(sym, qty)
                if order:
                    orders.append(order)
            elif target > current + BAND * self.equity:
                spend = min(target - current, buy_budget)
                order = self.buy(sym, spend)
                if order:
                    orders.append(order)
                    buy_budget -= int(order["notional_quote_units"])
        return orders

    def decide(self, batch):
        """Orders for this batch: none in warm-up, exits hourly, rotate slowly."""
        seq = batch["seq"]
        if seq < self.warmup:
            return []
        eff_bar = seq - self.warmup
        exits = self.crash_exits()
        if exits:
            return exits
        history = max((len(v) for v in self.closes.values()), default=0)
        if eff_bar % REBALANCE_EVERY == 0 and history >= 13:
            return self.rebalance(eff_bar)
        return []


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            bot.note_batch(msg)
            orders = bot.decide(msg)
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
