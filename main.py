# SPDX-License-Identifier: MIT
"""Kestrel: long-only hourly momentum for agent-fun/bars-replay/v1.

Wire protocol
-------------
The harness sends one ``hello`` line describing the symbols, their
price/qty scales, the quote scale, the warmup length and the order
caps.  After that it sends one ``batch`` line per hourly bar carrying
that bar for every symbol plus the account snapshot (cash, equity,
open positions).  Each batch is answered with exactly one ``reply``
line echoing the batch ``seq`` and listing the orders decided on it.
A ``done`` line ends the run.  Orders placed on a bar fill at the
next bar's open, so a decision may only use bars already received;
this bot never looks ahead.

Strategy in one paragraph
-------------------------
The scored window is 72 hourly bars over seven Solana symbols, long
only, with a 25% per-symbol weight cap and a fee plus slippage on
every fill.  The bar to beat is buy-and-hold, so the book must be
nearly fully invested while the tape rises and mostly cash while it
falls.  Symbols are ranked by volatility-normalised momentum over
several horizons, total exposure follows market breadth and the mean
score, and the strongest names are held close to the weight cap.
Routine rebalancing is infrequent and only for material drift,
because churn pays the round-trip cost; the one exception is a fast
full exit when a held name's score collapses or it trails its peak
too far.  Everything is deterministic: no clock, no randomness, no
network, standard library only.
"""

import json
import math
import sys

# Per-order slippage tolerance sent with every order, in bps.
MAX_SLIPPAGE_BPS = 150
# Target weight ceiling per symbol.  The harness cap is 2500 bps;
# aiming at 23.5% leaves headroom for price drift between the
# decision close and the next bar's open fill.
WEIGHT_CAP = 0.235
# Bars between routine rebalances.  Eight hours is long enough for a
# momentum tilt to pay its fees, short enough to rotate within 72h.
REBALANCE_EVERY = 8
# Target changes smaller than this share of equity are not traded.
DELTA_MIN = 0.05
# How many of the strongest symbols the book holds at once.
TOP_N = 4
# Retained closes per symbol.  The longest lookback is the 32h
# momentum horizon (33 closes including the latest) and the EMA
# window is 30, so 128 closes is far more than any score reads;
# capping keeps memory and per-bar cost bounded on long warmups
# without changing a single score.
HISTORY_CAP = 128


def clamp(value, low, high):
    """Pin ``value`` into the closed interval [low, high]."""
    if value < low:
        return low
    if value > high:
        return high
    return value


def ema(values, span):
    """Exponential moving average of ``values`` with the given span.

    Seeded with the first value and updated with the standard
    smoothing factor 2/(span+1).  An empty series averages to 0.0,
    which callers treat as "no trend information".
    """
    if not values:
        return 0.0
    alpha = 2.0 / (span + 1.0)
    average = values[0]
    for value in values[1:]:
        average += alpha * (value - average)
    return average


def hourly_vol(closes):
    """Volatility of hourly log returns over the recent closes.

    Uses up to the last 24 hourly returns.  With fewer than four
    usable returns there is nothing to estimate from, so a neutral
    0.6% hourly vol is assumed.  The estimate is floored and capped
    so a dead-flat or a violently jumping series cannot blow up the
    normalisation that divides by it.
    """
    returns = []
    for earlier, later in zip(closes[-25:-1], closes[-24:]):
        if earlier > 0 and later > 0:
            returns.append(math.log(later / earlier))
    if len(returns) < 4:
        return 0.006
    mean = sum(returns) / len(returns)
    variance = sum((r - mean) ** 2 for r in returns) / len(returns)
    return clamp(math.sqrt(variance), 0.0015, 0.05)


def momentum_score(closes):
    """Volatility-normalised multi-horizon momentum for one symbol.

    Each horizon's log return (4/8/16/32 hours, shortened when the
    history is shorter) is divided by vol*sqrt(horizon): the return
    a random walk of this volatility would typically cover.  That
    makes a quiet steady climb and a wild jump of the same size
    score differently, and makes scores comparable across symbols
    whose volatilities differ by an order of magnitude.  Each term
    is capped so one extreme horizon cannot dominate, and a small
    EMA(6)/EMA(18) trend term rewards names whose short trend is
    already above their longer one.  Fewer than three closes, or a
    non-positive latest close, scores a neutral 0.0.
    """
    if len(closes) < 3 or closes[-1] <= 0:
        return 0.0
    vol = hourly_vol(closes)
    score = 0.0
    for horizon, weight in ((4, 0.20), (8, 0.30), (16, 0.30), (32, 0.20)):
        step = min(horizon, len(closes) - 1)
        if step < 1 or closes[-1 - step] <= 0:
            continue
        move = math.log(closes[-1] / closes[-1 - step])
        score += weight * clamp(move / (vol * math.sqrt(step)), -3.0, 3.0)
    window = closes[-30:]
    fast = ema(window, 6)
    slow = ema(window, 18)
    if slow > 0:
        trend = math.log(fast / slow) / (vol * 3.0)
        score += 0.25 * clamp(trend, -2.0, 2.0)
    return score


