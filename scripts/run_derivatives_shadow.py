"""Research-only shadow tracker for the LS23, LS42, and LS43 long/short candidates.

This script rebuilds a frozen long/short target book from point-in-time data,
records the signed long/short targets, and runs the derivatives research
engine.  It never creates orders, never touches the live executor, and never
changes the live LS45-G125 track (the explicit wrapper selects that ID).

The default funding source is zero, which is an explicit upper bound because
the OOS mark tree extends beyond the exact Bitget funding history.  When a
non-zero funding source is selected, short selection is stopped once that
source becomes stale; positions are flattened at the first subsequent signal
day rather than silently carrying the last settlement forever.
"""

# ruff: noqa: E402

from __future__ import annotations

import argparse
import copy
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sys
from datetime import date, datetime, timezone
from typing import Any, Iterable, Mapping

import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_ROOT / "src"
for path in (PROJECT_ROOT, SRC_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from atlas20.derivatives.data import load_mark_candles  # noqa: E402
from atlas20.derivatives.engine import (  # noqa: E402
    DerivativeBacktestConfig,
    run_derivative_backtest,
)
from atlas20.derivatives.execution import ContractSpec  # noqa: E402
from atlas20.derivatives.data_audit import audit_derivatives_data  # noqa: E402
from atlas20.derivatives.live_chain import (  # noqa: E402
    L106_PURELONG_G125_M090_FROZEN_CONFIG,
    L106_PURELONG_G125_M090_SPEC,
    L106_PURELONG_MINDOF_G125_M090_FROZEN_CONFIG,
    L106_PURELONG_MINDOF_G125_M090_SPEC,
    LS104_G175_M090_SPEC,
    file_sha256,
)
from atlas20.derivatives.signals import (  # noqa: E402
    build_l106_derivative_targets,
    build_short_episode_block_windows,
    combine_long_with_cash_budgeted_short,
    normalize_funding_rates_to_daily_carry,
    scale_long_targets,
)
from atlas20.derivatives.top50_readiness import (
    SelectionMember,  # noqa: E402
    ReadyTop20,
    bind_executable_top20_history,
    load_ready_top20_history,
)
from atlas20.config import load_config  # noqa: E402
from atlas20.logging_utils import configure_logging, ensure_dir  # noqa: E402
from atlas20.reporting.report import dataframe_to_markdown  # noqa: E402

from scripts.run_derivatives_backtest import (  # noqa: E402
    _funding_for_source,
    _long_targets_from_build,
    _restrict_targets,
)
from scripts.run_derivatives_oos import load_symbol_map, resolve_signal_window  # noqa: E402
from scripts.run_h5_regime_short_router import (  # noqa: E402
    BASELINE_ID,
    FROZEN_CONFIG,
    LS23_CANDIDATE_ID,
    LS42_CANDIDATE_ID,
    LS42_SPEC_PATH,
    LS43_CANDIDATE_ID,
    LS43_SPEC_PATH,
    LS45_CANDIDATE_ID,
    LS45_SPEC_PATH,
    LS46_CANDIDATE_ID,
    LS46_SPEC_PATH,
    LS47_CANDIDATE_ID,
    LS47_SPEC_PATH,
    LS48_CANDIDATE_ID,
    LS48_SPEC_PATH,
    LS49_CANDIDATE_ID,
    LS49_SPEC_PATH,
    LS50_CANDIDATE_ID,
    LS50_SPEC_PATH,
    LS51_CANDIDATE_ID,
    LS51_SPEC_PATH,
    LS52_CANDIDATE_ID,
    LS52_SPEC_PATH,
    LS53_CANDIDATE_ID,
    LS53_SPEC_PATH,
    LS54_CANDIDATE_ID,
    LS54_SPEC_PATH,
    LS55_CANDIDATE_ID,
    LS55_SPEC_PATH,
    LS56_CANDIDATE_ID,
    LS56_SPEC_PATH,
    LS57_CANDIDATE_ID,
    LS57_SPEC_PATH,
    L106_MINDOF_CANDIDATE_ID,
    L106_MINDOF_SPEC_PATH,
    L106_PURELONG_TRIALS,
    L106_SMOOTH_CANDIDATE_ID,
    L106_SMOOTH_SPEC_PATH,
    L106_SPEC_BY_TRIAL,
    PROFIT_LOCK_REDISTRIBUTE_CONFIG_BY_TRIAL,
    REVERSAL_SHORT_CONFIG_BY_TRIAL,
    SHORT_CANDIDATES,
    STOP_STATE_REVERSAL_SHORT_TRIALS,
    build_reversal_short_block_windows,
    build_long_targets_for_trial,
    build_short_targets_for_trial,
    suppress_long_targets_while_reversal_short,
)
from scripts.run_phase_momentum import _load_market  # noqa: E402
from scripts.run_phase_momentum_live_signal import _resolve_build  # noqa: E402
from scripts.run_strategy_evidence_audit import _metrics_from_returns  # noqa: E402

SHADOW_SPEC = LS23_CANDIDATE_ID
OOS_START = "2026-09-22"
DEFAULT_WARMUP_START = "2021-01-01"
DEFAULT_RAW_DIR = Path("data/raw/bitget_derivatives/merged_oos_20261112")
DEFAULT_OUTPUT_DIR = Path(
    "reports/derivatives_track_h5_profit_lock_regime_short/shadow_oos_2026_11"
)
TRIAL_CHOICES = (
    BASELINE_ID,
    LS23_CANDIDATE_ID,
    LS42_CANDIDATE_ID,
    LS43_CANDIDATE_ID,
    LS45_CANDIDATE_ID,
    LS46_CANDIDATE_ID,
    LS47_CANDIDATE_ID,
    LS48_CANDIDATE_ID,
    LS49_CANDIDATE_ID,
    LS50_CANDIDATE_ID,
    LS51_CANDIDATE_ID,
    LS52_CANDIDATE_ID,
    LS53_CANDIDATE_ID,
    LS54_CANDIDATE_ID,
    LS55_CANDIDATE_ID,
    LS56_CANDIDATE_ID,
    LS57_CANDIDATE_ID,
    L106_SMOOTH_CANDIDATE_ID,
    L106_MINDOF_CANDIDATE_ID,
)
_TARGET_COLUMNS = [
    "signal_date",
    "execution_hint",
    "asset",
    "side",
    "target_weight",
    "target_notional_per_1k",
    "change_weight",
    "change_notional_per_1k",
    "action",
]


def _as_utc(value: object) -> pd.Timestamp:
    stamp = pd.Timestamp(value)
    if stamp.tzinfo is None:
        return stamp.tz_localize("UTC")
    return stamp.tz_convert("UTC")


def _as_utc_index(index: pd.Index) -> pd.DatetimeIndex:
    if isinstance(index, pd.DatetimeIndex):
        if index.tz is None:
            return index.tz_localize("UTC")
        if str(index.tz) == "UTC":
            return index
        return index.tz_convert("UTC")
    return pd.DatetimeIndex([_as_utc(value) for value in index])


def _execution_hint(
    signal: pd.Timestamp,
    *,
    execution_hour: int = 1,
    execution_minute: int = 5,
) -> pd.Timestamp:
    """Return the configured T+1 execution hint for a daily signal."""

    return _as_utc(signal).normalize() + pd.Timedelta(
        days=1,
        hours=execution_hour,
        minutes=execution_minute,
    )


def _execution_price_model(snap: str) -> str:
    """Name the hourly-bar execution-price convention written to manifests."""

    return f"mark_1h_open_{snap}"


def _targets_executing_after(
    targets: Mapping[pd.Timestamp, pd.Series],
    start: pd.Timestamp,
    *,
    execution_hour: int = 1,
    execution_minute: int = 5,
) -> dict[pd.Timestamp, pd.Series]:
    """Keep signals whose T+1 fill falls inside the requested OOS window.

    The engine filters by normalized execution time.  Filtering by signal date
    instead would omit the carry-in signal from the previous day even though
    its configured T+1 fill is the first trade in the window.
    """
    start = _as_utc(start)
    return {
        _as_utc(signal): target
        for signal, target in targets.items()
        if _execution_hint(
            signal,
            execution_hour=execution_hour,
            execution_minute=execution_minute,
        )
        >= start
    }


def resolve_auxiliary_data_path(config_path: str, relative: str) -> Path:
    """Resolve research inputs from the selected config, not the caller's cwd."""

    return (Path(config_path).resolve().parent.parent / relative).resolve()


def validate_bear_lookback(value: int | None) -> int | None:
    """Return a predeclared weak-short lookback override, never a silent default change."""

    if value is None:
        return None
    if int(value) < 1:
        raise ValueError("bear lookback must be positive")
    return int(value)


def validate_short_universe(value: str) -> str:
    """Allow only the pre-registered short pools; default remains Top20."""

    mode = str(value).strip().lower()
    if mode not in {"top20", "top50", "21-50"}:
        raise ValueError(f"unsupported short universe: {value}")
    return mode


def _shadow_targets(
    targets: Mapping[pd.Timestamp, pd.Series],
    *,
    capital: float = 1000.0,
    execution_hour: int = 1,
    execution_minute: int = 5,
) -> pd.DataFrame:
    """Return a signed target ledger without losing short-side information.

    ``target_weight`` and ``target_notional_per_1k`` stay signed.  ``side`` is
    derived from the sign, while ``action`` describes the change from the
    previous target snapshot.  Closing rows use side ``flat`` and a zero target.
    """

    if not np.isfinite(capital) or capital <= 0.0:
        raise ValueError("capital must be positive and finite")

    rows: list[dict[str, object]] = []
    previous = pd.Series(dtype=float)
    for raw_signal, raw_target in sorted(targets.items()):
        signal = _as_utc(raw_signal)
        target = pd.to_numeric(pd.Series(raw_target), errors="coerce")
        target.index = target.index.astype(str)
        if target.isna().any() or not np.isfinite(target.to_numpy(dtype=float)).all():
            raise ValueError("shadow targets must be finite")
        target = target.astype(float).sort_index()

        index = previous.index.union(target.index)
        current = target.reindex(index).fillna(0.0)
        prior = previous.reindex(index).fillna(0.0)
        delta = current - prior
        for asset in index:
            weight = float(current.loc[asset])
            change = float(delta.loc[asset])
            if abs(weight) <= 1e-15 and abs(change) <= 1e-15:
                continue
            if weight > 1e-15:
                side = "long"
            elif weight < -1e-15:
                side = "short"
            else:
                side = "flat"
            if abs(change) <= 1e-12:
                action = "HOLD"
            elif abs(prior.loc[asset]) <= 1e-15 and abs(weight) > 1e-15:
                action = "OPEN"
            elif abs(weight) <= 1e-15 and abs(prior.loc[asset]) > 1e-15:
                action = "CLOSE"
            elif abs(weight) > abs(prior.loc[asset]):
                action = "INCREASE"
            else:
                action = "DECREASE"
            rows.append(
                {
                    "signal_date": signal,
                    "execution_hint": _execution_hint(
                        signal,
                        execution_hour=execution_hour,
                        execution_minute=execution_minute,
                    ),
                    "asset": str(asset),
                    "side": side,
                    "target_weight": weight,
                    "target_notional_per_1k": weight * float(capital),
                    "change_weight": change,
                    "change_notional_per_1k": change * float(capital),
                    "action": action,
                }
            )
        previous = target

    if not rows and targets:
        latest_signal = max(_as_utc(raw_signal) for raw_signal in targets)
        rows.append(
            {
                "signal_date": latest_signal,
                "execution_hint": _execution_hint(
                    latest_signal,
                    execution_hour=execution_hour,
                    execution_minute=execution_minute,
                ),
                "asset": "bitcoin",
                "side": "flat",
                "target_weight": 0.0,
                "target_notional_per_1k": 0.0,
                "change_weight": 0.0,
                "change_notional_per_1k": 0.0,
                "action": "HOLD",
            }
        )

    return pd.DataFrame(rows, columns=_TARGET_COLUMNS)



def _mark_coverage(
    marks: Mapping[str, pd.DataFrame],
    *,
    start: pd.Timestamp,
    end: pd.Timestamp,
) -> dict[str, Any]:
    """Measure hourly mark coverage over each asset's available history.

    Assets enter the point-in-time universe at different times.  Counting the
    pre-listing period as a data gap makes every later-listed asset look
    corrupt and hides the gaps that actually matter after it starts trading.
    """
    start = _as_utc(start)
    end = _as_utc(end)
    if end <= start:
        raise ValueError("coverage end must be after coverage start")
    missing_hours = 0
    expected_hours = 0
    expected_asset_hours_sum = 0
    assets_with_gaps = 0
    assets_with_observations = 0
    max_gap_hours = 0.0
    gap_event_count = 0
    two_hour_gap_count = 0
    for frame in marks.values():
        idx = _as_utc_index(frame.index)
        if idx.is_monotonic_increasing and not idx.has_duplicates:
            lo = int(idx.searchsorted(start, side="left"))
            hi = int(idx.searchsorted(end, side="left"))
            index = idx[lo:hi]
        else:
            index = idx[(idx >= start) & (idx < end)].drop_duplicates().sort_values()
        if index.empty:
            continue
        assets_with_observations += 1
        # A delisted/short-history asset is not expected to print after its
        # last observed mark.  Count only the interval in which it actually
        # has observations; otherwise a normal end-of-series is misreported as
        # thousands of provider gap hours.
        observed_end = min(end, index[-1] + pd.Timedelta(hours=1))
        expected = pd.date_range(index[0], observed_end, freq="h", inclusive="left")
        expected_hours = max(expected_hours, len(expected))
        expected_asset_hours_sum += len(expected)
        missing = expected.difference(index)
        if len(missing):
            assets_with_gaps += 1
            missing_hours += len(missing)
        if len(index) > 1:
            gaps = np.diff(index.as_unit("ns").asi8) / 3_600_000_000_000.0
            max_gap_hours = max(max_gap_hours, float(gaps.max()))
            material_gaps = gaps[gaps > 1.0]
            gap_event_count += int(len(material_gaps))
            two_hour_gap_count += int((material_gaps <= 2.0).sum())
    return {
        "window_start": str(start),
        "window_end": str(end),
        "assets": len(marks),
        "assets_with_observations": int(assets_with_observations),
        "expected_hours": int(expected_hours),
        "expected_asset_hours_sum": int(expected_asset_hours_sum),
        "missing_hours": int(missing_hours),
        "assets_with_gaps": int(assets_with_gaps),
        "max_gap_hours": float(max_gap_hours),
        "gap_event_count": int(gap_event_count),
        "two_hour_gap_count": int(two_hour_gap_count),
    }


def _candle_tree_provenance(
    raw_dir: Path,
    symbol_map: pd.DataFrame,
    *,
    candle_type: str,
) -> dict[str, Any]:
    """Hash every mapped candle file and report symbols without a local file.

    The live data audit fingerprints the *current* raw tree.  Historical
    stateful research also consumes a separate warmup tree, so that tree needs
    its own content identity instead of inheriting the current tree's pass.
    """

    raw_dir = Path(raw_dir)
    paths: set[Path] = set()
    missing_symbols: set[str] = set()
    required = {"coin_id", "bitget_symbol"}
    missing_columns = required.difference(symbol_map.columns)
    if missing_columns:
        raise ValueError(f"symbol map missing columns {sorted(missing_columns)}")
    for record in symbol_map.to_dict("records"):
        raw_symbol = record.get("bitget_symbol")
        if pd.isna(raw_symbol):
            continue
        symbol = str(raw_symbol).strip()
        if not symbol or symbol.lower() in {"nan", "none"}:
            continue
        path = raw_dir / "candles" / f"{symbol}_{candle_type}.csv"
        if path.is_file():
            paths.add(path)
        else:
            missing_symbols.add(symbol)

    files: dict[str, str] = {}
    for path in sorted(paths, key=str):
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        files[str(path.relative_to(raw_dir))] = digest.hexdigest()
    payload = "\n".join(f"{name}\0{digest}" for name, digest in files.items()).encode()
    fingerprint = "sha256:" + hashlib.sha256(payload).hexdigest() if files else None
    return {
        "raw_dir": str(raw_dir),
        "files": files,
        "file_count": len(files),
        "missing_symbols": sorted(missing_symbols),
        "fingerprint": fingerprint,
    }


def _mark_tree_provenance(
    raw_dir: Path,
    symbol_map: pd.DataFrame,
) -> dict[str, Any]:
    """Backward-compatible mark-candle provenance record."""

    payload = _candle_tree_provenance(raw_dir, symbol_map, candle_type="mark")
    return {
        **payload,
        "mark_file_count": int(payload["file_count"]),
    }


def _load_market_fill_candles(
    *,
    execution_dir: Path | None,
    warmup_dir: Path | None,
    symbol_map: pd.DataFrame,
    required_assets: Iterable[str] | None = None,
    require_all_mapped: bool = False,
) -> tuple[dict[str, pd.DataFrame], dict[str, Any]]:
    """Load last-price candles for scheduled fills and fingerprint both trees."""

    execution = (
        load_mark_candles(execution_dir, symbol_map, candle_type="market")
        if execution_dir is not None
        else {}
    )
    warmup = (
        load_mark_candles(warmup_dir, symbol_map, candle_type="market")
        if warmup_dir is not None
        else {}
    )
    candles = _merge_mark_maps(warmup, execution)
    if required_assets is None:
        required = (
            {
                str(record["coin_id"])
                for record in symbol_map.to_dict("records")
                if str(record.get("bitget_symbol") or "").strip()
                and str(record.get("contract_status") or "normal").strip().lower()
                == "normal"
            }
            if require_all_mapped
            else set(candles)
        )
    else:
        required = {str(asset) for asset in required_assets}
    missing = sorted(required.difference(candles))
    if missing:
        raise ValueError("missing market fill candles for: " + ", ".join(missing))

    files: dict[str, str] = {}
    trees: dict[str, object] = {}
    for label, directory in (("warmup", warmup_dir), ("execution", execution_dir)):
        if directory is None:
            trees[label] = None
            continue
        provenance = _candle_tree_provenance(directory, symbol_map, candle_type="market")
        trees[label] = provenance
        for name, digest in dict(provenance["files"]).items():
            files[f"{label}/{name}"] = str(digest)
    payload = "\n".join(f"{name}\0{digest}" for name, digest in sorted(files.items())).encode()
    fingerprint = "sha256:" + hashlib.sha256(payload).hexdigest() if files else None
    return candles, {
        "source": "bitget_market_1h_open",
        "execution_dir": None if execution_dir is None else str(execution_dir),
        "warmup_dir": None if warmup_dir is None else str(warmup_dir),
        "assets": sorted(candles),
        "missing_symbols": missing,
        "missing_required_assets": missing,
        "file_count": len(files),
        "files": files,
        "trees": trees,
        "fingerprint": fingerprint,
    }


def _execution_mark_audit(
    targets: Mapping[pd.Timestamp, pd.Series],
    mark_candles: Mapping[str, pd.DataFrame],
    *,
    execution_hour: int = 1,
    execution_minute: int = 5,
    execution_price_snap: str = "floor",
    max_lag_minutes: float = 60.0,
    start: pd.Timestamp | None = None,
) -> dict[str, Any]:
    """Check that every target change has a usable execution bar.

    ``_restrict_targets`` removes an asset when its own mark frame has no bar
    near the fill time.  This audit applies the same resolver after the signed
    long/short book is assembled and also includes assets that are being
    closed, making a silent target drop visible in the research manifest.
    """

    window_start = None if start is None else _as_utc(start)
    exact_bar_count = 0
    floor_resolved_count = 0
    provisional_resolved_count = 0
    unavailable_count = 0
    required_pair_count = 0
    missing: list[dict[str, str]] = []
    previous_assets: set[str] = set()
    mark_indices: dict[str, pd.DatetimeIndex] = {
        asset: (
            idx if idx.is_monotonic_increasing else idx.sort_values()
        )
        for asset, frame in mark_candles.items()
        for idx in (_as_utc_index(frame.index),)
    }
    empty_dt_index = pd.DatetimeIndex([], tz="UTC")
    max_lag = pd.Timedelta(minutes=float(max_lag_minutes))
    for signal_time in sorted(targets):
        signal = _as_utc(signal_time)
        execution_time = _execution_hint(
            signal,
            execution_hour=execution_hour,
            execution_minute=execution_minute,
        )
        if window_start is not None and execution_time < window_start:
            continue
        raw = pd.to_numeric(pd.Series(targets[signal_time]), errors="coerce")
        raw.index = raw.index.astype(str)
        if raw.isna().any() or not np.isfinite(raw.to_numpy(dtype=float)).all():
            raise ValueError("target weights must be finite numbers")
        current_assets = {
            str(asset) for asset, weight in raw.items() if abs(float(weight)) > 1e-15
        }
        required_assets = current_assets | previous_assets
        previous_assets = current_assets
        for asset in sorted(required_assets):
            required_pair_count += 1
            index = mark_indices.get(asset, empty_dt_index)
            pos = int(index.searchsorted(execution_time))
            if pos < len(index) and index[pos] == execution_time:
                exact_bar_count += 1
                continue
            lag = None
            if execution_price_snap == "floor":
                fpos = int(index.searchsorted(execution_time, side="right")) - 1
                if fpos >= 0:
                    lag = execution_time - index[fpos]
                resolved = lag is not None and lag <= max_lag
            elif execution_price_snap == "ceil":
                cpos = int(index.searchsorted(execution_time, side="left"))
                if cpos < len(index):
                    lag = index[cpos] - execution_time
                resolved = lag is not None and lag <= max_lag
            elif execution_price_snap == "exact":
                resolved = False
            else:
                raise ValueError("execution_price_snap must be 'exact', 'floor', or 'ceil'")
            if resolved:
                if lag is not None and lag > pd.Timedelta(hours=1):
                    provisional_resolved_count += 1
                else:
                    floor_resolved_count += 1
                continue
            unavailable_count += 1
            missing.append(
                {
                    "signal_date": str(signal),
                    "execution_hint": str(execution_time),
                    "asset": asset,
                    "reason": f"no mark within one hour for {execution_price_snap} snap",
                }
            )

    return {
        "execution_utc": f"{int(execution_hour):02d}:{int(execution_minute):02d}",
        "execution_price_snap": execution_price_snap,
        "required_pair_count": required_pair_count,
        "resolved_pair_count": exact_bar_count + floor_resolved_count,
        "exact_bar_count": exact_bar_count,
        "floor_resolved_count": floor_resolved_count,
        "provisional_resolved_count": provisional_resolved_count,
        "unavailable_pair_count": unavailable_count,
        # This count includes the one newest T+1 bar intentionally deferred to
        # the live executor; the caller filters that pair from hard failures.
        "missing_pair_count": len(missing),
        "missing": missing,
    }


def _fill_required_assets(
    targets: Mapping[pd.Timestamp, pd.Series],
    *,
    start: pd.Timestamp,
    execution_hour: int = 1,
    execution_minute: int = 5,
) -> set[str]:
    """Assets that can open, change or close after the evaluated start."""

    required: set[str] = set()
    previous: set[str] = set()
    seen_evaluation_signal = False
    for signal_time in sorted(targets):
        execution_time = _execution_hint(
            signal_time,
            execution_hour=execution_hour,
            execution_minute=execution_minute,
        )
        raw = pd.to_numeric(pd.Series(targets[signal_time]), errors="coerce")
        raw.index = raw.index.astype(str)
        current = {
            str(asset)
            for asset, weight in raw.items()
            if pd.notna(weight) and abs(float(weight)) > 1e-15
        }
        if execution_time >= start:
            required.update(current | (previous if seen_evaluation_signal else set()))
            seen_evaluation_signal = True
        previous = current
    return required


def _merge_mark_maps(
    warmup: Mapping[str, pd.DataFrame],
    execution: Mapping[str, pd.DataFrame],
) -> dict[str, pd.DataFrame]:
    """Merge warmup history with OOS marks; execution marks win on overlap."""
    merged: dict[str, pd.DataFrame] = {}
    for asset in sorted(set(warmup) | set(execution)):
        raw_frames = [
            frame
            for frame in (warmup.get(asset), execution.get(asset))
            if frame is not None
        ]
        if not raw_frames:
            continue
        if len(raw_frames) == 1:
            single = raw_frames[0]
            idx = _as_utc_index(single.index)
            if (
                idx is single.index
                and idx.is_monotonic_increasing
                and not idx.has_duplicates
            ):
                merged[asset] = single.copy()
            else:
                frame = single.copy()
                frame.index = idx
                frame = frame[~frame.index.duplicated(keep="last")].sort_index()
                merged[asset] = frame
            continue
        prepared_frames: list[pd.DataFrame] = []
        for part in raw_frames:
            idx = _as_utc_index(part.index)
            if idx is part.index:
                prepared_frames.append(part)
            else:
                part_copy = part.copy()
                part_copy.index = idx
                prepared_frames.append(part_copy)
        frame = pd.concat(prepared_frames)
        if frame.index.has_duplicates or not frame.index.is_monotonic_increasing:
            frame = frame[~frame.index.duplicated(keep="last")].sort_index()
        merged[asset] = frame
    return merged

def _funding_last_timestamp(funding: pd.DataFrame) -> pd.Timestamp | None:
    """Latest settlement timestamp available in a funding panel, if any."""
    if funding.empty:
        return None
    index = _as_utc_index(funding.index)
    if index.empty:
        return None
    return pd.Timestamp(index.max())


def _cap_short_schedule_at_funding_end(
    schedule: Mapping[pd.Timestamp, pd.Series],
    *,
    calendar: pd.DatetimeIndex,
    funding_last: pd.Timestamp | None,
) -> dict[pd.Timestamp, pd.Series]:
    """Prevent stale funding from selecting shorts after the data ends.

    A signal may use a settlement stamped at the signal day's 00:00.  Once the
    next calendar day is reached, the funding panel is no longer fresh enough
    for a point-in-time short decision; add a flattening target at that first
    day so an already-open short cannot be silently carried on stale data.
    """

    if funding_last is None:
        kept: dict[pd.Timestamp, pd.Series] = {}
        for raw_date, raw_target in schedule.items():
            date = _as_utc(raw_date)
            target = pd.to_numeric(pd.Series(raw_target), errors="coerce")
            target.index = target.index.astype(str)
            if target.isna().any() or not np.isfinite(target.to_numpy(dtype=float)).all():
                raise ValueError("short targets must be finite")
            kept[date] = target.astype(float)
        return dict(sorted(kept.items()))
    cutoff = funding_last.normalize()
    dates = _as_utc_index(calendar).sort_values()
    capped_kept: dict[pd.Timestamp, pd.Series] = {}
    for raw_date, raw_target in schedule.items():
        date = _as_utc(raw_date)
        if date <= cutoff:
            target = pd.to_numeric(pd.Series(raw_target), errors="coerce")
            target.index = target.index.astype(str)
            if target.isna().any() or not np.isfinite(target.to_numpy(dtype=float)).all():
                raise ValueError("short targets must be finite")
            capped_kept[date] = target.astype(float)
    flatten_dates = dates[dates > cutoff]
    if len(flatten_dates):
        flatten_date = pd.Timestamp(flatten_dates[0])
        if flatten_date not in capped_kept:
            capped_kept[flatten_date] = pd.Series(dtype=float)
    return dict(sorted(capped_kept.items()))


def _daily_frame(
    result: Any,
    *,
    start: pd.Timestamp,
    end_date: pd.Timestamp,
    last_mark: pd.Timestamp,
) -> pd.DataFrame:
    """Full-day OOS returns plus the daily end-of-path gross exposure."""
    returns = result.daily_returns.loc[result.daily_returns.index >= start].copy()
    returns = returns.loc[returns.index <= end_date]
    if last_mark.normalize() == end_date and last_mark.hour < 23:
        returns = returns.loc[returns.index < end_date]
    if returns.empty:
        raise SystemExit("no complete out-of-sample daily returns in the requested window")
    daily = returns.rename("daily_return").to_frame()
    daily["nav_multiple"] = (1.0 + daily["daily_return"]).cumprod()
    gross = result.gross_exposure.resample("1D").last()
    daily["gross_exposure"] = gross.reindex(daily.index)
    daily["equity"] = result.daily_equity.reindex(daily.index)
    return daily.reset_index(names="date")


def _engine_end_for_signal_end(
    signal_end: pd.Timestamp,
    *,
    execution_hour: int = 1,
    execution_minute: int = 5,
) -> pd.Timestamp:
    """Include the last signal's next-day execution in the engine path.

    The engine treats ``end_time`` as exclusive and floors ``01:05`` to the
    ``01:00`` mark bar.  Ending at ``signal_end + 1 day`` excludes that bar and
    silently omits the final OPEN from trades, positions, quantisation and stop
    statistics even though the live executor executes it.
    """

    return _execution_hint(
        signal_end,
        execution_hour=execution_hour,
        execution_minute=execution_minute,
    ) + pd.Timedelta(seconds=1)


def _latest_target_rows(targets: pd.DataFrame) -> pd.DataFrame:
    if targets.empty:
        return targets
    latest = targets["signal_date"].max()
    return targets.loc[targets["signal_date"] == latest].copy()


def _normalized_target_event_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """Normalize a target ledger for exact historical-event comparison."""

    required = set(_TARGET_COLUMNS)
    missing = sorted(required.difference(frame.columns))
    extra = sorted(set(frame.columns).difference(required))
    if missing or extra:
        raise ValueError(
            "target ledger columns are not the frozen schema: "
            f"missing={missing}, extra={extra}"
        )
    normalized = frame.copy()
    signal_dates = pd.to_datetime(normalized["signal_date"], utc=True, errors="coerce")
    execution_hints = pd.to_datetime(
        normalized["execution_hint"], utc=True, errors="coerce"
    )
    if signal_dates.isna().any() or execution_hints.isna().any():
        raise ValueError("target ledger contains invalid signal/execution dates")
    normalized["signal_date"] = signal_dates.dt.strftime("%Y-%m-%d")
    normalized["execution_hint"] = execution_hints.astype("int64")
    normalized["asset"] = normalized["asset"].fillna("").astype(str).str.strip()
    if normalized[["signal_date", "asset"]].duplicated().any():
        raise ValueError("target ledger contains duplicate signal_date/asset rows")
    for column in (
        "target_weight",
        "target_notional_per_1k",
        "change_weight",
        "change_notional_per_1k",
    ):
        values = pd.to_numeric(normalized[column], errors="raise")
        if values.isna().any() or not np.isfinite(values.to_numpy(dtype=float)).all():
            raise ValueError(f"target ledger contains invalid {column}")
        normalized[column] = values.astype(float).round(12)
    for column in ("side", "action"):
        normalized[column] = normalized[column].fillna("").astype(str)
    return normalized


def _preserve_existing_target_events(
    existing: pd.DataFrame,
    rebuilt: pd.DataFrame,
) -> tuple[pd.DataFrame, bool]:
    """Merge a rebuilt ledger without changing any historical event.

    The signal builder intentionally reconstructs the full history.  That is
    useful for research, but a live event may only be appended once.  Existing
    dates are therefore retained byte-for-byte at the row level, and any
    changed or missing historical date fails closed before output is written.
    """

    existing_normalized = _normalized_target_event_frame(existing)
    rebuilt_normalized = _normalized_target_event_frame(rebuilt)
    existing_is_cash_placeholder = bool(
        not existing_normalized.empty
        and (existing_normalized["side"] == "flat").all()
        and (existing_normalized["action"] == "HOLD").all()
        and (existing_normalized["target_weight"].abs() <= 1e-12).all()
        and (existing_normalized["change_weight"].abs() <= 1e-12).all()
    )
    rebuilt_is_cash_placeholder = bool(
        not rebuilt_normalized.empty
        and (rebuilt_normalized["side"] == "flat").all()
        and (rebuilt_normalized["action"] == "HOLD").all()
        and (rebuilt_normalized["target_weight"].abs() <= 1e-12).all()
        and (rebuilt_normalized["change_weight"].abs() <= 1e-12).all()
    )
    if existing_is_cash_placeholder and rebuilt_is_cash_placeholder:
        if existing_normalized.equals(rebuilt_normalized):
            return existing.copy(), False
        return rebuilt.copy(), True
    if existing_is_cash_placeholder and not rebuilt_normalized.empty:
        return rebuilt.copy(), True
    existing_days = set(existing_normalized["signal_date"])
    rebuilt_days = set(rebuilt_normalized["signal_date"])
    missing = sorted(existing_days.difference(rebuilt_days))
    if missing:
        raise ValueError(
            "rebuilt target ledger dropped historical signal date(s): "
            + ", ".join(missing)
        )
    for signal_day in sorted(existing_days):
        old_rows = existing_normalized.loc[
            existing_normalized["signal_date"] == signal_day
        ].drop(columns=["signal_date"]).reset_index(drop=True)
        new_rows = rebuilt_normalized.loc[
            rebuilt_normalized["signal_date"] == signal_day
        ].drop(columns=["signal_date"]).reset_index(drop=True)
        old_rows = old_rows.sort_values("asset").reset_index(drop=True)
        new_rows = new_rows.sort_values("asset").reset_index(drop=True)
        if not old_rows.equals(new_rows):
            raise ValueError(
                f"historical target event was restated for signal date {signal_day}"
            )
    appended_days = rebuilt_days.difference(existing_days)
    if not appended_days:
        return existing.copy(), False
    appended_rows = rebuilt.loc[
        rebuilt_normalized["signal_date"].isin(appended_days)
    ].copy()
    merged = pd.concat([existing.copy(), appended_rows], ignore_index=True)
    return merged, True


def _shadow_spec(trial_id: str) -> str:
    """Return the frozen specification or baseline label for a shadow run."""
    if trial_id == LS23_CANDIDATE_ID:
        return "docs/superpowers/specs/2026-11-12-h5-profit-lock-regime-short-design.md"
    if trial_id == LS42_CANDIDATE_ID:
        return LS42_SPEC_PATH
    if trial_id == LS43_CANDIDATE_ID:
        return LS43_SPEC_PATH
    if trial_id == LS45_CANDIDATE_ID:
        return LS45_SPEC_PATH
    if trial_id == LS46_CANDIDATE_ID:
        return LS46_SPEC_PATH
    if trial_id == LS47_CANDIDATE_ID:
        return LS47_SPEC_PATH
    if trial_id == LS48_CANDIDATE_ID:
        return LS48_SPEC_PATH
    if trial_id == LS49_CANDIDATE_ID:
        return LS49_SPEC_PATH
    if trial_id == LS50_CANDIDATE_ID:
        return LS50_SPEC_PATH
    if trial_id == LS51_CANDIDATE_ID:
        return LS51_SPEC_PATH
    if trial_id == LS52_CANDIDATE_ID:
        return LS52_SPEC_PATH
    if trial_id == LS53_CANDIDATE_ID:
        return LS53_SPEC_PATH
    if trial_id == LS54_CANDIDATE_ID:
        return LS54_SPEC_PATH
    if trial_id == LS55_CANDIDATE_ID:
        return LS55_SPEC_PATH
    if trial_id == LS56_CANDIDATE_ID:
        return LS56_SPEC_PATH
    if trial_id == LS57_CANDIDATE_ID:
        return LS57_SPEC_PATH
    if trial_id == L106_SMOOTH_CANDIDATE_ID:
        return L106_SMOOTH_SPEC_PATH
    if trial_id == L106_MINDOF_CANDIDATE_ID:
        return L106_MINDOF_SPEC_PATH
    if trial_id == BASELINE_ID:
        return "frozen H5 1.25x long-only baseline"
    raise ValueError(f"unsupported shadow trial: {trial_id}")


def _track_spec_for(tracked_spec: str) -> str | None:
    """Return the design document for an execution profile layered on a trial."""

    if tracked_spec == LS104_G175_M090_SPEC:
        return "docs/superpowers/specs/2026-11-15-ls104-g175-m090-live-design.md"
    if tracked_spec == L106_PURELONG_G125_M090_SPEC:
        return L106_SMOOTH_SPEC_PATH
    if tracked_spec == L106_PURELONG_MINDOF_G125_M090_SPEC:
        return L106_MINDOF_SPEC_PATH
    return None


def _executable_universe_evidence(ready: ReadyTop20) -> dict[str, object]:
    """Serialize the exact READY membership consumed by the signal."""

    return {
        "source": str(ready.source_path),
        "source_sha256": ready.source_sha256,
        "fingerprint": ready.fingerprint,
        "source_fingerprint": ready.source_fingerprint,
        "as_of": ready.as_of.isoformat(),
        "members": [
            {
                "final_rank": member.final_rank,
                "original_rank": member.original_rank,
                "coin_id": member.coin_id,
                "symbol": member.symbol,
                "bitget_symbol": member.bitget_symbol,
                "panel_symbol": member.panel_symbol,
            }
            for member in ready.members
        ],
        "skipped": [
            {
                "original_rank": item.original_rank,
                "coin_id": item.coin_id,
                "symbol": item.symbol,
                "reason": item.reason,
            }
            for item in ready.skipped
        ],
        "input_files": dict(ready.input_files),
    }


def _executable_universe_history_evidence(
    ready_by_date: Mapping[Any, ReadyTop20],
) -> dict[str, Any]:
    """Serialize the complete archived READY membership used by the replay."""

    ordered = sorted(ready_by_date.values(), key=lambda ready: ready.as_of)
    return {
        "coverage_start": ordered[0].as_of.isoformat(),
        "coverage_end": ordered[-1].as_of.isoformat(),
        "snapshots": [
            _executable_universe_evidence(ready)
            for ready in ordered
        ],
    }


def _resolve_max_total_gross(value: float | None) -> float:
    if value is None:
        return float(FROZEN_CONFIG["max_total_gross"])
    resolved = float(value)
    if not np.isfinite(resolved) or resolved <= 0.0:
        raise ValueError("max_total_gross must be positive and finite")
    return resolved


def _resolve_short_scale(value: float, *, allow_zero: bool = False) -> float:
    resolved = float(value)
    if not np.isfinite(resolved) or (
        resolved < 0.0 if allow_zero else resolved <= 0.0
    ):
        raise ValueError("short_scale must be positive and finite")
    return resolved


def _resolve_max_margin_utilization(value: float) -> float:
    resolved = float(value)
    if not np.isfinite(resolved) or not 0.0 < resolved <= 1.0:
        raise ValueError("max_margin_utilization must be in (0, 1]")
    return resolved


def _resolve_venue_leverage(value: float) -> float:
    resolved = float(value)
    if not np.isfinite(resolved) or resolved <= 0.0:
        raise ValueError("venue_leverage must be positive and finite")
    return resolved


def _scale_short_config(config: Mapping[str, Any], scale: float) -> dict[str, Any]:
    """Return a copy with only the short request weights scaled."""

    resolved = _resolve_short_scale(scale)
    scaled = dict(config)
    for key in ("bear_per_asset_weight", "exit_per_asset_weight"):
        if key not in scaled:
            raise ValueError(f"short config is missing {key}")
        raw = float(scaled[key])
        if not np.isfinite(raw) or raw < 0.0:
            raise ValueError(f"{key} must be finite and non-negative")
        scaled[key] = raw * resolved
    return scaled


def _apply_short_scale_in_place(config: dict[str, Any], scale: float) -> None:
    """Scale the two short weights without clearing the config prematurely."""

    scaled = _scale_short_config(config, scale)
    config.clear()
    config.update(scaled)


def _cap_short_schedule(
    schedule: Mapping[pd.Timestamp, pd.Series],
    *,
    max_gross: float,
) -> dict[pd.Timestamp, pd.Series]:
    """Cap each short schedule event at the requested gross."""

    cap = _resolve_short_scale(max_gross)
    capped: dict[pd.Timestamp, pd.Series] = {}
    for raw_date, raw_target in schedule.items():
        date = _as_utc(raw_date)
        target = pd.to_numeric(pd.Series(raw_target), errors="coerce").astype(float)
        target.index = target.index.astype(str)
        if target.isna().any() or not np.isfinite(target.to_numpy()).all():
            raise ValueError("short target weights must be finite")
        total = float(target.sum())
        if total > cap + 1e-15 and total > 0.0:
            target = target * (cap / total)
        capped[date] = target.sort_index()
    return dict(sorted(capped.items()))


def _contract_spec_provenance(contract_specs_from_symbol_map: bool) -> dict[str, str]:
    """Describe contract metadata without overstating historical coverage."""

    if contract_specs_from_symbol_map:
        return {
            "contract_spec_source": "bitget_contract_snapshot_symbol_map",
            "contract_spec_coverage": "point_in_time_snapshots_not_daily_history",
        }
    return {
        "contract_spec_source": "ideal_unquantized",
        "contract_spec_coverage": "not_quantized",
    }


def _contract_specs_from_symbol_map(
    symbol_map: pd.DataFrame,
    raw_dir: Path | None = None,
) -> dict[str, ContractSpec]:
    """Build current-snapshot venue specs from symbol_map and contracts.json."""

    contracts_by_symbol: dict[str, Mapping[str, Any]] = {}
    if raw_dir is not None:
        contracts_path = Path(raw_dir) / "contracts.json"
        if contracts_path.is_file():
            try:
                payload = json.loads(contracts_path.read_text(encoding="utf-8"))
                rows = (
                    payload.get("data", [])
                    if isinstance(payload, Mapping)
                    else payload
                    if isinstance(payload, list)
                    else []
                )
                for item in rows:
                    if isinstance(item, Mapping):
                        sym = str(item.get("symbol") or "").strip().upper()
                        if sym:
                            contracts_by_symbol[sym] = item
            except (OSError, json.JSONDecodeError):
                contracts_by_symbol = {}

    def _opt_float(row: Mapping[str, Any], *keys: str) -> float:
        for key in keys:
            val = row.get(key)
            if val in (None, ""):
                continue
            try:
                num = float(val)
            except (TypeError, ValueError):
                continue
            if np.isfinite(num) and num > 0.0:
                return num
        return 0.0

    def _opt_int(row: Mapping[str, Any], *keys: str) -> int | None:
        for key in keys:
            val = row.get(key)
            if val in (None, ""):
                continue
            try:
                parsed = int(val)
            except (TypeError, ValueError):
                continue
            if parsed >= 0:
                return parsed
        return None

    specs: dict[str, ContractSpec] = {}
    for record in symbol_map.to_dict("records"):
        asset = str(record.get("coin_id") or "").strip()
        symbol = str(record.get("bitget_symbol") or "").strip()
        if not asset or not symbol:
            continue
        status = str(record.get("contract_status") or "").strip().lower()
        if status and status != "normal":
            continue
        try:
            step = float(record.get("size_multiplier"))
            min_usdt = float(record.get("min_trade_usdt"))
        except (TypeError, ValueError):
            continue
        if not np.isfinite(step) or step <= 0.0:
            continue
        if not np.isfinite(min_usdt) or min_usdt <= 0.0:
            continue
        raw_contract = contracts_by_symbol.get(symbol.upper(), {})
        min_order_qty = _opt_float(raw_contract, "minTradeNum", "minOrderQty")
        quantity_precision = _opt_int(raw_contract, "volumePlace", "quantityPrecision")
        price_precision = _opt_int(raw_contract, "pricePlace", "pricePrecision")
        end_step = _opt_float(raw_contract, "priceEndStep")
        if end_step > 0.0 and price_precision is not None:
            price_multiplier = end_step * (10.0 ** (-int(price_precision)))
        else:
            price_multiplier = _opt_float(raw_contract, "priceMultiplier")
        specs[asset] = ContractSpec(
            symbol=symbol,
            min_order_qty=min_order_qty,
            quantity_multiplier=step,
            min_order_usdt=min_usdt,
            quantity_precision=quantity_precision,
            price_multiplier=price_multiplier,
            price_precision=price_precision,
        )
    return specs


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--config", default="config/base.yaml")
    parser.add_argument("--panel", type=Path, default=Path("data/processed/panel_daily.csv"))
    parser.add_argument(
        "--top50-readiness",
        type=Path,
        default=None,
        help="READY Top50 payload whose first twenty executable members drive the signal date",
    )
    parser.add_argument(
        "--expected-top50-fingerprint",
        default=None,
        help="pin the exact readiness payload fingerprint recorded by a prior manifest",
    )
    parser.add_argument(
        "--require-top50-current-inputs",
        action="store_true",
        help="require panel/metadata/symbol_map to match the ready payload byte-for-byte",
    )
    parser.add_argument("--trial-id", choices=TRIAL_CHOICES, default=SHADOW_SPEC)
    parser.add_argument("--raw-dir", type=Path, default=DEFAULT_RAW_DIR)
    parser.add_argument(
        "--warmup-raw-dir",
        type=Path,
        default=None,
        help="optional full-history mark tree used to rebuild stateful signals before the OOS window",
    )
    parser.add_argument(
        "--market-raw-dir",
        type=Path,
        default=None,
        help="tree containing <symbol>_market.csv last-price candles for OOS fills",
    )
    parser.add_argument(
        "--warmup-market-raw-dir",
        type=Path,
        default=None,
        help="warmup tree containing <symbol>_market.csv last-price candles",
    )
    parser.add_argument(
        "--require-market-fills",
        action="store_true",
        help="fail unless every asset that can trade has a usable market fill candle",
    )
    parser.add_argument(
        "--allow-final-provisional-fill",
        action="store_true",
        help=(
            "allow the newest signal's execution to use the last observed hourly "
            "bar when the D+1 01:00 bar has not been published yet; the manifest "
            "records the exact provisional lag"
        ),
    )
    parser.add_argument("--start-date", default=OOS_START)
    parser.add_argument("--warmup-start", default=DEFAULT_WARMUP_START)
    parser.add_argument(
        "--end-date",
        default=None,
        help="latest completed signal date; default is the latest complete mark day",
    )
    parser.add_argument(
        "--short-universe",
        choices=("top20", "top50", "21-50"),
        default="top20",
        help="bear weak-four candidate pool; long H5 and funding-exit stay Top20",
    )
    parser.add_argument(
        "--bear-lookback-days",
        type=int,
        default=None,
        help="explicit research-only weak-short lookback; default remains frozen 14D",
    )
    parser.add_argument("--cost-bps", type=float, default=20.0)
    parser.add_argument("--capital", type=float, default=1000.0)
    parser.add_argument(
        "--engine-capital",
        type=float,
        default=None,
        help="starting equity for live-parity venue minimums; defaults to --capital",
    )
    parser.add_argument("--execution-hour", type=int, default=1)
    parser.add_argument("--execution-minute", type=int, default=5)
    parser.add_argument(
        "--execution-price-snap",
        choices=("exact", "floor", "ceil"),
        default="floor",
        help="snap the configured execution minute to an available hourly mark bar",
    )
    parser.add_argument(
        "--contract-specs-from-symbol-map",
        action="store_true",
        help="apply the frozen symbol-map quantity step and minimum notional",
    )
    parser.add_argument("--min-rebalance-usdt", type=float, default=0.0)
    parser.add_argument(
        "--normalize-isolated-margin",
        choices=("none", "rebalance", "daily"),
        default="none",
    )
    parser.add_argument(
        "--max-total-gross",
        type=float,
        default=None,
        help="override the frozen total gross cap; live candidate uses 1.25",
    )
    parser.add_argument(
        "--short-scale",
        type=float,
        default=None,
        help="scale the frozen short request weights; LS104 uses 2.0, L106 uses 0.0",
    )
    parser.add_argument(
        "--max-margin-utilization",
        type=float,
        default=0.85,
        help="portfolio isolated-margin utilization cap",
    )
    parser.add_argument(
        "--venue-leverage",
        type=float,
        default=2.0,
        help="venue leverage ceiling; LS104 uses 4.0",
    )
    parser.add_argument(
        "--tracked-spec",
        default=None,
        help="manifest track identity when --trial-id is the underlying signal trial",
    )
    parser.add_argument(
        "--funding-source",
        choices=("zero", "binance-proxy", "bitget-exact"),
        default="zero",
        help="zero is an explicit upper bound; non-zero sources are capped when stale",
    )
    parser.add_argument(
        "--funding-missing-policy",
        choices=("error", "skip", "carry_last", "stress_median"),
        default="skip",
    )
    parser.add_argument(
        "--funding-stress",
        choices=("none", "long-adverse", "short-adverse", "two-sided-adverse"),
        default="none",
        help="explicit adverse funding stress; recorded in the manifest",
    )
    parser.add_argument(
        "--funding-multiplier",
        type=float,
        default=1.0,
        help="multiplier applied to every charged funding rate",
    )
    parser.add_argument(
        "--missing-mark-policy",
        choices=("error", "carry", "exit_last"),
        default="carry",
    )
    parser.add_argument("--missing-mark-max-carry-hours", type=int, default=3)
    parser.add_argument("--max-staleness-hours", type=float, default=30.0)
    parser.add_argument("--allow-stale", action="store_true")
    parser.add_argument(
        "--allow-incomplete-marks",
        action="store_true",
        help="continue only for a deliberately labelled incomplete-data diagnostic",
    )
    parser.add_argument(
        "--allow-data-audit-failures",
        action="store_true",
        help="allow a research-only run whose data audit has hard failures; never live-ready",
    )
    parser.add_argument(
        "--preserve-existing-target-events",
        action="store_true",
        help=(
            "refuse to restate an existing signal_date and append only newly "
            "completed signal dates; intended for the live signal wrapper"
        ),
    )
    parser.add_argument(
        "--normalize-funding-cadence",
        action="store_true",
        help="opt-in Tier 1C: normalize signal funding to 24h daily carry and use a uniform 24h bear window",
    )
    parser.add_argument(
        "--short-stop-episode-block",
        action="store_true",
        help="opt-in Tier 1B: block re-opening a stopped short within the same 7D/21D episode",
    )
    parser.add_argument(
        "--short-same-side-deadband",
        type=float,
        default=0.0,
        help="opt-in Tier 2A: same-side short no-trade jump deadband fraction of NAV (e.g. 0.05)",
    )
    parser.add_argument(
        "--bear-short-7d-nonneg-funding",
        action="store_true",
        help="opt-in Tier 2B: require 7D mean funding >= 0 on bear weak-four short candidates",
    )
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    args = parser.parse_args()

    start = _as_utc(args.start_date)
    warmup_start = _as_utc(args.warmup_start)
    if start <= warmup_start:
        parser.error("--start-date must be after --warmup-start")
    if args.cost_bps < 0.0:
        parser.error("--cost-bps must be non-negative")
    if args.capital <= 0.0:
        parser.error("--capital must be positive")
    engine_capital = float(args.capital if args.engine_capital is None else args.engine_capital)
    if engine_capital <= 0.0:
        parser.error("--engine-capital must be positive")
    if not 0 <= args.execution_hour <= 23:
        parser.error("--execution-hour must be in [0, 23]")
    if not 0 <= args.execution_minute <= 59:
        parser.error("--execution-minute must be in [0, 59]")
    if args.min_rebalance_usdt < 0.0:
        parser.error("--min-rebalance-usdt must be non-negative")
    if not np.isfinite(float(args.short_same_side_deadband)) or not (
        0.0 <= float(args.short_same_side_deadband) < 1.0
    ):
        parser.error("--short-same-side-deadband must be in [0, 1)")
    if args.require_market_fills and args.market_raw_dir is None:
        parser.error("--require-market-fills requires --market-raw-dir")
    is_l106_purelong = args.trial_id in L106_PURELONG_TRIALS
    try:
        max_total_gross = _resolve_max_total_gross(
            float(L106_PURELONG_G125_M090_FROZEN_CONFIG["max_total_gross"])
            if is_l106_purelong and args.max_total_gross is None
            else args.max_total_gross
        )
        raw_short_scale = (
            (0.0 if is_l106_purelong else 1.0)
            if args.short_scale is None
            else float(args.short_scale)
        )
        short_scale = _resolve_short_scale(
            raw_short_scale,
            allow_zero=is_l106_purelong,
        )
        max_margin_utilization = _resolve_max_margin_utilization(
            args.max_margin_utilization
        )
        venue_leverage = _resolve_venue_leverage(args.venue_leverage)
    except ValueError as exc:
        parser.error(str(exc))
    if is_l106_purelong and abs(short_scale) > 1e-15:
        parser.error("L106 pure-long trials require --short-scale 0.0")
    try:
        short_universe = validate_short_universe(args.short_universe)
    except ValueError as exc:
        parser.error(str(exc))
    try:
        bear_lookback = validate_bear_lookback(args.bear_lookback_days)
    except ValueError as exc:
        parser.error(str(exc))
    tracked_spec = str(args.tracked_spec or args.trial_id).strip()
    if not tracked_spec:
        parser.error("tracked_spec must not be empty")
    if (
        tracked_spec in {LS104_G175_M090_SPEC, L106_PURELONG_G125_M090_SPEC}
        and args.top50_readiness is None
    ):
        parser.error(
            f"the {tracked_spec} live signal requires --top50-readiness; an executable "
            "Top20 must be bound instead of rebuilding a CMC-only membership"
        )
    if args.expected_top50_fingerprint is not None and args.top50_readiness is None:
        parser.error("--expected-top50-fingerprint requires --top50-readiness")
    # Build an isolated per-run copy of FROZEN_CONFIG rather than mutating the
    # imported module dictionary in place across in-process invocations.
    if is_l106_purelong:
        base_l106_cfg = (
            L106_PURELONG_MINDOF_G125_M090_FROZEN_CONFIG
            if args.trial_id == L106_MINDOF_CANDIDATE_ID
            else L106_PURELONG_G125_M090_FROZEN_CONFIG
        )
        run_frozen_config = copy.deepcopy(base_l106_cfg)
        run_frozen_config["short_scale"] = float(short_scale)
    else:
        run_frozen_config = _scale_short_config(
            copy.deepcopy(FROZEN_CONFIG), short_scale
        )
    configure_logging("ERROR")

    symbol_map = load_symbol_map(args.raw_dir)
    contract_specs = (
        _contract_specs_from_symbol_map(symbol_map, raw_dir=args.raw_dir)
        if args.contract_specs_from_symbol_map
        else None
    )
    execution_marks = load_mark_candles(args.raw_dir, symbol_map)
    if not execution_marks:
        raise SystemExit(f"no market candles found in {args.raw_dir}/candles")
    last_mark = max(frame.index.max() for frame in execution_marks.values())
    try:
        signal_end_day, staleness_hours = resolve_signal_window(
            last_mark,
            requested_end=args.end_date,
            max_staleness_hours=float(args.max_staleness_hours),
            allow_stale=bool(args.allow_stale),
        )
    except ValueError as exc:
        raise SystemExit(
            f"{exc}. Refresh the OOS marks (make derivatives-live-data) or pass "
            "--allow-stale for a deliberate backfill."
        ) from exc
    end_date = pd.Timestamp(signal_end_day).normalize()
    if end_date <= start:
        raise SystemExit("no completed signal days in the requested OOS window")
    # A pinned end-date is a point-in-time rebuild: audit the inputs as they
    # stood just after that day's UTC close, not against a later wall clock
    # whose panel refresh may not have run yet.
    audit_now = datetime.now(timezone.utc)
    expected_panel_day = None
    historical_panel_day = None
    if args.end_date is not None:
        # A pinned end-date is a point-in-time rebuild.  Cap the audit clock
        # at the last observed mark (plus one hour) so later rows in the same
        # raw tree are not mislabelled as future, and compare the panel with
        # the explicitly pinned day rather than the wall-clock day.
        audit_now = min(
            audit_now,
            (last_mark + pd.Timedelta(hours=1)).to_pydatetime(),
        )
        historical_panel_day = end_date.date()
    engine_end = _engine_end_for_signal_end(
        end_date,
        execution_hour=int(args.execution_hour),
        execution_minute=int(args.execution_minute),
    )
    coverage_end = min(engine_end, last_mark + pd.Timedelta(hours=1))

    warmup_marks: dict[str, pd.DataFrame] = {}
    warmup_mark_provenance: dict[str, Any] = {
        "raw_dir": None,
        "files": {},
        "mark_file_count": 0,
        "missing_symbols": [],
        "fingerprint": None,
    }
    warmup_mark_coverage: dict[str, Any] = {
        "assets": 0,
        "expected_hours": 0,
        "expected_asset_hours_sum": 0,
        "missing_hours": 0,
        "assets_with_gaps": 0,
        "max_gap_hours": 0.0,
        "gap_event_count": 0,
        "two_hour_gap_count": 0,
    }
    if args.warmup_raw_dir is not None:
        if not args.warmup_raw_dir.is_dir():
            raise SystemExit(f"warmup mark directory does not exist: {args.warmup_raw_dir}")
        warmup_marks = load_mark_candles(args.warmup_raw_dir, symbol_map)
        if not warmup_marks:
            raise SystemExit(f"no warmup market candles found in {args.warmup_raw_dir}/candles")
        warmup_mark_provenance = _mark_tree_provenance(args.warmup_raw_dir, symbol_map)
        warmup_mark_coverage = _mark_coverage(
            warmup_marks,
            start=warmup_start,
            end=min(start, coverage_end),
        )
    marks = _merge_mark_maps(warmup_marks, execution_marks)
    mark_coverage = _mark_coverage(marks, start=start, end=coverage_end)
    if int(mark_coverage["missing_hours"]) > 0 and not args.allow_incomplete_marks:
        raise SystemExit(
            f"mark coverage is incomplete in {args.raw_dir}"
            + (f" + {args.warmup_raw_dir}" if args.warmup_raw_dir is not None else "")
            + f": {mark_coverage['missing_hours']} missing hours across "
            f"{mark_coverage['assets_with_gaps']} assets (max gap "
            f"{mark_coverage['max_gap_hours']:.1f}h) in {start}..{coverage_end}; "
            "refresh the marks or pass --allow-incomplete-marks only for a "
            "deliberately labelled diagnostic"
        )

    ready_top20: ReadyTop20 | None = None
    ready_top20_history: dict[date, ReadyTop20] = {}
    executable_universe_evidence: dict[str, object] | None = None
    executable_universe_history: dict[str, object] | None = None
    universe_size = 20
    ready_short_members: dict[date, tuple[SelectionMember, ...]] = {}
    research_short_universe = None
    if args.top50_readiness is not None:
        config_for_inputs = load_config(args.config)
        processed_dir = config_for_inputs.resolve_path(
            config_for_inputs.paths.processed_dir
        )
        try:
            ready_top20, ready_top20_history = load_ready_top20_history(
                args.top50_readiness,
                expected_as_of=end_date.date(),
                expected_fingerprint=args.expected_top50_fingerprint,
                panel_path=processed_dir / "panel_daily.csv",
                metadata_path=processed_dir / "metadata.csv",
                symbol_map_path=args.raw_dir / "symbol_map.csv",
                require_current_inputs=bool(args.require_top50_current_inputs),
            )
        except ValueError as exc:
            raise SystemExit(f"ready Top20 binding failed: {exc}") from exc
        # Binding a new Top20 must not fail merely because venue skips pushed
        # one of its members below the historical 60-row candidate pool.  Load
        # exactly wide enough to include every authenticated READY member;
        # historical dates still use the strategy's Top20 cutoff.
        universe_size = max(
            60,
            max(
                (
                    member.original_rank
                    for ready in ready_top20_history.values()
                    for member in ready.members
                ),
                default=20,
            ),
        )
        executable_universe_evidence = _executable_universe_evidence(ready_top20)
        if short_universe != "top20":
            _, ready_short_history = load_ready_top20_history(
                args.top50_readiness,
                expected_as_of=end_date.date(),
                expected_fingerprint=args.expected_top50_fingerprint,
                panel_path=processed_dir / "panel_daily.csv",
                metadata_path=processed_dir / "metadata.csv",
                symbol_map_path=args.raw_dir / "symbol_map.csv",
                require_current_inputs=bool(args.require_top50_current_inputs),
                include_top50=True,
            )
            ready_short_members = {day: ready.members for day, ready in ready_short_history.items()}
            research_short_universe = _executable_universe_history_evidence(ready_short_history)
        executable_universe_history = _executable_universe_history_evidence(
            ready_top20_history
        )

    _, market, universe, index = _load_market(
        args.config,
        start_date=str(warmup_start.date()),
        end_date=str(end_date.date()),
        universe_size=universe_size,
    )
    if ready_top20 is not None:
        try:
            long_universe = bind_executable_top20_history(universe, ready_top20_history)
            short_pool = (
                bind_executable_top20_history(
                    universe,
                    ready_top20_history,
                    short_universe=short_universe,
                    ready_members=ready_short_members,
                )
                if short_universe != "top20"
                else long_universe
            )
        except ValueError as exc:
            raise SystemExit(f"ready Top20 binding failed: {exc}") from exc
    else:
        long_universe = universe
        short_pool = universe
    if index.empty:
        raise SystemExit("the processed market panel has no rows in the requested window")
    available = set(marks)
    funding = _funding_for_source(
        args.funding_source,
        raw_dir=args.raw_dir,
        binance_dir=resolve_auxiliary_data_path(args.config, "data/raw/binance_funding"),
        symbol_map=symbol_map,
        coins=set(market.price.columns),
    )
    if args.funding_source != "zero" and funding.empty:
        raise SystemExit(
            f"requested funding source {args.funding_source} loaded no observations; "
            "refusing to relabel missing funding as zero"
        )
    if not funding.empty:
        funding = funding.dropna(how="all").loc[:, funding.notna().any(axis=0)]
    funding_last = _funding_last_timestamp(funding)
    funding_intervals: dict[str, float] = {}
    if "fund_interval" in symbol_map.columns:
        for record in symbol_map.to_dict("records"):
            interval = pd.to_numeric(record.get("fund_interval"), errors="coerce")
            if pd.notna(interval) and float(interval) > 0.0:
                funding_intervals[str(record["coin_id"])] = float(interval)
    signal_funding = (
        normalize_funding_rates_to_daily_carry(funding, funding_intervals)
        if args.normalize_funding_cadence and not funding.empty
        else funding
    )

    if is_l106_purelong:
        l106_spec = replace(
            L106_SPEC_BY_TRIAL[args.trial_id],
            leverage=float(run_frozen_config["h5_leverage"]),
            max_gross=float(max_total_gross),
        )
        long_targets, dropped = build_l106_derivative_targets(
            market,
            long_universe,
            index,
            spec=l106_spec,
            available=available,
            mark_candles=marks,
        )
        long_raw = long_targets
        profit_lock_audit = pd.DataFrame()
    else:
        _, _, built, _ = _resolve_build(market, long_universe, index, None)
        long_raw = _long_targets_from_build(built, index)
        restricted, dropped = _restrict_targets(
            long_raw,
            available,
            marks,
            execution_hour=int(args.execution_hour),
            execution_minute=int(args.execution_minute),
            execution_price_snap=str(args.execution_price_snap),
        )
        long_base = scale_long_targets(
            restricted,
            leverage=float(run_frozen_config["h5_leverage"]),
            max_gross=float(run_frozen_config["h5_leverage"]),
        )
        long_targets, profit_lock_audit = build_long_targets_for_trial(
            trial_id=args.trial_id,
            long_targets=long_base,
            funding_rates=signal_funding,
            universe=long_universe,
            available=available,
            prices=market.price,
        )
    short_targets: dict[pd.Timestamp, pd.Series] = {}
    sleeve_audit = pd.DataFrame()
    bear_schedule: dict[pd.Timestamp, pd.Series] = {}
    exit_schedule: dict[pd.Timestamp, pd.Series] = {}
    opt_bear_threshold = (
        float(run_frozen_config.get("bear_funding_threshold", 0.0)) * 3.0
        if args.normalize_funding_cadence
        else None
    )
    opt_bear_funding_lookback_days = 1 if args.normalize_funding_cadence else None
    opt_nonneg_days = 7 if args.bear_short_7d_nonneg_funding else None
    if args.trial_id in SHORT_CANDIDATES:
        short_targets, sleeve_audit, bear_schedule, exit_schedule = build_short_targets_for_trial(
            trial_id=args.trial_id,
            market=market,
            universe=long_universe,
            short_universe_frame=short_pool,
            index=index,
            long_raw=long_raw,
            long_targets=long_targets,
            funding=signal_funding,
            available=available,
            mark_candles=marks,
            start_date=str(warmup_start.date()),
            short_funding=signal_funding,
            profit_lock_audit=profit_lock_audit,
            short_universe=short_universe,
            bear_lookback_days=bear_lookback,
            bear_funding_threshold=opt_bear_threshold,
            bear_funding_lookback_days=opt_bear_funding_lookback_days,
            bear_require_nonneg_funding_days=opt_nonneg_days,
            frozen_config=run_frozen_config,
        )
        short_targets = _cap_short_schedule(
            short_targets,
            max_gross=0.25 * short_scale,
        )
        short_targets = _cap_short_schedule_at_funding_end(
            short_targets,
            calendar=index,
            funding_last=funding_last,
        )
        if args.trial_id in {
            LS47_CANDIDATE_ID,
            LS48_CANDIDATE_ID,
            LS49_CANDIDATE_ID,
            LS50_CANDIDATE_ID,
        }:
            base_short_targets, _, _, _ = build_short_targets_for_trial(
                trial_id=LS23_CANDIDATE_ID,
                market=market,
                universe=long_universe,
                index=index,
                long_raw=long_raw,
                long_targets=long_targets,
                funding=signal_funding,
                available=available,
                mark_candles=marks,
                start_date=str(warmup_start.date()),
                short_funding=signal_funding,
                bear_funding_threshold=opt_bear_threshold,
                bear_funding_lookback_days=opt_bear_funding_lookback_days,
                bear_require_nonneg_funding_days=opt_nonneg_days,
                frozen_config=run_frozen_config,
            )
            base_short_targets = _cap_short_schedule_at_funding_end(
                base_short_targets,
                calendar=index,
                funding_last=funding_last,
            )
            long_targets = suppress_long_targets_while_reversal_short(
                long_targets,
                short_targets,
                base_short_targets,
            )

    combined, target_audit = combine_long_with_cash_budgeted_short(
        long_targets,
        short_targets,
        max_total_gross=max_total_gross,
    )
    execution_max_lag_minutes = 60.0
    provisional_latest_signal = False
    # The newest signal's 01:05 fill bar is deliberately deferred to the live
    # executor.  The pre-execution signal build must not wait for the 01:00
    # bar; historical bars still have to be complete below.
    if combined:
        latest_signal_time = max(combined)
        latest_execution_time = _execution_hint(
            latest_signal_time,
            execution_hour=int(args.execution_hour),
            execution_minute=int(args.execution_minute),
        )
        if latest_execution_time > last_mark:
            execution_max_lag_minutes = max(
                60.0,
                (latest_execution_time - last_mark).total_seconds() / 60.0 + 1.0,
            )
            provisional_latest_signal = True
    execution_mark_audit = _execution_mark_audit(
        combined,
        marks,
        execution_hour=int(args.execution_hour),
        execution_minute=int(args.execution_minute),
        execution_price_snap=str(args.execution_price_snap),
        max_lag_minutes=execution_max_lag_minutes,
        start=start,
    )
    if int(execution_mark_audit["missing_pair_count"]) > 0 and not args.allow_incomplete_marks:
        # The newest signal's T+1 fill bar is intentionally not required by
        # this pre-execution signal build.  It is fetched and checked by the
        # executor at 01:05.  Every historical target pair still needs a bar.
        latest_signal = max(combined) if combined else None
        latest_execution = (
            _execution_hint(
                latest_signal,
                execution_hour=int(args.execution_hour),
                execution_minute=int(args.execution_minute),
            )
            if latest_signal is not None
            else None
        )
        historical_missing = [
            item
            for item in execution_mark_audit["missing"]
            if (
                pd.Timestamp(item["signal_date"]),
                pd.Timestamp(item["execution_hint"]),
            )
            != (latest_signal, latest_execution)
        ]
        if historical_missing:
            raise SystemExit(
                "target execution mark audit failed: "
                f"{len(historical_missing)} historical target pair(s) lack a usable "
                f"mark near {int(args.execution_hour):02d}:{int(args.execution_minute):02d} UTC; "
                f"examples={historical_missing[:10]}. Refresh the marks or pass "
                "--allow-incomplete-marks only for a deliberately labelled diagnostic"
            )
        if latest_signal is not None and latest_execution is not None:
            provisional_latest_signal = True
            execution_max_lag_minutes = max(
                execution_max_lag_minutes,
                (latest_execution - last_mark).total_seconds() / 60.0 + 1.0,
            )
            print(
                "newest execution bar "
                f"{latest_execution.isoformat()} is deferred to the 01:05 "
                "executor; historical execution bars are complete"
            )
    latest_target = combined[max(combined)] if combined else pd.Series(dtype=float)
    fill_required_assets = _fill_required_assets(
        combined,
        start=start,
        execution_hour=int(args.execution_hour),
        execution_minute=int(args.execution_minute),
    )
    market_fill_candles: dict[str, pd.DataFrame] = {}
    market_fill_provenance: dict[str, Any] = {
        "source": None,
        "assets": [],
        "missing_required_assets": [],
        "file_count": 0,
        "fingerprint": None,
    }
    if args.market_raw_dir is not None or args.warmup_market_raw_dir is not None:
        market_fill_candles, market_fill_provenance = _load_market_fill_candles(
            execution_dir=args.market_raw_dir,
            warmup_dir=args.warmup_market_raw_dir,
            symbol_map=symbol_map,
            required_assets=fill_required_assets if args.require_market_fills else None,
            require_all_mapped=bool(args.require_market_fills),
        )
    required_short_assets = {
        str(asset) for asset, weight in latest_target.items() if float(weight) < 0.0
    }
    data_audit = audit_derivatives_data(
        args.raw_dir,
        args.panel,
        args.raw_dir / "symbol_map.csv",
        now=audit_now,
        expected_panel_day=expected_panel_day,
        historical_panel_day=historical_panel_day,
        required_short_assets=required_short_assets,
        required_leverage_assets={str(asset) for asset in latest_target.index},
        required_funding_assets=(
            {str(asset) for asset in latest_target.index}
            if args.funding_source != "zero"
            else None
        ),
        required_leverage=float(venue_leverage),
        require_all_funding_fresh=False,
    )
    if not data_audit.passed and not args.allow_data_audit_failures:
        raise SystemExit(
            "data audit failed before the research run: "
            + "; ".join(data_audit.hard_failures[:10])
            + "; use --allow-data-audit-failures only for an explicitly labelled "
            "historical diagnostic"
        )
    data_fingerprint = data_audit.provenance.get("fingerprint")
    reversal_block_windows = (
        build_reversal_short_block_windows(
            profit_lock_audit,
            hold_days=int(REVERSAL_SHORT_CONFIG_BY_TRIAL[args.trial_id]["hold_days"]),
            execution_hour=int(args.execution_hour),
            execution_minute=(
                0
                if str(args.execution_price_snap) == "floor"
                else int(args.execution_minute)
            ),
        )
        if args.trial_id in STOP_STATE_REVERSAL_SHORT_TRIALS
        else ()
    )
    episode_block_windows = (
        build_short_episode_block_windows(
            bear_schedule,
            exit_schedule,
            execution_hour=int(args.execution_hour),
            execution_minute=(
                0
                if str(args.execution_price_snap) == "floor"
                else int(args.execution_minute)
            ),
            bear_rebalance_days=int(run_frozen_config["bear_rebalance_days"]),
            exit_holding_days=int(run_frozen_config["exit_holding_days"]),
        )
        if args.short_stop_episode_block and not is_l106_purelong
        else ()
    )
    short_deadband = float(args.short_same_side_deadband)
    effective_no_trade_band = (
        short_deadband
        if short_deadband > 0.0
        else float(SHORT_CANDIDATES.get(args.trial_id, 0.0))
    )

    # Evaluate through the last signal's next-day execution, but not through
    # newer warmup marks.  The daily performance frame is still cut at
    # ``end_date``; this extension only lets the final OPEN happen and makes
    # trades, positions, quantisation and stop statistics match the live book.
    result = run_derivative_backtest(
        marks,
        combined,
        market_candles=market_fill_candles or None,
        funding_rates=funding if not funding.empty else None,
        funding_intervals_hours=funding_intervals if not funding.empty else None,
        config=DerivativeBacktestConfig(
            initial_capital=engine_capital,
            taker_fee_bps=float(args.cost_bps),
            slippage_bps=0.0,
            liquidation_slippage_bps=5.0,
            long_buffer=float(run_frozen_config["long_buffer"]),
            short_buffer=float(run_frozen_config["short_buffer"]),
            short_stop_loss_pct=(
                None
                if run_frozen_config["short_stop_loss_pct"] is None
                else float(run_frozen_config["short_stop_loss_pct"])
            ),
            short_stop_reentry_block_windows=tuple(
                sorted(
                    set(reversal_block_windows) | set(episode_block_windows),
                    key=lambda item: (item[0], item[1], item[2]),
                )
            ),
            short_stop_reentry_rearm_ma_days=(
                int(REVERSAL_SHORT_CONFIG_BY_TRIAL[args.trial_id]["rearm_ma_days"])
                if args.trial_id in STOP_STATE_REVERSAL_SHORT_TRIALS
                and REVERSAL_SHORT_CONFIG_BY_TRIAL[args.trial_id].get("rearm_ma_days")
                is not None
                else None
            ),
            short_stop_reentry_rearm_below_stop=bool(
                REVERSAL_SHORT_CONFIG_BY_TRIAL[args.trial_id].get(
                    "rearm_below_stop", False
                )
                if args.trial_id in STOP_STATE_REVERSAL_SHORT_TRIALS
                else False
            ),
            max_gross_exposure=max_total_gross,
            # The live profile treats 1.75x as an actual gross ceiling, not
            # only a label on target weights.  Without this guard the backtest
            # could let a price rally push the book above the same limit that
            # the live maintenance planner reduces.
            hard_gross_exposure=max_total_gross,
            max_margin_utilization=max_margin_utilization,
            rebalance_no_trade_band=effective_no_trade_band,
            rebalance_no_trade_band_sides=(
                "short_only" if short_deadband > 0.0 else "both"
            ),
            rebalance_no_trade_band_jump_to_target=bool(short_deadband > 0.0),
            execution_hour=int(args.execution_hour),
            execution_minute=int(args.execution_minute),
            execution_price_snap=str(args.execution_price_snap),
            execution_price_max_lag_minutes=execution_max_lag_minutes,
            contract_specs=contract_specs,
            min_rebalance_usdt=float(args.min_rebalance_usdt),
            normalize_isolated_margin=str(args.normalize_isolated_margin),
            funding_missing_policy=args.funding_missing_policy,
            funding_stress=args.funding_stress,
            funding_multiplier=float(args.funding_multiplier),
            missing_mark_policy=args.missing_mark_policy,
            missing_mark_max_carry_hours=int(args.missing_mark_max_carry_hours),
        ),
        start_time=start,
        end_time=engine_end,
    )
    if args.require_market_fills and not result.fill_downgrades.empty:
        missing_fill_assets = sorted(
            set(result.fill_downgrades["asset"].astype(str))
        )
        raise SystemExit(
            "market fill candles were not usable at every scheduled execution: "
            + ", ".join(missing_fill_assets)
        )
    daily = _daily_frame(result, start=start, end_date=end_date, last_mark=last_mark)
    oos_returns = pd.Series(
        daily["daily_return"].to_numpy(dtype=float),
        index=pd.DatetimeIndex(daily["date"]),
        name="daily_return",
    )
    # The engine's first daily point measures the first execution day against
    # initial capital.  It is real PnL, so it belongs in both the compounded
    # metric and the Sharpe/volatility sample.
    metric_returns = oos_returns
    metrics = _metrics_from_returns(
        metric_returns, periods=max(len(metric_returns), 1)
    )

    shadow = _shadow_targets(
        _targets_executing_after(
            combined,
            start,
            execution_hour=int(args.execution_hour),
            execution_minute=int(args.execution_minute),
        ),
        capital=float(args.capital),
        execution_hour=int(args.execution_hour),
        execution_minute=int(args.execution_minute),
    )
    latest = _latest_target_rows(shadow)
    output_dir = ensure_dir(args.output_dir)
    targets_path = output_dir / "oos_targets.csv"
    targets_to_write = shadow
    write_targets = True
    if args.preserve_existing_target_events and targets_path.is_file():
        try:
            existing_targets = pd.read_csv(targets_path)
        except (OSError, pd.errors.ParserError, pd.errors.EmptyDataError) as exc:
            raise SystemExit(
                f"existing target ledger could not be read: {targets_path}: {exc}"
            ) from exc
        try:
            targets_to_write, write_targets = _preserve_existing_target_events(
                existing_targets,
                shadow,
            )
        except ValueError as exc:
            raise SystemExit(
                f"existing target ledger cannot be extended without restating history: {exc}"
            ) from exc
    daily.to_csv(output_dir / "oos_daily.csv", index=False)
    if write_targets:
        targets_to_write.to_csv(targets_path, index=False)
    result.trades.to_csv(output_dir / "oos_trades.csv", index=False)
    result.funding.to_csv(output_dir / "oos_funding.csv", index=False)
    result.positions.to_csv(output_dir / "oos_positions.csv", index=False)
    result.margin_events.to_csv(output_dir / "oos_margin_events.csv", index=False)
    result.order_quantizations.to_csv(
        output_dir / "oos_order_quantizations.csv",
        index=False,
    )
    result.order_skips.to_csv(output_dir / "oos_order_skips.csv", index=False)
    result.mark_carries.to_csv(output_dir / "oos_mark_carries.csv", index=False)
    result.fill_downgrades.to_csv(output_dir / "oos_fill_downgrades.csv", index=False)
    result.stop_events.to_csv(output_dir / "oos_stop_events.csv", index=False)
    pd.DataFrame(
        execution_mark_audit["missing"],
        columns=["signal_date", "execution_hint", "asset", "reason"],
    ).to_csv(output_dir / "oos_execution_mark_gaps.csv", index=False)
    result.gross_exposure.rename("gross_exposure").to_csv(
        output_dir / "oos_gross_exposure.csv", header=True
    )
    if not result.liquidations.empty:
        result.liquidations.to_csv(output_dir / "oos_liquidations.csv", index=False)
    profit_lock_oos = profit_lock_audit.copy()
    if "date" in profit_lock_oos.columns and not profit_lock_oos.empty:
        signal_dates = pd.to_datetime(profit_lock_oos["date"], utc=True)
        profit_lock_oos = profit_lock_oos.loc[
            signal_dates.map(
                lambda value: _execution_hint(
                    value,
                    execution_hour=int(args.execution_hour),
                    execution_minute=int(args.execution_minute),
                )
                >= start
            )
        ]
    if not profit_lock_oos.empty:
        profit_lock_oos.to_csv(output_dir / "oos_profit_lock_audit.csv", index=False)
    sleeve_oos = sleeve_audit.copy()
    if "date" in sleeve_oos.columns and not sleeve_oos.empty:
        sleeve_oos = sleeve_oos.loc[
            pd.to_datetime(sleeve_oos["date"], utc=True) >= start
        ]
    if not sleeve_oos.empty:
        sleeve_oos.to_csv(output_dir / "oos_sleeve_audit.csv", index=False)
    target_audit_oos = target_audit.copy()
    if isinstance(target_audit_oos.index, pd.DatetimeIndex):
        target_audit_oos = target_audit_oos.loc[
            [
                _execution_hint(
                    value,
                    execution_hour=int(args.execution_hour),
                    execution_minute=int(args.execution_minute),
                )
                >= start
                for value in target_audit_oos.index
            ]
        ]
        target_audit_table = target_audit_oos.reset_index(names="date")
    else:
        target_audit_table = target_audit_oos
    target_audit_table.to_csv(output_dir / "oos_target_gross.csv", index=False)
    dropped_oos = dropped.copy()
    if "date" in dropped_oos.columns and not dropped_oos.empty:
        dropped_dates = pd.to_datetime(dropped_oos["date"], utc=True)
        dropped_oos = dropped_oos.loc[
            dropped_dates.map(
                lambda value: _execution_hint(
                    value,
                    execution_hour=int(args.execution_hour),
                    execution_minute=int(args.execution_minute),
                )
                >= start
            )
        ]

    trades = result.trades
    short_side = trades.get("side", pd.Series(dtype=object)) == "short"
    if args.funding_source == "zero":
        funding_status = "zero (explicit upper bound; no funding charged)"
    elif funding_last is not None and funding_last >= coverage_end:
        funding_status = f"{args.funding_source} (complete for the OOS window)"
    else:
        funding_status = (
            f"{args.funding_source} (available through {funding_last}; "
            "stale shorts flattened)"
        )
    short_opens = int((short_side & (trades.get("action") == "open")).sum()) if not trades.empty else 0
    stop_fill_downgrades = (
        not result.stop_events.empty
        and bool((result.stop_events["fill_source"] == "mark_open_gap").any())
    )
    live_parity = bool(
        args.contract_specs_from_symbol_map
        and market_fill_candles
        and result.fill_downgrades.empty
        and not stop_fill_downgrades
    )
    execution_price_model = (
        f"market_1h_open_{args.execution_price_snap}"
        if market_fill_candles
        else _execution_price_model(str(args.execution_price_snap))
    )
    targets_sha256 = file_sha256(output_dir / "oos_targets.csv")
    pd.DataFrame(
        [
            {
                "targets_sha256": targets_sha256,
                "signal_end_date": str(end_date.date()),
                "last_mark": str(last_mark),
                "execution_price_model": execution_price_model,
                "fill_price_source": (
                    "bitget_market_1h_open" if market_fill_candles else "bitget_mark_1h_open"
                ),
                "market_fill_fingerprint": market_fill_provenance.get("fingerprint"),
                "fill_downgrade_count": int(len(result.fill_downgrades)),
                "live_parity": bool(live_parity),
                "executable_universe_fingerprint": (
                    ready_top20.fingerprint if ready_top20 is not None else None
                ),
                "executable_universe_as_of": (
                    ready_top20.as_of.isoformat() if ready_top20 is not None else None
                ),
            }
        ]
    ).to_csv(output_dir / "signal_receipt.csv", index=False)
    summary: dict[str, Any] = {
        "tracked_spec": tracked_spec,
        "signal_trial_id": args.trial_id,
        **(
            {"executable_universe": executable_universe_evidence}
            if executable_universe_evidence is not None
            else {}
        ),
        **(
            {"executable_universe_history": executable_universe_history}
            if executable_universe_history is not None
            else {}
        ),
        "research_only": True,
        "live_execution": False,
        "short_universe": short_universe,
        "bear_lookback_days": (
            bear_lookback
            if bear_lookback is not None
            else None
            if run_frozen_config.get("bear_lookback_days") is None
            else int(run_frozen_config["bear_lookback_days"])
        ),
        "research_track": tracked_spec,
        "research_universe_history": research_short_universe,
        "start": str(start),
        "warmup_start": str(warmup_start),
        "end_date": str(end_date),
        "engine_end": str(engine_end),
        "last_mark": str(last_mark),
        "staleness_hours": float(staleness_hours),
        "days": int(len(daily)),
        "metric_days": int(len(metric_returns)),
        "cost_bps": float(args.cost_bps),
        "short_scale": float(short_scale),
        "max_margin_utilization": float(max_margin_utilization),
        "venue_leverage": float(venue_leverage),
        "capital": float(args.capital),
        "engine_capital": engine_capital,
        "execution_utc": f"{int(args.execution_hour):02d}:{int(args.execution_minute):02d}",
        "execution_price_model": execution_price_model,
        "execution_price_resolution": (
            f"configured_snap_within_{execution_max_lag_minutes:g}_minutes"
        ),
        "final_execution_provisional": provisional_latest_signal,
        "final_execution_mark_lag_minutes": (
            round(execution_max_lag_minutes, 3) if provisional_latest_signal else None
        ),
        "execution_mark_provisional_pair_count": int(
            execution_mark_audit["provisional_resolved_count"]
        ),
        "execution_source": "signal_ledger_daily_close_next_day",
        "live_parity": live_parity,
        "fill_price_source": (
            "bitget_market_1h_open" if market_fill_candles else "bitget_mark_1h_open"
        ),
        "market_fill_asset_count": int(len(market_fill_candles)),
        "market_fill_provenance": market_fill_provenance,
        **_contract_spec_provenance(args.contract_specs_from_symbol_map),
        "min_rebalance_usdt": float(args.min_rebalance_usdt),
        "normalize_isolated_margin": str(args.normalize_isolated_margin),
        "order_skip_count": int(len(result.order_skips)),
        "order_quantization_count": int(len(result.order_quantizations)),
        "margin_event_count": int(len(result.margin_events)),
        "mark_carry_count": int(len(result.mark_carries)),
        "mark_carry_hours_total": (
            float(result.mark_carries["hours"].sum())
            if not result.mark_carries.empty
            else 0.0
        ),
        "fill_downgrade_count": int(len(result.fill_downgrades)),
        "stop_event_count": int(len(result.stop_events)),
        "stop_fill_model": (
            "mark_trigger_market_open_on_gap_else_trigger_plus_slippage"
            if len(result.stop_events)
            else None
        ),
        "execution_mark_audit": execution_mark_audit,
        "warmup_data_fingerprint": warmup_mark_provenance["fingerprint"],
        "warmup_mark_file_count": warmup_mark_provenance["mark_file_count"],
        "warmup_missing_symbols": warmup_mark_provenance["missing_symbols"],
        "warmup_mark_coverage": warmup_mark_coverage,
        "targets_file": "oos_targets.csv",
        "targets_sha256": targets_sha256,
        "data_fingerprint": data_fingerprint,
        "data_audit_passed": bool(data_audit.passed),
        "data_audit_hard_failures": len(data_audit.hard_failures),
        "data_audit_warnings": len(data_audit.warnings),
        "allow_data_audit_failures": bool(args.allow_data_audit_failures),
        "funding_source": args.funding_source,
        "funding_last": None if funding_last is None else str(funding_last),
        "funding_missing_policy": args.funding_missing_policy,
        "funding": funding_status,
        "mark_source": "bitget_mark",
        "missing_mark_policy": args.missing_mark_policy,
        "missing_mark_max_carry_hours": int(args.missing_mark_max_carry_hours),
        "h5_leverage": float(run_frozen_config["h5_leverage"]),
        "max_total_gross": float(max_total_gross),
        "rebalance_no_trade_band": effective_no_trade_band,
        **(
            {"normalize_funding_cadence": True}
            if args.normalize_funding_cadence
            else {}
        ),
        **(
            {"short_stop_episode_block": True}
            if args.short_stop_episode_block
            else {}
        ),
        **(
            {"short_same_side_deadband": short_deadband}
            if short_deadband > 0.0
            else {}
        ),
        **(
            {"bear_short_7d_nonneg_funding": True}
            if args.bear_short_7d_nonneg_funding
            else {}
        ),
        "max_target_total_gross": (
            float(target_audit_oos["total_gross"].max())
            if not target_audit_oos.empty
            else 0.0
        ),
        "max_funded_short_gross": (
            float(target_audit_oos["funded_short_gross"].max())
            if not target_audit_oos.empty
            else 0.0
        ),
        "max_observed_gross": (
            float(result.gross_exposure.max()) if not result.gross_exposure.empty else 0.0
        ),
        "gross_breach_hours": int(
            (result.gross_exposure > max_total_gross + 1e-12).sum()
        ),
        "short_open_count": short_opens,
        "short_stop_loss_count": int(
            (short_side & (trades.get("reason") == "stop_loss")).sum()
        ) if not trades.empty else 0,
        "liquidation_count": int(len(result.liquidations)),
        "funding_total": float(result.funding["amount"].sum()) if not result.funding.empty else 0.0,
        "fees_total": float(trades["fee"].sum()) if not trades.empty else 0.0,
        "profit_lock_trimmed_count": (
            int(profit_lock_oos["trimmed"].sum())
            if "trimmed" in profit_lock_oos.columns
            else 0
        ),
        "profit_lock_redistributed_weight_total": (
            float(profit_lock_oos["redistributed_weight"].sum())
            if "redistributed_weight" in profit_lock_oos.columns
            else 0.0
        ),
        "profit_lock_cash_weight_total": (
            float(profit_lock_oos["cash_weight"].sum())
            if "cash_weight" in profit_lock_oos.columns
            else 0.0
        ),
        "profit_lock_confirmed_recipient_event_count": (
            int(
                (
                    profit_lock_oos["trimmed"].fillna(False)
                    & (profit_lock_oos["eligible_recipient_count"] > 0)
                ).sum()
            )
            if {
                "trimmed",
                "eligible_recipient_count",
            }.issubset(profit_lock_oos.columns)
            else 0
        ),
        "dropped_target_rows": int(len(dropped_oos)),
        "available_mark_count": int(len(marks)),
        "execution_mark_count": int(len(execution_marks)),
        "raw_dir": str(args.raw_dir),
        "warmup_raw_dir": str(args.warmup_raw_dir) if args.warmup_raw_dir else None,
        "mark_coverage": mark_coverage,
        "allow_incomplete_marks": bool(args.allow_incomplete_marks),
        **metrics,
    }
    (output_dir / "summary.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True, default=str) + "\n",
        encoding="utf-8",
    )
    (output_dir / "manifest.json").write_text(
        json.dumps(
            {
                "tracked_spec": tracked_spec,
                "signal_trial_id": args.trial_id,
                **(
                    {"executable_universe": executable_universe_evidence}
                    if executable_universe_evidence is not None
                    else {}
                ),
                **(
                    {"executable_universe_history": executable_universe_history}
                    if executable_universe_history is not None
                    else {}
                ),
                "spec": _shadow_spec(args.trial_id),
                **(
                    {"track_spec": _track_spec_for(tracked_spec)}
                    if _track_spec_for(tracked_spec) is not None
                    else {}
                ),
                "research_only": True,
                "live_execution": False,
                "short_universe": short_universe,
                "research_track": tracked_spec,
                "last_mark": str(last_mark),
                "staleness_hours": float(staleness_hours),
                "index_end_date": str(end_date.date()),
                "signal_end_date": str(end_date.date()),
                "engine_end": str(engine_end),
                "max_total_gross": float(max_total_gross),
                "short_scale": float(short_scale),
                "max_margin_utilization": float(max_margin_utilization),
                "venue_leverage": float(venue_leverage),
                "frozen_config": {
                    **run_frozen_config,
                    "rebalance_no_trade_band": effective_no_trade_band,
                    "max_total_gross": float(max_total_gross),
                    **(
                        {"normalize_funding_cadence": True}
                        if args.normalize_funding_cadence
                        else {}
                    ),
                    **(
                        {"short_stop_episode_block": True}
                        if args.short_stop_episode_block
                        else {}
                    ),
                    **(
                        {"short_same_side_deadband": short_deadband}
                        if short_deadband > 0.0
                        else {}
                    ),
                    **(
                        {"bear_short_7d_nonneg_funding": True}
                        if args.bear_short_7d_nonneg_funding
                        else {}
                    ),
                    **(
                        {
                            "profit_lock_redistribution": PROFIT_LOCK_REDISTRIBUTE_CONFIG_BY_TRIAL[
                                args.trial_id
                            ]
                        }
                        if args.trial_id in PROFIT_LOCK_REDISTRIBUTE_CONFIG_BY_TRIAL
                        else {}
                    ),
                    **(
                        {
                            "profit_lock_reversal_short": REVERSAL_SHORT_CONFIG_BY_TRIAL[
                                args.trial_id
                            ]
                        }
                        if args.trial_id in REVERSAL_SHORT_CONFIG_BY_TRIAL
                        else {}
                    ),
                },
                "start": str(start),
                "warmup_start": str(warmup_start),
                "end_date": str(end_date),
                "cost_bps": float(args.cost_bps),
                "engine_capital": engine_capital,
                "execution_utc": f"{int(args.execution_hour):02d}:{int(args.execution_minute):02d}",
                "execution_price_model": execution_price_model,
                "execution_price_resolution": (
                    f"configured_snap_within_{execution_max_lag_minutes:g}_minutes"
                ),
                "final_execution_provisional": provisional_latest_signal,
                "final_execution_mark_lag_minutes": (
                    round(execution_max_lag_minutes, 3)
                    if provisional_latest_signal
                    else None
                ),
                "execution_mark_provisional_pair_count": int(
                    execution_mark_audit["provisional_resolved_count"]
                ),
                "execution_source": "signal_ledger_daily_close_next_day",
                "live_parity": live_parity,
                "fill_price_source": (
                    "bitget_market_1h_open" if market_fill_candles else "bitget_mark_1h_open"
                ),
                "market_fill_asset_count": int(len(market_fill_candles)),
                "market_fill_fingerprint": market_fill_provenance["fingerprint"],
                "market_fill_files": market_fill_provenance.get("files", {}),
                "market_fill_missing_symbols": market_fill_provenance.get(
                    "missing_symbols", []
                ),
                **_contract_spec_provenance(args.contract_specs_from_symbol_map),
                "min_rebalance_usdt": float(args.min_rebalance_usdt),
                "normalize_isolated_margin": str(args.normalize_isolated_margin),
                "mark_carry_count": int(len(result.mark_carries)),
                "fill_downgrade_count": int(len(result.fill_downgrades)),
                "stop_event_count": int(len(result.stop_events)),
                "stop_fill_model": (
                    "mark_trigger_market_open_on_gap_else_trigger_plus_slippage"
                    if len(result.stop_events)
                    else None
                ),
                "execution_mark_audit": execution_mark_audit,
                "targets_file": "oos_targets.csv",
                "targets_sha256": targets_sha256,
                "warmup_data_fingerprint": warmup_mark_provenance["fingerprint"],
                "warmup_mark_files": warmup_mark_provenance["files"],
                "warmup_mark_file_count": warmup_mark_provenance["mark_file_count"],
                "warmup_missing_symbols": warmup_mark_provenance["missing_symbols"],
                "warmup_mark_coverage": warmup_mark_coverage,
                "data_fingerprint": data_fingerprint,
                "data_audit_required": True,
                "data_audit_passed": bool(data_audit.passed),
                "data_audit_hard_failures": data_audit.hard_failures[:20],
                "data_audit_warnings": data_audit.warnings[:20],
                "allow_data_audit_failures": bool(args.allow_data_audit_failures),
                "funding_source": args.funding_source,
                "funding_last": None if funding_last is None else str(funding_last),
                "funding_missing_policy": str(args.funding_missing_policy),
                "funding_stress": str(args.funding_stress),
                "funding_multiplier": float(args.funding_multiplier),
                "mark_missing_policy": args.missing_mark_policy,
                "mark_missing_max_carry_hours": int(args.missing_mark_max_carry_hours),
                "mark_source": "bitget_mark",
                "raw_dir": str(args.raw_dir),
                "warmup_raw_dir": str(args.warmup_raw_dir) if args.warmup_raw_dir else None,
                "mark_coverage": mark_coverage,
                "allow_incomplete_marks": bool(args.allow_incomplete_marks),
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )

    latest_table = latest[
        [
            "asset",
            "side",
            "target_weight",
            "target_notional_per_1k",
            "change_weight",
            "change_notional_per_1k",
            "action",
            "execution_hint",
        ]
    ].set_index("asset") if not latest.empty else latest
    metrics_table = pd.DataFrame([{"spec": args.trial_id, **metrics}]).set_index("spec")
    counters_table = pd.DataFrame(
        [
            {
                "spec": args.trial_id,
                "max_target_gross": summary["max_target_total_gross"],
                "max_observed_gross": summary["max_observed_gross"],
                "gross_breach_hours": summary["gross_breach_hours"],
                "short_opens": summary["short_open_count"],
                "short_stop_exits": summary["short_stop_loss_count"],
                "liquidations": summary["liquidation_count"],
                "funding_total": summary["funding_total"],
                "fees_total": summary["fees_total"],
            }
        ]
    ).set_index("spec")
    warmup_coverage_text = (
        "no observations in requested warmup window"
        if int(warmup_mark_coverage["expected_asset_hours_sum"]) == 0
        else (
            f"{int(warmup_mark_coverage['missing_hours'])} missing hours; "
            f"{int(warmup_mark_coverage['gap_event_count'])} gaps "
            f"({int(warmup_mark_coverage['two_hour_gap_count'])} two-hour); "
            f"max gap {float(warmup_mark_coverage['max_gap_hours']):.1f}h"
        )
    )
    report_lines = [
        f"# Derivatives Shadow OOS Tracker — {tracked_spec}",
        "",
        f"- window: {start} → {end_date} ({len(daily)} daily rows; {len(metric_returns)} metric returns)",
        "- research only: yes; live execution: **no**",
        (
            "- frozen long/short book: H5 1.25x + LS23 profit-lock/regime short"
            if args.trial_id == LS23_CANDIDATE_ID
            else "- frozen long/short book: H5 1.25x + LS42 profit-lock redistribution/regime short"
            if args.trial_id == LS42_CANDIDATE_ID
            else "- frozen long/short book: H5 1.25x + LS43 stronger-7D profit-lock redistribution/regime short"
            if args.trial_id == LS43_CANDIDATE_ID
            else "- frozen long/short book: H5 1.25x + LS45 stronger-21D profit-lock redistribution/regime short"
            if args.trial_id == LS45_CANDIDATE_ID
            else "- frozen long/short book: H5 1.25x + LS46 profit-lock reversal short/regime router"
            if args.trial_id == LS46_CANDIDATE_ID
            else "- frozen long/short book: H5 1.25x + LS47 no-reentry reversal short/regime router"
            if args.trial_id == LS47_CANDIDATE_ID
            else "- frozen long/short book: H5 1.25x + LS48 one-shot reversal short/regime router"
            if args.trial_id == LS48_CANDIDATE_ID
            else "- frozen long/short book: H5 1.25x + LS49 MA21-rearmed reversal short/regime router"
            if args.trial_id == LS49_CANDIDATE_ID
            else "- frozen long/short book: H5 1.25x + LS50 below-stop-rearmed reversal short/regime router"
            if args.trial_id == LS50_CANDIDATE_ID
            else "- frozen long/short book: H5 1.25x + LS51 profit-lock skip on 7D-negative leader"
            if args.trial_id == LS51_CANDIDATE_ID
            else "- frozen long/short book: H5 1.25x + LS52 bull-only 7D-negative profit-lock skip"
            if args.trial_id == LS52_CANDIDATE_ID
            else "- frozen long/short book: H5 1.25x + LS53 MA21-confirmed 7D-negative profit-lock skip"
            if args.trial_id == LS53_CANDIDATE_ID
            else "- frozen long/short book: H5 1.25x + LS54 MA21-confirmed skip with stronger-21D redistribution"
            if args.trial_id == LS54_CANDIDATE_ID
            else "- frozen long/short book: H5 1.25x + LS55 75% MA21-confirmed skip with stronger-21D redistribution"
            if args.trial_id == LS55_CANDIDATE_ID
            else "- frozen long/short book: H5 1.25x + LS56 62.5% MA21-confirmed skip with stronger-21D redistribution"
            if args.trial_id == LS56_CANDIDATE_ID
            else "- frozen long/short book: H5 1.25x + LS57 MA21 skip gated by non-negative 1D confirmation"
            if args.trial_id == LS57_CANDIDATE_ID
            else "- frozen pure-long book: L106-Smooth 1.25x de-overfitted trend rotation (0.0x short)"
            if args.trial_id == L106_SMOOTH_CANDIDATE_ID
            else "- frozen pure-long book: L106-MinDOF 1.25x unified single-book de-overfitted trend rotation (0.0x short)"
            if args.trial_id == L106_MINDOF_CANDIDATE_ID
            else "- frozen long/short book: H5 1.25x baseline"
        ),
        f"- research track: {tracked_spec}",
        (
            "- short sleeve: disabled (0.0x pure-long); universe: Top20"
            if is_l106_purelong
            else f"- bear weak-four short pool: {short_universe}; long H5 and funding-exit: Top20"
        ),
        f"- execution profile: short_scale {short_scale:g}x, gross cap {max_total_gross:g}x, "
        f"margin cap {max_margin_utilization:.0%}, venue leverage {venue_leverage:g}x",
        f"- cost: {float(args.cost_bps):g} bps; capital reference: {args.capital:,.0f} units",
        f"- execution: {int(args.execution_hour):02d}:{int(args.execution_minute):02d} UTC; "
        f"price model {execution_price_model}",
        f"- scheduled fills: {summary['fill_price_source']} across "
        f"{summary['market_fill_asset_count']} asset(s); "
        f"downgrades {summary['fill_downgrade_count']}",
        f"- engine end: {engine_end} (includes the final T+1 execution; "
        f"daily metrics end {end_date.date()})",
        f"- target ledger: oos_targets.csv; sha256 {summary['targets_sha256']}",
        f"- funding: {summary['funding']}",
        f"- last mark: {last_mark}; staleness: {staleness_hours:.1f}h",
        f"- warmup history: {args.warmup_raw_dir or 'same as OOS marks'}",
        f"- warmup provenance: {summary['warmup_data_fingerprint'] or 'not supplied'}; "
        f"{summary['warmup_mark_file_count']} mark files; "
        f"{warmup_coverage_text}",
        f"- mark coverage: {mark_coverage['missing_hours']} missing hours; "
        f"{mark_coverage['assets']} assets checked; "
        f"{mark_coverage['gap_event_count']} gaps "
        f"({mark_coverage['two_hour_gap_count']} two-hour); "
        f"max gap {mark_coverage['max_gap_hours']:.1f}h",
        f"- execution-bar audit: {execution_mark_audit['resolved_pair_count']}/"
        f"{execution_mark_audit['required_pair_count']} target pairs resolved; "
        f"{execution_mark_audit['missing_pair_count']} missing",
        "",
        "## OOS metrics",
        "",
        dataframe_to_markdown(metrics_table),
        "",
        "## Execution and risk counters",
        "",
        dataframe_to_markdown(counters_table),
        "",
        "## Latest target book",
        "",
        f"- signal date: {latest['signal_date'].max() if not latest.empty else 'none'}",
        "",
        dataframe_to_markdown(latest_table) if not latest_table.empty else "_No target rows._",
        "",
        "The first daily row is measured against the engine's initial capital; it is included in the reported metrics.",
        "",
        "Research output only; not an order or a live approval.",
    ]
    (output_dir / "report.md").write_text("\n".join(report_lines) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "spec": args.trial_id,
                "metrics": metrics,
                "days": int(len(daily)),
                "end_date": str(end_date),
                "funding_source": args.funding_source,
            },
            indent=2,
            sort_keys=True,
            default=str,
        )
    )
    print(f"Wrote research-only shadow tracker to {output_dir}")


if __name__ == "__main__":
    main()
