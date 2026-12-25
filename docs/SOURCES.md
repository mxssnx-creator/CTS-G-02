# Search for new strategy sources (hourly data, two years)

Reproduce: `scripts/history_long.py`, `scripts/research_sources.py`, `scripts/robust_momentum.py`.
141 symbols with at least 90 days, hourly bars 2024-12 to 2026-12, round-trip cost 0.1%, funding included.
Split: train up to 2026-02, check 2026-03 to 2026-08, test from 2026-09. 122 variants tried.

## Candidate: cross-sectional momentum
Long the 20% strongest symbols of the last 14 days, short the 20% weakest, rebalanced daily, no leverage.

| | train | check | test |
|---|---|---|---|
| net % | 102 | 39 | 26 |
| Sharpe | 3.7 | 2.4 | 2.7 |

Holds with 0.4% cost, entries up to 4 h late, other rebalance hours; positive in 21 of 24 months.

## Why it is not proven
The symbol list is today's top 150 by volume, so coins that grew are in and dead ones are out. In the test span the
result turns negative with only symbols listed for the whole two years (-10%), or only the 20 (-39%) or 40 (-8%)
most traded ones. Without the 10 best-earning coins the check span is negative. Slippage is not modelled.
It needs a forward test (demo account) before any real money. The engine does not implement it yet.

## Not working
Short-term reversal, funding carry, low volatility: negative on check and test.
Time-series momentum, channel breakout, Bitcoin lead: weak on train (Sharpe at or below about 1).

## Small TP steps
30 symbols, 10 days, 145 short-range and base indications: pooled PF for TP 1 to 8 is 0.92 to 0.99 with **zero** cost
and 0.39 to 0.83 with 0.1%. These indications have no directional edge at small targets.
