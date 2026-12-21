#!/bin/sh
# Atlas20 19:00 Beijing (11:00 UTC) live health monitor wrapper (macOS launchd & Linux systemd).
#
# Read-only: never places orders and never touches the executor's state.
# Runs the audit plus drift/gross/execution-freshness checks and pushes a
# Telegram alert ONLY when something needs attention (silence = healthy).
# If timezone sanity, virtualenv resolution, or Python startup fails before
# monitor_live_track.py can write a fresh health report, notify_live_failure.py
# sends an explicit wrapper failure alert so an unexpected crash is never silent.

set -eu

# Checked-in workstation root for macOS launchd plist contract verification;
# runtime resolves dynamically from $0 unless ATLAS20_PROJECT_ROOT is set.
PROJECT_ROOT="/Users/ww/Project/Atlas20"
SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
REPO_FALLBACK="$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)"

PROJECT_ROOT="${ATLAS20_PROJECT_ROOT:-$REPO_FALLBACK}"
CONFIG_DIR="${ATLAS20_CONFIG_DIR:-$HOME/.config/atlas20}"

BITGET_ENV="$CONFIG_DIR/bitget.env"
TELEGRAM_ENV="$CONFIG_DIR/telegram.env"
TRACK_ENV="$PROJECT_ROOT/config/track.env"

export PATH="/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin${PATH:+:$PATH}"
export MALLOC_ARENA_MAX="${MALLOC_ARENA_MAX:-2}"

HOST_OS="${ATLAS20_HOST_OS:-$(uname -s)}"
if [ -n "${ATLAS20_LOG_HINT:-}" ]; then
  LOG_HINT="$ATLAS20_LOG_HINT"
elif [ "$HOST_OS" = "Linux" ]; then
  LOG_HINT="journalctl -u atlas20-monitor.service -n 100"
else
  LOG_HINT="~/Library/Logs/atlas20-live-monitor.log"
fi

NOTIFY_SCRIPT="$PROJECT_ROOT/scripts/notify_live_failure.py"
if [ ! -f "$NOTIFY_SCRIPT" ] && [ -f "$REPO_FALLBACK/scripts/notify_live_failure.py" ]; then
  NOTIFY_SCRIPT="$REPO_FALLBACK/scripts/notify_live_failure.py"
fi

MONITOR_PYTHON="${ATLAS20_MONITOR_PYTHON:-$PROJECT_ROOT/.venv/bin/python}"
PYTHON_BIN="$MONITOR_PYTHON"
NOTIFY_PYTHON="$MONITOR_PYTHON"
if [ ! -x "$NOTIFY_PYTHON" ]; then
  if [ -x "$REPO_FALLBACK/.venv/bin/python" ]; then
    NOTIFY_PYTHON="$REPO_FALLBACK/.venv/bin/python"
  else
    NOTIFY_PYTHON="$(command -v python3 || echo python3)"
  fi
fi

for env_file in "$BITGET_ENV" "$TELEGRAM_ENV"; do
  if [ ! -r "$env_file" ]; then
    printf '%s\n' "missing credentials file: $env_file" >&2
    exit 1
  fi
done

set -a
. "$BITGET_ENV"
. "$TELEGRAM_ENV"
set +a

if [ -z "${ATLAS20_TRACK_PROFILE+x}" ]; then
  if [ ! -r "$TRACK_ENV" ]; then
    printf '%s\n' "missing track profile file: $TRACK_ENV" >&2
    printf '%s\n' "missing ATLAS20_TRACK_PROFILE; refusing to monitor" >&2
    exit 1
  fi
  set -a
  . "$TRACK_ENV"
  set +a
fi

TRACK_PROFILE="${ATLAS20_TRACK_PROFILE:-}"
if [ -z "$TRACK_PROFILE" ]; then
  printf '%s\n' "missing ATLAS20_TRACK_PROFILE; refusing to monitor" >&2
  exit 1
fi

