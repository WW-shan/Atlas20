#!/bin/sh
# Idempotent Linux cloud server setup and systemd deployment for Atlas20.
#
# Installs and verifies:
#   - Python virtualenv (.venv) & compiled web SPA (apps/web/dist)
#   - Credentials directory permissions (0700 dir, 0600 *.env)
#   - Canonical systemd units:
#       atlas20-prepare.{service,timer}  (00:18:00 UTC, Persistent=false)
#       atlas20-execute.{service,timer}  (01:05:00 UTC, Persistent=false)
#       atlas20-monitor.{service,timer}  (11:00:00 UTC, Persistent=true)
#       atlas20-dashboard.service        (opt-in via --enable-standalone-web; default disabled
#                                         in zero-RAM snapshot mode for unified :8787 dashboard)
#   - Initial dashboard_snapshot.json & capital_handoff.json export on disk
#
# Supports --dry-run on any POSIX OS (including macOS/CI) to validate unit
# invariants, wrapper syntax, and path rendering without root or systemctl.
set -eu

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
DEFAULT_ROOT="$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)"

PROJECT_ROOT="${ATLAS20_PROJECT_ROOT:-$DEFAULT_ROOT}"
if [ "$(id -u)" = "0" ]; then
  DEFAULT_CONFIG_DIR="/etc/atlas20"
else
  DEFAULT_CONFIG_DIR="$HOME/.config/atlas20"
fi
CONFIG_DIR="${ATLAS20_CONFIG_DIR:-$DEFAULT_CONFIG_DIR}"
SYSTEMD_DIR="${ATLAS20_SYSTEMD_DIR:-/etc/systemd/system}"
SYSTEMCTL="${ATLAS20_SYSTEMCTL:-systemctl}"
SERVICE_USER="${ATLAS20_SERVICE_USER:-${SUDO_USER:-}}"
DRY_RUN=0
SKIP_VENV=0
SKIP_WEB_BUILD=0
ENABLE_DASHBOARD=0

usage() {
  cat <<'EOF'
Usage: ops/install_linux_server.sh [options]

Options:
  --dry-run                  Validate scripts/timers and print rendered deployment plan without root changes
  --project-root DIR         Repository path to bind into systemd units (default: auto-detected repo root)
  --config-dir DIR           Credentials directory containing bitget.env & telegram.env
  --systemd-dir DIR          Destination directory for systemd unit files (default: /etc/systemd/system)
  --service-user USER        Optional Linux User= to run systemd services under
  --systemctl BIN            systemctl binary path (default: systemctl)
  --skip-venv                Skip .venv bootstrap/update
  --skip-web-build           Skip npm apps/web/dist build
  --enable-standalone-web    Opt in to standalone :8788 atlas20-dashboard.service (default: disabled on 2GB server; :8787 reads dashboard_snapshot.json directly)
  --no-dashboard             Explicitly keep standalone :8788 atlas20-dashboard.service disabled (default)
  -h, --help                 Show this help message
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1 ;;
    --project-root)
      shift
      PROJECT_ROOT="$1"
      ;;
    --config-dir)
      shift
      CONFIG_DIR="$1"
      ;;
    --systemd-dir)
      shift
      SYSTEMD_DIR="$1"
      ;;
    --service-user)
      shift
      SERVICE_USER="$1"
      ;;
    --systemctl)
      shift
      SYSTEMCTL="$1"
      ;;
    --skip-venv) SKIP_VENV=1 ;;
    --skip-web-build) SKIP_WEB_BUILD=1 ;;
    --enable-standalone-web) ENABLE_DASHBOARD=1 ;;
    --no-dashboard) ENABLE_DASHBOARD=0 ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
  shift
done

PROJECT_ROOT="$(CDPATH= cd -- "$PROJECT_ROOT" && pwd)"
UNIT_SRC_DIR="$PROJECT_ROOT/ops/systemd"
. "$PROJECT_ROOT/ops/systemd_checks.sh"

CANONICAL_UNITS="
atlas20-prepare.service
atlas20-prepare.timer
atlas20-execute.service
atlas20-execute.timer
atlas20-monitor.service
atlas20-monitor.timer
atlas20-dashboard.service
"

WRAPPER_SCRIPTS="
ops/run_derivatives_prepare.sh
ops/run_derivatives_daily.sh
ops/run_live_monitor.sh
ops/run_dashboard_server.sh
"

# 1. Validate wrapper scripts & safety gates fail-closed before touching system state.
for rel in $WRAPPER_SCRIPTS; do
  script_path="$PROJECT_ROOT/$rel"
  if [ ! -f "$script_path" ]; then
    echo "missing wrapper script: $script_path" >&2
    exit 1
  fi
  if [ ! -x "$script_path" ]; then
    echo "wrapper script is not executable (chmod +x required): $script_path" >&2
    exit 1
  fi
  /bin/sh -n "$script_path"
