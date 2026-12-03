# Short Top50 Universe Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Reproduce LS104 with separate long-Top20 and short-Top50/21–50 universes, compare complete performance and risks, and record a research-only verdict.

**Architecture:** Add an explicit `short_universe` filter to the existing weak-short scheduler and a new ready-Top50 binding helper. `run_derivatives_shadow.py` opts into these only through `--short-universe top50|21-50`; default Top20 remains unchanged. Store outputs outside the live report tree.

**Tech Stack:** Python 3.11, pandas, numpy, pytest, existing Atlas20 derivatives engine and CMC/Bitget readers.

**Spec:** `docs/superpowers/specs/2026-12-03-ls105-short-top50-universe-design.md`

## Global Constraints

Use `.venv/bin/python` for Python. Do not alter live LS104 parameters, current target/state/journal, positions or stops. Historical CMC membership must be point in time. Treat recent Bitget exact funding and older Binance proxy as separate evidence. Commit only code/tests/design/research conclusions, never runtime production state.

---

### Task 1: Universe semantics and regression tests

**Files:**
- Modify: `src/atlas20/derivatives/signals.py`
- Modify: `src/atlas20/derivatives/top50_readiness.py`
- Test: `tests/test_derivatives_signals.py`, `tests/test_top50_readiness.py`

**Interfaces:** `build_cross_sectional_weak_short_schedule(..., short_universe="top20")`; `bind_executable_top20_history(..., short_universe="top20", ready_members=...)`; `load_ready_top50_history(...)` returning a distinct record type.

- [ ] Add failing tests proving default Top20 is unchanged, Top50 selects the weakest eligible rank-21 coin, `21-50` rejects a Top20 weak coin, and current H5 holdings remain excluded.
- [ ] Run the tests and confirm `short_universe`/Top50 binding are missing before implementation.
- [ ] Implement minimal rank filtering plus authenticated READY Top50 binding without changing long Top20 membership.
- [ ] Run both test files and existing shadow tests.

### Task 2: Explicit research runner option and provenance

**Files:**
- Modify: `scripts/run_derivatives_shadow.py`, `scripts/run_h5_regime_short_router.py`
- Test: `tests/test_run_derivatives_shadow.py`

**Interfaces:** CLI `--short-universe top20|top50|21-50`; manifests and reports record the selected mode; READY evidence preserves every member consumed by the short pool.

- [ ] Add failing tests for default compatibility, invalid modes and exact manifest/report provenance.
- [ ] Confirm failures, then thread the option only into the bear weak-four scheduler; do not change funding-exit.
- [ ] Run focused tests and `make lint`, `make typecheck`.
- [ ] Commit the reviewed implementation on `research/short-top50-universe`.

### Task 3: Latest OOS and full-history controlled trials

**Files:**
- Create: `/tmp/atlas20_short_top50_20261203/<trial>/{manifest,summary,targets,trades}.json/csv`
- Modify: `RESEARCH.md`

- [ ] Run latest exact-funding baseline/LS105/LS106 at 20bps with current READY inputs and check hard audits.
- [ ] Run full-history baseline/LS105/LS106 at 20/50/100bps using the explicitly labelled proxy-funding protocol.
- [ ] Compare metrics, annual/rolling returns, stops/liquidations/fees/funding and constituent changes; run the predeclared lookback neighborhood and rolling-window diagnostic.
- [ ] Record all results and rejected limitations in `RESEARCH.md`, with no live promotion.

### Task 4: Verification, review and publication

**Files:**
- Modify: relevant test/source/doc files only

- [ ] Run `make test`, `make lint`, `make typecheck`, frontend tests and `git diff --check`.
- [ ] Review that no production runtime state was staged and that the latest data was actually used.
- [ ] Commit research conclusions separately, push `research/short-top50-universe`, then fast-forward `main` only after confirming the worktree is clean and production jobs are idle.
