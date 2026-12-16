# Strategy

Scored window: 72 hourly bars, seven long-only Solana symbols
(FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF), 25% max weight per
symbol, orders fill at the next bar's open, 10 bps fee + 5 bps slippage
per side. The prize bar is beating buy-and-hold, so the bot must be
near-fully invested in a rising tape and mostly in cash in a falling
one; a permanently half-invested bot loses to buy-and-hold in a rally
and still bleeds in a sell-off.

## Signal

For each symbol, momentum over 4/8/16/32 hours is normalised by hourly
volatility times sqrt(horizon), capped per horizon, and blended with an
EMA(6)/EMA(18) trend term. Normalisation makes a quiet steady climb in
SOL comparable with a jumpy move in a memecoin, and the multi-horizon
blend is less whipsaw-prone than any single lookback. Only bars already
received are used; the one-bar fill latency is respected by deciding on
the latest close and accepting the next open.

## Exposure and sizing

Total exposure ramps smoothly with breadth (share of symbols scoring
above +0.15) and mean score, from about 8% in a broad decline to 94%
in a broad advance. The top four positive-scoring symbols are held,
weighted by exp(score) divided by sqrt(relative volatility), each
capped at 23.5% of equity (under the 25% harness cap, leaving room
for price drift before the fill). If nothing scores above -0.10, only
the two strongest names are held at at most 16% total exposure.

## Turnover control

Routine rebalancing happens at most every 8 bars, only for target
changes above 5% of equity, and only when the whole target book has
drifted at least 24% of equity from the held book, because a round trip costs about 30 bps
before impact. Sells and buys are never mixed in one reply (sell
proceeds cannot fund same-reply buys), so rotations take two steps.
The exception is a fast exit, checked every bar: a held symbol is sold
in full if its score collapses below -0.65, if it falls to rank 7
with a score below -0.25, or if it trails its holding-period peak by
max(2.5%, 3 hourly vols) while its score is already negative. Late in
the window, if fewer than 10 orders have been sent, the rebalance
delta shrinks so the 8-trade guardrail is met without churn early on.

## Risks

Momentum on hourly crypto bars can reverse violently; the exposure
ramp and trailing exit limit, but do not remove, drawdown (guardrail:
25%). Concentration in four names raises variance versus diversified
buy-and-hold in both directions, which is the deliberate bet needed to
beat it. Deterministic: no clock, environment, network, or randomness.
