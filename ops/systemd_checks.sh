#!/bin/sh
# Sourced by the installer and make status-systemd. SYSTEMCTL is the selected
# binary. The schedule validator accepts either a template or systemctl cat.
atlas20_check_timer_schedule() {
  case "$1" in
    atlas20-prepare.timer) clock=00:18:00; persistent=false; accuracy=1s ;;
    atlas20-execute.timer) clock=01:05:00; persistent=false; accuracy=1s ;;
    atlas20-monitor.timer) clock=11:00:00; persistent=true; accuracy=15s ;;
    *) echo "[UNSAFE] unknown timer $1" >&2; return 1 ;;
  esac
  if ! awk -v clock="$clock" -v persistent="$persistent" -v accuracy="$accuracy" -v unit="$1" '
      BEGIN { sub(/\.timer$/, ".service", unit) }
      { sub(/^[[:space:]]+/, ""); sub(/[[:space:]]+$/, "") }
      /^\[/ { in_timer = ($0 == "[Timer]"); next }
      !in_timer || /^(#|;|$)/ { next }
      { sub(/[[:space:]]*=[[:space:]]*/, "=") }
      /^OnCalendar=/ { if ($0 != "OnCalendar=*-*-* " clock " UTC") bad=1; calendars++; next }
      /^Persistent=/ { if ($0 != "Persistent=" persistent) bad=1; persistences++; next }
      /^Unit=/ { if ($0 != "Unit=" unit) bad=1; units++; next }
      /^AccuracySec=/ { if ($0 != "AccuracySec=" accuracy) bad=1; accuracies++; next }
      /^(On[A-Za-z]+|RandomizedDelaySec|RandomizedOffsetSec)=/ { bad=1 }
      END { exit (bad || calendars != 1 || persistences != 1 || units != 1 || accuracies != 1) }
    '; then
    echo "[UNSAFE] $1 requires one $clock UTC schedule, Persistent=$persistent, AccuracySec=$accuracy and the matching service" >&2
    return 1
  fi
}

atlas20_check_loaded_timer() {
  if ! timer_config=$("$SYSTEMCTL" cat "$1" --no-pager) ||
     ! printf '%s\n' "$timer_config" | atlas20_check_timer_schedule "$1" ||
     ! reload=$("$SYSTEMCTL" show "$1" --property=NeedDaemonReload --value) || [ "$reload" != no ]; then
    echo "[UNSAFE] cannot verify the loaded timer and its drop-ins for $1" >&2
    return 1
  fi
}

atlas20_check_legacy_timers() {
  for legacy in atlas20-derivatives-prepare.timer atlas20-derivatives-execute.timer; do
    if ! load=$("$SYSTEMCTL" show "$legacy" --property=LoadState --value); then
      echo "[UNSAFE] unable to query $legacy" >&2
      return 1
    fi
    case "$load" in
      not-found) continue ;;
      loaded|masked) ;;
      *) echo "[UNSAFE] $legacy has unexpected LoadState=$load" >&2; return 1 ;;
    esac
    if [ "$1" = retire ] && [ "$load" = loaded ]; then
      if ! "$SYSTEMCTL" disable --now "$legacy"; then
        echo "[UNSAFE] failed to stop and disable $legacy" >&2
        return 1
      fi
    fi
    # systemctl exits nonzero for both an inactive unit and a query failure.
    # Accept only the explicit states indicating a retired timer.
    active=$("$SYSTEMCTL" is-active "$legacy") || :
    enabled=$("$SYSTEMCTL" is-enabled "$legacy") || :
    case "$active/$enabled" in
      inactive/disabled|inactive/masked|inactive/masked-runtime|inactive/static) ;;
      *) echo "[UNSAFE] $legacy is not retired ($active/$enabled)" >&2; return 1 ;;
    esac
  done
}
