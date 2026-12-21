# Agent Instructions

## Strategy Research Constraints

### Current stage and scope

- Atlas20 evolves through research and trading stages. Rules used by one stage describe that stage; they are not permanent prohibitions on later stages.
- The earlier spot long-only strategy and the `LS45` / `LS104` long-short stages are previous stages, not the current live default.
- The current live track is **`PR2026-12-L106-PURELONG-SMOOTH-G125-M090`** (`l106-purelong-g125-m090`, pinned in `config/track.env`) on Bitget USDT-M: the de-overfitted **Pure Long-Only** `L106-Smooth` trend engine (`Uni5` `(10,14,21,28,42)D` equal-weight momentum × continuous `{14,21,28}D` fast-horizon agreement, `1D` daily evaluation with `Top-3 Mean` `(0.80,0.95,1.10)` leader-frontier hysteresis, `score > 0` + smooth `{0,1,2,3%}` BTC relative fallback, `G4p` positive-surplus vol-normalized `(75,100,125)D × (1,2,3)σ_60` BTC ramp, `B2` 2-book `(40,50,60)D` `[0.40,0.60]` breadth ramp, `D1` smooth `(14,21,28)D × P(70,75,80)` dispersion scalar, and `P0 = None` with zero profit-lock or `STRONGER21` redistribution), operating with a **0.0x short sleeve** (`short_stop_loss_pct = None` on the pure-long book), capped at **1.25x target gross**, with a **0.90 portfolio isolated-margin utilization cap**, isolated margin, **50% initial buffers per leg**, and **4x isolated venue leverage** (plus companion MinDOF shadow preset **`PR2026-12-L106-PURELONG-MINDOF-G125-M090`** via `make shadow-l106-mindof`). The target book may be empty, in which case the live plan is **100% cash**. **`ls104-g175-m090`** (`PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090`) and **`ls45-g125`** (`PR2026-11-LS45-H5-LS23-PROFITLOCK-STRONGER21`) remain independently preserved rollback profiles; live state, journals, receipts, and kill switches (`reports/l106_live_g125*` / `data/l106_g125*` vs `reports/ls45_live_g175*` / `data/ls45_g175*` vs `reports/ls45_live_g125*` / `data/ls45_g125*`) are never shared across tracks.
- Per-leg isolated margin is sized via the unified 3-term `uPnL`-aware target ($\max(0.515 QP,\; 0.515 QP - \text{uPnL},\; \mathbb{I}_{\text{short}} \cdot 0.515 Q P_{\text{entry}})$) so adverse floating losses never consume the 50% liquidation buffer (and, on any short leg, never push `liquidationPrice` inside the 20% stop). All short-stop normalization and `CLOSE` unwind safeguards remain active in the executor for cutover and rollback: during `--bootstrap-track` cutover from `LS104` to `L106` (including when the `L106` target book is `100% cash` or pure-long), the executor emits `CLOSE` (`buy`, `reduceOnly`) orders for all untargeted legacy short positions and cancels/cleans up residual venue strategy stops while honoring `reports/l106_live_g125_live/prior_track_order_registry.json`; and whenever a short-enabled rollback profile (`ls104-g175-m090` or `ls45-g125`) is active, every newly opened or increased short carries a **20% mark-price market stop** (an unconfirmed venue stop triggers an immediate emergency close, and open shorts are normalized to a single full-position stop with exact quantity and weighted-entry 20% price). Live order routing on Bitget UTA v3 (`/api/v3/*`, `2.0 bps` Maker vs `6.0 bps` Taker) uses **Smart Maker-First** execution (`--execution-mode auto`, resolving to `maker_first` on `L106` — passive BBO `post_only` chase -> `±15 bps` `IOC` collar -> `market` fallback, with multi-child `child_order_ids` / `child_fills` conservation reconciled in `journal.csv` and `audit_live_track.py` — and `ioc_collar` on legacy rollback tracks, bypassing `post_only` immediately on `EMERGENCY_CLOSE` or stop-bearing orders). The daily production topology uses **00:18 UTC / 08:18 Beijing** pre-fill preparation (`ops/run_derivatives_prepare.sh` -> `make prepare-live-l106`, publishing a content-addressed `prepared.json` receipt without placing orders) and a single unified signal/backtest/live execution clock at **T+1 +1h5m = 01:05 UTC / 09:05 Beijing** (`ops/run_derivatives_daily.sh` -> `make execute-live-plan-l106`, one scheduled execution attempt per day, no automatic post-01:05 retry timers; operator-authorized catch-up requires explicit `--allow-late-execution` or `make derivatives-live-l106`, plus an independent **11:00 UTC / 19:00 Beijing** read-only health monitor `ops/run_live_monitor.sh`), supported on both macOS `launchd` (`make install-launchd` / `make status-launchd`) and Linux `systemd` cgroup-isolated services/timers (`ops/systemd/`, `ops/install_linux_server.sh`, `make install-systemd` / `make status-systemd`, `docs/operations/linux_server_deployment.md`; `Persistent=false` on prepare/execute timers). Both `00:18 UTC` preparation and `01:05 UTC` execution (plus `11:00 UTC` monitoring / `scripts/export_dashboard_snapshot.py`) atomically publish Schema `1.0` `reports/l106_live_g125_live/capital_handoff.json` and `reports/l106_live_g125_live/dashboard_snapshot.json` (`LiveDashboardPayload` for zero-RAM integration into the co-located `:8787` unified multi-strategy dashboard, or served via opt-in `GET /api/live/handoff` & `GET /api/live/dashboard` on `127.0.0.1:8788` via `make serve-dashboard` / `ops/run_dashboard_server.sh`), providing a 47-minute `00:18 UTC` `PRE_OPEN_RECLAIM_WARNING` for external funding-arbitrage coexistence without cross-account API earn sweeps. The legacy 03:00 UTC reports are retained only as historical comparisons. Live execution must pass the data audit (including `*_market.csv` fill bars and `warmup_data_fingerprint` / `market_fill_fingerprint` commitments), manifest fingerprint, data-freshness, isolated-mode, preflight, reconciliation and idempotency gates. Authoritative runtime details live in `scripts/plan_live_execution.py`, `scripts/execute_live_plan.py`, and `docs/operations/derivatives_live_runbook.md`; runtime code/state wins over this summary.
- Research may also cover spot or derivatives, long-only or long-short portfolios, leverage or isolated margin, and single-venue or multi-venue execution when the track specification says so. Research and live execution must stay clearly separated by track name, specification and reporting.