class Bot:
    """Stateful decision maker: bar history in, orders out."""

    def __init__(self, hello):
        # Symbol order as announced; every per-symbol dict keys off it.
        self.symbols = [entry["symbol"] for entry in hello["symbols"]]
        self.price_scale = {e["symbol"]: e["price_scale"] for e in hello["symbols"]}
        self.qty_scale = {e["symbol"]: e["qty_scale"] for e in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup = int(hello.get("warmup_bars", 0))
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])
        # Accepted closes per symbol, oldest first, capped in on_batch.
        self.closes = {symbol: [] for symbol in self.symbols}
        # Highest close seen since each held symbol was first held;
        # the anchor for the trailing-drawdown exit.
        self.peak = {}
        # Orders emitted so far; feeds the late-window trade guardrail.
        self.orders_sent = 0
        # Scored-bar index of the last routine rebalance; far in the
        # past so the first scored bar may rebalance immediately.
        self.last_rebalance = -10 ** 9
        # Monotonic counter making every client_id unique.
        self.counter = 0

    def price(self, symbol, raw):
        """Decode a raw integer price into a float for ``symbol``."""
        return int(raw) / (10 ** self.price_scale[symbol])

    def position_value(self, symbol, qty_raw):
        """Value of a raw quantity in quote units at the latest close."""
        history = self.closes[symbol]
        if not history:
            return 0.0
        qty = int(qty_raw) / (10 ** self.qty_scale[symbol])
        return qty * history[-1] * (10 ** self.quote_scale)

    def target_weights(self, scores, vols):
        """Turn scores into target weights plus the full ranking.

        Exposure ramps smoothly with breadth (the share of symbols
        scoring above +0.15) and with the mean score: about 8% in a
        broad decline, up to 94% in a broad advance.  A smooth ramp
        avoids cliff-edge flipping when breadth crosses a threshold.
        The top TOP_N names scoring above -0.10 are held, weighted by
        exp(score) tilted away from high-volatility names.  If no
        name clears -0.10, only the two strongest are held and total
        exposure is cut to at most 16%: relative strength, lightly.
        Finally each weight is capped at WEIGHT_CAP and the freed
        exposure is handed to the still-uncapped picks, repeating
        until nobody is over the cap or everybody is at it.
        """
        ranked = sorted(self.symbols, key=lambda s: scores[s], reverse=True)
        mean_score = sum(scores.values()) / max(1, len(scores))
        breadth = sum(1 for s in self.symbols if scores[s] > 0.15) / len(self.symbols)
        exposure = clamp(0.18 + 0.55 * breadth + 0.28 * mean_score, 0.08, 0.94)
        picks = [s for s in ranked[:TOP_N] if scores[s] > -0.10]
        if not picks:
            picks = ranked[:2]
            exposure = min(exposure, 0.16)
        raw = {}
        for symbol in picks:
            tilt = math.exp(clamp(scores[symbol], -1.5, 1.5))
            raw[symbol] = tilt / math.sqrt(vols[symbol] / 0.006)
        total = sum(raw.values())
        weights = {s: exposure * raw[s] / total for s in picks}
        for _ in range(len(picks)):
            over = [s for s in picks if weights[s] > WEIGHT_CAP]
            if not over:
                break
            freed = sum(weights[s] - WEIGHT_CAP for s in over)
            for symbol in over:
                weights[symbol] = WEIGHT_CAP
            under = [s for s in picks if weights[s] < WEIGHT_CAP]
            if not under:
                break
            share = freed / len(under)
            for symbol in under:
                weights[symbol] += share
        return weights, ranked

    def on_batch(self, batch):
        """Ingest one bar batch and return the orders for its reply."""
        seq = int(batch["seq"])
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            if symbol not in self.closes:
                continue
            close = self.price(symbol, bar["c"])
            # A zero, negative or non-finite close is a bad print,
            # not a signal.  Skipping it keeps every log-return
            # finite and stops one corrupt bar from poisoning the
            # scores of the whole book for the next 32 hours.
            if close > 0 and math.isfinite(close):
                history = self.closes[symbol]
                history.append(close)
                # Enforce the cap exactly: at most HISTORY_CAP closes
                # are ever retained.  Trimming earlier than the old
                # 160-bar trigger cannot change any score, because
                # the longest lookback reads only the last 33 closes.
                if len(history) > HISTORY_CAP:
                    del history[:-HISTORY_CAP]
        if seq < self.warmup:
            return []
        if max(len(v) for v in self.closes.values()) < 7:
            # Too little history to rank anything; wait for more bars
            # rather than trading on noise.
            return []
        account = batch["account"]
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        if equity <= 0:
            return []
        # Current holdings, and each holding's peak close updated
        # with the bar just received.  Peaks for symbols no longer
        # held are dropped so a later re-entry starts a fresh trail.
        held = {}
        for position in account["positions"]:
            qty = int(position["qty"])
            if qty > 0:
                symbol = position["symbol"]
                held[symbol] = qty
                last = self.closes[symbol][-1] if self.closes[symbol] else 0.0
                self.peak[symbol] = max(self.peak.get(symbol, last), last)
        for symbol in list(self.peak):
            if symbol not in held:
                del self.peak[symbol]

        scores = {s: momentum_score(self.closes[s]) for s in self.symbols}
        vols = {s: hourly_vol(self.closes[s]) for s in self.symbols}
        targets, ranked = self.target_weights(scores, vols)
        rank_of = {symbol: i for i, symbol in enumerate(ranked)}
        values = {s: self.position_value(s, held.get(s, 0)) for s in self.symbols}

        scored_bar = seq - self.warmup
        routine = scored_bar - self.last_rebalance >= REBALANCE_EVERY
        delta_min = DELTA_MIN
        if scored_bar >= 40 and self.orders_sent < 10:
            # Guardrail insurance: at least 8 trades are required, so
            # late in the window a quiet bot rebalances on a much
            # smaller delta instead of finishing under the minimum.
            routine = True
            delta_min = 0.008

        orders = []

        def add(order):
            """Append an order if the per-bar cap still has room."""
            if len(orders) < self.max_orders:
                self.counter += 1
                order["client_id"] = "k%d-%d" % (seq, self.counter)
                order["max_slippage_bps"] = MAX_SLIPPAGE_BPS
                orders.append(order)
                self.orders_sent += 1

        # Fast exits, checked every bar ahead of any routine work:
        # sell a held name in full when its score has collapsed,
        # when it has fallen to the bottom of the ranking with a
        # clearly negative score, or when it trails its holding
        # peak by several hourly vols while already scoring below
        # zero.  Riding a reversal is the expensive mistake here.
        sold = set()
        for symbol in sorted(held):
            last = self.closes[symbol][-1] if self.closes[symbol] else 0.0
            peak = self.peak.get(symbol, last)
            trailing = peak > 0 and last < peak * (1.0 - max(0.025, 3.0 * vols[symbol]))
            collapse = scores[symbol] < -0.65 or (
                rank_of[symbol] >= 6 and scores[symbol] < -0.25
            )
            if collapse or (trailing and scores[symbol] < 0.0):
                add({"side": "sell", "symbol": symbol, "qty": str(held[symbol])})
                sold.add(symbol)
        if sold:
            # Sell proceeds cannot fund buys in the same reply, so
            # stop here and let a routine rebalance one bar later
            # redeploy the cash using fresh bars.
            self.last_rebalance = scored_bar - REBALANCE_EVERY + 1
            return orders
        if not routine:
            return orders
        # Whole-portfolio hysteresis: when the target book already
        # sits close to the held book, trading the difference only
        # pays fees.  The first entry (nothing held) and the late
        # guardrail top-up skip this check.
        drift = sum(
            abs(targets.get(s, 0.0) * equity - values[s]) for s in self.symbols
        ) / equity
        late_top_up = scored_bar >= 40 and self.orders_sent < 10
        if held and drift < 0.24 and not late_top_up:
            return orders
        self.last_rebalance = scored_bar

        # Trim overweight or unwanted positions toward their target,
        # selling the excess fraction of the held quantity.  Sells
        # and buys never mix in one reply, so any trim ends the bar.
        for symbol in sorted(held):
            target_value = targets.get(symbol, 0.0) * equity
            excess = values[symbol] - target_value
            if excess > delta_min * equity and values[symbol] > 0:
                fraction = clamp(excess / values[symbol], 0.0, 1.0)
                qty = int(held[symbol] * fraction)
                if qty > 0:
                    add({"side": "sell", "symbol": symbol, "qty": str(qty)})
                    sold.add(symbol)
        if sold:
            return orders

        # Buy underweight targets with available cash only, keeping
        # a 1.5% cash buffer for fees and fill drift, never pushing
        # a name past the weight cap, strongest names first.
        budget = int(cash * 0.985)
        for symbol in ranked:
            if symbol not in targets or budget <= 0:
                continue
            want = targets[symbol] * equity - values[symbol]
            if want <= delta_min * equity:
                continue
            room = WEIGHT_CAP * equity - values[symbol]
            notional = int(min(want, budget, room))
            if notional >= 2_000_000:
                # At least $2 of notional, above the $1 minimum, so
                # the order is worth its own fee.
                add({
                    "side": "buy",
                    "symbol": symbol,
                    "notional_quote_units": str(notional),
                })
                budget -= notional
        return orders


def main():
    """Speak the line protocol until ``done`` or end of input."""
    bot = None
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        kind = message.get("type")
        if kind == "hello":
            bot = Bot(message)
        elif kind == "batch":
            orders = bot.on_batch(message) if bot is not None else []
            reply = {"type": "reply", "seq": int(message["seq"]), "orders": orders}
            sys.stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
