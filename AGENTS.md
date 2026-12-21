# Agent Instructions

## Strategy Research Constraints

### Current stage and scope

- Atlas20 evolves through research and trading stages. Rules used by one stage describe that stage; they are not permanent prohibitions on later stages.
- The earlier spot long-only strategy is a previous stage, not the current live default.
- The current live track is **`PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090`** (`LS104-G175-M090`) on Bitget USDT-M: the frozen H5 long book with profit protection, an LS23 routed short sleeve at **0.50x total request** and 21D stronger-holder redistribution, capped at **1.75x target gross**, with a **0.90 portfolio isolated-margin utilization cap**, isolated margin, **50% initial buffers per leg**, and **4x isolated venue leverage**. The target book is signed and may be empty, in which case the live plan is 100% cash. `LS45-G125` remains an independently preserved rollback profile; the current live state/journal is never shared with it.
- Every newly opened or increased short carries a **20% mark-price market stop**; an unconfirmed venue stop triggers an immediate emergency close. Bitget keeps one strategy stop per entry/increase and does not resize them automatically after a partial reduce, so the executor normalizes each open short to one full-position stop (exact quantity and weighted-entry 20% price) before declaring the leg protected, and sizes per-leg isolated margin via the unified 3-term `uPnL`-aware target ($\max(0.515 QP,\; 0.515 QP - \text{uPnL},\; \mathbb{I}_{\text{short}} \cdot 0.515 Q P_{\text{entry}})$) so adverse floating losses never consume the 50% liquidation buffer or push `liquidationPrice` inside the 20% stop. The daily production topology uses **00:18 UTC / 08:18 Beijing** pre-fill preparation (`ops/run_derivatives_prepare.sh` publishing a content-addressed `prepared.json` receipt without placing orders) and a single unified signal/backtest/live execution clock at **T+1 +1h5m = 01:05 UTC / 09:05 Beijing** (`ops/run_derivatives_daily.sh`, one scheduled execution attempt per day, no automatic post-01:05 retry timers; operator-authorized catch-up requires explicit `--allow-late-execution`, plus an independent **11:00 UTC / 19:00 Beijing** read-only health monitor). The legacy 03:00 UTC reports are retained only as historical comparisons. Live execution must pass the data audit (including `*_market.csv` fill bars and `warmup_data_fingerprint` / `market_fill_fingerprint` commitments), manifest fingerprint, data-freshness, isolated-mode, preflight, reconciliation and idempotency gates. Authoritative runtime details live in `scripts/plan_live_execution.py`, `scripts/execute_live_plan.py`, and `docs/operations/derivatives_live_runbook.md`; runtime code/state wins over this summary.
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
