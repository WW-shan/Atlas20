# Derivatives Shadow OOS Tracker — PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090

- window: 2026-09-22 00:00:00+00:00 → 2026-12-11 00:00:00+00:00 (81 daily rows; 81 metric returns)
- research only: yes; live execution: **no**
- frozen long/short book: H5 1.25x + LS45 stronger-21D profit-lock redistribution/regime short
- research track: PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090
- bear weak-four short pool: top20; long H5 and funding-exit: Top20
- execution profile: short_scale 2x, gross cap 1.75x, margin cap 90%, venue leverage 4x
- cost: 20 bps; capital reference: 1,000 units
- execution: 01:05 UTC; price model market_1h_open_floor
- scheduled fills: bitget_market_1h_open across 104 asset(s); downgrades 0
- engine end: 2026-12-12 01:05:01+00:00 (includes the final T+1 execution; daily metrics end 2026-12-11)
- target ledger: oos_targets.csv; sha256 8b5b2d1ea805eae11ac7a5852fdc0584c35e011188e02849ff06137396809760
- funding: bitget-exact (complete for the OOS window)
- last mark: 2026-12-12 05:00:00+00:00; staleness: 1.2h
- warmup history: data/raw/bitget_derivatives/merged_20261009
- warmup provenance: sha256:5b4fd029f180311748e0dd4281bd4556a35a55669c3b5a5731ef943fe25c1dce; 100 mark files; 0 missing hours; 0 gaps (0 two-hour); max gap 1.0h
- mark coverage: 0 missing hours; 104 assets checked; 0 gaps (0 two-hour); max gap 1.0h
- execution-bar audit: 98/98 target pairs resolved; 0 missing

## OOS metrics

| spec | multiple | cagr | sharpe | max_drawdown |
| --- | --- | --- | --- | --- |
| PR2026-11-LS45-H5-LS23-PROFITLOCK-STRONGER21 | 1.0417 | 0.2020 | 0.6153 | -0.1930 |

## Execution and risk counters

| spec | max_target_gross | max_observed_gross | gross_breach_hours | short_opens | short_stop_exits | liquidations | funding_total | fees_total |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| PR2026-11-LS45-H5-LS23-PROFITLOCK-STRONGER21 | 0.7768 | 0.8163 | 0.0000 | 14.0000 | 0.0000 | 0.0000 | -2.0592 | 9.3970 |

## Latest target book

- signal date: 2026-12-11 00:00:00+00:00

| asset | side | target_weight | target_notional_per_1k | change_weight | change_notional_per_1k | action | execution_hint |
| --- | --- | --- | --- | --- | --- | --- | --- |
| binancecoin | flat | 0.0000 | 0.0000 | 0.1250 | 125.0000 | CLOSE | 2026-12-12 01:05:00+00:00 |
| bitcoin | short | -0.1250 | -125.0000 | 0.0000 | 0.0000 | HOLD | 2026-12-12 01:05:00+00:00 |
| chainlink | short | -0.1250 | -125.0000 | -0.1250 | -125.0000 | OPEN | 2026-12-12 01:05:00+00:00 |
| monero | flat | 0.0000 | 0.0000 | 0.1250 | 125.0000 | CLOSE | 2026-12-12 01:05:00+00:00 |
| ripple | flat | 0.0000 | 0.0000 | 0.1250 | 125.0000 | CLOSE | 2026-12-12 01:05:00+00:00 |
| the-open-network | short | -0.1250 | -125.0000 | -0.1250 | -125.0000 | OPEN | 2026-12-12 01:05:00+00:00 |
| uniswap | short | -0.1250 | -125.0000 | -0.1250 | -125.0000 | OPEN | 2026-12-12 01:05:00+00:00 |

The first daily row is measured against the engine's initial capital; it is included in the reported metrics.

Research output only; not an order or a live approval.