ENFORCE_TZ="${ATLAS20_ENFORCE_SHANGHAI_TZ:-}"
if [ -z "$ENFORCE_TZ" ]; then
  if [ "$HOST_OS" = "Darwin" ] && [ -z "${INVOCATION_ID:-}" ] && [ -z "${PYTEST_CURRENT_TEST:-}" ]; then
    ENFORCE_TZ="1"
  else
    ENFORCE_TZ="0"
  fi
fi
if [ "$ENFORCE_TZ" = "1" ]; then
  local_offset="$(date +%z)"
  if [ "$local_offset" != "+0800" ]; then
    printf '%s\n' "host local timezone offset is $local_offset, expected +0800 (Asia/Shanghai)" >&2
    cd "$PROJECT_ROOT" 2>/dev/null || true
    "$NOTIFY_PYTHON" "$NOTIFY_SCRIPT" \
      --stage "19:00 只读巡检" \
      --profile "$TRACK_PROFILE" \
      --exit-code 1 \
      --log-hint "$LOG_HINT" || true
    exit 1
  fi
fi

cd "$PROJECT_ROOT"
case "$TRACK_PROFILE" in
  ls45-g125)
    SPEC="PR2026-11-LS45-H5-LS23-PROFITLOCK-STRONGER21"
    TARGETS_FILE="reports/ls45_live_g125/oos_targets.csv"
    MANIFEST_FILE="reports/ls45_live_g125/manifest.json"
    STATE_FILE="data/ls45_g125_execution_state.json"
    JOURNAL_FILE="reports/ls45_live_g125_live/journal.csv"
    HEALTH_JSON="reports/ls45_live_g125_live/health.json"
    AUDIT_JSON="reports/ls45_live_g125_live/audit.json"
    PRIOR_ORDER_REGISTRY=""
    ACKNOWLEDGED_RESTATEMENTS=""
    ;;
  ls104-g175-m090)
    SPEC="PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090"
    TARGETS_FILE="reports/ls45_live_g175/oos_targets.csv"
    MANIFEST_FILE="reports/ls45_live_g175/manifest.json"
    STATE_FILE="data/ls45_g175_execution_state.json"
    JOURNAL_FILE="reports/ls45_live_g175_live/journal.csv"
    HEALTH_JSON="reports/ls45_live_g175_live/health.json"
    AUDIT_JSON="reports/ls45_live_g175_live/audit.json"
    PRIOR_ORDER_REGISTRY="reports/ls45_live_g175_live/prior_track_order_registry.json"
    ACKNOWLEDGED_RESTATEMENTS="reports/ls45_live_g175_live/acknowledged_restatements.json"
    ;;
  l106-purelong-g125-m090)
    SPEC="PR2026-12-L106-PURELONG-SMOOTH-G125-M090"
    TARGETS_FILE="reports/l106_live_g125/oos_targets.csv"
    MANIFEST_FILE="reports/l106_live_g125/manifest.json"
    STATE_FILE="data/l106_g125_execution_state.json"
    JOURNAL_FILE="reports/l106_live_g125_live/journal.csv"
    HEALTH_JSON="reports/l106_live_g125_live/health.json"
    AUDIT_JSON="reports/l106_live_g125_live/audit.json"
    PRIOR_ORDER_REGISTRY="reports/l106_live_g125_live/prior_track_order_registry.json"
    ACKNOWLEDGED_RESTATEMENTS="reports/l106_live_g125_live/acknowledged_restatements.json"
    ;;
  *)
    printf '%s\n' "unknown ATLAS20_TRACK_PROFILE: $TRACK_PROFILE" >&2
    "$NOTIFY_PYTHON" "$NOTIFY_SCRIPT" \
      --stage "19:00 只读巡检" \
      --profile "$TRACK_PROFILE" \
      --exit-code 1 \
      --log-hint "$LOG_HINT" || true
    exit 1
    ;;
esac
export ATLAS20_TRACK_PROFILE="$TRACK_PROFILE"

