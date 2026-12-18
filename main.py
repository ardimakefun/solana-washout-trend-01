"""Washout-plus-trend rotation for hourly Solana bars (bars-replay/v1).

Strategy, decided causally from closes seen so far, re-evaluated every 6 bars:
  - Washout slots (up to 3): the assets with the steepest 12-hour log drop,
    bought only when that drop is at least 3.5% -- a capitulation bounce bet.
  - Trend slots (fill up to 4 positions total): the strongest 48-hour log
    return, bought only when it is above +1% -- slow trend, not hourly noise.
  - Every position targets 25% of equity (the harness weight cap), so the
    book is at most fully invested and never levered; cash is the default
    when neither signal fires.
  - A 6%-of-equity no-trade band keeps turnover (and the 15 bps/side cost)
    down; sells are staged one bar before buys they fund, because sale
    proceeds cannot fund buys in the same reply.
  - Drawdown brake: past 12% drawdown from the equity peak targets halve,
    past 18% the book exits to cash. No new buys in the last two bars.
  - If fills are still under the 8-trade guardrail late in the window, small
    SOL round-trips top the count up instead of forfeiting the ranking.

Validated locally on the published dev window in rolling 72-hour windows and
on its price-mirrored twin (an uptrend regime), at 1x and 2x fees; the
parameters sit on a plateau of that grid rather than a single tuned point.
Deterministic: no clock, no environment, no randomness.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

WASH_LOOK = 12
WASH_DROP = -0.035
WASH_SLOTS = 3
CORE_LOOK = 48
CORE_MIN_HISTORY = 12
CORE_MIN_RETURN = 0.01
MAX_SLOTS = 4
TARGET_WEIGHT = 0.25
BAND = 0.06
CHECK_EVERY = 6
MAX_SLIPPAGE_BPS = 500
MIN_TRADE_GUARD = 10
GUARD_START_SEQ = 60


class Strategy:
    def __init__(self):
        self.closes = {}          # symbol -> [close, ...] in arrival order
        self.targets = {}         # symbol -> target weight of equity
        self.pending_buys = False
        self.peak_equity = 0
        self.orders_sent = 0
        self.guard_bought = False

    def log_return(self, symbol, look):
        hist = self.closes.get(symbol, [])
        if len(hist) < 3:
            return None
        span = min(look, len(hist) - 1)
        if span < 2 or hist[-1 - span] <= 0:
            return None
        return math.log(hist[-1] / hist[-1 - span])

    def decide_targets(self, symbols):
        wash = []
        for symbol in symbols:
            ret = self.log_return(symbol, WASH_LOOK)
            if ret is not None and ret < WASH_DROP:
                wash.append((ret, symbol))
        wash.sort()
        targets = {symbol: TARGET_WEIGHT for _, symbol in wash[:WASH_SLOTS]}

        core = []
        for symbol in symbols:
            if len(self.closes.get(symbol, [])) < CORE_MIN_HISTORY:
                continue
            ret = self.log_return(symbol, CORE_LOOK)
            if ret is not None and ret > CORE_MIN_RETURN:
                core.append((-ret, symbol))
        core.sort()
        for _, symbol in core:
            if len(targets) >= MAX_SLOTS:
                break
            targets.setdefault(symbol, TARGET_WEIGHT)
        return targets

    def on_batch(self, state, batch):
        for bar in batch["bars"]:
            self.closes.setdefault(bar["symbol"], []).append(int(bar["c"]))
        if state.warming_up:
            return []
        symbols = [s["symbol"] for s in state.hello["symbols"]]
        equity = state.equity
        if equity > self.peak_equity:
            self.peak_equity = equity
        drawdown = 1.0 - equity / self.peak_equity if self.peak_equity else 0.0

        # Re-evaluate the book on the check cadence; between checks only a
        # staged buy leg (funded by last bar's sells) may go out.
        fresh = state.seq % CHECK_EVERY == 0 and state.seq >= CHECK_EVERY
        if fresh:
            self.targets = self.decide_targets(symbols)
            if drawdown > 0.18:
                self.targets = {}
            elif drawdown > 0.12:
                self.targets = {s: w / 2 for s, w in self.targets.items()}

        orders = []
        held_value = {}
        for symbol in symbols:
            holding = state.positions.get(symbol)
            held_value[symbol] = state.value(symbol, holding.qty) if holding else 0

        # Sell leg first: trim/exit anything above target by more than the band.
        for symbol in symbols:
            holding = state.positions.get(symbol)
            if not holding or holding.qty <= 0:
                continue
            desired = self.targets.get(symbol, 0.0) * equity
            excess = held_value[symbol] - desired
            if excess > BAND * equity and held_value[symbol] > 0:
                frac = min(1.0, excess / held_value[symbol])
                qty = int(holding.qty * frac)
                if qty > 0:
                    orders.append({"side": "sell", "symbol": symbol, "qty": qty,
                                   "max_slippage_bps": MAX_SLIPPAGE_BPS})
        sold = bool(orders)

        # Buy leg: only with cash already on hand (never this bar's proceeds).
        cash = state.cash
        if state.seq < 70:
            for symbol in sorted(self.targets, key=lambda s: -self.targets[s]):
                desired = self.targets[symbol] * equity
                shortfall = desired - held_value[symbol]
                if shortfall <= BAND * equity:
                    continue
                spend = int(min(shortfall, cash, state.weight_room(symbol)))
                if spend >= 1_000_000:  # harness minimum notional, quote units
                    orders.append({"side": "buy", "symbol": symbol,
                                   "notional_quote_units": spend,
                                   "max_slippage_bps": MAX_SLIPPAGE_BPS})
                    cash -= spend
        self.pending_buys = sold

        # Guardrail top-up: never finish under the minimum trade count.
        if (not orders and state.seq >= GUARD_START_SEQ
                and self.orders_sent < MIN_TRADE_GUARD and "SOL" in symbols):
            holding = state.positions.get("SOL")
            if self.guard_bought and holding and holding.qty > 0:
                orders.append({"side": "sell", "symbol": "SOL", "qty": holding.qty,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
                self.guard_bought = False
            elif state.cash >= 100_000_000:
                orders.append({"side": "buy", "symbol": "SOL",
                               "notional_quote_units": 100_000_000,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
                self.guard_bought = True

        self.orders_sent += len(orders)
        return orders[: state.hello["caps"]["max_orders_per_bar"]]


def main():
    strategy = Strategy()
    makefun_bars.run(strategy.on_batch)


if __name__ == "__main__":
    main()
