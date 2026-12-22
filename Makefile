VENV ?= .venv
PYTHON := $(VENV)/bin/python
PIP := $(PYTHON) -m pip
VENV_STAMP := $(VENV)/.installed

.PHONY: setup dev test test-fast lint typecheck build build-dashboard serve-dashboard export-dashboard-snapshot docker-build backup storage openapi load-test protect-logs install-launchd status-launchd install-systemd status-systemd clean record-capital-flow derivatives-live derivatives-live-data derivatives-ls45-signal derivatives-ls104-signal derivatives-l106-signal top50-readiness top50-readiness-unlocked top50-readiness-check derivatives-notify-ls104 derivatives-notify-l106 derivatives-live-ls104 derivatives-live-l106 prepare-live-ls104 prepare-live-l106 publish-live-preparation-ls104 publish-live-preparation-l106 execution-plan-live-ls104 execution-plan-l106 execution-plan-live-l106 execute-plan-ls104 execute-plan-l106 execute-live-plan-ls104 execute-live-plan-l106 protect-live-ls104 protect-live-l106 reconcile-live-ls104 reconcile-live-l106 shadow-l106-mindof shadow-l107-mincore audit-data audit-data-chain audit-data-ls104 audit-data-l106 audit-market-cap-gaps audit-market-cap-gaps-l106 audit-signal audit-signal-ls104 audit-signal-l106 audit-symbols audit-symbols-ls104 audit-symbols-l106 audit-live audit-live-ls104 audit-live-l106 audit-accounting-ls104 audit-accounting-l106 audit-contract-specs-ls104 audit-contract-specs-l106 audit-funding-semantics-ls104 audit-funding-publication-boundary-ls104

$(PYTHON):
	python -m venv $(VENV)

$(VENV_STAMP): pyproject.toml $(PYTHON)
	$(PYTHON) -m pip install --upgrade pip
	$(PIP) install -e ".[dev]"
	touch $(VENV_STAMP)

setup: $(VENV_STAMP)

dev: $(VENV_STAMP)
	PYTHONPATH=src $(PYTHON) -m uvicorn atlas20.api.app:create_app --factory --reload --host 127.0.0.1 --port 8000

test: $(VENV_STAMP)
	$(PYTHON) -m pytest tests/ -q
	npm --prefix apps/web test -- --run

test-fast: $(VENV_STAMP)
	$(PYTHON) -m pytest tests/ -x -q --ff

lint: $(VENV_STAMP)
	$(PYTHON) -m ruff check src tests
	npm --prefix apps/web run lint

# typecheck mirrors CI's strict API mypy scope.
typecheck: $(VENV_STAMP)
	$(PYTHON) -m mypy --strict src/atlas20/api
	npm --prefix apps/web run typecheck

build:
	npm --prefix apps/web run build

build-dashboard:
	npm --prefix apps/web run build

ATLAS20_HOST ?= 127.0.0.1
ATLAS20_PORT ?= 8788
ATLAS20_ROOT_PATH ?=

serve-dashboard: $(VENV_STAMP)
	ATLAS20_HOST="$(ATLAS20_HOST)" ATLAS20_PORT="$(ATLAS20_PORT)" ATLAS20_ROOT_PATH="$(ATLAS20_ROOT_PATH)" /bin/sh ops/run_dashboard_server.sh $(ARGS)

export-dashboard-snapshot: $(VENV_STAMP)
	$(PYTHON) scripts/export_dashboard_snapshot.py $(ARGS)

docker-build:
	docker compose build

backup: $(VENV_STAMP)
	$(PYTHON) -m atlas20.api.backup

storage: $(VENV_STAMP)
	$(PYTHON) -m atlas20.api.storage

openapi: $(VENV_STAMP)
	$(PYTHON) -m atlas20.api.openapi

load-test: $(VENV_STAMP)
	$(PYTHON) scripts/load_test_api.py --rps 100 --duration-seconds 60 --p95-ms 200

# Refresh the CMC/Binance cache and rebuild the processed PIT panel.  The
# derivatives signal reads data/processed/panel_daily.csv, so this must run on
# every host that serves the daily broadcast (mirrors the macOS launchd job).
refresh-data: $(VENV_STAMP)
	$(PYTHON) scripts/download_data.py --config config/base.yaml
	$(PYTHON) scripts/build_datasets.py --config config/base.yaml

# Executable Top50 data readiness. The single chain uses the locking target;
# the unlocked and check-only forms remain manual diagnostics, not extra daily
# jobs or duplicate readiness gates.
TOP50_READINESS_STATE ?= data/top50_readiness_state.json
TOP50_READINESS_REPORTS ?= reports/top50_data_readiness
TOP50_READINESS_LOCK ?= data/derivatives_execution.lock
TOP50_READINESS_LOCK_ARGS = $(if $(ATLAS20_EXECUTION_LOCK_HELD),--no-lock,--lock-file $(TOP50_READINESS_LOCK) --wait-seconds 900)

top50-readiness: $(VENV_STAMP)
	$(PYTHON) scripts/run_top50_readiness.py \
		--state-file $(TOP50_READINESS_STATE) \
		--reports-dir $(TOP50_READINESS_REPORTS) \
		$(TOP50_READINESS_LOCK_ARGS) $(ARGS)

top50-readiness-unlocked: $(VENV_STAMP)
	$(PYTHON) scripts/run_top50_readiness.py \
		--state-file $(TOP50_READINESS_STATE) \
		--reports-dir $(TOP50_READINESS_REPORTS) \
		--no-lock $(ARGS)

top50-readiness-check: $(VENV_STAMP)
	$(PYTHON) scripts/run_top50_readiness.py \
		--reports-dir $(TOP50_READINESS_REPORTS) \
		--check-current