if [ ! -x "$MONITOR_PYTHON" ]; then
  printf '%s\n' "missing virtualenv python: $MONITOR_PYTHON" >&2
  "$NOTIFY_PYTHON" "$NOTIFY_SCRIPT" \
    --stage "19:00 只读巡检" \
    --profile "$TRACK_PROFILE" \
    --exit-code 127 \
    --log-hint "$LOG_HINT" || true
  exit 127
fi

if [ ! -f "scripts/monitor_live_track.py" ]; then
  printf '%s\n' "missing monitor script: $PROJECT_ROOT/scripts/monitor_live_track.py" >&2
  "$NOTIFY_PYTHON" "$NOTIFY_SCRIPT" \
    --stage "19:00 只读巡检" \
    --profile "$TRACK_PROFILE" \
    --exit-code 127 \
    --log-hint "$LOG_HINT" || true
  exit 127
fi

effective_health_json="$HEALTH_JSON"
prev_arg=""
for arg in "$@"; do
  if [ "$prev_arg" = "--out" ]; then
    effective_health_json="$arg"
    prev_arg=""
    continue
  fi
  case "$arg" in
    --out=*) effective_health_json="${arg#--out=}" ;;
    --out) prev_arg="--out" ;;
    *) prev_arg="" ;;
  esac
done

file_inode() {
  if [ -e "$1" ]; then
    ls -di "$1" 2>/dev/null | awk '{print $1}'
  else
    printf '%s\n' "none"
  fi
}

before_health_inode="$(file_inode "$effective_health_json")"

echo "Atlas20 monitor track profile: $TRACK_PROFILE"

set -- \
  --notify \
  --spec "$SPEC" \
  --state-file "$STATE_FILE" \
  --journal-file "$JOURNAL_FILE" \
  --targets-file "$TARGETS_FILE" \
  --manifest-file "$MANIFEST_FILE" \
  --out "$HEALTH_JSON" \
  --audit-out "$AUDIT_JSON" \
  "$@"
if [ -n "$PRIOR_ORDER_REGISTRY" ]; then
  set -- "$@" --prior-track-registry "$PRIOR_ORDER_REGISTRY"
fi
if [ -n "$ACKNOWLEDGED_RESTATEMENTS" ]; then
  set -- "$@" --acknowledged-restatements "$ACKNOWLEDGED_RESTATEMENTS"
fi

set +e
"$MONITOR_PYTHON" scripts/monitor_live_track.py "$@"
monitor_rc=$?
set -e

if [ "$monitor_rc" -ne 0 ]; then
  after_health_inode="$(file_inode "$effective_health_json")"
  # monitor_live_track.py exits 0 when healthy (silence = healthy) and exits 1
  # after atomically writing HEALTH_JSON and sending its own diagnostic alert.
  # Emit a wrapper-level failure alert only when Python/.venv failed before
  # producing a fresh health report or exited with an unexpected status != 1.
  if [ "$monitor_rc" -ne 1 ] || [ "$after_health_inode" = "$before_health_inode" ]; then
    "$NOTIFY_PYTHON" "$NOTIFY_SCRIPT" \
      --stage "19:00 只读巡检" \
      --profile "$TRACK_PROFILE" \
      --exit-code "$monitor_rc" \
      --log-hint "$LOG_HINT" || true
  fi
fi
if [ "${ATLAS20_SKIP_SNAPSHOT_EXPORT:-0}" != "1" ] && { [ -z "${PYTEST_CURRENT_TEST:-}" ] || [ ! -e "$PROJECT_ROOT/.git" ] || [ -n "${ATLAS20_REPORT_ROOT:-}" ]; } && [ -f "$PROJECT_ROOT/scripts/export_dashboard_snapshot.py" ]; then
  "$PYTHON_BIN" scripts/export_dashboard_snapshot.py --project-root "$PROJECT_ROOT" --quiet || true
fi
exit "$monitor_rc"
