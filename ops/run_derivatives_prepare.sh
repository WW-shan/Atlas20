#!/bin/sh
# 08:18 Beijing (00:18 UTC): complete all data, signal and audit work without trading.
set -eu

PROJECT_ROOT="/Users/ww/Project/Atlas20"
CONFIG_DIR="$HOME/.config/atlas20"
PROJECT_ROOT="${ATLAS20_PROJECT_ROOT:-$PROJECT_ROOT}"
CONFIG_DIR="${ATLAS20_CONFIG_DIR:-$CONFIG_DIR}"
BITGET_ENV="$CONFIG_DIR/bitget.env"
TELEGRAM_ENV="$CONFIG_DIR/telegram.env"
TRACK_ENV="$PROJECT_ROOT/config/track.env"
export PATH="/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"

PYTHON_BIN="$PROJECT_ROOT/.venv/bin/python"
if [ ! -x "$PYTHON_BIN" ]; then
  if [ -x "/Users/ww/Project/Atlas20/.venv/bin/python" ]; then
    PYTHON_BIN="/Users/ww/Project/Atlas20/.venv/bin/python"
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

ENFORCE_TZ="${ATLAS20_ENFORCE_SHANGHAI_TZ:-}"
if [ -z "$ENFORCE_TZ" ]; then
  if [ "$(uname -s)" = "Darwin" ] && [ -z "${INVOCATION_ID:-}" ] && [ -z "${PYTEST_CURRENT_TEST:-}" ]; then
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
    "$PYTHON_BIN" scripts/notify_live_failure.py \
      --stage "08:18 盘前准备" \
      --profile "${ATLAS20_TRACK_PROFILE:-}" \
      --exit-code 1 \
      --log-hint "~/Library/Logs/atlas20-derivatives-prepare.log" || true
    exit 1
  fi
fi

cd "$PROJECT_ROOT"
case "${ATLAS20_TRACK_PROFILE:-}" in
  l106-purelong-g125-m090) PREPARE_TARGET="prepare-live-l106" ;;
  ls104-g175-m090) PREPARE_TARGET="prepare-live-ls104" ;;
  *) echo "pre-fill preparation is only configured for l106-purelong-g125-m090 or ls104-g175-m090; refusing to trade" >&2; exit 1 ;;
esac
export ATLAS20_TRACK_PROFILE

if [ -n "${ATLAS20_EXECUTION_LOCK_FILE:-}" ]; then
  LOCK_FILE="$ATLAS20_EXECUTION_LOCK_FILE"
elif [ -n "${PYTEST_CURRENT_TEST:-}" ]; then
  LOCK_FILE="${TMPDIR:-/tmp}/atlas20_pytest_execution_$$.lock"
else
  LOCK_FILE="$PROJECT_ROOT/data/derivatives_execution.lock"
fi
LOCK_WAIT_SECONDS="${ATLAS20_PREPARE_LOCK_WAIT_SECONDS:-300}"
mkdir -p "$(dirname "$LOCK_FILE")"
exec 9>>"$LOCK_FILE"
set +e
"$PYTHON_BIN" -c '
import fcntl, sys, time
fd = int(sys.argv[1])
deadline = time.monotonic() + max(0.0, float(sys.argv[2]))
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
  "$PYTHON_BIN" scripts/notify_live_failure.py \
    --stage "08:18 盘前准备" \
    --profile "$ATLAS20_TRACK_PROFILE" \
    --exit-code "$lock_rc" \
    --log-hint "~/Library/Logs/atlas20-derivatives-prepare.log" || true
  exit "$lock_rc"
fi
export ATLAS20_EXECUTION_LOCK_HELD=1

echo "Atlas20 pre-fill preparation: $PREPARE_TARGET (no orders)"
set +e
/usr/bin/make "$PREPARE_TARGET" "$@"
prepare_rc=$?
set -e
exec 9>&-
unset ATLAS20_EXECUTION_LOCK_HELD
if [ "$prepare_rc" -ne 0 ]; then
  "$PYTHON_BIN" scripts/notify_live_failure.py \
    --stage "08:18 盘前准备" \
    --profile "$ATLAS20_TRACK_PROFILE" \
    --exit-code "$prepare_rc" \
    --log-hint "~/Library/Logs/atlas20-derivatives-prepare.log" || true
fi
exit "$prepare_rc"
