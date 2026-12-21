#!/bin/sh
# Lightweight single-process Atlas20 Live Dashboard + Handoff API launcher.
# Tuned for Tokyo AWS 2GB RAM Ubuntu 24.04 coexistence alongside HFTtraining (:8787):
#   - Binds 127.0.0.1:8788 by default (leaving 127.0.0.1:8787 to tokyo_live_dashboard.py)
#   - Serves compiled apps/web/dist SPA + /api/* from a single uvicorn worker
#   - Supports Nginx subpath mounting via ATLAS20_ROOT_PATH (--root-path)
#   - Disables internal APScheduler so systemd timers remain the sole scheduler
#   - Caps glibc malloc arenas (MALLOC_ARENA_MAX=2) to keep RSS within MemoryMax=180M
set -eu

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
REPO_FALLBACK="$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)"
PROJECT_ROOT="${ATLAS20_PROJECT_ROOT:-$REPO_FALLBACK}"
CONFIG_DIR="${ATLAS20_CONFIG_DIR:-$HOME/.config/atlas20}"
DASHBOARD_ENV="$CONFIG_DIR/dashboard.env"
TRACK_ENV="$PROJECT_ROOT/config/track.env"

export PATH="/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin${PATH:+:$PATH}"
export MALLOC_ARENA_MAX="${MALLOC_ARENA_MAX:-2}"

if [ -r "$DASHBOARD_ENV" ]; then
  set -a
  . "$DASHBOARD_ENV"
  set +a
fi

if [ -z "${ATLAS20_TRACK_PROFILE+x}" ] && [ -r "$TRACK_ENV" ]; then
  set -a
  . "$TRACK_ENV"
  set +a
fi

PYTHON_BIN="${ATLAS20_PYTHON_BIN:-$PROJECT_ROOT/.venv/bin/python}"
if [ ! -x "$PYTHON_BIN" ]; then
  if [ -x "$REPO_FALLBACK/.venv/bin/python" ]; then
    PYTHON_BIN="$REPO_FALLBACK/.venv/bin/python"
  else
    PYTHON_BIN="$(command -v python3 || echo python3)"
  fi
fi

export ATLAS20_SERVE_WEB_DIST="${ATLAS20_SERVE_WEB_DIST:-1}"
export ATLAS20_DISABLE_SCHEDULER="${ATLAS20_DISABLE_SCHEDULER:-1}"
export PYTHONPATH="$PROJECT_ROOT/src${PYTHONPATH:+:$PYTHONPATH}"

HOST="${ATLAS20_HOST:-${ATLAS20_DASHBOARD_HOST:-127.0.0.1}}"
PORT="${ATLAS20_PORT:-${ATLAS20_DASHBOARD_PORT:-8788}}"
ROOT_PATH="${ATLAS20_ROOT_PATH:-}"
export ATLAS20_HOST="$HOST"
export ATLAS20_PORT="$PORT"
export ATLAS20_ROOT_PATH="$ROOT_PATH"

cd "$PROJECT_ROOT"

if [ "${1:-}" = "--print-command" ]; then
  shift
  printf '%s\n' \
    "PROJECT_ROOT=$PROJECT_ROOT" \
    "PYTHON_BIN=$PYTHON_BIN" \
    "ATLAS20_HOST=$HOST" \
    "ATLAS20_PORT=$PORT" \
    "ATLAS20_ROOT_PATH=$ROOT_PATH" \
    "ATLAS20_SERVE_WEB_DIST=$ATLAS20_SERVE_WEB_DIST" \
    "ATLAS20_DISABLE_SCHEDULER=$ATLAS20_DISABLE_SCHEDULER" \
    "MALLOC_ARENA_MAX=$MALLOC_ARENA_MAX" \
    "CMD=$PYTHON_BIN -m uvicorn atlas20.api.app:create_app --factory --host $HOST --port $PORT --root-path $ROOT_PATH --workers 1 --no-access-log --timeout-keep-alive 15 $*"
  exit 0
fi

exec "$PYTHON_BIN" -m uvicorn atlas20.api.app:create_app \
  --factory \
  --host "$HOST" \
  --port "$PORT" \
  --root-path "$ROOT_PATH" \
  --workers 1 \
  --no-access-log \
  --timeout-keep-alive 15 \
  "$@"