# Shared derivatives live chain.  The selected profile produces a frozen
# research wrapper from Bitget mark candles; it is never parameter-selected by
# this target.  Keep the raw directory stable so daily downloads append to one
# resumable cache and every live artifact points at the same identity.
DERIVATIVES_LIVE_RAW_DIR ?= data/raw/bitget_derivatives/merged_oos_20261112
DERIVATIVES_LIVE_MARK_WAIT_SECONDS ?= 180
DERIVATIVES_LIVE_FUNDING_WAIT_SECONDS ?= 180
DERIVATIVES_LIVE_MARK_POLL_SECONDS ?= 30
REFRESH_MAX_ATTEMPTS ?= 5
REFRESH_RETRY_DELAY_SECONDS ?= 240
REFRESH_ARGS ?=
AUDIT_REQUIRED_LEVERAGE ?= 2.0
AUDIT_SYMBOL_OUT ?= reports/ls45_live_g125_live/venue_symbol_audit.json

derivatives-live-data: $(VENV_STAMP)
	$(PYTHON) scripts/download_bitget_derivatives_data.py \
		--output-dir $(DERIVATIVES_LIVE_RAW_DIR) \
		--start $(shell $(PYTHON) -c "import datetime;print((datetime.datetime.now(datetime.UTC)-datetime.timedelta(days=3)).date())") \
		--end $(shell $(PYTHON) -c "import datetime;print((datetime.datetime.now(datetime.UTC)+datetime.timedelta(days=1)).date())") \
		--types mark,market \
		--wait-for-live-mark-seconds $(DERIVATIVES_LIVE_MARK_WAIT_SECONDS) \
		--wait-for-live-funding-seconds $(DERIVATIVES_LIVE_FUNDING_WAIT_SECONDS) \
		--wait-for-live-mark-poll-seconds $(DERIVATIVES_LIVE_MARK_POLL_SECONDS) \
		--execution-utc 01:05

derivatives-ls45-signal: $(VENV_STAMP)
	$(PYTHON) scripts/run_ls45_live_signal.py

derivatives-live: $(VENV_STAMP)
	$(PYTHON) scripts/refresh_daily_data.py --config config/base.yaml --wait-seconds 300
	$(MAKE) derivatives-live-data
	$(MAKE) top50-readiness
	$(MAKE) derivatives-ls45-signal
	$(MAKE) audit-data-chain
	$(MAKE) audit-data
	$(MAKE) audit-symbols
	$(MAKE) audit-signal
	$(PYTHON) scripts/execute_live_plan.py --live --notify --require-isolated $(ARGS)

# LS104 is the owner-approved aggressive track.  It is deliberately a
# separate artifact/state family: LS45-G125 files are never overwritten.
LS104_SPEC ?= PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090
LS104_TARGETS ?= reports/ls45_live_g175/oos_targets.csv
LS104_MANIFEST ?= reports/ls45_live_g175/manifest.json
LS104_STATE ?= data/ls45_g175_execution_state.json
LS104_JOURNAL ?= reports/ls45_live_g175_live/journal.csv
LS104_AUDIT ?= reports/ls45_live_g175_live/audit.json
LS104_SIGNAL_EQUIVALENCE ?= reports/ls45_live_g175_live/signal_equivalence.json
LS104_KILL ?= data/ls45_g175_execution.KILL
LS104_LOCK ?= data/derivatives_execution.lock
LS104_LOCK_WAIT_SECONDS ?= 60
LS104_PLAN_STATE ?= data/ls45_g175_plan_state.json
LS104_PREPARED ?= reports/ls45_live_g175_live/prepared.json
LS104_TELEGRAM_STATE ?= data/ls45_g175_telegram_state.json
LS104_BOOTSTRAP_ARG = $(if $(wildcard $(LS104_STATE)),,--bootstrap-track)
LS104_EXTRA_EXEC_ARGS ?=
AUDIT_DATA_CHAIN_ARGS ?=
LS104_PRIOR_ORDER_REGISTRY ?= reports/ls45_live_g175_live/prior_track_order_registry.json
LS104_ACKNOWLEDGED_RESTATEMENTS ?= reports/ls45_live_g175_live/acknowledged_restatements.json
LS104_TRACK_PROFILE = $(if $(ATLAS20_TRACK_PROFILE),$(ATLAS20_TRACK_PROFILE),$(shell [ -r config/track.env ] && sh -c '. ./config/track.env && printf "%s" "$$ATLAS20_TRACK_PROFILE"' 2>/dev/null))


# Rebuild the frozen LS104 ledger without downloading.  When the UTC day has
# just rolled over and the panel/01:00 mark are not ready yet, an end-date pin
# is the last fully evaluated signal day; it lets the same target ledger be
# audited repeatedly while the data chain catches up.
LS104_SIGNAL_END_DATE ?= $(shell $(PYTHON) -S scripts/resolve_signal_end_date.py --panel data/processed/panel_daily.csv --raw-dir $(DERIVATIVES_LIVE_RAW_DIR) --execution-utc 01:05 2>/dev/null || true)

derivatives-ls104-signal: $(VENV_STAMP)
	$(PYTHON) scripts/run_ls45_live_signal.py --track ls104-g175-m090 --allow-final-provisional-fill $(if $(LS104_SIGNAL_END_DATE),--end-date $(LS104_SIGNAL_END_DATE))


derivatives-notify-ls104: $(VENV_STAMP)
	$(PYTHON) scripts/send_derivatives_signal.py \
		--targets-file $(LS104_TARGETS) \
		--spec $(LS104_SPEC) \
		--state-file $(LS104_TELEGRAM_STATE) \
		--execution-state-file $(LS104_STATE) $(ARGS)


audit-data-ls104: $(VENV_STAMP)
	$(PYTHON) scripts/audit_derivatives_data.py \
		--manifest $(LS104_MANIFEST) \
		--targets-file $(LS104_TARGETS) \
		--json-out reports/ls45_live_g175/data_audit.json \
		--markdown-out reports/ls45_live_g175/data_audit.md \
		--required-leverage 4.0 \
		--require-all-funding-fresh \
		--execution-utc 01:05
	$(MAKE) audit-market-cap-gaps


