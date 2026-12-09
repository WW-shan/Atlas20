## Current production schedule

| UTC | Operation | Implementation |
|---|---|---|
| 00:05 | data → Top50 → signal → audit → bound receipt; no orders | `ops/com.atlas20.derivatives-prepare.plist`, `ops/run_derivatives_prepare.sh`, `make prepare-live-ls104` |
| 01:05 | receipt-bound execution and account reconciliation | `ops/com.atlas20.derivatives-execute.plist`, `ops/run_derivatives_daily.sh`, `make execute-live-plan-ls104` |
| 11:00 | independent read-only monitor | `ops/com.atlas20.live-monitor.plist`, `ops/run_live_monitor.sh` |

The former 00:30/00:35 jobs, data-ready receipt and 00:50 deadline are retired.
Elapsed time is not an execution ban; stale data and stale live quotes still fail.

# Atlas20 Execution Latency Operations

> **Historical note (2026-11-16):** this document records the 2026-11-14 latency
> investigation for LS45-G125 and is superseded for live operations. The current
> track is LS104-G175-M090, and its signal ledger, live-parity research and live
> execution all use T+1 01:05 UTC. See the live runbook and RESEARCH §00.152–00.155.

How to shorten the gap between the 00:00 UTC signal close and the live fill, and
why that is the one remaining compliant lever on the frozen champion.

## Goal and expected gain

The frozen champion is filled about **three hours** after the close. Moving the
fill to about **one hour** after the close recovers roughly 1.7x of terminal
wealth at 20 bps, with no rule change, no new parameter and no new trial.

| Fill (worse missing-candle policy) | 2 bps | 20 bps | 50 bps | 100 bps |
| --- | ---: | ---: | ---: | ---: |
| At the signal close (lag 0) | 28.80x | 23.09x | 15.97x | 8.62x |
| **+1h** | **26.48x** | **21.22x** | **14.66x** | **7.90x** |
| +3h (previous live timing) | 24.42x | 19.56x | 13.50x | 7.27x |

Source: `reports/phase_momentum_execution_lag_2022/fill_timing.csv`. The +3h
figure is the `--fill-hours 3` run that already backs `RESEARCH.md` section 00.1.

**Why this is compliant.** Signals are still generated at the 00:00 UTC close
and executed afterwards. Intraday data is used only to time the fill, which the
task brief allows. `docs/research/literature_review_2026-09.md` section 4 (H1)
records this as the compliant alternative to the 23:00-decision variant that
needs the owner's sign-off.

**What it does not fix.** The Deflated Sharpe (0.731) and PBO (0.526) gates fail
on the selection history, not on execution. Only data no trial has seen can move
them. This work is operational; the champion stays provisional either way.

## Historical live schedule (2026-11-14; superseded)

The production track at that time was LS45-G125. Its research and live fills
still differed. The current LS104 track uses T+1 **01:05 UTC** (+1h5m) for both
research and live execution. Target weights come from the latest event row; the daily execution
timestamp comes from the manifest's latest completed data day plus one day and
01:05 UTC. That distinction matters because the event book can stay unchanged
for many days while the executor still reconciles and journals every day.

| UTC | What happens | Where |
| --- | --- | --- |
| 00:00 | Day D-1 closes; CMC starts writing D-1 rows asset by asset | provider |

The 08:05 preparation publishes a content-bound receipt only after all audits;
the 09:05 executor consumes that exact book. There is no later retry timer.
A missed run is surfaced by the monitor and requires an operator decision;
there is no arbitrary late-execution cutoff for an explicitly reviewed rerun.

Before every order the chain checks both the panel date and finished-last-day
volume/market-cap coverage. Stale or partial inputs fail before trading. At
order time, Bitget tickers supply fresh last/mark/best-bid/best-ask/size
snapshots. Stale or missing required quotes fail closed; wide spreads, large
last/mark gaps and orders larger than the visible top-of-book are surfaced in
the execution report.

## The previous chain

This table records the earlier L125 timing for comparison:

| UTC | What happens | Where |
| --- | --- | --- |
| 00:00 | Day D-1 closes; CMC starts writing D-1 rows asset by asset | provider |
| 02:30 | former panel refresh (now a fallback) | `src/atlas20/api/scheduler.py`, `ops/com.atlas20.daily-refresh.plist` |
| ~02:30-03:00 | `download_and_cache_raw_data` pulls each coin's CMC tail, cross-checks, rebuilds `data/processed/panel_daily.csv` | `src/atlas20/data/processor.py` |
| after that | `scripts/run_derivatives_oos.py` writes the frozen target snapshot | live wrapper |
| ~03:00 | former order fill; the backtest models +3h as its conservative protocol | `reports/phase_momentum_execution_lag_2022/` |
| 06:30 | conditional catch-up refresh | `daily_refresh_catchup_offset_hours` |

## The real bottleneck

It is **CoinMarketCap's publication latency**, not our job time. CMC writes day
D-1 row by row, and the panel refuses to append a day until
`data_quality.min_daily_coverage` (0.9) of live assets carry it
(`_panel_end` in `src/atlas20/data/processor.py`). `src/atlas20/api/settings.py`
already records that CMC "is sometimes still writing it when the first job
runs" at 02:00. The measured curve and the production completeness gate are
what make the earlier fill safe; without either, do not claim +1h is reachable.