### Objective and acceptance

- The current primary research objective is at least **20x total return** from **2022-01-01** through the latest fully verified data while materially outperforming BTC buy-and-hold with acceptable risk.
- The objective is a research target, not a substitute for validation. Each candidate or track must declare its acceptance criteria before evaluation: benchmark, return target, drawdown/risk tolerance, leverage and gross limits, capacity, execution assumptions and required out-of-sample evidence.
- Use the owner's real operating standards for those acceptance criteria. Do not add universal gates that the owner has not requested, and do not relax a declared criterion after seeing the result merely to make a candidate pass.

### Data and universe

- Every backtest must state its universe and membership method. When market-cap ranks are used, reconstruct them point in time and do not backfill membership with a current ranking.
- CoinMarketCap remains the authoritative source for market-cap ranking unless a track explicitly documents another ranking source.
- Assets without valid point-in-time data are ineligible for that track. Newly listed or newly included assets use only their available history and actual inclusion date.
- Missing, stale, duplicate or corrupt data must be detected and reported. Never silently fill missing returns with zero or stale prices.

### Portfolio and execution

- Each track specification must state instrument type (spot or derivative), direction (long-only or long-short), target gross and notional exposure, venue leverage, margin mode and buffer, execution schedule, fill model, fees, slippage and funding treatment where applicable.
- No strategy form is excluded merely because it was not used in the previous stage. Shorting, derivatives, leverage and isolated margin are valid research and live candidates when their risk and execution model is explicitly defined and verified.
- A track is not live-ready until its specification, implementation, risk controls, reconciliation, failure handling and operational runbook have been verified. Live promotion requires explicit owner approval.
- Signals, fills and defensive assets are defined by the track. T+1 execution and cash-only defence are current live conventions, not universal requirements.

### Validation and evidence

- Register each serious trial before running it and record every trial, variant, failure and rejected hypothesis.
- Validate data quality, execution feasibility and accounting independently from the alpha result.
- Stress-test costs and fills at levels appropriate to the venue and instrument, including fees, slippage, funding and financing where applicable.
- Use parameter-neighborhood, start-date, regime and rolling-window checks where relevant to the claim. Use genuinely out-of-sample or walk-forward evidence appropriate to the number of trials already examined.
- Use a multiple-testing or selection-bias correction appropriate to the number of trials, or an equivalent predeclared out-of-sample acceptance protocol.
- Do not call a track robust if its result depends on one narrow parameter, one phase, one year, one asset or a small number of trades. State remaining concentration and tail risk explicitly.
- `RESEARCH.md` is the authoritative research record. Supersede stale conclusions explicitly instead of leaving contradictory active claims.
- Commit and push after each substantive research milestone. Run the relevant tests, lint and type checks before claiming a code change is complete.

## Python Environment

- Do not install Python dependencies into the system interpreter.
- Use the project virtual environment at `.venv` for every Python command in this repository.
- Bootstrap it with `make setup`, or run the equivalent commands:

```bash
python -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -e ".[dev]"
```

- Prefer the Makefile targets because they call `.venv/bin/python` directly:
  `make test`, `make lint`, `make typecheck`, `make dev`, and `make openapi`.
- If a one-off isolated check is needed before `.venv` exists, use
  `UV_CACHE_DIR=/tmp/atlas20-uv-cache uv run --isolated --with-editable ".[dev]" ...`
  instead of global `pip`.
- Never commit `.venv/`; it is a local environment directory.

## Frontend

- Keep frontend dependencies under `apps/web/node_modules` via
  `npm --prefix apps/web ci`.
- Use the existing `npm --prefix apps/web ...` scripts for tests, typecheck,
  build, lint, and development server commands.