audit-contract-specs-ls104: $(VENV_STAMP)
	$(PYTHON) scripts/audit_contract_spec_snapshots.py --targets-file $(LS104_TARGETS)


audit-funding-semantics-ls104: $(VENV_STAMP)
	$(PYTHON) scripts/audit_bitget_funding_semantics.py


audit-funding-publication-boundary-ls104: $(VENV_STAMP)
	@test -n "$(FUNDING_SETTLEMENT)" || (echo "FUNDING_SETTLEMENT is required, e.g. FUNDING_SETTLEMENT=2026-11-16T16:00:00Z" >&2; exit 2)
	$(PYTHON) scripts/audit_bitget_funding_publication.py \
		--expected-settlement $(FUNDING_SETTLEMENT) \
		--json-out reports/ls45_live_g175/funding_publication_boundary_probe.json


audit-market-cap-gaps: $(VENV_STAMP)
	$(PYTHON) scripts/audit_market_cap_gaps.py \
		--config config/base.yaml \
		--panel data/processed/panel_daily.csv \
		--csv-out reports/ls45_live_g175/market_cap_gaps.csv \
		--json-out reports/ls45_live_g175/market_cap_gaps.json


audit-symbols-ls104: $(VENV_STAMP)
	$(PYTHON) scripts/audit_venue_symbols.py \
		--required-leverage 4.0 \
		--out reports/ls45_live_g175_live/venue_symbol_audit.json


audit-signal-ls104: $(VENV_STAMP)
	$(PYTHON) scripts/audit_signal_equivalence.py \
		--targets-file $(LS104_TARGETS) \
		--manifest-file $(LS104_MANIFEST) \
		--json-out $(LS104_SIGNAL_EQUIVALENCE) \
		--track ls104-g175-m090 \
		--execution-state-file $(LS104_STATE) \
		--acknowledged-restatements $(LS104_ACKNOWLEDGED_RESTATEMENTS)


audit-accounting-ls104: $(VENV_STAMP)
	$(PYTHON) scripts/audit_derivatives_accounting.py \
		--output-dir reports/ls45_live_g175 \
		--raw-dir $(DERIVATIVES_LIVE_RAW_DIR) \
		--initial-capital 500 \
		--cost-bps 20 \
		--max-gross 1.75 \
		--json-out reports/ls45_live_g175/accounting_audit.json


audit-live-ls104: $(VENV_STAMP)
	$(PYTHON) scripts/audit_live_track.py \
		--spec $(LS104_SPEC) \
		--targets-file $(LS104_TARGETS) \
		--manifest-file $(LS104_MANIFEST) \
		--state-file $(LS104_STATE) \
		--journal-file $(LS104_JOURNAL) \
		--prior-track-registry $(LS104_PRIOR_ORDER_REGISTRY) \
		--acknowledged-restatements $(LS104_ACKNOWLEDGED_RESTATEMENTS) \
		--json-out $(LS104_AUDIT)


execute-live-plan-ls104: $(VENV_STAMP)
	ATLAS20_TRACK_PROFILE="$(LS104_TRACK_PROFILE)" $(PYTHON) scripts/execute_live_plan.py \
		--live --notify --require-isolated --require-prepared \
		--prepared-receipt $(LS104_PREPARED) \
		--spec $(LS104_SPEC) \
		--targets-file $(LS104_TARGETS) \
		--manifest-file $(LS104_MANIFEST) \
		--state-file $(LS104_STATE) \
		--journal-file $(LS104_JOURNAL) \
		--json-out reports/ls45_live_g175_live/latest.json \
		--kill-switch $(LS104_KILL) \
		--lock-file $(LS104_LOCK) \
		--lock-wait-seconds $(LS104_LOCK_WAIT_SECONDS) \
		--leverage 4.0 \
		--max-gross-multiple 1.75 \
		--max-margin-utilization 0.90 $(LS104_BOOTSTRAP_ARG) $(LS104_EXTRA_EXEC_ARGS) $(ARGS)

# 08:18 Beijing: prepare and audit the exact book used at the 09:05 fill.
# No order-placing command belongs to this target. Publication is the final
# action, so a failed refresh, signal or audit cannot produce a valid receipt.
prepare-live-ls104: $(VENV_STAMP)
	$(PYTHON) scripts/refresh_daily_data.py --config config/base.yaml --wait-seconds 300 --max-attempts $(REFRESH_MAX_ATTEMPTS) --retry-delay-seconds $(REFRESH_RETRY_DELAY_SECONDS) $(REFRESH_ARGS)
	$(MAKE) derivatives-live-data
	$(MAKE) top50-readiness ARGS=
	$(MAKE) derivatives-ls104-signal
	$(MAKE) audit-data-chain AUDIT_DATA_CHAIN_ARGS="--max-panel-lag-days 0"
	$(MAKE) audit-data-ls104
	$(MAKE) audit-symbols-ls104
	$(MAKE) audit-contract-specs-ls104
	$(MAKE) audit-signal-ls104
	$(MAKE) publish-live-preparation-ls104

publish-live-preparation-ls104: $(VENV_STAMP)
	@test -n "$(LS104_TRACK_PROFILE)" || (echo "ATLAS20_TRACK_PROFILE is required" >&2; exit 1)
	$(PYTHON) scripts/live_execution_preparation.py \
		--receipt $(LS104_PREPARED) \
		--targets-file $(LS104_TARGETS) \
		--manifest-file $(LS104_MANIFEST) \
		--track "$(LS104_TRACK_PROFILE)" \
		--spec "$(LS104_SPEC)"
	-ATLAS20_TRACK_PROFILE="$(LS104_TRACK_PROFILE)" $(PYTHON) scripts/export_dashboard_snapshot.py --quiet