## Step 0 - Measure the publication curve (gate; do this first)

Run `scripts/probe_cmc_publication.py` every 15 minutes from about 00:05 UTC to
03:50 UTC for 7-10 days. Each run spends one CMC request per sampled asset (the
launchd job samples 10, the script default is 20) and appends one row.

```bash
.venv/bin/python scripts/probe_cmc_publication.py \
  --sample-size 20 --output reports/provider_publication/cmc_publication_probe.csv
```

`--from-cache` reads the cache instead of spending requests; use it only as a
sanity check, because a cache read reflects the last refresh, not the provider.

The probe caches its CMC fetches under `data/raw/cmc_publication_probe`
(`--cache-dir`), **never** in the production `data/raw/coinmarketcap/history`.
Writing them into the shared cache advances the sampled coins' CMC history
without refreshing their Binance/Gate windows, so the next
`build_datasets.py` sees CMC one day ahead of every venue and excludes the
sampled assets - which are the largest coins - as unverified. Keep the two
caches separate.

The CMC publication probe is historical research tooling. Its launchd job,
local cache and log have been retired from the production host; the measured
T90 result is what fixed the 00:30 UTC data-node schedule. Do not reinstall the
probe unless a new publication-timing study is explicitly requested.

**Historical decision rule.** Let `T90` be the earliest UTC time by which >=90% of the
sample carries D-1 on >=90% of days (the P90 across days):

| `T90` | Action |
| --- | --- |
| `<= 00:30` | refresh at `T90 + 10 min`; fill at **+1h5m** (01:05) |
| `00:30 < T90 <= 01:30` | fill at **+2h** (02:00); refresh at `T90 + 10 min` |
| `> 01:30` | keep the current +3h chain and record why |

Do not move the schedule before this measurement exists; a refresh that runs
too early appends nothing (the coverage gate holds the panel end) and only
produces a wasted run and a PARTIAL-day warning.

**Measured result.** The committed operational probe (10 largest candidates,
not the full 102-asset candidate pool) has 34 target days from 2026-10-08 to
2026-11-09. On the latest 32 target days, the 10/10 sample first reached full
coverage at 00:20 UTC every day; the first two probe days were setup outliers.
This is strong enough to justify the early execution path only because the
production gate now independently checks the **actual panel's** finished-day
volume and market-cap coverage. The 10-asset sample is not a claim that all
102 candidate histories are complete at 00:20, so fallback and self-healing
remain mandatory.

## Step 1 - Move the refresh (implemented)

- The workstation `ops/com.atlas20.derivatives-prepare.plist` fires at 08:05 Beijing
  (00:05 UTC) and owns the entire data/signal/audit preparation chain without trading.
  `ops/com.atlas20.derivatives-execute.plist` fires at 09:05 Beijing (01:05 UTC) and
  runs only the executor against the content-bound preparation receipt. The receipt
  is a successful same-run handoff, not a wall-clock preparation deadline.
- `scripts/refresh_daily_data.py` owns the panel lock, skip-if-current behavior,
  and latest-complete-day check. No preparation-wall-clock alarm can terminate
  a valid provider refresh; a genuine missing/partial provider day still fails.
- The API scheduler's `ATLAS20_DAILY_REFRESH_*` environment remains a separate
  deployment path and is not silently changed by this workstation plist.

## Step 2 - Move the fill (implemented)

- **Current live chain:** preparation starts at 00:05 UTC; execution starts at
  01:05 UTC after the frozen signal's completed day. A later manual run is not rejected merely for being
  late: current data, fresh venue quotes, active-event ownership and
  idempotency govern it. Research reporting keeps the conservative +3h
  timestamp where explicitly labelled.
- The live executor fetches one server-timestamped Bitget ticker snapshot for
  the required symbols. Missing/stale quotes fail closed; wide spreads,
  last/mark divergence and orders larger than the visible top-of-book level are
  printed in the daily report.
- The strategy selection, target weights, 1.25x gross cap and T+1 signal rule
  are unchanged. This is an execution-latency change, not a new alpha trial.

## Step 3 - Audit (required, ongoing)

The review states the compliant alternative "needs only an audit that the live
data reproduce the historical daily snapshot". Concretely, for every new day:

1. Re-run `.venv/bin/python scripts/audit_data_chain.py --config config/base.yaml`
   and require `FAIL=0`. This already checks freshness, the finished-last-day
   volume/market-cap floors, and that no live asset dropped out of the newest
   dates.
2. Compare the live-built D-1 rows with a fresh CMC re-fetch for the same date;
   a mismatch is a provider revision, not something to smooth over.
3. Re-run `.venv/bin/python scripts/run_phase_momentum_oos.py` so the frozen
   specification keeps accumulating genuine out-of-sample days.

## Rollback

Only the refresh and order schedules changed. Reverting the launchd/systemd
execute calendars to 03:05 UTC restores the old live timing; the strategy,
universe, research +3h reporting and cost state do not move.

## Record

After the measurement, record `T90` (median and P90 across days), the chosen
fill hour and the resulting OOS tracking numbers in `RESEARCH.md` as a new
section, and supersede this document's decision table if the numbers disagree.
