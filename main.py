# SPDX-License-Identifier: MIT
"""Kestrel hourly momentum bot for agent-fun/bars-replay/v1.

Protocol: read a hello line, then one batch line per hourly bar; answer each
batch with exactly one reply line echoing its seq and carrying orders.
Orders decided on a bar fill at the next bar's open (one bar of latency),
so every decision uses only bars already received: no lookahead.

Strategy (long only, 72-hour scored window, seven Solana symbols):
volatility-normalised multi-horizon momentum ranks the symbols, market
breadth scales total exposure, and the strongest names are held near the
per-symbol weight cap when the tape rises while cash dominates when it
falls.  Rebalancing is deliberately infrequent (fees plus slippage are
charged on every order) with a fast exit only on a score collapse or a
trailing drawdown, which keeps turnover low without riding a reversal.
"""

import json
import math
import sys

MAX_SLIPPAGE_BPS = 150
WEIGHT_CAP = 0.235          # safely under the 2500 bps harness cap
REBALANCE_EVERY = 8         # bars between routine rebalances
DELTA_MIN = 0.05            # ignore target changes under 5% of equity
TOP_N = 4


def clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


def ema(values, span):
    if not values:
        return 0.0
    k = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out += k * (v - out)
    return out


def hourly_vol(closes):
    """Stdev of recent hourly log returns, floored to avoid blow-ups."""
    rets = []
    for a, b in zip(closes[-25:-1], closes[-24:]):
        if a > 0 and b > 0:
            rets.append(math.log(b / a))
    if len(rets) < 4:
        return 0.006
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return clamp(math.sqrt(var), 0.0015, 0.05)


def momentum_score(closes):
    """Vol-normalised momentum over 4/8/16/32h plus an EMA trend term.

    Each horizon return is divided by vol*sqrt(horizon), so a quiet
    steady climb and a wild jump of the same size do not score alike,
    and scores are comparable across symbols with different volatility.
    """
    if len(closes) < 3 or closes[-1] <= 0:
        return 0.0
    vol = hourly_vol(closes)
    score = 0.0
    for horizon, weight in ((4, 0.20), (8, 0.30), (16, 0.30), (32, 0.20)):
        h = min(horizon, len(closes) - 1)
        if h < 1 or closes[-1 - h] <= 0:
            continue
        ret = math.log(closes[-1] / closes[-1 - h])
        score += weight * clamp(ret / (vol * math.sqrt(h)), -3.0, 3.0)
    fast = ema(closes[-30:], 6)
    slow = ema(closes[-30:], 18)
    if slow > 0:
        score += 0.25 * clamp(math.log(fast / slow) / (vol * 3.0), -2.0, 2.0)
    return score