# Manual catch-up deliberately runs both phases. The scheduled 09:05 wrapper
# calls only execute-live-plan-ls104 with its preparation binding enabled.
derivatives-live-ls104: $(VENV_STAMP)
	$(MAKE) prepare-live-ls104 ARGS=
	$(MAKE) execute-live-plan-ls104 LS104_EXTRA_EXEC_ARGS="$(if $(findstring --allow-late-execution,$(ARGS)),,--allow-late-execution)"

# L106 Pure-Long De-Overfit is the active owner-approved live track.
# State and journals are strictly isolated from LS104-G175-M090 and LS45-G125.
L106_SPEC ?= PR2026-12-L106-PURELONG-SMOOTH-G125-M090
L106_MINDOF_SPEC ?= PR2026-12-L106-PURELONG-MINDOF-G125-M090
L106_MINDOF_OUTPUT_DIR ?= reports/l106_shadow_mindof_g125
L107_MINCORE_SPEC ?= PR2026-12-L107-PURELONG-MINCORE-DUALOHLC-SHADOW
L107_MINCORE_OUTPUT_DIR ?= reports/l107_shadow_mincore
L106_TARGETS ?= reports/l106_live_g125/oos_targets.csv
L106_MANIFEST ?= reports/l106_live_g125/manifest.json
L106_STATE ?= data/l106_g125_execution_state.json
L106_TELEGRAM_STATE ?= data/l106_g125_telegram_state.json
L106_PLAN_STATE ?= data/l106_g125_plan_state.json
L106_JOURNAL ?= reports/l106_live_g125_live/journal.csv
L106_PREPARED ?= reports/l106_live_g125_live/prepared.json
L106_AUDIT ?= reports/l106_live_g125_live/audit.json
L106_HEALTH ?= reports/l106_live_g125_live/health.json
L106_SIGNAL_EQUIVALENCE ?= reports/l106_live_g125_live/signal_equivalence.json
L106_PRIOR_ORDER_REGISTRY ?= reports/l106_live_g125_live/prior_track_order_registry.json
L106_ACKNOWLEDGED_RESTATEMENTS ?= reports/l106_live_g125_live/acknowledged_restatements.json
L106_KILL ?= data/l106_g125_execution.KILL
L106_LOCK ?= data/derivatives_execution.lock
L106_LOCK_WAIT_SECONDS ?= 60
L106_BOOTSTRAP_ARG = $(if $(wildcard $(L106_STATE)),,--bootstrap-track)
L106_STATE_EXEC_ARG = $(if $(wildcard $(L106_STATE)),--execution-state-file $(L106_STATE),)
L106_EXTRA_EXEC_ARGS ?=
L106_TRACK_PROFILE = $(if $(ATLAS20_TRACK_PROFILE),$(ATLAS20_TRACK_PROFILE),$(shell [ -r config/track.env ] && sh -c '. ./config/track.env && printf "%s" "$$ATLAS20_TRACK_PROFILE"' 2>/dev/null))
L106_SIGNAL_END_DATE ?= $(shell $(PYTHON) -S scripts/resolve_signal_end_date.py --panel data/processed/panel_daily.csv --raw-dir $(DERIVATIVES_LIVE_RAW_DIR) --execution-utc 01:05 2>/dev/null || true)

derivatives-l106-signal: $(VENV_STAMP)
	$(PYTHON) scripts/run_ls45_live_signal.py --track l106-purelong-g125-m090 --allow-final-provisional-fill $(if $(L106_SIGNAL_END_DATE),--end-date $(L106_SIGNAL_END_DATE))

derivatives-notify-l106: $(VENV_STAMP)
	$(PYTHON) scripts/send_derivatives_signal.py \
		--targets-file $(L106_TARGETS) \
		--spec $(L106_SPEC) \
		--state-file $(L106_TELEGRAM_STATE) \
		$(L106_STATE_EXEC_ARG) $(ARGS)

audit-market-cap-gaps-l106: $(VENV_STAMP)
	$(PYTHON) scripts/audit_market_cap_gaps.py \
		--config config/base.yaml \
		--panel data/processed/panel_daily.csv \
		--csv-out reports/l106_live_g125/market_cap_gaps.csv \
		--json-out reports/l106_live_g125/market_cap_gaps.json

audit-data-l106: $(VENV_STAMP)
	$(PYTHON) scripts/audit_derivatives_data.py \
		--manifest $(L106_MANIFEST) \
		--targets-file $(L106_TARGETS) \
		--json-out reports/l106_live_g125/data_audit.json \
		--markdown-out reports/l106_live_g125/data_audit.md \
		--required-leverage 4.0 \
		--execution-utc 01:05
	$(MAKE) audit-market-cap-gaps-l106

audit-contract-specs-l106: $(VENV_STAMP)
	$(PYTHON) scripts/audit_contract_spec_snapshots.py \
		--targets-file $(L106_TARGETS) \
		--json-out reports/l106_live_g125/contract_spec_snapshots.json

audit-symbols-l106: $(VENV_STAMP)
	$(PYTHON) scripts/audit_venue_symbols.py \
		--required-leverage 4.0 \
		--out reports/l106_live_g125_live/venue_symbol_audit.json

audit-signal-l106: $(VENV_STAMP)
	$(PYTHON) scripts/audit_signal_equivalence.py \
		--targets-file $(L106_TARGETS) \
		--manifest-file $(L106_MANIFEST) \
		--json-out $(L106_SIGNAL_EQUIVALENCE) \
		--track l106-purelong-g125-m090 \
		$(L106_STATE_EXEC_ARG) \
		--acknowledged-restatements $(L106_ACKNOWLEDGED_RESTATEMENTS)

audit-accounting-l106: $(VENV_STAMP)
	$(PYTHON) scripts/audit_derivatives_accounting.py \
		--output-dir reports/l106_live_g125 \
		--raw-dir $(DERIVATIVES_LIVE_RAW_DIR) \
		--initial-capital 500 \
		--cost-bps 20 \
		--max-gross 1.25 \
		--json-out reports/l106_live_g125/accounting_audit.json

