#!/bin/sh
# 08:18 Beijing (00:18 UTC): complete all data, signal and audit work without trading.
set -eu

# Checked-in workstation root for macOS launchd plist contract verification;
# runtime resolves dynamically from $0 unless ATLAS20_PROJECT_ROOT is set.
PROJECT_ROOT="/Users/ww/Project/Atlas20"
SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
REPO_FALLBACK="$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)"
PROJECT_ROOT="${ATLAS20_PROJECT_ROOT:-$REPO_FALLBACK}"
PYTHON_BIN="${ATLAS20_PYTHON:-$REPO_FALLBACK/.venv/bin/python}"
if [ "${1:-}" = "--verify-lock" ]; then
  # The environment flag alone cannot establish ownership. Reassert the flock
  # on the very same open file description before the first data writer runs.
  exec "$PYTHON_BIN" -S -c '
import fcntl, os
try:
    path = os.environ["ATLAS20_EXECUTION_LOCK_FILE"]
    if not os.path.samestat(os.fstat(9), os.stat(path)):
        raise SystemExit("inherited preparation lock does not match the execution lock")
    fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
except (KeyError, OSError) as exc:
    raise SystemExit(f"cannot verify inherited preparation lock: {exc}")
'
fi

MANUAL_PREPARE=0
if [ "${1:-}" = "--manual-prepare" ]; then
  # Direct make calls need only serialization. Keep their original project,
  # environment and target, with no scheduler credentials or notification hooks.
  MANUAL_PREPARE=1
  PROJECT_ROOT="$REPO_FALLBACK"
  case "${2:-}" in
    prepare-live-l106|prepare-live-ls104) PREPARE_TARGET="$2" ;;
    *) echo "expected a preparation target" >&2; exit 2 ;;
  esac
  [ "$#" -eq 2 ] || exit 2
  shift 2
fi
export PATH="/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin${PATH:+:$PATH}"
export MALLOC_ARENA_MAX="${MALLOC_ARENA_MAX:-2}"

PYTHON_BIN="${ATLAS20_PYTHON:-$PROJECT_ROOT/.venv/bin/python}"
if [ "$MANUAL_PREPARE" -eq 0 ]; then
  CONFIG_DIR="${ATLAS20_CONFIG_DIR:-$HOME/.config/atlas20}"
  BITGET_ENV="$CONFIG_DIR/bitget.env"
  TELEGRAM_ENV="$CONFIG_DIR/telegram.env"
  TRACK_ENV="$PROJECT_ROOT/config/track.env"
  HOST_OS="${ATLAS20_HOST_OS:-$(uname -s)}"
  if [ -n "${ATLAS20_LOG_HINT:-}" ]; then
    LOG_HINT="$ATLAS20_LOG_HINT"
  elif [ "$HOST_OS" = "Linux" ]; then
    LOG_HINT="journalctl -u atlas20-prepare.service -n 100"
  else
    LOG_HINT="~/Library/Logs/atlas20-derivatives-prepare.log"
  fi

  NOTIFY_SCRIPT="$PROJECT_ROOT/scripts/notify_live_failure.py"
  if [ ! -f "$NOTIFY_SCRIPT" ] && [ -f "$REPO_FALLBACK/scripts/notify_live_failure.py" ]; then
    NOTIFY_SCRIPT="$REPO_FALLBACK/scripts/notify_live_failure.py"
  fi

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
  if [ -z "${ATLAS20_TRACK_PROFILE+x}" ]; then
    if [ ! -r "$TRACK_ENV" ]; then
      echo "missing track profile file: $TRACK_ENV" >&2
      echo "missing ATLAS20_TRACK_PROFILE; refusing to prepare" >&2
      exit 1
    fi
    set -a
    . "$TRACK_ENV"
    set +a
  fi

  # macOS launchd StartCalendarInterval uses host local time (+0800 required);
  # Linux systemd timers fire in explicit UTC regardless of host /etc/localtime.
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
        --stage "08:18 盘前准备" \
        --profile "${ATLAS20_TRACK_PROFILE:-}" \
        --exit-code 1 \
        --log-hint "$LOG_HINT" || true
      exit 1
    fi
  fi

  case "${ATLAS20_TRACK_PROFILE:-}" in
    l106-purelong-g125-m090) PREPARE_TARGET="prepare-live-l106" ;;
    ls104-g175-m090) PREPARE_TARGET="prepare-live-ls104" ;;
    *) echo "pre-fill preparation is only configured for l106-purelong-g125-m090 or ls104-g175-m090; refusing to trade" >&2; exit 1 ;;
  esac
  export ATLAS20_TRACK_PROFILE
