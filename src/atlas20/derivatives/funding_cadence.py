"""Point-in-time funding cadence validation for Bitget perpetual contracts.

Bitget dynamically adjusts a perpetual contract's funding interval across
standard cadences (typically 8h, 4h, 2h, 1h) when funding hits extreme caps
(for example BTWUSDT switched from 4h to 1h on 2026-12-12 after printing -2%).
Retained point-in-time contract snapshots prove which cadences the exchange
actually declared for a symbol; this module validates piecewise-constant
cadence regimes without weakening missing-settlement or corruption checks.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd

STANDARD_FUNDING_INTERVALS_HOURS: frozenset[float] = frozenset({1.0, 2.0, 4.0, 8.0})
_MIN_HISTORICAL_REGIME_GAPS = 2
_SNAPSHOT_INTERVALS_CACHE: dict[
    tuple[str, tuple[tuple[str, int, int, int], ...]],
    dict[str, frozenset[float]],
] = {}


@dataclass(frozen=True)
class CadenceSegment:
    """One contiguous run of settlements sharing a single cadence."""

    interval_hours: float
    gap_count: int
    start: pd.Timestamp
    end: pd.Timestamp


@dataclass(frozen=True)
class CadenceAnalysis:
    """Result of validating a funding timestamp series against allowed cadences."""

    declared_interval_hours: float
    allowed_intervals_hours: tuple[float, ...]
    segments: tuple[CadenceSegment, ...]
    off_grid_gaps: tuple[float, ...]
    off_cadence_gaps: tuple[float, ...]
    isolated_regime_gaps: tuple[float, ...]
    tail_interval_hours: float | None
    tail_matches_declared: bool
    observed_interval_hours: float | None
    interval_history_matches: bool
    recent_gap_ok: bool
    recent_largest_gap_hours: float | None
    recent_allowed_max_hours: float | None
    missing_settlements: tuple[pd.Timestamp, ...]


def is_standard_funding_interval(value: object) -> bool:
    """True when ``value`` parses to a standard Bitget funding interval in hours."""

    try:
        hours = float(str(value))
    except (TypeError, ValueError):
        return False
    return math.isfinite(hours) and any(
        math.isclose(hours, standard, abs_tol=1e-9)
        for standard in STANDARD_FUNDING_INTERVALS_HOURS
    )


def _contract_rows_from_payload(payload: object) -> list[dict[str, object]]:
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    if isinstance(payload, dict):
        wrapped = payload.get("contracts")
        if isinstance(wrapped, list):
            return [row for row in wrapped if isinstance(row, dict)]
        rows: list[dict[str, object]] = []
        for key, value in payload.items():
            if not isinstance(value, dict):
                continue
            row = dict(value)
            row.setdefault("symbol", key)
            rows.append(row)
        return rows
    return []


def load_snapshot_funding_intervals(raw_dir: Path) -> dict[str, set[float]]:
    """Collect every valid standard ``fundInterval`` observed in retained snapshots."""

    raw_path = Path(raw_dir)
    paths: list[Path] = []
    current = raw_path / "contracts.json"
    if current.is_file():
        paths.append(current)
    snapshot_dir = raw_path / "contract_snapshots"
    if snapshot_dir.is_dir():
        paths.extend(sorted(snapshot_dir.glob("contracts_*.json")))

    sig_items: list[tuple[str, int, int, int]] = []
    valid_paths: list[Path] = []
    for path in paths:
        try:
            st = path.stat()
        except OSError:
            continue
        valid_paths.append(path)
        sig_items.append((str(path.resolve()), st.st_size, st.st_mtime_ns, st.st_ino))

    cache_key = (str(raw_path.resolve()), tuple(sig_items))
    cached = _SNAPSHOT_INTERVALS_CACHE.get(cache_key)
    if cached is not None:
        return {symbol: set(intervals) for symbol, intervals in cached.items()}

    observed: dict[str, set[float]] = {}
    for path in valid_paths:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        for row in _contract_rows_from_payload(payload):
            symbol = str(row.get("symbol") or "").strip().upper()
            if not symbol:
                continue
            raw_interval = row.get("fundInterval")
            if raw_interval is None:
                continue
            try:
                hours = float(str(raw_interval))
            except (TypeError, ValueError):
                continue
            if math.isfinite(hours) and hours > 0.0:
                observed.setdefault(symbol, set()).add(hours)

    if len(_SNAPSHOT_INTERVALS_CACHE) >= 64:
        _SNAPSHOT_INTERVALS_CACHE.clear()
    _SNAPSHOT_INTERVALS_CACHE[cache_key] = {
        symbol: frozenset(intervals) for symbol, intervals in observed.items()
    }
    return observed


def _match_interval(gap_hours: float, candidates: Iterable[float], *, tol: float) -> float | None:
    best: float | None = None
    best_diff = tol + 1.0
    for candidate in candidates:
        diff = abs(gap_hours - candidate)
        if diff <= tol and diff < best_diff:
            best = candidate
            best_diff = diff
    return best


def _build_segments(
    times: pd.DatetimeIndex,
    gaps: list[float],
    allowed: tuple[float, ...],
    *,
    tol: float = 0.25,
) -> tuple[list[CadenceSegment], list[float]]:
    segments: list[CadenceSegment] = []
    off_cadence: list[float] = []
    for index, gap in enumerate(gaps):
        if not math.isfinite(gap) or gap <= 0.0:
            off_cadence.append(float(gap))
            continue
        matched = _match_interval(gap, allowed, tol=tol)
        if matched is None:
            off_cadence.append(float(gap))
            continue
        start_ts = pd.Timestamp(times[index])
        end_ts = pd.Timestamp(times[index + 1])
        if (
            segments
            and math.isclose(segments[-1].interval_hours, matched, abs_tol=1e-9)
            and segments[-1].end == start_ts
        ):
            prev = segments[-1]
            segments[-1] = CadenceSegment(
                interval_hours=prev.interval_hours,
                gap_count=prev.gap_count + 1,
                start=prev.start,
                end=end_ts,
            )
        else:
            segments.append(
                CadenceSegment(
                    interval_hours=matched,
                    gap_count=1,
                    start=start_ts,
                    end=end_ts,
                )
            )
    return segments, off_cadence


def _tail_missing_settlements(
    last_time: pd.Timestamp,
    *,
    required_end: pd.Timestamp,
    interval_hours: float,
) -> tuple[pd.Timestamp, ...]:
    if not math.isfinite(interval_hours) or interval_hours <= 0.0:
        return ()
    step = pd.Timedelta(hours=float(interval_hours))
    next_due = last_time + step
    if next_due > required_end:
        return ()
    return tuple(pd.Timestamp(stamp) for stamp in pd.date_range(next_due, required_end, freq=step))


def analyze_funding_cadence(
    times: pd.DatetimeIndex,
    *,
    declared_interval_hours: float,
    allowed_intervals_hours: Iterable[float] | None = None,
    now: pd.Timestamp | None = None,
    recent_window_days: int = 30,
    required_end: pd.Timestamp | None = None,
) -> CadenceAnalysis:
    """Validate funding timestamps against declared and snapshot-proven cadences.

    When no snapshot-proven cadence change exists (``allowed`` has only
    ``declared_interval_hours``), every single gap must equal the declared
    interval.  When retained snapshots prove multiple cadences (for example
    4h -> 1h on Bitget), contiguous historical regimes using those exact
    cadences are accepted while isolated missing settlements, off-grid gaps,
    or a mismatched current tail still fail closed.
    """

    declared = float(declared_interval_hours)
    allowed_set: set[float] = {declared}
    if allowed_intervals_hours is not None:
        for item in allowed_intervals_hours:
            hours = float(item)
            if math.isfinite(hours) and hours > 0.0 and is_standard_funding_interval(hours):
                allowed_set.add(hours)
    allowed = tuple(sorted(allowed_set))
    multi_regime_allowed = len(allowed) > 1

    idx = pd.DatetimeIndex(times)
    orig_tz = idx.tz
    if idx.isna().any():
        idx = idx.dropna()
    utc_ns = (idx.tz_convert("UTC") if orig_tz is not None else idx).as_unit("ns").asi8
    ns_unique = np.unique(utc_ns)
    sorted_times = (
        pd.DatetimeIndex(ns_unique, tz="UTC").tz_convert(orig_tz)
        if orig_tz is not None
        else pd.DatetimeIndex(ns_unique)
    )
    if len(sorted_times) < 2:
        missing_single = (
            _tail_missing_settlements(
                pd.Timestamp(sorted_times[-1]),
                required_end=required_end,
                interval_hours=declared,
            )
            if len(sorted_times) == 1 and required_end is not None
            else ()
        )
        return CadenceAnalysis(
            declared_interval_hours=declared,
            allowed_intervals_hours=allowed,
            segments=(),
            off_grid_gaps=(),
            off_cadence_gaps=(),
            isolated_regime_gaps=(),
            tail_interval_hours=None,
            tail_matches_declared=False,
            observed_interval_hours=None,
            interval_history_matches=False,
            recent_gap_ok=True,
            recent_largest_gap_hours=None,
            recent_allowed_max_hours=declared,
            missing_settlements=missing_single,
        )

    gaps_arr = np.diff(ns_unique) / 3_600_000_000_000.0
    gaps = gaps_arr.tolist()

    if not multi_regime_allowed:
        ratios = gaps_arr / declared
        off_mask = np.abs(ratios - np.round(ratios)) > 1e-9
        off_grid = tuple(float(gap) for gap in gaps_arr[off_mask])
    else:
        ok_any = np.zeros(len(gaps_arr), dtype=bool)
        for candidate in allowed:
            ratios = gaps_arr / candidate
            ok_any |= np.abs(ratios - np.round(ratios)) <= 1e-9
        off_grid = tuple(float(gap) for gap in gaps_arr[~ok_any])

    valid_pos = gaps_arr[np.isfinite(gaps_arr) & (gaps_arr > 0.0)]
    observed_interval: float | None = None
    if valid_pos.size > 0:
        mins = np.rint(valid_pos * 60.0).astype(np.int64)
        observed_minutes = int(np.gcd.reduce(np.abs(mins)))
        if observed_minutes > 0:
            observed_interval = observed_minutes / 60.0

    segments: list[CadenceSegment] = []
    off_cadence: list[float] = []
    cur_matched: float | None = None
    cur_start_idx = 0
    cur_end_idx = 0
    cur_count = 0
    for index, gap in enumerate(gaps):
        if not math.isfinite(gap) or gap <= 0.0:
            off_cadence.append(float(gap))
            continue
        matched = _match_interval(gap, allowed, tol=0.25)
        if matched is None:
            off_cadence.append(float(gap))
            continue
        if (
            cur_matched is not None
            and math.isclose(cur_matched, matched, abs_tol=1e-9)
            and cur_end_idx == index
        ):
            cur_end_idx = index + 1
            cur_count += 1
        else:
            if cur_matched is not None:
                segments.append(
                    CadenceSegment(
                        interval_hours=cur_matched,
                        gap_count=cur_count,
                        start=pd.Timestamp(sorted_times[cur_start_idx]),
                        end=pd.Timestamp(sorted_times[cur_end_idx]),
                    )
                )
            cur_matched = matched
            cur_start_idx = index
            cur_end_idx = index + 1
            cur_count = 1
    if cur_matched is not None:
        segments.append(
            CadenceSegment(
                interval_hours=cur_matched,
                gap_count=cur_count,
                start=pd.Timestamp(sorted_times[cur_start_idx]),
                end=pd.Timestamp(sorted_times[cur_end_idx]),
            )
        )

    isolated_regime_gaps: list[float] = []
    if multi_regime_allowed and len(segments) > 1:
        for seg_idx, segment in enumerate(segments[:-1]):
            if segment.gap_count < _MIN_HISTORICAL_REGIME_GAPS:
                # A lone gap of a different allowed cadence inside a regime is
                # indistinguishable from missed settlements (e.g. a single 4h
                # gap inside a 1h series means 3 missed 1h prints).
                if seg_idx > 0 or not math.isclose(
                    segment.interval_hours, declared, abs_tol=1e-9
                ):
                    isolated_regime_gaps.append(segment.interval_hours)

    tail_interval = segments[-1].interval_hours if segments else None
    last_time = pd.Timestamp(sorted_times[-1])
    # Immediately after an exchange flips fundInterval (before the first
    # settlement on the new cadence is due), the last observed segment may
    # still reflect the prior snapshot-proven cadence.
    in_pre_first_new_settlement_window = (
        multi_regime_allowed
        and tail_interval is not None
        and now is not None
        and (now - pd.Timedelta(hours=1.0)) < (last_time + pd.Timedelta(hours=declared))
    )
    tail_matches_declared = bool(
        tail_interval is not None
        and (
            math.isclose(tail_interval, declared, abs_tol=0.01)
            or in_pre_first_new_settlement_window
        )
    )

    if not multi_regime_allowed:
        interval_history_matches = bool(
            observed_interval is not None
            and math.isclose(observed_interval, declared, abs_tol=0.01)
            and not off_cadence
        )
    else:
        interval_history_matches = bool(
            segments
            and not off_cadence
            and not isolated_regime_gaps
            and tail_matches_declared
        )

    # Recent-gap check: within the recent window, no gap may exceed its own
    # validated segment cadence (or declared interval when single-regime).
    recent_gap_ok = True
    recent_largest_gap: float | None = None
    recent_allowed_max: float | None = declared
    if now is not None:
        recent_cutoff = pd.Timestamp(now) - pd.Timedelta(days=recent_window_days)
        cutoff_ns = (
            recent_cutoff.tz_convert("UTC").as_unit("ns").value
            if recent_cutoff.tzinfo is not None
            else recent_cutoff.as_unit("ns").value
        )
        rec_idx = int(np.searchsorted(ns_unique[:-1], cutoff_ns, side="left"))
        if rec_idx < len(gaps_arr):
            rec_gaps = gaps_arr[rec_idx:]
            recent_largest_gap = float(rec_gaps.max())
            if not multi_regime_allowed:
                recent_allowed_max = declared
                recent_gap_ok = recent_largest_gap <= declared + 0.01
            else:
                recent_segment_bounds = [
                    segment.interval_hours
                    for segment in segments
                    if segment.end > recent_cutoff
                ]
                recent_allowed_max = (
                    max(recent_segment_bounds) if recent_segment_bounds else declared
                )
                recent_gap_ok = bool(
                    not off_cadence
                    and not isolated_regime_gaps
                    and all(
                        _match_interval(float(gap), allowed, tol=0.01) is not None
                        for gap in rec_gaps
                    )
                )

    # Missing settlements: any gap violating cadence inside the observed span,
    # plus any overdue settlements after the last observed print through
    # required_end using the current declared interval.
    missing: list[pd.Timestamp] = []
    if not multi_regime_allowed:
        if required_end is not None:
            first = pd.Timestamp(sorted_times[0])
            if required_end >= first:
                elapsed_hours = (required_end - first).total_seconds() / 3600.0
                periods = int(math.floor(elapsed_hours / declared + 1e-9))
                if periods >= 0:
                    expected_last = first + pd.Timedelta(hours=float(periods) * declared)
                    expected = pd.date_range(
                        start=first,
                        end=expected_last,
                        freq=pd.Timedelta(hours=declared),
                    )
                    expected_ns = (
                        expected.tz_convert("UTC").as_unit("ns").asi8
                        if expected.tz is not None
                        else expected.as_unit("ns").asi8
                    )
                    present_mask = np.isin(expected_ns, ns_unique, assume_unique=True)
                    if not present_mask.all():
                        missing.extend(
                            pd.Timestamp(stamp) for stamp in expected[~present_mask]
                        )
    else:
        # Check internal missing timestamps wherever an off-cadence gap occurred
        # and then check tail completeness at the current declared interval.
        if off_cadence or isolated_regime_gaps:
            for i, gap in enumerate(gaps):
                if _match_interval(gap, allowed, tol=0.25) is None:
                    step_hours = declared if gap > declared else min(allowed)
                    step = pd.Timedelta(hours=step_hours)
                    cursor = pd.Timestamp(sorted_times[i]) + step
                    target = pd.Timestamp(sorted_times[i + 1])
                    while cursor < target - pd.Timedelta(minutes=1):
                        missing.append(cursor)
                        cursor += step
        if required_end is not None:
            missing.extend(
                _tail_missing_settlements(
                    last_time,
                    required_end=required_end,
                    interval_hours=declared,
                )
            )

    return CadenceAnalysis(
        declared_interval_hours=declared,
        allowed_intervals_hours=allowed,
        segments=tuple(segments),
        off_grid_gaps=off_grid,
        off_cadence_gaps=tuple(off_cadence),
        isolated_regime_gaps=tuple(isolated_regime_gaps),
        tail_interval_hours=tail_interval,
        tail_matches_declared=tail_matches_declared,
        observed_interval_hours=tail_interval if multi_regime_allowed else observed_interval,
        interval_history_matches=interval_history_matches,
        recent_gap_ok=recent_gap_ok,
        recent_largest_gap_hours=recent_largest_gap,
        recent_allowed_max_hours=recent_allowed_max,
        missing_settlements=tuple(missing),
    )


def effective_historical_interval_hours(
    times: pd.DatetimeIndex,
    position: int,
    *,
    declared_interval_hours: float,
) -> float:
    """Return the active funding interval at ``times[position]``.

    At the live tail (no subsequent settlement observed yet) this always
    returns ``declared_interval_hours``.  Inside historical data, if
    ``times[position]`` sits inside a contiguous standard-cadence regime (at
    least two consecutive identical standard gaps, such as BTWUSDT's 723 x 4h
    history before switching to 1h), that regime's cadence is returned so a
    later cadence tightening does not falsely flag earlier settlements as gaps.
    An isolated missing settlement (e.g. a single 8h gap inside a 4h series)
    still falls back to ``declared_interval_hours`` and is caught as a gap.
    """

    declared = float(declared_interval_hours)
    if position < 0 or position + 1 >= len(times):
        return declared
    next_gap = (
        pd.Timestamp(times[position + 1]) - pd.Timestamp(times[position])
    ).total_seconds() / 3600.0
    matched = _match_interval(next_gap, STANDARD_FUNDING_INTERVALS_HOURS, tol=0.05)
    if matched is None:
        return declared
    if math.isclose(matched, declared, abs_tol=0.05):
        return declared
    # Require at least one adjacent gap of the exact same standard cadence so a
    # single missed settlement (e.g. one 8h hole in a 4h series) is never
    # mistaken for a historical cadence regime.
    matches_prev = False
    if position > 0:
        prev_gap = (
            pd.Timestamp(times[position]) - pd.Timestamp(times[position - 1])
        ).total_seconds() / 3600.0
        matches_prev = math.isclose(prev_gap, matched, abs_tol=0.05)
    matches_following = False
    if position + 2 < len(times):
        following_gap = (
            pd.Timestamp(times[position + 2]) - pd.Timestamp(times[position + 1])
        ).total_seconds() / 3600.0
        matches_following = math.isclose(following_gap, matched, abs_tol=0.05)
    if matches_prev or matches_following:
        return matched
    return declared


__all__ = [
    "CadenceAnalysis",
    "CadenceSegment",
    "STANDARD_FUNDING_INTERVALS_HOURS",
    "analyze_funding_cadence",
    "effective_historical_interval_hours",
    "is_standard_funding_interval",
    "load_snapshot_funding_intervals",
]