audit-live-l106: $(VENV_STAMP)
	$(PYTHON) scripts/audit_live_track.py \
		--spec $(L106_SPEC) \
		--targets-file $(L106_TARGETS) \
		--manifest-file $(L106_MANIFEST) \
		--state-file $(L106_STATE) \
		--journal-file $(L106_JOURNAL) \
		--prior-track-registry $(L106_PRIOR_ORDER_REGISTRY) \
		--acknowledged-restatements $(L106_ACKNOWLEDGED_RESTATEMENTS) \
		--json-out $(L106_AUDIT)

execute-live-plan-l106: $(VENV_STAMP)
	ATLAS20_TRACK_PROFILE="$(L106_TRACK_PROFILE)" $(PYTHON) scripts/execute_live_plan.py \
		--live --notify --require-isolated --require-prepared \
		--prepared-receipt $(L106_PREPARED) \
		--spec $(L106_SPEC) \
		--targets-file $(L106_TARGETS) \
		--manifest-file $(L106_MANIFEST) \
		--state-file $(L106_STATE) \
		--journal-file $(L106_JOURNAL) \
		--json-out reports/l106_live_g125_live/latest.json \
		--kill-switch $(L106_KILL) \
		--lock-file $(L106_LOCK) \
		--lock-wait-seconds $(L106_LOCK_WAIT_SECONDS) \
		--leverage 4.0 \
		--max-gross-multiple 1.25 \
		--max-margin-utilization 0.90 $(L106_BOOTSTRAP_ARG) $(L106_EXTRA_EXEC_ARGS) $(ARGS)

prepare-live-l106: $(VENV_STAMP)
	$(PYTHON) scripts/refresh_daily_data.py --config config/base.yaml --wait-seconds 300 --max-attempts $(REFRESH_MAX_ATTEMPTS) --retry-delay-seconds $(REFRESH_RETRY_DELAY_SECONDS) $(REFRESH_ARGS)
	$(MAKE) derivatives-live-data
	$(MAKE) top50-readiness ARGS=
	$(MAKE) derivatives-l106-signal
	$(MAKE) audit-data-chain AUDIT_DATA_CHAIN_ARGS="--max-panel-lag-days 0"
	$(MAKE) audit-data-l106
	$(MAKE) audit-symbols-l106
	$(MAKE) audit-contract-specs-l106
	$(MAKE) audit-signal-l106
	$(MAKE) publish-live-preparation-l106

publish-live-preparation-l106: $(VENV_STAMP)
	@test -n "$(L106_TRACK_PROFILE)" || (echo "ATLAS20_TRACK_PROFILE is required" >&2; exit 1)
	$(PYTHON) scripts/live_execution_preparation.py \
		--receipt $(L106_PREPARED) \
		--targets-file $(L106_TARGETS) \
		--manifest-file $(L106_MANIFEST) \
		--track "$(L106_TRACK_PROFILE)" \
		--spec "$(L106_SPEC)"
	-ATLAS20_TRACK_PROFILE="$(L106_TRACK_PROFILE)" $(PYTHON) scripts/export_dashboard_snapshot.py --quiet

derivatives-live-l106: $(VENV_STAMP)
	$(MAKE) prepare-live-l106 ARGS=
	$(MAKE) execute-live-plan-l106 L106_EXTRA_EXEC_ARGS="$(if $(findstring --allow-late-execution,$(ARGS)),,--allow-late-execution)"

execution-plan-l106: $(VENV_STAMP)
	$(PYTHON) scripts/plan_live_execution.py \
		--equity $(or $(EQUITY),1000) \
		--spec $(L106_SPEC) \
		--targets-file $(L106_TARGETS) \
		--manifest-file $(L106_MANIFEST) \
		--state-file $(L106_PLAN_STATE) \
		--leverage 4.0 \
		--max-gross-multiple 1.25 \
		--max-margin-utilization 0.90 \
		--cost-bps 20.0 $(ARGS)

execution-plan-live-l106: $(VENV_STAMP)
	$(PYTHON) scripts/plan_live_execution.py \
		--live --notify \
		--spec $(L106_SPEC) \
		--targets-file $(L106_TARGETS) \
		--manifest-file $(L106_MANIFEST) \
		--state-file $(L106_PLAN_STATE) \
		--execution-state-file $(L106_STATE) \
		--leverage 4.0 \
		--max-gross-multiple 1.25 \
		--max-margin-utilization 0.90 \
		--cost-bps 20.0 $(L106_BOOTSTRAP_ARG) $(ARGS)

execute-plan-l106: $(VENV_STAMP)
	$(PYTHON) scripts/execute_live_plan.py \
		--spec $(L106_SPEC) \
		--targets-file $(L106_TARGETS) \
		--manifest-file $(L106_MANIFEST) \
		--state-file $(L106_STATE) \
		--journal-file $(L106_JOURNAL) \
		--kill-switch $(L106_KILL) \
		--lock-file $(L106_LOCK) \
		--leverage 4.0 \
		--max-gross-multiple 1.25 \
		--max-margin-utilization 0.90 $(L106_BOOTSTRAP_ARG) $(ARGS)

protect-live-l106: $(VENV_STAMP)
	$(PYTHON) scripts/execute_live_plan.py \
		--live --notify --require-isolated --protect-only \
		--spec $(L106_SPEC) \
		--targets-file $(L106_TARGETS) \
		--manifest-file $(L106_MANIFEST) \
		--state-file $(L106_STATE) \
		--journal-file $(L106_JOURNAL) \
		--json-out reports/l106_live_g125_live/latest.json \
		--kill-switch $(L106_KILL) \
		--lock-file $(L106_LOCK) \
		--leverage 4.0 \
		--max-gross-multiple 1.25 \
		--max-margin-utilization 0.90 $(ARGS)