done

for unit in $CANONICAL_UNITS; do
  if [ ! -f "$UNIT_SRC_DIR/$unit" ]; then
    echo "missing systemd unit template: $UNIT_SRC_DIR/$unit" >&2
    exit 1
  fi
done

require_line() {
  file_path="$1"
  expected="$2"
  if ! grep -Fqx "$expected" "$file_path"; then
    echo "safety gate failed in $file_path: missing exact line '$expected'" >&2
    exit 1
  fi
}

for timer in atlas20-prepare.timer atlas20-execute.timer atlas20-monitor.timer; do
  atlas20_check_timer_schedule "$timer" < "$UNIT_SRC_DIR/$timer"
done

require_line "$UNIT_SRC_DIR/atlas20-prepare.service" "Nice=10"
require_line "$UNIT_SRC_DIR/atlas20-prepare.service" "CPUWeight=25"
require_line "$UNIT_SRC_DIR/atlas20-prepare.service" "IOSchedulingClass=best-effort"
require_line "$UNIT_SRC_DIR/atlas20-prepare.service" "MemoryMax=600M"

require_line "$UNIT_SRC_DIR/atlas20-monitor.service" "Nice=10"
require_line "$UNIT_SRC_DIR/atlas20-monitor.service" "CPUWeight=25"
require_line "$UNIT_SRC_DIR/atlas20-monitor.service" "IOSchedulingClass=best-effort"
require_line "$UNIT_SRC_DIR/atlas20-monitor.service" "MemoryMax=600M"

require_line "$UNIT_SRC_DIR/atlas20-dashboard.service" "Environment=ATLAS20_SERVE_WEB_DIST=1"
require_line "$UNIT_SRC_DIR/atlas20-dashboard.service" "Environment=ATLAS20_DISABLE_SCHEDULER=1"
require_line "$UNIT_SRC_DIR/atlas20-dashboard.service" "Environment=ATLAS20_PORT=8788"
require_line "$UNIT_SRC_DIR/atlas20-dashboard.service" "MemoryMax=180M"

render_unit() {
  src_file="$1"
  sed \
    -e "s|/home/ubuntu/Atlas20|$PROJECT_ROOT|g" \
    -e "s|/opt/atlas20|$PROJECT_ROOT|g" \
    -e "s|/etc/atlas20|$CONFIG_DIR|g" \
    "$src_file" | awk -v svc_user="$SERVICE_USER" '
      { print }
      svc_user != "" && $0 == "[Service]" { print "User=" svc_user }
    '
}

if [ "$DRY_RUN" = "1" ]; then
  echo "[DRY-RUN] Atlas20 Linux server deployment validated successfully"
  echo "  PROJECT_ROOT=$PROJECT_ROOT"
  echo "  CONFIG_DIR=$CONFIG_DIR"
  echo "  SYSTEMD_DIR=$SYSTEMD_DIR"
  echo "  SERVICE_USER=${SERVICE_USER:-<default>}"
  echo "  ENABLE_DASHBOARD=$ENABLE_DASHBOARD"
  for unit in $CANONICAL_UNITS; do
    echo "  UNIT: $UNIT_SRC_DIR/$unit -> $SYSTEMD_DIR/$unit"
  done
  echo "--- Rendered atlas20-execute.service preview ---"
  render_unit "$UNIT_SRC_DIR/atlas20-execute.service"
  exit 0
fi

if [ "$(uname -s)" != "Linux" ] && [ "${ATLAS20_ALLOW_NON_LINUX_INSTALL:-0}" != "1" ]; then
  echo "install_linux_server.sh requires Linux (use --dry-run on macOS)" >&2
  exit 1
fi

# 2. Ensure credentials directory exists with strict permissions (0700 / 0600).
mkdir -p "$CONFIG_DIR"
chmod 700 "$CONFIG_DIR"
for secret_name in bitget.env telegram.env dashboard.env; do
  secret_file="$CONFIG_DIR/$secret_name"
  if [ -f "$secret_file" ]; then
    chmod 600 "$secret_file"
  elif [ "$secret_name" != "dashboard.env" ]; then
    echo "required credential file missing: $secret_file" >&2
    exit 1
  fi
done

# 3. Bootstrap or update .venv.
if [ "$SKIP_VENV" = "0" ]; then
  if [ ! -x "$PROJECT_ROOT/.venv/bin/python" ]; then
    python3 -m venv "$PROJECT_ROOT/.venv"
  fi
  "$PROJECT_ROOT/.venv/bin/python" -m pip install --upgrade pip
  "$PROJECT_ROOT/.venv/bin/python" -m pip install -e "$PROJECT_ROOT[dev]"
  touch "$PROJECT_ROOT/.venv/.installed"
