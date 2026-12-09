#!/bin/sh
# 08:05 Beijing: complete all data, signal and audit work without trading.
set -eu

PROJECT_ROOT="/Users/ww/Project/Atlas20"
CONFIG_DIR="$HOME/.config/atlas20"
PROJECT_ROOT="${ATLAS20_PROJECT_ROOT:-$PROJECT_ROOT}"
CONFIG_DIR="${ATLAS20_CONFIG_DIR:-$CONFIG_DIR}"
BITGET_ENV="$CONFIG_DIR/bitget.env"
TELEGRAM_ENV="$CONFIG_DIR/telegram.env"
TRACK_ENV="$PROJECT_ROOT/config/track.env"
export PATH="/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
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
    exit 1
  fi
  set -a
  . "$TRACK_ENV"
  set +a
fi
cd "$PROJECT_ROOT"
case "${ATLAS20_TRACK_PROFILE:-}" in
  ls104-g175-m090) PREPARE_TARGET="prepare-live-ls104" ;;
  *) echo "pre-fill preparation is only configured for ls104-g175-m090; refusing to trade" >&2; exit 1 ;;
esac
export ATLAS20_TRACK_PROFILE
echo "Atlas20 pre-fill preparation: $PREPARE_TARGET (no orders)"
set +e
/usr/bin/make "$PREPARE_TARGET" "$@"
prepare_rc=$?
set -e
if [ "$prepare_rc" -ne 0 ]; then
  .venv/bin/python scripts/notify_live_failure.py \
    --stage "08:05 盘前准备" \
    --profile "$ATLAS20_TRACK_PROFILE" \
    --exit-code "$prepare_rc" \
    --log-hint "~/Library/Logs/atlas20-derivatives-prepare.log" || true
fi
exit "$prepare_rc"
