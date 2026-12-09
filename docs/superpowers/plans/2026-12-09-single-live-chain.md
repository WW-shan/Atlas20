# Single Live Chain Implementation Plan

> **For agentic workers:** Execute task-by-task in the current checkout; no sub-agent has been requested.

**Goal:** Make the 09:05 Beijing job refresh verified inputs, build the frozen signal, audit it once, and execute it without inter-job races or arbitrary late-execution deadlines.

**Architecture:** The existing launchd/systemd execution entry point loads the persisted profile and credentials, then calls the same profile-bound Make chain used manually. Each step exits on failure; the executor remains the only order-placing component and retains its own account, idempotency, margin, stop, fingerprint, and reconciliation gates. The separate 19:00 monitor stays read-only.

**Tech Stack:** POSIX shell, GNU Make, launchd/systemd declarations, Python 3.11/pytest, existing Bitget execution modules.

**Spec:** The owner-approved request in this task: one 09:05 chain, simplified redundant checks, no proxy edits, and no weakening of true data/funds-safety checks.

## Global Constraints

- Use `.venv/bin/python`; do not change proxy configuration.
- Preserve complete point-in-time CMC inputs, frozen manifest/input identity, event ownership, isolated margin, 4x leverage, margin buffers, 20% stops, idempotency, and venue fill reconciliation.
- No stale-data bypass flags in the scheduled chain. No backfill or invented CMC rows.
- Preserve existing generated runtime/report edits; stage only intentional code/config/verification evidence.

### Task 1: Pin the single production topology

**Files:** `tests/test_launchd_derivatives_schedule.py`, `tests/test_launchd_refresh_schedule.py`, `tests/test_systemd_units.py`, `ops/run_derivatives_daily.sh`, `Makefile`, production plist/systemd files.

- [x] Replace tests that require 08:30/08:35 races and receipt handoffs with a failing test for one sequential Make chain.
- [x] Run the focused tests and record the expected failure.
- [x] Put refresh → Bitget inputs → Top50 → frozen signal → required audits → executor in one profile-bound target used by both the wrapper and manual operation.
- [x] Remove the two old production timers and their wrapper/receipt/deadline handoffs; leave the 19:00 read-only monitor intact.
- [x] Run focused schedule tests and shell/plist validation.

### Task 2: Remove arbitrary time-only execution refusal

**Files:** `tests/test_execute_live_plan.py`, `scripts/execute_live_plan.py`.

- [x] Add a failing regression showing a late run with a current manifest and live quotes is not rejected merely for being late, while a future event remains forbidden.
- [x] Remove the elapsed-hours gate from normal execution; keep current-data, target-ownership, event-idempotency, and fresh-quote gates.
- [x] Run execution-plan and window-related tests.

### Task 3: Remove obsolete handoff-only machinery

**Files:** `scripts/refresh_daily_data.py`, `tests/test_refresh_daily_data.py`, obsolete handoff scripts/tests if no non-production users remain.

- [x] Pin removal of the redundant 08:50 signal alarm from the production refresh path.
- [x] Keep the panel file lock, overlap avoidance, and latest-complete-day verification.
- [x] Remove unused receipt/deadline entry points and tests rather than leaving misleading operational code.

### Task 4: Real-data verification and audit

**Files:** `docs/operations/*.md`, `RESEARCH.md`, generated runtime evidence.

- [x] Check the actual CMC/Bitget inputs and account without placing an order.
- [x] Run the full chain through planning/dry-run; inspect proposed orders, signal identity, margin buffers, and stops.
- [x] Run read-only live/accounting/monitor audits and complete Python/frontend checks.
- [x] Install the single launchd job and disable the two obsolete production jobs; prove no duplicate scheduler remains.
- [x] Record the exact results, including any provider outage or unexecuted live-order limitation; commit and push intentional changes.