reconcile-live-l106: $(VENV_STAMP)
	$(PYTHON) scripts/execute_live_plan.py \
		--live --notify --reconcile-only \
		--spec $(L106_SPEC) \
		--state-file $(L106_STATE) \
		--journal-file $(L106_JOURNAL) \
		--json-out reports/l106_live_g125_live/reconcile.json \
		--kill-switch $(L106_KILL) \
		--lock-file $(L106_LOCK) $(ARGS)

shadow-l106-mindof: $(VENV_STAMP)
	$(PYTHON) scripts/run_derivatives_shadow.py \
		--config config/base.yaml \
		--trial-id $(L106_MINDOF_SPEC) \
		--tracked-spec $(L106_MINDOF_SPEC) \
		--short-scale 0.0 \
		--raw-dir $(DERIVATIVES_LIVE_RAW_DIR) \
		--warmup-raw-dir data/raw/bitget_derivatives/merged_20261009 \
		--market-raw-dir $(DERIVATIVES_LIVE_RAW_DIR) \
		--warmup-market-raw-dir data/raw/bitget_derivatives/merged_market_20261009 \
		--require-market-fills \
		--start-date 2026-09-22 \
		--warmup-start 2021-01-01 \
		--cost-bps 20 \
		--max-margin-utilization 0.90 \
		--venue-leverage 4.0 \
		--capital 1000 \
		--engine-capital 500 \
		--execution-hour 1 \
		--execution-minute 5 \
		--execution-price-snap floor \
		--contract-specs-from-symbol-map \
		--preserve-existing-target-events \
		--min-rebalance-usdt 5 \
		--normalize-isolated-margin daily \
		--max-total-gross 1.25 \
		--funding-source bitget-exact \
		--funding-missing-policy error \
		--top50-readiness reports/top50_data_readiness/latest_ready.json \
		--require-top50-current-inputs \
		--allow-final-provisional-fill \
		$(if $(L106_SIGNAL_END_DATE),--end-date $(L106_SIGNAL_END_DATE)) \
		--output-dir $(L106_MINDOF_OUTPUT_DIR) $(ARGS)

shadow-l107-mincore: $(VENV_STAMP)
	$(PYTHON) scripts/run_l107_dual_ohlc_shadow.py \
		--config config/base.yaml \
		--raw-dir $(DERIVATIVES_LIVE_RAW_DIR) \
		--warmup-raw-dir data/raw/bitget_derivatives/merged_20261009 \
		--market-raw-dir $(DERIVATIVES_LIVE_RAW_DIR) \
		--warmup-market-raw-dir data/raw/bitget_derivatives/merged_market_20261009 \
		--top50-readiness reports/top50_data_readiness/latest_ready.json \
		$(if $(L106_SIGNAL_END_DATE),--end-date $(L106_SIGNAL_END_DATE)) \
		--output-dir $(L107_MINCORE_OUTPUT_DIR) $(ARGS)

# Legacy L125 research refresher. The live chain above no longer calls these
# targets; they remain only for reproducing the previous research track.
# The start date has to roll: the downloader caches per window start, so a
# fixed start would mark the window complete once and then never extend the
# candles again (which silently froze the OOS clock on 2026-10-09).
derivatives-oos-data: $(VENV_STAMP)
	$(PYTHON) scripts/download_bitget_derivatives_data.py \
		--output-dir data/raw/bitget_derivatives/merged_oos_20261009 \
		--start $(shell $(PYTHON) -c "import datetime;print((datetime.datetime.now(datetime.UTC)-datetime.timedelta(days=3)).date())") \
		--end $(shell $(PYTHON) -c "import datetime;print((datetime.datetime.now(datetime.UTC)+datetime.timedelta(days=1)).date())") \
		--types mark

derivatives-oos: $(VENV_STAMP)
	$(PYTHON) scripts/run_derivatives_oos.py

# The sender refuses to run without an explicit --spec, so an unspecified
# invocation can never report a rollback book while L106 is live.
derivatives-signal: $(VENV_STAMP)
	$(PYTHON) scripts/send_derivatives_signal.py --dry-run --spec $(or $(SIGNAL_SPEC),$(L106_SPEC))

# Live execution planning sized from the real balance (manual, dry by default).
# EQUITY=500 make execution-plan        -> plan from a manual equity number
# make execution-plan-live              -> read the Bitget UTA account, notify
execution-plan: $(VENV_STAMP)
	$(PYTHON) scripts/plan_live_execution.py --equity $(or $(EQUITY),1000)

execution-plan-live: $(VENV_STAMP)
	$(PYTHON) scripts/plan_live_execution.py \
		--live --notify \
		--execution-state-file data/ls45_g125_execution_state.json

# Current LS104 read-only plan and executor dry-run.  Keep the legacy targets
# above untouched for the LS45 fallback, but do not make an operator infer the
# LS104 paths/limits from defaults that intentionally still describe LS45.
execution-plan-live-ls104: $(VENV_STAMP)
	$(PYTHON) scripts/plan_live_execution.py \
		--live --notify \
		--spec $(LS104_SPEC) \
		--targets-file $(LS104_TARGETS) \
		--manifest-file $(LS104_MANIFEST) \
		--state-file $(LS104_PLAN_STATE) \
		--execution-state-file $(LS104_STATE) \
		--leverage 4.0 \
		--max-gross-multiple 1.75 \
		--max-margin-utilization 0.90 \
		--cost-bps 20.0

execute-plan-ls104: $(VENV_STAMP)
	$(PYTHON) scripts/execute_live_plan.py \
		--spec $(LS104_SPEC) \
		--targets-file $(LS104_TARGETS) \
		--manifest-file $(LS104_MANIFEST) \
		--state-file $(LS104_STATE) \
		--journal-file $(LS104_JOURNAL) \
		--kill-switch $(LS104_KILL) \
		--lock-file $(LS104_LOCK) \
		--leverage 4.0 \
		--max-gross-multiple 1.75 \
		--max-margin-utilization 0.90