fi

cd "$PROJECT_ROOT"
if [ -n "${ATLAS20_EXECUTION_LOCK_FILE:-}" ]; then
  LOCK_FILE="$ATLAS20_EXECUTION_LOCK_FILE"
elif [ -n "${PYTEST_CURRENT_TEST:-}" ]; then
  LOCK_FILE="${TMPDIR:-/tmp}/atlas20_pytest_execution_$$.lock"
else
  LOCK_FILE="$PROJECT_ROOT/data/derivatives_execution.lock"
fi
export ATLAS20_EXECUTION_LOCK_FILE="$LOCK_FILE"
LOCK_WAIT_SECONDS="${ATLAS20_PREPARE_LOCK_WAIT_SECONDS:-300}"
mkdir -p "$(dirname "$LOCK_FILE")"
exec 9>>"$LOCK_FILE"
set +e
"$PYTHON_BIN" -c '
import fcntl, math, sys, time
fd = int(sys.argv[1])
wait_seconds = float(sys.argv[2])
if not math.isfinite(wait_seconds) or wait_seconds < 0:
    raise SystemExit("ATLAS20_PREPARE_LOCK_WAIT_SECONDS must be finite and non-negative")
deadline = time.monotonic() + wait_seconds
while True:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        break
    except BlockingIOError:
        if time.monotonic() >= deadline:
            sys.stderr.write(f"timed out waiting for execution lock ({sys.argv[3]})\n")
            raise SystemExit(75)
        time.sleep(0.2)
' 9 "$LOCK_WAIT_SECONDS" "$LOCK_FILE"
lock_rc=$?
set -e
if [ "$lock_rc" -ne 0 ]; then
  exec 9>&-
  if [ "$MANUAL_PREPARE" -eq 1 ]; then
    exit "$lock_rc"
  fi
  "$PYTHON_BIN" "$NOTIFY_SCRIPT" \
    --stage "08:18 盘前准备" \
    --profile "$ATLAS20_TRACK_PROFILE" \
    --exit-code "$lock_rc" \
    --log-hint "$LOG_HINT" || true
  exit "$lock_rc"
fi
export ATLAS20_EXECUTION_LOCK_HELD=1

if [ "$MANUAL_PREPARE" -eq 1 ]; then
  # Keep fd 9 in the recursive make until its last preparation job exits.
  exec "${MAKE:-make}" "$PREPARE_TARGET" ATLAS20_EXECUTION_LOCK_HELD=1
fi

echo "Atlas20 pre-fill preparation: $PREPARE_TARGET (no orders)"
set +e
if [ -x /usr/bin/make ]; then
  /usr/bin/make "$PREPARE_TARGET" "$@"
else
  make "$PREPARE_TARGET" "$@"
fi
prepare_rc=$?
set -e
exec 9>&-
unset ATLAS20_EXECUTION_LOCK_HELD
if [ "${ATLAS20_SKIP_SNAPSHOT_EXPORT:-0}" != "1" ] && { [ -z "${PYTEST_CURRENT_TEST:-}" ] || [ ! -e "$PROJECT_ROOT/.git" ] || [ -n "${ATLAS20_REPORT_ROOT:-}" ]; } && [ -f "$PROJECT_ROOT/scripts/export_dashboard_snapshot.py" ]; then
  "$PYTHON_BIN" scripts/export_dashboard_snapshot.py --project-root "$PROJECT_ROOT" --quiet || true
fi
if [ "$prepare_rc" -ne 0 ]; then
  "$PYTHON_BIN" "$NOTIFY_SCRIPT" \
    --stage "08:18 盘前准备" \
    --profile "$ATLAS20_TRACK_PROFILE" \
    --exit-code "$prepare_rc" \
    --log-hint "$LOG_HINT" || true
fi
exit "$prepare_rc"
