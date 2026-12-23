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

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_ROOT / "src"
for path in (PROJECT_ROOT, SRC_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from atlas20.config import load_config  # noqa: E402
from atlas20.data.coinmarketcap import cmc_rows
from atlas20.data.completeness import TRAILING_DAYS, assess_last_day
from atlas20.data.fast_panel_cache import fast_panel_last_day
from atlas20.data.processor import _load_cached_id_map
from atlas20.data.raw_windows import EPOCH_ORDINAL, raw_window_session, window_index
from atlas20.data.validation import utc_days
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
    """Check the same newest valid close as the builder before spending a retry.

    An older cap cannot certify a newer close with a missing cap. An absent
    anchor history leaves the decision to the full build and its normal gates.
    """
    try:
        cfg = load_config(config_path)
    except (OSError, ValueError):
        return True, []
    raw_dir = cfg.resolve_path(cfg.paths.raw_dir)
    index = window_index(raw_dir / "coinmarketcap" / "history")
    id_by_symbol = _load_cached_id_map(raw_dir) or {}
    id_by_symbol.update({key.upper(): int(value) for key, value in cfg.universe.cmc_symbol_aliases.items()})
    target = target_day.toordinal() - EPOCH_ORDINAL
    missing_anchors: list[str] = []
    for coin_id, symbol, default_cmc_id in _ANCHOR_CMC_COINS:
        files = index.manifest(str(id_by_symbol.get(symbol, default_cmc_id)))
        if not files:
            continue
        for window in reversed(files):
            try:
                payload = json.loads((index.directory / window.name).read_bytes())
            except (OSError, ValueError):
                continue
            if not isinstance(payload, list):
                continue
            rows = cmc_rows(payload).rows
            quote = next((values for day, values in reversed(rows) if day == target), None)
            if quote is not None:
                if not quote[2] > 0:
                    missing_anchors.append(coin_id)
                break
        else:
            missing_anchors.append(coin_id)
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
    """Scan for invalid dates but keep only the scoring window, even for unsorted panels."""
    if not panel.is_file():
        return None
    required = {"date", "coin_id", "volume_usd", "market_cap"}
    tail = pd.DataFrame(columns=sorted(required))
    try:
        with pd.read_csv(panel, usecols=required.__contains__, chunksize=8192) as chunks:
            for chunk in chunks:
                if chunk.empty or not required.issubset(chunk.columns):
                    return chunk.head(0)
                chunk["date"] = utc_days(chunk["date"])
                if chunk["date"].isna().any():
                    return chunk.loc[chunk["date"].isna()].head(1).copy()
                latest = chunk["date"].max()
                if not tail.empty:
                    latest = max(latest, tail["date"].max())
                start = latest - pd.Timedelta(days=TRAILING_DAYS)
                current = chunk.loc[chunk["date"] >= start]
                if tail.empty:
                    tail = current.copy()
                else:
                    tail = pd.concat([tail.loc[tail["date"] >= start], current], ignore_index=True)
                # Two copies suffice to reject a duplicate if that day is still
                # in the scoring window after all later chunks have been read.
                if tail.duplicated(["date", "coin_id"]).any():
                    copies = tail.groupby(["date", "coin_id"], dropna=False).cumcount()
                    tail = tail.loc[copies < 2].copy()
    except (OSError, ValueError):
        return None
    return tail


def _panel_incomplete_reason(panel: Path, *, expected_day: date | None = None) -> str | None:
    """Detect a persisted panel whose newest day is partial or has stale live cross-checks."""

    frame = _read_completeness_panel(panel)
    if frame is None:
        return f"cannot read {panel.name} to check last-day completeness"
    if {"date", "coin_id", "volume_usd", "market_cap"}.issubset(frame.columns):
        verdict = assess_last_day(frame)
        if not verdict.complete:
            return f"last panel day is incomplete ({verdict.describe()})"
        # Sparse tail probes can miss a newer day in an unsorted file. The
        # bounded completeness scan has the true UTC maximum at no extra I/O.
        if expected_day is not None and verdict.date is not None and verdict.date.date() != expected_day:
            return f"latest panel day {verdict.date.date()} differs from the last completed UTC day {expected_day}"
    quality_path = panel.parent / "data_quality.csv"
    if quality_path.is_file():
        try:
            quality = pd.read_csv(quality_path)
        except (OSError, ValueError):
            return f"cannot read {quality_path.name} to verify independent-source coverage"
        if {"crosscheck_reason", "crosscheck_primary_ended"}.issubset(quality.columns):
            ended = (
                quality["crosscheck_primary_ended"].astype(str).str.strip().str.lower()
                .isin({"true", "1", "1.0"})
            )
            reasons = quality["crosscheck_reason"].fillna("").astype(str)
            # The adjudicator reports "unverified" when no venue passed. Its
            # individual verdicts distinguish staleness from insufficient history.
            providers = quality.filter(regex=r"^crosscheck_.+_reason$")
            stale_venue = providers.isin(_STALE_CROSSCHECK_REASONS).any(axis=1)
            stale = quality.loc[~ended & (
                reasons.isin(_STALE_CROSSCHECK_REASONS) | (reasons.eq("unverified") & stale_venue)
            )]
            if not stale.empty:
                ids = stale.get("coin_id", stale.index.to_series())
                labels = stale.get("symbol", ids).fillna(ids).astype(str).tolist()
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
    incomplete = _panel_incomplete_reason(panel, expected_day=last_completed_utc_day(now))
    if incomplete is not None:
        return False, incomplete
    return True, None


@raw_window_session()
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
