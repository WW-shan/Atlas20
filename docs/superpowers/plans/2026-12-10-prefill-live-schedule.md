# 08:05 Prepare / 09:05 Execute Implementation Plan

> **For agentic workers:** Execute in the current checkout with systematic debugging, TDD and verification-before-completion. No sub-agent was requested.

**Goal:** Complete all data, signal and audit work at 08:05 Beijing and run only the bound live executor at 09:05 Beijing.

**Architecture:** The preparation wrapper shares credential/profile loading with the execution wrapper. A successful preparation publishes a content-addressed receipt binding track, targets, manifest, data fingerprint and execution day. The scheduled executor requires that receipt before entering the existing data/account/quote/idempotency gates. Preparation never places an order.

**Tech Stack:** POSIX shell, GNU Make, launchd/systemd, Python 3.11, pytest.

**Spec:** Owner instruction: preparation at 08:05 Beijing, execution at 09:05 Beijing with ample preparation slack.

## Global Constraints

- Use `.venv/bin/python`; do not change proxy configuration.
- Do not weaken current-data, manifest/targets identity, event ownership, idempotency, isolated margin, stop or fill reconciliation checks.
- A missing, stale, future or content-mismatched receipt blocks scheduled execution.
- Preserve the 19:00 read-only monitor and existing manual catch-up behavior.

### Task 1: Receipt contract

- [x] Add failing tests for exact valid binding, wrong target/manifest/data day and wrong execution day.
- [x] Implement a small receipt publisher/validator with atomic publication.
- [x] Run receipt tests.

### Task 2: Two production entry points and schedules

- [x] Replace single-chain schedule expectations with 08:05 prepare and 09:05 execute tests.
- [x] Add prepare wrapper, Make targets and launchd/systemd declarations; retain 09:05 execution wrapper.
- [x] Add `--require-prepared` to the scheduled executor only; fail closed on binding errors.
- [x] Run schedule/executor tests and shell/plist validation.

### Task 3: Real two-phase verification

- [x] Run preparation against real current inputs; inspect the receipt and confirm no order is placed.
- [x] Run the bound live executor after the current fill time and verify account/stops/idempotency.
- [x] Run live/accounting audits and full Python/frontend/lint/type checks.
- [x] Install both launchd jobs, verify exact schedule, update runbook/research, commit and push.