protect-live-ls104: $(VENV_STAMP)
	$(PYTHON) scripts/execute_live_plan.py \
		--live --notify --require-isolated --protect-only \
		--spec $(LS104_SPEC) \
		--targets-file $(LS104_TARGETS) \
		--manifest-file $(LS104_MANIFEST) \
		--state-file $(LS104_STATE) \
		--journal-file $(LS104_JOURNAL) \
		--json-out reports/ls45_live_g175_live/latest.json \
		--kill-switch $(LS104_KILL) \
		--lock-file $(LS104_LOCK) \
		--leverage 4.0 \
		--max-gross-multiple 1.75 \
		--max-margin-utilization 0.90 $(ARGS)

reconcile-live-ls104: $(VENV_STAMP)
	$(PYTHON) scripts/execute_live_plan.py \
		--live --notify --reconcile-only \
		--spec $(LS104_SPEC) \
		--state-file $(LS104_STATE) \
		--journal-file $(LS104_JOURNAL) \
		--json-out reports/ls45_live_g175_live/reconcile.json \
		--kill-switch $(LS104_KILL) \
		--lock-file $(LS104_LOCK) $(ARGS)

# Automated daily execution: reads the frozen book, sizes it from the real
# balance, places the orders, and reports the *venue's* fills/positions.
# Dry run (no orders) unless --live is passed.
execute-plan: $(VENV_STAMP)
	$(PYTHON) scripts/execute_live_plan.py

execute-plan-live: $(VENV_STAMP)
	$(PYTHON) scripts/execute_live_plan.py --live --notify --require-isolated $(ARGS)

# Record an external account transfer without polluting strategy PnL.
# Usage: make record-capital-flow AMOUNT=400 NOTE='deposit'
record-capital-flow: $(VENV_STAMP)
	@test -n "$(AMOUNT)" || (echo "AMOUNT is required: use AMOUNT=400 or AMOUNT=-100" >&2; exit 2)
	$(PYTHON) scripts/record_capital_flow.py --amount="$(AMOUNT)" --note="$(NOTE)"

# Read-only end-to-end reconciliation: account identities, ledger vs venue
# order history, book vs frozen target, and the selected profile's risk caps.
audit-live: $(VENV_STAMP)
	$(PYTHON) scripts/audit_live_track.py

# Read-only full-universe capability proof: every mapped CMC asset against
# Bitget's live v3 instruments, quotes, long/short order plans and flip plans.
audit-symbols: $(VENV_STAMP)
	$(PYTHON) scripts/audit_venue_symbols.py \
		--required-leverage $(AUDIT_REQUIRED_LEVERAGE) \
		--out $(AUDIT_SYMBOL_OUT)

# Fail-closed reliability audit for the CMC panel, symbol map, contracts,
# Bitget marks and funding. The daily wrapper runs this after the signal book
# is rebuilt and before the executor can place an order.
audit-data: $(VENV_STAMP)
	$(PYTHON) scripts/audit_derivatives_data.py

# Full provider-to-panel audit for the daily live chain.  The derivatives
# audit above checks the execution inputs; this target additionally proves the
# point-in-time universe, provider cross-checks, feed continuity and engine
# missing-return policy from the rebuilt canonical panel.
audit-data-chain: $(VENV_STAMP)
	$(PYTHON) scripts/audit_data_chain.py --config config/base.yaml $(AUDIT_DATA_CHAIN_ARGS)

# Prove the live target book is the same computation as the reviewed
# backtest (rebuild both, compare every overlapping target event).
audit-signal: $(VENV_STAMP)
	$(PYTHON) scripts/audit_signal_equivalence.py

# macOS only: make the launchd logs append-only so cleanup tools cannot delete
# them. The com.atlas20.protect-live-logs agent reruns this at login and every
# five minutes; this target is for immediate application and troubleshooting.
protect-logs:
	/bin/sh ops/protect_live_logs.sh

LAUNCHCTL ?= /bin/launchctl
LAUNCHD_DOMAIN ?= gui/$(shell id -u)
LAUNCHD_AGENTS_DIR ?= $(HOME)/Library/LaunchAgents
LAUNCHD_PLISTS ?= $(sort $(wildcard ops/com.atlas20.*.plist))
LAUNCHD_SCRIPTS ?= ops/run_derivatives_prepare.sh ops/run_derivatives_daily.sh ops/run_live_monitor.sh ops/protect_live_logs.sh
LAUNCHD_PROTECT_LOGS ?= 1
LAUNCHD_PYTHON := $(if $(wildcard $(PYTHON)),$(PYTHON),python3)

# Sync checked-in macOS LaunchAgents into ~/Library/LaunchAgents (0644),
# validate plist/shell syntax and RunAtLoad=false safety gates on all
# calendar-scheduled jobs, and reload cleanly via bootout + bootstrap.
install-launchd:
	@test "$$(uname -s)" = "Darwin" || (echo "install-launchd is macOS-only" >&2; exit 1)
	@test -n "$(LAUNCHD_PLISTS)" || (echo "no ops/com.atlas20.*.plist files found" >&2; exit 1)
	plutil -lint $(LAUNCHD_PLISTS)
	@for script in $(LAUNCHD_SCRIPTS); do \
		test -x "$$script" || (echo "$$script must be executable (chmod +x)" >&2; exit 1); \
		/bin/sh -n "$$script"; \
		/bin/zsh -n "$$script"; \
	done
	@$(LAUNCHD_PYTHON) -c 'import pathlib, plistlib, sys; scheduled = {"com.atlas20.derivatives-prepare", "com.atlas20.derivatives-execute", "com.atlas20.live-monitor"}; bad = [data.get("Label", raw) for raw in sys.argv[1:] for data in [plistlib.loads(pathlib.Path(raw).read_bytes())] if data.get("Label", "") in scheduled and (data.get("RunAtLoad") is not False or bool(data.get("KeepAlive")))]; bad and sys.exit(f"refusing to bootstrap {bad[0]}: RunAtLoad must be false and KeepAlive unset")' $(LAUNCHD_PLISTS)
	mkdir -p "$(LAUNCHD_AGENTS_DIR)"
	@for plist in $(LAUNCHD_PLISTS); do \
		base=$$(basename "$$plist"); \
		dest="$(LAUNCHD_AGENTS_DIR)/$$base"; \
		label=$${base%.plist}; \
		/usr/bin/install -m 0644 "$$plist" "$$dest"; \
		plutil -lint -s "$$dest"; \
		cmp -s "$$plist" "$$dest" || (echo "installed plist drifted after copy: $$dest" >&2; exit 1); \
		"$(LAUNCHCTL)" bootout "$(LAUNCHD_DOMAIN)/$$label" >/dev/null 2>&1 || true; \
		attempt=0; \
		while "$(LAUNCHCTL)" print "$(LAUNCHD_DOMAIN)/$$label" >/dev/null 2>&1; do \
			attempt=$$((attempt + 1)); \
			if [ "$$attempt" -ge 30 ]; then break; fi; \
			sleep 0.1; \
		done; \
		"$(LAUNCHCTL)" bootstrap "$(LAUNCHD_DOMAIN)" "$$dest"; \
		echo "reloaded $(LAUNCHD_DOMAIN)/$$label -> $$dest"; \
	done
	@if [ "$(LAUNCHD_PROTECT_LOGS)" = "1" ]; then /bin/sh ops/protect_live_logs.sh; fi

