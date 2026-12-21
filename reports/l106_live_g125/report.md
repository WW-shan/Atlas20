# Derivatives Shadow OOS Tracker — PR2026-12-L106-PURELONG-SMOOTH-G125-M090

- window: 2026-09-22 00:00:00+00:00 → 2026-12-20 00:00:00+00:00 (90 daily rows; 90 metric returns)
- research only: yes; live execution: **no**
- frozen pure-long book: L106-Smooth 1.25x de-overfitted trend rotation (0.0x short)
- research track: PR2026-12-L106-PURELONG-SMOOTH-G125-M090
- short sleeve: disabled (0.0x pure-long); universe: Top20
- execution profile: short_scale 0x, gross cap 1.25x, margin cap 90%, venue leverage 4x
- cost: 20 bps; capital reference: 1,000 units
- execution: 01:05 UTC; price model market_1h_open_floor
- scheduled fills: bitget_market_1h_open across 106 asset(s); downgrades 0
- engine end: 2026-12-21 01:05:01+00:00 (includes the final T+1 execution; daily metrics end 2026-12-20)
- target ledger: oos_targets.csv; sha256 9d5d5199754698696802b1e1eb6bab574b3241158ba3690f7bc35d7fae63b815
- funding: bitget-exact (complete for the OOS window)
- last mark: 2026-12-20 23:00:00+00:00; staleness: 20.7h
- warmup history: data/raw/bitget_derivatives/merged_20261009
- warmup provenance: sha256:ebd800d2a44d76edbf90d9ec19dbabf01bdcdbf6a18efc52a706c1e2fe6cf8d4; 101 mark files; 0 missing hours; 0 gaps (0 two-hour); max gap 1.0h
- mark coverage: 0 missing hours; 106 assets checked; 0 gaps (0 two-hour); max gap 1.0h
- execution-bar audit: 44/44 target pairs resolved; 0 missing

## OOS metrics

| spec | multiple | cagr | sharpe | max_drawdown |
| --- | --- | --- | --- | --- |
| PR2026-12-L106-PURELONG-SMOOTH-G125-M090 | 1.0012 | 0.0050 | 0.2518 | -0.1328 |

## Execution and risk counters

| spec | max_target_gross | max_observed_gross | gross_breach_hours | short_opens | short_stop_exits | liquidations | funding_total | fees_total |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| PR2026-12-L106-PURELONG-SMOOTH-G125-M090 | 0.7055 | 0.7253 | 0.0000 | 0.0000 | 0.0000 | 0.0000 | -2.5265 | 7.3999 |

## Latest target book

- signal date: 2026-11-10 00:00:00+00:00

| asset | side | target_weight | target_notional_per_1k | change_weight | change_notional_per_1k | action | execution_hint |
| --- | --- | --- | --- | --- | --- | --- | --- |
| monero | flat | 0.0000 | 0.0000 | -0.0132 | -13.1741 | CLOSE | 2026-11-11 01:05:00+00:00 |

The first daily row is measured against the engine's initial capital; it is included in the reported metrics.

Research output only; not an order or a live approval.
