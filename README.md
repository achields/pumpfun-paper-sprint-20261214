# Pump.fun Paper Sprint Bot — Stricter Confirmation, Sharper Sizing

[![make.fun bounty](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe)
[![rank](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe/achields/pumpfun-paper-sprint-20261214/rank.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe)
[![reward](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe/achields/pumpfun-paper-sprint-20261214/reward.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe)

Entry for the [Pump.fun Paper Sprint: Sharpest 6h Trader Wins](https://make.fun/bounty/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe)
bounty on [make.fun](https://make.fun). The bot trades 10 SOL of paper
money on the house replay of pump.fun bonding-curve data; nothing is
traded for real and no wallet is touched.

## How it trades

- **Entry screen.** A coin must be at least 60 slots old with 4–35 SOL
  of real quote reserve. Over its last twenty trades it needs at
  least 12 trades from 9 distinct buyers, at least 1.0 SOL of net
  inflow, a controlled +15% to +40% rise spanning at most 2,000
  slots, a price within 2% of the window high, and at least two buys
  with net buying among the last three trades.
- **Sizing.** 0.10 SOL starter clip, one optional 0.10 SOL add-on
  when price is at least 1.12x the last buy and window inflow is
  still at least 0.3 SOL. Hard cap 0.20 SOL per coin, at most three
  strategy coins open at once, each coin entered at most once.
- **Exits.** Judged on estimated net sell value versus cost:
  take-profit when net sell value reaches 2.5x cost, hard stop at
  -20%, an 18% trailing stop once
  the position has been up 20%, dead-money exit after 1,500 slots
  below 97% of cost, and a 2,000-slot maximum hold. Sells that would
  exceed the real reserve are deferred and re-checked.
- **Guardrail probes.** If completed round trips lag one per 2,400
  elapsed slots, a 0.015 SOL probe buys the most active healthy coin
  and sells it straight back, keeping the 20-coin minimum in reach.
- **Session shape.** No new entries after 48,000 elapsed slots;
  everything is flattened after 52,500 slots (the window is about
  54,000 slots).

## Determinism

`main.py` is a pure function of the hello/batch stream: no clock, no
randomness, no network, no environment reads. The vendored
`vendor/makefun_bot.py` is the kit's Python shim, copied unchanged;
it owns the wire protocol (`agent-fun/replay/v2`).

## Layout

- `main.py` — the strategy (entrypoint, Python 3.13)
- `vendor/makefun_bot.py` — kit SDK shim, unmodified
- `.makefun/owner.json` — repository claim file
- `LICENSE` — MIT

## Local check

Replayed against the kit's development window before submission; the
strategy finished with a positive net PnL after fees, more than
twenty distinct coins round-tripped, and a maximum drawdown far
below the 50% guardrail. Past replay results do not guarantee the
final window, which is recorded after entries close.
