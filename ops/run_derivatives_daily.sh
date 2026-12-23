#!/bin/sh
# Atlas20 09:05 Beijing (01:05 UTC): execute the exact 08:18 prepared book.

# Data, Top50, signal generation and full audits are deliberately absent here.
# They run in ops/run_derivatives_prepare.sh earlier the same morning. The
# executor requires that successful receipt, then rechecks current inputs,
# fresh quotes, account state, frozen quantities, exposure and isolated margin.
# The 19:00 monitor remains a separate read-only job.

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

# launchd starts jobs with a minimal PATH; systemd units start with almost
# none. make, git and the venv python all need to be reachable.
export PATH="/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin${PATH:+:$PATH}"
export MALLOC_ARENA_MAX="${MALLOC_ARENA_MAX:-2}"

HOST_OS="${ATLAS20_HOST_OS:-$(uname -s)}"
if [ -n "${ATLAS20_LOG_HINT:-}" ]; then
  LOG_HINT="$ATLAS20_LOG_HINT"
elif [ "$HOST_OS" = "Linux" ]; then
  LOG_HINT="journalctl -u atlas20-execute.service -n 100"
else
  LOG_HINT="~/Library/Logs/atlas20-derivatives-execute.log"
fi

NOTIFY_SCRIPT="$PROJECT_ROOT/scripts/notify_live_failure.py"
if [ ! -f "$NOTIFY_SCRIPT" ] && [ -f "$REPO_FALLBACK/scripts/notify_live_failure.py" ]; then
  NOTIFY_SCRIPT="$REPO_FALLBACK/scripts/notify_live_failure.py"
fi

PYTHON_BIN="${ATLAS20_PYTHON:-$PROJECT_ROOT/.venv/bin/python}"
if [ ! -x "$PYTHON_BIN" ]; then
  if [ -x "$REPO_FALLBACK/.venv/bin/python" ]; then
    PYTHON_BIN="$REPO_FALLBACK/.venv/bin/python"
  else
    PYTHON_BIN="$(command -v python3 || echo python3)"
  fi
fi

for env_file in "$BITGET_ENV" "$TELEGRAM_ENV"; do
  if [ ! -r "$env_file" ]; then
    echo "missing credentials file: $env_file" >&2
    exit 1
  fi
done

set -a
. "$BITGET_ENV"
. "$TELEGRAM_ENV"
set +a

# The non-secret profile pin lives in the repository so launchd, systemd and
# an interactive shell all read the same tracked value. Credentials remain in
# the external config directory. An explicit environment variable wins, which
# keeps emergency rollback to LS104/LS45 one command away.
if [ -z "${ATLAS20_TRACK_PROFILE+x}" ]; then
  if [ ! -r "$TRACK_ENV" ]; then
    echo "missing track profile file: $TRACK_ENV" >&2
    echo "missing ATLAS20_TRACK_PROFILE; refusing to trade" >&2
    exit 1
  fi
  set -a
  . "$TRACK_ENV"
  set +a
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
    echo "host local timezone offset is $local_offset, expected +0800 (Asia/Shanghai)" >&2
    cd "$PROJECT_ROOT" 2>/dev/null || true
    "$PYTHON_BIN" "$NOTIFY_SCRIPT" \
      --stage "09:05 自动执行" \
      --profile "${ATLAS20_TRACK_PROFILE:-}" \
      --exit-code 1 \
      --log-hint "$LOG_HINT" || true
    exit 1
  fi
fi

cd "$PROJECT_ROOT"

case "${ATLAS20_TRACK_PROFILE:-}" in
  l106-purelong-g125-m090) LIVE_TARGET="execute-live-plan-l106" ;;
  ls104-g175-m090) LIVE_TARGET="execute-live-plan-ls104" ;;
  *) echo "scheduled fill is only configured for l106-purelong-g125-m090 or ls104-g175-m090; refusing to trade" >&2; exit 1 ;;
esac

export ATLAS20_TRACK_PROFILE

# Serialize against wake-coalesced or overrunning run_derivatives_prepare.sh
# before handing control to make (which invokes the executor with its own flock).
if [ -n "${ATLAS20_EXECUTION_LOCK_FILE:-}" ]; then
  LOCK_FILE="$ATLAS20_EXECUTION_LOCK_FILE"
elif [ -n "${PYTEST_CURRENT_TEST:-}" ]; then
  LOCK_FILE="${TMPDIR:-/tmp}/atlas20_pytest_execution_$$.lock"
else
  LOCK_FILE="$PROJECT_ROOT/data/derivatives_execution.lock"
fi
export ATLAS20_EXECUTION_LOCK_FILE="$LOCK_FILE"
LOCK_WAIT_SECONDS="${ATLAS20_DAILY_LOCK_WAIT_SECONDS:-900}"
mkdir -p "$(dirname "$LOCK_FILE")"
set +e
"$PYTHON_BIN" -c '
import fcntl, sys, time
path = sys.argv[1]
deadline = time.monotonic() + max(0.0, float(sys.argv[2]))
with open(path, "a", encoding="utf-8") as handle:
    while True:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            break
        except BlockingIOError:
            if time.monotonic() >= deadline:
                sys.stderr.write(f"timed out waiting for execution lock ({path})\n")
                raise SystemExit(75)
            time.sleep(0.2)
' "$LOCK_FILE" "$LOCK_WAIT_SECONDS"
wait_rc=$?
set -e
if [ "$wait_rc" -ne 0 ]; then
  "$PYTHON_BIN" "$NOTIFY_SCRIPT" \
    --stage "09:05 自动执行" \
    --profile "$ATLAS20_TRACK_PROFILE" \
    --exit-code "$wait_rc" \
    --log-hint "$LOG_HINT" || true
  exit "$wait_rc"
fi

echo "Atlas20 09:05 prepared-plan execution: $LIVE_TARGET"
set +e
if [ -x /usr/bin/make ]; then
  /usr/bin/make "$LIVE_TARGET" "$@"
else
  make "$LIVE_TARGET" "$@"
fi
daily_rc=$?
set -e
if [ "${ATLAS20_SKIP_SNAPSHOT_EXPORT:-0}" != "1" ] && { [ -z "${PYTEST_CURRENT_TEST:-}" ] || [ ! -e "$PROJECT_ROOT/.git" ] || [ -n "${ATLAS20_REPORT_ROOT:-}" ]; } && [ -f "$PROJECT_ROOT/scripts/export_dashboard_snapshot.py" ]; then
  "$PYTHON_BIN" scripts/export_dashboard_snapshot.py --project-root "$PROJECT_ROOT" --quiet || true
fi
if [ "$daily_rc" -ne 0 ]; then
  "$PYTHON_BIN" "$NOTIFY_SCRIPT" \
    --stage "09:05 自动执行" \
    --profile "$ATLAS20_TRACK_PROFILE" \
    --exit-code "$daily_rc" \
    --log-hint "$LOG_HINT" || true
fi
exit "$daily_rc"