fi

# 4. Build static web dashboard bundle (apps/web/dist) only when standalone :8788 web is opted in.
if [ "$ENABLE_DASHBOARD" = "1" ] && [ "$SKIP_WEB_BUILD" = "0" ]; then
  if command -v npm >/dev/null 2>&1; then
    if [ ! -d "$PROJECT_ROOT/apps/web/node_modules" ]; then
      npm --prefix "$PROJECT_ROOT/apps/web" ci
    fi
    npm --prefix "$PROJECT_ROOT/apps/web" run build
  elif [ ! -f "$PROJECT_ROOT/apps/web/dist/index.html" ]; then
    echo "[WARN] npm not found and apps/web/dist/index.html is missing; API routes will work without SPA assets" >&2
  fi
elif [ "$ENABLE_DASHBOARD" = "0" ]; then
  echo "[INFO] standalone :8788 web disabled by default (zero-RAM snapshot mode; pass --enable-standalone-web to opt in)"
fi

# The wrappers source both env files as the service user. A successful read
# by the root installer (or systemd EnvironmentFile) would not prove access.
run_as_service_user() {
  if [ -z "$SERVICE_USER" ] || [ "$(id -un)" = "$SERVICE_USER" ]; then
    "$@"
  else
    runuser -u "$SERVICE_USER" -- "$@"
  fi
}

if ! run_as_service_user /bin/sh -ec '
  cd "$1"
  for file in "$2/bitget.env" "$2/telegram.env" config/track.env Makefile; do
    if [ ! -f "$file" ] || [ ! -r "$file" ]; then
      echo "service user cannot read $file" >&2
      exit 1
    fi
  done
  if [ ! -f .venv/bin/python ] || [ ! -x .venv/bin/python ]; then
    echo "service user cannot execute .venv/bin/python" >&2
    exit 1
  fi
  for dir in data reports data/processed data/raw reports/top50_data_readiness \
      reports/l106_live_g125 reports/l106_live_g125_live; do
    if [ ! -e "$dir" ]; then
      case "$dir" in */*) continue ;; esac
      dir=.
    fi
    if [ ! -d "$dir" ] || [ ! -x "$dir" ] || [ ! -w "$dir" ]; then
      echo "service user cannot write to $dir" >&2
      exit 1
    fi
  done
' sh "$PROJECT_ROOT" "$CONFIG_DIR"; then
  echo "service-user preflight failed for $SERVICE_USER. Verify ownership and access before installing timers." >&2
  exit 1
fi

# 5. Install rendered systemd units atomically (0644).
mkdir -p "$SYSTEMD_DIR"
for unit in $CANONICAL_UNITS; do
  dest="$SYSTEMD_DIR/$unit"
  tmp_dest="$dest.tmp.$$"
  render_unit "$UNIT_SRC_DIR/$unit" > "$tmp_dest"
  chmod 0644 "$tmp_dest"
  mv -f "$tmp_dest" "$dest"
  echo "installed $dest"
done

"$SYSTEMCTL" daemon-reload
for timer in atlas20-prepare.timer atlas20-execute.timer atlas20-monitor.timer; do
  atlas20_check_loaded_timer "$timer"
done
atlas20_check_legacy_timers retire
"$SYSTEMCTL" enable --now atlas20-prepare.timer atlas20-execute.timer atlas20-monitor.timer
if [ "$ENABLE_DASHBOARD" = "1" ]; then
  "$SYSTEMCTL" enable --now atlas20-dashboard.service
else
  "$SYSTEMCTL" disable --now atlas20-dashboard.service >/dev/null 2>&1 || true
fi

# 6. Export initial dashboard_snapshot.json & capital_handoff.json so unified :8787 has immediate telemetry.
EXPORT_PYTHON="$PROJECT_ROOT/.venv/bin/python"
if [ "${ATLAS20_SKIP_SNAPSHOT_EXPORT:-0}" != "1" ] && { [ -z "${PYTEST_CURRENT_TEST:-}" ] || [ ! -e "$PROJECT_ROOT/.git" ] || [ -n "${ATLAS20_REPORT_ROOT:-}" ]; } && [ -f "$PROJECT_ROOT/scripts/export_dashboard_snapshot.py" ] && [ -x "$EXPORT_PYTHON" ]; then
  run_as_service_user "$EXPORT_PYTHON" "$PROJECT_ROOT/scripts/export_dashboard_snapshot.py" --project-root "$PROJECT_ROOT" || true
fi

echo "Atlas20 systemd timers & snapshot bridge installed cleanly:"
"$SYSTEMCTL" list-timers --all 'atlas20-*' --no-pager || true