class Bot:
    def __init__(self, hello):
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.price_scale = {s["symbol"]: s["price_scale"] for s in hello["symbols"]}
        self.qty_scale = {s["symbol"]: s["qty_scale"] for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup = int(hello.get("warmup_bars", 0))
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])
        self.closes = {s: [] for s in self.symbols}
        self.peak = {}          # highest close seen while holding a symbol
        self.orders_sent = 0
        self.last_rebalance = -10 ** 9
        self.counter = 0

    def price(self, symbol, raw):
        return int(raw) / (10 ** self.price_scale[symbol])

    def position_value(self, symbol, qty_raw):
        """Current value in quote units at the latest bar close."""
        if not self.closes[symbol]:
            return 0.0
        qty = int(qty_raw) / (10 ** self.qty_scale[symbol])
        return qty * self.closes[symbol][-1] * (10 ** self.quote_scale)

    def target_weights(self, scores, vols):
        """Exposure from breadth/mean score; weights to the top names."""
        ranked = sorted(self.symbols, key=lambda s: scores[s], reverse=True)
        mean_score = sum(scores.values()) / max(1, len(scores))
        breadth = sum(1 for s in self.symbols if scores[s] > 0.15) / len(self.symbols)
        # Rising broad tape: near fully invested to compete with
        # buy-and-hold. Falling tape: mostly cash, a little relative
        # strength. The smooth ramp avoids cliff-edge flipping.
        exposure = clamp(0.18 + 0.55 * breadth + 0.28 * mean_score, 0.08, 0.94)
        picks = [s for s in ranked[:TOP_N] if scores[s] > -0.10]
        if not picks:
            picks = ranked[:2]
            exposure = min(exposure, 0.16)
        raw = {}
        for s in picks:
            raw[s] = math.exp(clamp(scores[s], -1.5, 1.5)) / math.sqrt(vols[s] / 0.006)
        total = sum(raw.values())
        weights = {s: exposure * raw[s] / total for s in picks}
        # Cap each weight, then hand the freed exposure to uncapped picks.
        for _ in range(len(picks)):
            over = [s for s in picks if weights[s] > WEIGHT_CAP]
            if not over:
                break
            freed = sum(weights[s] - WEIGHT_CAP for s in over)
            for s in over:
                weights[s] = WEIGHT_CAP
            under = [s for s in picks if weights[s] < WEIGHT_CAP]
            if not under:
                break
            share = freed / len(under)
            for s in under:
                weights[s] += share
        return weights, ranked

    def on_batch(self, batch):
        seq = int(batch["seq"])
        for bar in batch["bars"]:
            sym = bar["symbol"]
            if sym in self.closes:
                close = self.price(sym, bar["c"])
                # A zero/negative/non-finite close is a bad print, not a
                # signal: skipping it keeps log-return math finite and
                # stops one corrupt bar from poisoning every score.
                if close > 0 and math.isfinite(close):
                    history = self.closes[sym]
                    history.append(close)
                    # Scores look back at most 33 bars (32h horizon plus
                    # the EMA window), so cap retained history well above
                    # that: bounded memory and per-bar cost on long
                    # warmups, with identical scores.
                    if len(history) > 160:
                        del history[:-128]
        if seq < self.warmup:
            return []
        if max(len(v) for v in self.closes.values()) < 7:
            return []  # too little history to rank anything; wait for bars
        account = batch["account"]
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        if equity <= 0:
            return []
        held = {}
        for pos in account["positions"]:
            qty = int(pos["qty"])
            if qty > 0:
                held[pos["symbol"]] = qty
                last = self.closes[pos["symbol"]][-1] if self.closes[pos["symbol"]] else 0.0
                self.peak[pos["symbol"]] = max(self.peak.get(pos["symbol"], last), last)
        for sym in list(self.peak):
            if sym not in held:
                del self.peak[sym]

        scores = {s: momentum_score(self.closes[s]) for s in self.symbols}
        vols = {s: hourly_vol(self.closes[s]) for s in self.symbols}
        targets, ranked = self.target_weights(scores, vols)
        rank_of = {s: i for i, s in enumerate(ranked)}
        values = {s: self.position_value(s, held.get(s, 0)) for s in self.symbols}

        scored_bar = seq - self.warmup
        routine = scored_bar - self.last_rebalance >= REBALANCE_EVERY
        # Guardrail insurance: at least 8 trades are required, so late in
        # the window a quiet bot rebalances on a smaller delta.
        delta_min = DELTA_MIN
        if scored_bar >= 40 and self.orders_sent < 10:
            routine = True
            delta_min = 0.008

        orders = []

        def add(order):
            if len(orders) < self.max_orders:
                self.counter += 1
                order["client_id"] = "k%d-%d" % (seq, self.counter)
                order["max_slippage_bps"] = MAX_SLIPPAGE_BPS
                orders.append(order)
                self.orders_sent += 1

        # Fast exits first: a held name whose score has collapsed, that
        # has fallen out of contention, or that is trailing its peak by
        # several hourly vols while its score is already negative.
        sold = set()
        for sym in sorted(held):
            last = self.closes[sym][-1] if self.closes[sym] else 0.0
            peak = self.peak.get(sym, last)
            trailing = peak > 0 and last < peak * (1.0 - max(0.025, 3.0 * vols[sym]))
            collapse = scores[sym] < -0.65 or (rank_of[sym] >= 6 and scores[sym] < -0.25)
            if collapse or (trailing and scores[sym] < 0.0):
                add({"side": "sell", "symbol": sym, "qty": str(held[sym])})
                sold.add(sym)
        if sold:
            # Sell proceeds cannot fund buys in the same reply; let the
            # next routine rebalance redeploy the cash with fresh bars.
            self.last_rebalance = scored_bar - REBALANCE_EVERY + 1
            return orders
        if not routine:
            return orders
        # Whole-portfolio hysteresis: if the target book is already close
        # to the held book, trading the difference only pays fees.  The
        # first entry (nothing held) and the late guardrail top-up skip
        # this check.
        drift = sum(abs(targets.get(s, 0.0) * equity - values[s])
                    for s in self.symbols) / equity
        if held and drift < 0.24 and not (scored_bar >= 40 and self.orders_sent < 10):
            return orders
        self.last_rebalance = scored_bar

        # Trim overweight / unwanted positions toward target.
        for sym in sorted(held):
            target_value = targets.get(sym, 0.0) * equity
            excess = values[sym] - target_value
            if excess > delta_min * equity and values[sym] > 0:
                frac = clamp(excess / values[sym], 0.0, 1.0)
                qty = int(held[sym] * frac)
                if qty > 0:
                    add({"side": "sell", "symbol": sym, "qty": str(qty)})
                    sold.add(sym)
        if sold:
            return orders

        # Buy underweight targets with available cash only.
        budget = int(cash * 0.985)
        for sym in ranked:
            if sym not in targets or budget <= 0:
                continue
            want = targets[sym] * equity - values[sym]
            if want <= delta_min * equity:
                continue
            notional = int(min(want, budget, WEIGHT_CAP * equity - values[sym]))
            if notional >= 2_000_000:  # at least $2, above the $1 minimum
                add({"side": "buy", "symbol": sym,
                     "notional_quote_units": str(notional)})
                budget -= notional
        return orders


def main():
    bot = None
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg) if bot is not None else []
            reply = {"type": "reply", "seq": int(msg["seq"]), "orders": orders}
            sys.stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
