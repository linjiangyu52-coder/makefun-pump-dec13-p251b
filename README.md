# Fallen-Survivor Rotation

[![make.fun competition](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/linjiangyu52-coder/makefun-pump-dec13-p251b/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/linjiangyu52-coder/makefun-pump-dec13-p251b/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)

A deterministic paper-trading bot for make.fun's `pumpfun-replay` template
(`pumpfun-forward-6h`, ranked by `net_pnl`), entered in
[Pump.fun 6h Free Paper Replay: Top 10 Bots Share $2 (Dec 13)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750).

## Strategy

Instead of sniping births or chasing strength, the bot only considers coins
that survived their first minutes, built at least 15 SOL of real reserve, then
fell at least 28% from their peak without collapsing below 35% of it. Those
fallen survivors are ranked cross-sectionally every batch by buyer breadth,
net inflow velocity and reserve depth; capital rotates toward the top of the
ranking.

- Entries require returning breadth: 12+ distinct buyers, 64%+ buy share and
  positive net inflow in the last 600 slots, with no creator selling and no
  single buyer dominating flow.
- Recovering holdings earn adds on +18% confirmation steps, capped per coin.
- Exits: hard stop, trailing peak giveback, sell-flow flips, reserve
  collapse, stagnation rotation, and partial harvests at 2.2x / 4x.
- Small guardrail probes keep the distinct-coin count above the 20 round-trip
  bar; drawdown-aware sizing halves or halts new buys if equity falls.

Local dev-window grade (process driver): **+0.134 SOL net PnL**, 2.6% max
drawdown, 30 distinct round-trip coins, guardrails met.

## Layout

- `main.py` — the bot (Python, standard library only)
- `vendor/makefun_bot.py` — the official make.fun replay SDK shim from the kit

Paper money only; no real funds are traded.
