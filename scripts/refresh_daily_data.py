"""Refresh the raw cache and rebuild the processed panel, safely and once.

The production chain calls this step before signal construction and execution.
A file lock prevents overlapping cache writers, and a current panel skips
redundant work. There is no preparation-wall-clock deadline: the chain stops
when a real refresh fails or the rebuilt panel lacks the last completed UTC
day. It never treats stale or partial data as a successful handoff.
"""

# ruff: noqa: E402

from __future__ import annotations

import argparse
from datetime import date, datetime, timezone
from filelock import FileLock, Timeout
import json
from pathlib import Path
import sys
import time

import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_ROOT / "src"
for path in (PROJECT_ROOT, SRC_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from atlas20.config import load_config  # noqa: E402
from atlas20.data.completeness import assess_last_day  # noqa: E402
from atlas20.data.fast_panel_cache import (  # noqa: E402
    fast_panel_last_day,
    read_panel_cached,
)
from atlas20.derivatives.live_chain import (  # noqa: E402
    as_utc,
    PANEL_FILENAME,
    last_completed_utc_day,
)

from scripts import build_datasets, download_data  # noqa: E402

DEFAULT_CONFIG = "config/base.yaml"
DEFAULT_LOCK = PROJECT_ROOT / "data" / ".daily-refresh.lock"
_STALE_CROSSCHECK_REASONS = frozenset({"secondary_stale", "latest_primary_unverified"})
_ANCHOR_CMC_COINS: tuple[tuple[str, str, int], ...] = (
    ("bitcoin", "BTC", 1),
    ("ethereum", "ETH", 1027),
)
_ACTIVE_RETRY_GATE: tuple[date, bool] | None = None


def _cmc_anchors_have_completed_day(
    config_path: str,
    target_day: date,
) -> tuple[bool, list[str]]:
    """Fast pre-build check that CMC raw cache has materialized ``target_day`` on BTC/ETH.

    When ``refresh_daily_data`` runs early (before CMC finalizes ``D-1``) and
    has retry attempts remaining, checking the newest cached JSON window for
    ``bitcoin`` and ``ethereum`` (<2ms) avoids wasting ~205s rebuilding
    ``panel_daily.csv`` across 33k+ JSON files on an incomplete provider day.
    If no local CMC history directory or anchor cache files exist (e.g., in
    synthetic unit tests), returns ``(True, [])`` so ``build_datasets`` runs
    normally.
    """

    try:
        cfg = load_config(config_path)
    except Exception:  # noqa: BLE001
        return True, []
    cmc_root = cfg.resolve_path(cfg.paths.raw_dir) / "coinmarketcap"
    history_dir = cmc_root / "history"
    if not history_dir.is_dir():
        return True, []

    id_by_symbol: dict[str, int] = {}
    id_map_path = cmc_root / "id_map.json"
    if id_map_path.is_file():
        try:
            raw_map = json.loads(id_map_path.read_text(encoding="utf-8"))
            if isinstance(raw_map, dict):
                for sym, cid in raw_map.items():
                    try:
                        id_by_symbol[str(sym).upper()] = int(cid)
                    except (TypeError, ValueError):
                        continue
        except (OSError, json.JSONDecodeError):
            pass

    target_iso = target_day.isoformat()
    any_anchor_files = False
    missing_anchors: list[str] = []
    for coin_id, symbol, default_cmc_id in _ANCHOR_CMC_COINS:
        cmc_id = id_by_symbol.get(symbol, default_cmc_id)
        files = sorted(
            history_dir.glob(f"{cmc_id}_*.json"),
            key=lambda item: item.stat().st_mtime_ns,
            reverse=True,
        )
        if not files:
            continue
        any_anchor_files = True
        found = False
        for path in files:
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                continue
            if not isinstance(payload, list):
                continue
            for row in payload:
                if not isinstance(row, dict):
                    continue
                if str(row.get("timeOpen") or "")[:10] != target_iso:
                    continue
                quote = row.get("quote") or {}
                raw_close = quote.get("close")
                raw_cap = quote.get("marketCap")
                if raw_close is None or raw_cap is None:
                    continue
                try:
                    close_f = float(raw_close)
                    cap_f = float(raw_cap)
                except (TypeError, ValueError):
                    continue
                if np.isfinite(close_f) and close_f > 0.0 and np.isfinite(cap_f) and cap_f > 0.0:
                    found = True
                    break
            if found:
                break
        if not found:
            missing_anchors.append(coin_id)

    if not any_anchor_files:
        return True, []
    return not missing_anchors, missing_anchors


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", default=DEFAULT_CONFIG)
    parser.add_argument("--lock", type=Path, default=DEFAULT_LOCK)
    parser.add_argument(
        "--panel",
        type=Path,
        default=None,
        help="processed panel to check (default: the path the strategy resolves)",
    )
    parser.add_argument(
        "--wait-seconds",
        type=float,
        default=0.0,
        help="how long to wait for a sibling refresh before skipping (default: do not wait)",
    )
    parser.add_argument(
        "--max-attempts",
        type=int,
        default=1,
        help="bounded refresh attempts when the provider has not yet published the completed UTC day",
    )
    parser.add_argument(
        "--retry-delay-seconds",
        type=float,
        default=300.0,
        help="seconds to wait between refresh attempts",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="refresh even when the panel already carries the last completed day",
    )
    parser.add_argument(
        "--now",
        default=None,
        help="ISO-8601 UTC timestamp to evaluate against (default: the real clock)",
    )
    return parser.parse_args(argv)


def panel_path_for(config_path: str) -> Path:
    """The processed panel the strategy reads, resolved the same way it does."""

    config = load_config(config_path)
    return Path(config.resolve_path(config.paths.processed_dir)) / PANEL_FILENAME


def panel_end_date(panel: Path) -> date | None:
    return fast_panel_last_day(panel)


def panel_lags_last_completed_day(panel: Path, now: datetime) -> bool:
    end = panel_end_date(panel)
    if end is None:
        return True
    return end != last_completed_utc_day(now)


_panel_end_date_fast = panel_end_date
_panel_lags_fast = panel_lags_last_completed_day


def _read_completeness_panel(panel: Path) -> pd.DataFrame | None:
    if not panel.is_file():
        return None
    try:
        return read_panel_cached(
            panel,
            usecols=["date", "coin_id", "volume_usd", "market_cap"],
            copy=False,
        )
    except (OSError, ValueError, pd.errors.ParserError, pd.errors.EmptyDataError):
        try:
            return read_panel_cached(panel, copy=False)
        except (OSError, ValueError, pd.errors.ParserError, pd.errors.EmptyDataError):
            return None


def _panel_incomplete_reason(panel: Path) -> str | None:
    """Detect a persisted panel whose newest day is partial or has stale live cross-checks."""

    frame = _read_completeness_panel(panel)
    if frame is None:
        return None
    if {"date", "coin_id", "volume_usd", "market_cap"}.issubset(frame.columns):
        verdict = assess_last_day(frame)
        if not verdict.complete:
            return f"last panel day is incomplete ({verdict.describe()})"
    quality_path = panel.parent / "data_quality.csv"
    if quality_path.is_file():
        try:
            quality = pd.read_csv(quality_path)
        except (OSError, ValueError, pd.errors.ParserError, pd.errors.EmptyDataError):
            quality = pd.DataFrame()
        if {"crosscheck_reason", "crosscheck_primary_ended"}.issubset(quality.columns):
            ended = quality["crosscheck_primary_ended"].fillna(False).astype(bool)
            reasons = quality["crosscheck_reason"].fillna("").astype(str)
            stale = quality.loc[~ended & reasons.isin(_STALE_CROSSCHECK_REASONS)]
            if not stale.empty:
                labels = (
                    stale["symbol"].fillna(stale["coin_id"]).astype(str).tolist()
                    if "symbol" in stale.columns and "coin_id" in stale.columns
                    else stale.index.astype(str).tolist()
                )
                return (
                    "live asset(s) lack latest-day independent cross-check coverage: "
                    + ", ".join(labels[:8])
                )
    return None


def _panel_needs_force_for_partial_day(panel: Path, now: datetime) -> bool:
    """True when the panel already carries the target day, but that day is partial volume."""

    if panel_lags_last_completed_day(panel, now) or not panel.is_file():
        return False
    frame = _read_completeness_panel(panel)
    if frame is None:
        return False
    if not {"date", "coin_id", "volume_usd", "market_cap"}.issubset(frame.columns):
        return False
    return not assess_last_day(frame).complete


def _panel_ready(panel: Path, now: datetime) -> tuple[bool, str | None]:
    if panel_lags_last_completed_day(panel, now):
        return (
            False,
            f"panel still lacks the last completed UTC day {last_completed_utc_day(now).isoformat()}",
        )
    incomplete = _panel_incomplete_reason(panel)
    if incomplete is not None:
        return False, incomplete
    return True, None


def run_refresh(config_path: str, *, force: bool = False) -> None:
    """The two steps the plist used to chain with ``&&``.

    ``force`` must reach the downloader, not just the panel-level skip gate:
    a partial provider day can have the expected date while still needing a
    fresh full-history fetch before the rebuild.
    """

    download_args = ["--config", config_path]
    if force:
        download_args.append("--force")
    download_data.main(download_args)
    gate = _ACTIVE_RETRY_GATE
    if gate is not None:
        target_day, retries_remaining = gate
        if retries_remaining:
            anchors_ready, missing_anchors = _cmc_anchors_have_completed_day(
                config_path, target_day
            )
            if not anchors_ready:
                print(
                    "CMC anchor finality check: "
                    f"{', '.join(missing_anchors)} missing {target_day.isoformat()}; "
                    "skipping build_datasets before retry",
                    file=sys.stderr,
                )
                return
    build_datasets.main(["--config", config_path])


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if int(args.max_attempts) < 1:
        raise SystemExit("--max-attempts must be at least 1")
    if float(args.retry_delay_seconds) < 0.0:
        raise SystemExit("--retry-delay-seconds must be non-negative")
    now = (
        as_utc(datetime.fromisoformat(args.now))
        if args.now
        else datetime.now(timezone.utc)
    )
    panel = Path(args.panel) if args.panel is not None else panel_path_for(args.config)

    ready_before, _ = _panel_ready(panel, now)
    if not args.force and ready_before:
        print(f"panel already carries {last_completed_utc_day(now).isoformat()}; skipping refresh")
        return 0

    lock = FileLock(str(args.lock))
    try:
        lock.acquire(timeout=float(args.wait_seconds))
    except Timeout:
        print(f"another refresh holds {args.lock}; skipping")
        return 0
    try:
        # A sibling may have finished while we waited for the lock.
        ready_after_lock, _ = _panel_ready(panel, now)
        if not args.force and ready_after_lock:
            print("panel became current while waiting for the lock; skipping refresh")
            return 0
        max_attempts = int(args.max_attempts)
        retry_delay = float(args.retry_delay_seconds)
        for attempt in range(1, max_attempts + 1):
            attempt_force = bool(args.force or _panel_needs_force_for_partial_day(panel, now))
            suffix = f" (attempt {attempt}/{max_attempts})" if max_attempts > 1 else ""
            print(
                f"refreshing{suffix}: panel ends {panel_end_date(panel) or 'missing'}, "
                f"{last_completed_utc_day(now).isoformat()} is the last completed UTC day"
            )
            try:
                global _ACTIVE_RETRY_GATE
                _ACTIVE_RETRY_GATE = (
                    last_completed_utc_day(now),
                    attempt < max_attempts,
                )
                try:
                    run_refresh(args.config, force=attempt_force)
                finally:
                    _ACTIVE_RETRY_GATE = None
            except Exception as exc:  # noqa: BLE001 - retry bounded transient failures, fail closed on final attempt
                if attempt >= max_attempts:
                    raise
                print(
                    f"refresh attempt {attempt}/{max_attempts} raised {type(exc).__name__}: {exc}; "
                    f"retrying in {retry_delay:g}s",
                    file=sys.stderr,
                )
                if retry_delay > 0.0:
                    time.sleep(retry_delay)
                continue

            # A refresh can finish without advancing the panel when one live asset
            # is still unverified (the processor intentionally holds the last
            # complete day) or when a partial day / lagging second source still
            # blocks live admission.  Never hand off a stale or partial snapshot.
            ready_now, reason = _panel_ready(panel, now)
            if ready_now:
                return 0
            if attempt < max_attempts:
                print(
                    f"refresh attempt {attempt}/{max_attempts} incomplete: {reason}; "
                    f"retrying in {retry_delay:g}s",
                    file=sys.stderr,
                )
                if retry_delay > 0.0:
                    time.sleep(retry_delay)
                continue
            print(
                f"refresh completed but {reason}; failing the data node",
                file=sys.stderr,
            )
            return 3
    finally:
        lock.release()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
