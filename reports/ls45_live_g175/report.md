# Derivatives Shadow OOS Tracker — PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090

- window: 2026-09-22 00:00:00+00:00 → 2026-12-20 00:00:00+00:00 (90 daily rows; 90 metric returns)
- research only: yes; live execution: **no**
- frozen long/short book: H5 1.25x + LS45 stronger-21D profit-lock redistribution/regime short
- research track: PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090
- bear weak-four short pool: top20; long H5 and funding-exit: Top20
- execution profile: short_scale 2x, gross cap 1.75x, margin cap 90%, venue leverage 4x
- cost: 20 bps; capital reference: 1,000 units
- execution: 01:05 UTC; price model market_1h_open_floor
- scheduled fills: bitget_market_1h_open across 106 asset(s); downgrades 0
- engine end: 2026-12-21 01:05:01+00:00 (includes the final T+1 execution; daily metrics end 2026-12-20)
- target ledger: oos_targets.csv; sha256 8bcb7b3344486cb9823b9f2f47262274dcab1c0bceaaea976492b56533447dec
- funding: bitget-exact (complete for the OOS window)
- last mark: 2026-12-20 23:00:00+00:00; staleness: 1.5h
- warmup history: data/raw/bitget_derivatives/merged_20261009
- warmup provenance: sha256:ebd800d2a44d76edbf90d9ec19dbabf01bdcdbf6a18efc52a706c1e2fe6cf8d4; 101 mark files; 0 missing hours; 0 gaps (0 two-hour); max gap 1.0h
- mark coverage: 0 missing hours; 106 assets checked; 0 gaps (0 two-hour); max gap 1.0h
- execution-bar audit: 105/105 target pairs resolved; 0 missing

## OOS metrics

| spec | multiple | cagr | sharpe | max_drawdown |
| --- | --- | --- | --- | --- |
| PR2026-11-LS45-H5-LS23-PROFITLOCK-STRONGER21 | 1.0149 | 0.0619 | 0.3700 | -0.1930 |

## Execution and risk counters

| spec | max_target_gross | max_observed_gross | gross_breach_hours | short_opens | short_stop_exits | liquidations | funding_total | fees_total |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| PR2026-11-LS45-H5-LS23-PROFITLOCK-STRONGER21 | 0.7768 | 0.8163 | 0.0000 | 17.0000 | 0.0000 | 0.0000 | -1.7308 | 10.1828 |

## Latest target book

- signal date: 2026-12-18 00:00:00+00:00

| asset | side | target_weight | target_notional_per_1k | change_weight | change_notional_per_1k | action | execution_hint |
| --- | --- | --- | --- | --- | --- | --- | --- |
| bitcoin | short | -0.1250 | -125.0000 | 0.0000 | 0.0000 | HOLD | 2026-12-19 01:05:00+00:00 |
| chainlink | flat | 0.0000 | 0.0000 | 0.1250 | 125.0000 | CLOSE | 2026-12-19 01:05:00+00:00 |
| near | short | -0.1250 | -125.0000 | -0.1250 | -125.0000 | OPEN | 2026-12-19 01:05:00+00:00 |
| solana | short | -0.1250 | -125.0000 | -0.1250 | -125.0000 | OPEN | 2026-12-19 01:05:00+00:00 |
| the-open-network | flat | 0.0000 | 0.0000 | 0.1250 | 125.0000 | CLOSE | 2026-12-19 01:05:00+00:00 |
| uniswap | flat | 0.0000 | 0.0000 | 0.1250 | 125.0000 | CLOSE | 2026-12-19 01:05:00+00:00 |
| zcash | short | -0.1250 | -125.0000 | -0.1250 | -125.0000 | OPEN | 2026-12-19 01:05:00+00:00 |

The first daily row is measured against the engine's initial capital; it is included in the reported metrics.

Research output only; not an order or a live approval.
