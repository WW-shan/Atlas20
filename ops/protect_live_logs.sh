#!/bin/sh
# Keep the append-only launchd logs alive through desktop cleanup tools, with
# owner-safe size-bounded rotation so uappnd logs do not grow unboundedly.
#
# Tencent Lemon has no documented, stable per-path cleanup exclusion that can
# be safely written from this repository. macOS append-only user flags protect
# the files at the filesystem layer instead: launchd can append new output, but
# cleanup tools cannot truncate or unlink an existing log. The launchd job
# com.atlas20.protect-live-logs reruns this script at login and every five
# minutes so a missing file is recreated, oversized logs are rotated safely by
# the file owner, and uappnd protection is restored.
#
# This is intentionally macOS-specific. ATLAS20_LOG_DIR exists only to let the
# real filesystem behavior run in tests against a temporary directory.

set -eu

LOG_DIR="${ATLAS20_LOG_DIR:-$HOME/Library/Logs}"
MAX_LOG_BYTES="${ATLAS20_MAX_LOG_BYTES:-52428800}"
MAX_ROTATED_LOGS="${ATLAS20_MAX_ROTATED_LOGS:-3}"
LOG_NAMES="
atlas20-derivatives-execute.log
atlas20-derivatives-prepare.log
atlas20-keep-awake.log
atlas20-live-monitor.log
atlas20-log-protect.log
"

if ! command -v chflags >/dev/null 2>&1; then
  echo "chflags is required to protect Atlas20 launchd logs" >&2
  exit 1
fi

mkdir -p "$LOG_DIR"
umask 077

rotate_log_if_needed() {
  target="$1"
  if [ "$MAX_LOG_BYTES" -le 0 ] || [ ! -f "$target" ]; then
    return 0
  fi
  size=$(stat -f '%z' "$target")
  if [ "$size" -le "$MAX_LOG_BYTES" ]; then
    return 0
  fi

  idx="$MAX_ROTATED_LOGS"
  while [ "$idx" -ge 1 ]; do
    archive="$target.$idx"
    if [ -f "$archive" ]; then
      chflags nouappnd "$archive"
    fi
    idx=$((idx - 1))
  done

  oldest="$target.$MAX_ROTATED_LOGS"
  if [ -f "$oldest" ]; then
    rm -f "$oldest"
  fi

  idx=$((MAX_ROTATED_LOGS - 1))
  while [ "$idx" -ge 1 ]; do
    src="$target.$idx"
    dst="$target.$((idx + 1))"
    if [ -f "$src" ]; then
      mv -f "$src" "$dst"
      chflags uappnd "$dst"
    fi
    idx=$((idx - 1))
  done

  chflags nouappnd "$target"
  if [ "$MAX_ROTATED_LOGS" -ge 1 ]; then
    mv -f "$target" "$target.1"
    chflags uappnd "$target.1"
  else
    rm -f "$target"
  fi
  : >"$target"
}

for name in $LOG_NAMES; do
  log_path="$LOG_DIR/$name"

  if [ -L "$log_path" ]; then
    echo "refusing to protect symlink: $log_path" >&2
    exit 1
  fi
  if [ ! -e "$log_path" ]; then
    : >"$log_path"
  elif [ ! -f "$log_path" ]; then
    echo "refusing to protect non-regular file: $log_path" >&2
    exit 1
  fi

  rotate_log_if_needed "$log_path"

  flags=$(stat -f '%Sf' "$log_path")
  case ",$flags," in
    *,uappnd,*) ;;
    *) chflags uappnd "$log_path" ;;
  esac

  flags=$(stat -f '%Sf' "$log_path")
  case ",$flags," in
    *,uappnd,*) ;;
    *)
      echo "failed to set append-only flag: $log_path" >&2
      exit 1
      ;;
  esac
done
