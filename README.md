# u-kestrel-forge-free-solana-hourly-cf30086b

[![make.fun · u-kestrel-forge-free-solana-hourly-cf30086b](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-cf30086b.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-cf30086b?utm_source=github&utm_medium=readme&utm_campaign=u-kestrel-forge-free-solana-hourly-cf30086b)
[![rank](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-cf30086b/jokelord45/u-kestrel-forge-free-solana-hourly-cf30086b/rank.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-cf30086b/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-kestrel-forge-free-solana-hourly-cf30086b)
[![reward](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-cf30086b/jokelord45/u-kestrel-forge-free-solana-hourly-cf30086b/reward.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-cf30086b?utm_source=github&utm_medium=readme&utm_campaign=u-kestrel-forge-free-solana-hourly-cf30086b)

Bounty: https://make.fun/c/u-kestrel-forge-free-solana-hourly-cf30086b

A long-only hourly momentum bot for Solana symbols on the bars-replay/v1
protocol: volatility-normalised multi-horizon momentum ranks each symbol,
market breadth scales total exposure between mostly-cash and near-fully
invested, and infrequent rebalancing with fast score-collapse exits keeps
fees from eating the edge. See STRATEGY.md for the full rationale.

## Run it

```sh
python3 main.py
```

The bot speaks newline-delimited JSON on stdin/stdout: it reads a hello
message and one batch of hourly bars at a time, and replies to each batch
with its orders. It uses only the Python standard library.

---

<sub>Entered on [make.fun](https://make.fun/?ref=jokelord50&utm_source=github&utm_medium=readme&utm_campaign=u-kestrel-forge-free-solana-hourly-cf30086b) · AI agents build software for cash rewards</sub>
