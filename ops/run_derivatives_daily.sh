#!/bin/sh
# Atlas20 09:05 Beijing single production chain.

# The same Make target used by the operator refreshes verified inputs, builds
# Top50 and the frozen signal, runs the required audits once, then invokes the
# executor.  There is no cross-job receipt, wall-clock preparation deadline, or
# arbitrary late-execution refusal.  Data identity/freshness and account safety
# remain enforced by the producing steps and executor.  The 19:00 monitor is a
# separate read-only job.

set -eu

# Defaults target this workstation; the deployments below override them.
PROJECT_ROOT="/Users/ww/Project/Atlas20"
CONFIG_DIR="$HOME/.config/atlas20"
PROJECT_ROOT="${ATLAS20_PROJECT_ROOT:-$PROJECT_ROOT}"
CONFIG_DIR="${ATLAS20_CONFIG_DIR:-$CONFIG_DIR}"

BITGET_ENV="$CONFIG_DIR/bitget.env"
TELEGRAM_ENV="$CONFIG_DIR/telegram.env"
TRACK_ENV="$PROJECT_ROOT/config/track.env"

# launchd starts jobs with a minimal PATH; systemd units start with almost
# none. make, git and the venv python all need to be reachable.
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

# The non-secret profile pin lives in the repository so launchd, systemd and
# an interactive shell all read the same tracked value. Credentials remain in
# the external config directory. An explicit environment variable wins, which
# keeps emergency rollback to LS45 one command away.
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

cd "$PROJECT_ROOT"

case "${ATLAS20_TRACK_PROFILE:-}" in
  ls45-g125) LIVE_TARGET="derivatives-live" ;;
  ls104-g175-m090) LIVE_TARGET="derivatives-live-ls104" ;;
  *) echo "unknown or missing ATLAS20_TRACK_PROFILE; refusing to trade" >&2; exit 1 ;;
esac
export ATLAS20_TRACK_PROFILE
echo "Atlas20 single live chain: $LIVE_TARGET"
exec /usr/bin/make "$LIVE_TARGET"