status-launchd:
	@test "$$(uname -s)" = "Darwin" || (echo "status-launchd is macOS-only" >&2; exit 1)
	@test -n "$(LAUNCHD_PLISTS)" || (echo "no ops/com.atlas20.*.plist files found" >&2; exit 1)
	plutil -lint -s $(LAUNCHD_PLISTS)
	@status_ok=1; \
	for plist in $(LAUNCHD_PLISTS); do \
		base=$$(basename "$$plist"); \
		dest="$(LAUNCHD_AGENTS_DIR)/$$base"; \
		label=$${base%.plist}; \
		if [ ! -f "$$dest" ]; then \
			echo "[MISSING] $$dest" >&2; \
			status_ok=0; \
			continue; \
		fi; \
		plutil -lint -s "$$dest" || status_ok=0; \
		perms=$$(stat -f '%Lp' "$$dest"); \
		if [ "$$perms" != "644" ]; then \
			echo "[PERMS] $$dest has mode $$perms (expected 644)" >&2; \
			status_ok=0; \
		fi; \
		if ! diff -u "$$dest" "$$plist"; then \
			echo "[DRIFT] $$dest differs from $$plist" >&2; \
			status_ok=0; \
		fi; \
		if out=$$("$(LAUNCHCTL)" print "$(LAUNCHD_DOMAIN)/$$label" 2>&1); then \
			summary=$$(printf '%s\n' "$$out" | awk '/^\t(state|pid|runs|last exit code|run interval) = / { sub(/^\t/, ""); printf "%s; ", $$0 }'); \
			summary=$${summary%; }; \
			echo "[OK] $(LAUNCHD_DOMAIN)/$$label ($$summary)"; \
		else \
			echo "[UNLOADED] $(LAUNCHD_DOMAIN)/$$label" >&2; \
			status_ok=0; \
		fi; \
	done; \
	test "$$status_ok" = "1"

SYSTEMCTL ?= systemctl
SYSTEMD_DIR ?= /etc/systemd/system
SYSTEMD_UNITS ?= atlas20-prepare.service atlas20-prepare.timer atlas20-execute.service atlas20-execute.timer atlas20-monitor.service atlas20-monitor.timer atlas20-dashboard.service
REQUIRE_STANDALONE_WEB ?= 0

install-systemd:
	ATLAS20_SYSTEMCTL="$(SYSTEMCTL)" ATLAS20_SYSTEMD_DIR="$(SYSTEMD_DIR)" /bin/sh ops/install_linux_server.sh $(ARGS)

status-systemd:
	@status_ok=1; \
	for unit in $(SYSTEMD_UNITS); do \
		dest="$(SYSTEMD_DIR)/$$unit"; \
		if [ ! -f "$$dest" ]; then \
			echo "[MISSING] $$dest" >&2; \
			status_ok=0; \
			continue; \
		fi; \
		case "$$unit" in \
			atlas20-prepare.timer|atlas20-execute.timer) \
				grep -Fqx "Persistent=false" "$$dest" || { echo "[UNSAFE] $$dest must have Persistent=false" >&2; status_ok=0; }; \
				;; \
		esac; \
		case "$$unit" in \
			*.timer) \
				if state=$$("$(SYSTEMCTL)" is-enabled "$$unit" 2>&1); then \
					echo "[OK] $$unit ($$state)"; \
				else \
					echo "[DISABLED] $$unit ($$state)" >&2; \
					status_ok=0; \
				fi; \
				;; \
			atlas20-dashboard.service) \
				if state=$$("$(SYSTEMCTL)" is-enabled "$$unit" 2>&1); then \
					echo "[OK] $$unit ($$state; standalone :8788 enabled)"; \
				elif [ "$(REQUIRE_STANDALONE_WEB)" = "1" ]; then \
					echo "[DISABLED] $$unit ($$state)" >&2; \
					status_ok=0; \
				else \
					echo "[OK] $$unit (opt-in standalone :8788 disabled; zero-RAM snapshot mode)"; \
				fi; \
				;; \
			*) \
				echo "[OK] $$dest"; \
				;; \
		esac; \
	done; \
	"$(SYSTEMCTL)" list-timers --all 'atlas20-*' --no-pager 2>/dev/null || true; \
	test "$$status_ok" = "1"

derivatives-notify: $(VENV_STAMP)
	$(PYTHON) scripts/send_derivatives_signal.py --spec $(or $(SIGNAL_SPEC),$(L106_SPEC))

clean:
	rm -rf .pytest_cache .mypy_cache apps/web/node_modules apps/web/dist
