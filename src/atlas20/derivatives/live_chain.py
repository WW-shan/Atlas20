"""Shared profile, clock and evidence checks for the live derivatives chain.

The prepare job publishes the frozen inputs. A separate daily job verifies
them before the scheduled execution. The read-only monitor checks results
independently. Each profile owns its event state, ledger and receipts.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
from typing import Any, cast

import pandas as pd

from atlas20.data.completeness import assess_last_day

#: The single selected live-track execution clock, in UTC: 09:05 Beijing. Signal
#: ledgers, backtests, preflight and the live executor all target this minute.
LIVE_EXECUTION_UTC = time(1, 5)
DEFAULT_SCHEDULED_UTC = LIVE_EXECUTION_UTC

#: The live track has one execution attempt at the backtest fill clock.  A
#: short 15-minute operational grace covers scheduler/process latency only; it
#: is not a catch-up window.  A later signal is a different trade and must be
#: left to the operator after the read-only monitor raises the failure.
DEFAULT_CATCHUP_HOURS = 0.25
LIVE_MAX_QUOTE_AGE_SECONDS = 120.0
LIVE_EQUITY_FLOOR_USDT = 20.0
LIVE_MIN_REBALANCE_USDT = 5.0
LIVE_MAX_MARK_STALENESS_HOURS = 30.0

PANEL_FILENAME = "panel_daily.csv"
# The live universe is a point-in-time Top20; a panel with only the old
# calibration minimum of ten names must not be accepted as an executable panel.
LIVE_PANEL_MIN_ASSETS = 20

# This is deliberately a pin, not a second source of strategy parameters.  The
# research wrapper writes the same values into its manifest; a mismatch means
# the live executor is looking at a different frozen book and must fail closed.
LS45_G125_SPEC = "PR2026-11-LS45-H5-LS23-PROFITLOCK-STRONGER21"
LS45_G125_FROZEN_CONFIG: dict[str, Any] = {
    "bear_funding_lookback_settlements": 3,
    "bear_funding_threshold": -0.0002,
    "bear_lookback_days": 14,
    "bear_per_asset_weight": 0.0625,
    "bear_rebalance_days": 7,
    "bear_short_count": 4,
    "btc_ma_window": 200,
    "exit_funding_lookback_days": 7,
    "exit_funding_min_assets": 5,
    "exit_funding_rank_min": 2.0 / 3.0,
    "exit_holding_days": 21,
    "exit_per_asset_weight": 0.025,
    "h5_leverage": 1.25,
    "long_buffer": 0.50,
    "max_total_gross": 1.25,
    "profit_lock_redistribution": {
        "lookback_days": 21,
        "max_asset_weight": 0.60,
        "recipient_confirmation_days": 21,
        "scale": 0.50,
        "threshold": 1.0,
    },
    "rebalance_no_trade_band": 0.0,
    "short_buffer": 0.50,
    "short_stop_loss_pct": 0.20,
}
LS45_G125_MANIFEST_TOP_LEVEL: dict[str, Any] = {
    "allow_incomplete_marks": False,
    "cost_bps": 20.0,
    "data_audit_required": True,
    "execution_price_model": "mark_1h_open_floor",
    "execution_utc": "01:05",
    "funding_source": "bitget-exact",
    "max_total_gross": 1.25,
    "research_only": True,
}

# LS104 is an owner-approved aggressive live track.  It inherits LS45's
# selection, profit-lock, 7D rerank and stop logic, but uses twice the short
# request, a 1.75x gross cap and a 0.90 portfolio margin-utilization cap.
LS104_G175_M090_SPEC = (
    "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090"
)
LS104_G175_M090_FROZEN_CONFIG: dict[str, Any] = {
    **LS45_G125_FROZEN_CONFIG,
    "bear_per_asset_weight": 0.125,
    "exit_per_asset_weight": 0.05,
    "max_total_gross": 1.75,
}
LS104_G175_M090_MANIFEST_TOP_LEVEL: dict[str, Any] = {
    "allow_incomplete_marks": False,
    "cost_bps": 20.0,
    "data_audit_required": True,
    "execution_price_model": "market_1h_open_floor",
    "execution_utc": "01:05",
    "fill_price_source": "bitget_market_1h_open",
    "funding_missing_policy": "error",
    "funding_source": "bitget-exact",
    "max_margin_utilization": 0.90,
    "max_total_gross": 1.75,
    "research_only": True,
    "short_scale": 2.0,
    "venue_leverage": 4.0,
}

# L106-Smooth is the de-overfitted pure-long 1.25x live track (0.0x short
# sleeve, zero short stops, zero profit-lock/STRONGER21 cliffs, 4x isolated
# venue leverage, 0.90 portfolio isolated-margin utilization cap).
L106_PURELONG_G125_M090_SPEC = "PR2026-12-L106-PURELONG-SMOOTH-G125-M090"
L106_PURELONG_MINDOF_G125_M090_SPEC = "PR2026-12-L106-PURELONG-MINDOF-G125-M090"
L106_PURELONG_G125_M090_FROZEN_CONFIG: dict[str, Any] = {
    "breadth_mode": "two_book_ramp",
    "breadth_ramp_bounds": [0.40, 0.60],
    "breadth_windows": [40, 50, 60],
    "btc_ramp_vol_multipliers": [1.0, 2.0, 3.0],
    "btc_ramp_vol_window": 60,
    "btc_ramp_windows": [75, 100, 125],
    "btc_relative_hurdles": [0.0, 0.01, 0.02, 0.03],
    "direction": "long_only",
    "dispersion_lookback": 252,
    "dispersion_mode": "smooth_grid",
    "dispersion_percentiles": [0.70, 0.75, 0.80],
    "dispersion_windows": [14, 21, 28],
    "fast_agree_mode": "fraction_scale",
    "fast_agree_windows": [14, 21, 28],
    "h5_leverage": 1.25,
    "long_buffer": 0.50,
    "max_hold_rank_cap": None,
    "max_total_gross": 1.25,
    "profit_lock_redistribution": None,
    "rebalance_days": 1,
    "rebalance_no_trade_band": 0.0,
    "require_positive_score": True,
    "short_buffer": 0.50,
    "short_scale": 0.0,
    "short_stop_loss_pct": None,
    "signal_windows": [10, 14, 21, 28, 42],
    "target_volatility": 0.80,
    "top3_mean_ratios": [0.80, 0.95, 1.10],
    "vol_window": 60,
    "weight_tolerance": 0.05,
}
L106_PURELONG_MINDOF_G125_M090_FROZEN_CONFIG: dict[str, Any] = {
    **L106_PURELONG_G125_M090_FROZEN_CONFIG,
    "breadth_mode": "unified_ramp",
    "dispersion_lookback": None,
    "dispersion_mode": "none",
    "dispersion_percentiles": [],
    "dispersion_windows": [],
}
L106_PURELONG_G125_M090_MANIFEST_TOP_LEVEL: dict[str, Any] = {
    "allow_incomplete_marks": False,
    "cost_bps": 20.0,
    "data_audit_required": True,
    "execution_price_model": "market_1h_open_floor",
    "execution_utc": "01:05",
    "fill_price_source": "bitget_market_1h_open",
    "funding_missing_policy": "error",
    "funding_source": "bitget-exact",
    "max_margin_utilization": 0.90,
    "max_total_gross": 1.25,
    "research_only": True,
    "short_scale": 0.0,
    "venue_leverage": 4.0,
}


@dataclass(frozen=True)
class LiveTrackProfile:
    """One frozen live track and its runtime risk budget."""

    spec: str
    frozen_config: dict[str, Any]
    manifest_top_level: dict[str, Any]
    venue_leverage: float
    max_margin_utilization: float
    signal_dir: Path
    state_prefix: str

    @property
    def name(self) -> str:
        return next(key for key, profile in LIVE_TRACK_PROFILES.items() if profile.spec == self.spec)

    @property
    def long_only(self) -> bool:
        return self.frozen_config.get("short_scale") == 0.0

    @property
    def live_dir(self) -> Path:
        return self.signal_dir.with_name(self.signal_dir.name + "_live")

    def canonical_receipts(self, state: Path, journal: Path) -> bool:
        return (
            state.resolve() == self.state_path("execution_state.json").resolve()
            and journal.resolve() == (self.live_dir / "journal.csv").resolve()
        )

    def state_path(self, suffix: str) -> Path:
        return Path("data") / f"{self.state_prefix}_{suffix}"


LIVE_TRACK_PROFILES: dict[str, LiveTrackProfile] = {
    "ls45-g125": LiveTrackProfile(
        spec=LS45_G125_SPEC,
        state_prefix="ls45_g125",
        signal_dir=Path("reports/ls45_live_g125"),
        frozen_config=LS45_G125_FROZEN_CONFIG,
        manifest_top_level=LS45_G125_MANIFEST_TOP_LEVEL,
        venue_leverage=2.0,
        max_margin_utilization=0.85,
    ),
    "ls104-g175-m090": LiveTrackProfile(
        spec=LS104_G175_M090_SPEC,
        state_prefix="ls45_g175",
        signal_dir=Path("reports/ls45_live_g175"),
        frozen_config=LS104_G175_M090_FROZEN_CONFIG,
        manifest_top_level=LS104_G175_M090_MANIFEST_TOP_LEVEL,
        venue_leverage=4.0,
        max_margin_utilization=0.90,
    ),
    "l106-purelong-g125-m090": LiveTrackProfile(
        spec=L106_PURELONG_G125_M090_SPEC,
        state_prefix="l106_g125",
        signal_dir=Path("reports/l106_live_g125"),
        frozen_config=L106_PURELONG_G125_M090_FROZEN_CONFIG,
        manifest_top_level=L106_PURELONG_G125_M090_MANIFEST_TOP_LEVEL,
        venue_leverage=4.0,
        max_margin_utilization=0.90,
    ),
}


def live_track_profile(name_or_spec: str) -> LiveTrackProfile:
    """Resolve a live track by profile name or exact frozen spec."""

    key = str(name_or_spec).strip()
    profile = LIVE_TRACK_PROFILES.get(key)
    if profile is not None:
        return profile
    for candidate in LIVE_TRACK_PROFILES.values():
        if candidate.spec == key:
            return candidate
    raise ValueError(f"unknown live track: {name_or_spec!r}")


def configured_live_profile(path: Path | None = None) -> LiveTrackProfile:
    """Use the same explicit override or repository pin as the daily wrappers."""

    name = os.environ.get("ATLAS20_TRACK_PROFILE")
    if name is None:
        config = path or Path(__file__).resolve().parents[3] / "config" / "track.env"
        try:
            entries = config.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError) as exc:
            raise ValueError(f"cannot read live track configuration {config}") from exc
        names = [
            value.strip().strip('"').strip("'")
            for key, sep, value in (entry.partition("=") for entry in entries)
            if sep and key.strip() == "ATLAS20_TRACK_PROFILE"
        ]
        if len(names) != 1:
            raise ValueError(f"expected exactly one ATLAS20_TRACK_PROFILE in {config}")
        name = names[0]
    profile = LIVE_TRACK_PROFILES.get(name.strip())
    if profile is None:
        raise ValueError(f"invalid ATLAS20_TRACK_PROFILE {name!r}")
    return profile


def frozen_event_quantities(raw: object) -> dict[str, float]:
    """Normalize an explicit quantity map. Only an empty object represents cash."""

    if not isinstance(raw, Mapping):
        raise ValueError("target_quantities must be an object")
    parsed: dict[str, float] = {}
    for symbol, value in raw.items():
        if not isinstance(symbol, str) or not symbol.strip() or symbol.upper() in parsed:
            raise ValueError(f"target_quantities has a missing or duplicate symbol {symbol!r}")
        if symbol != symbol.strip() or isinstance(value, bool):
            raise ValueError(f"invalid target_quantities entry for {symbol!r}")
        try:
            quantity = float(value)
        except (ValueError, TypeError, OverflowError) as exc:
            raise ValueError(f"invalid target_quantities for {symbol}") from exc
        if not math.isfinite(quantity) or quantity < 0:
            raise ValueError(f"invalid target_quantities for {symbol}")
        parsed[symbol.upper()] = quantity
    return parsed


def utc_timestamp(value: object) -> datetime | None:
    """The executor records absolute instants with a UTC offset."""

    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return stamp.astimezone(timezone.utc) if stamp.tzinfo else None
    except (ValueError, OverflowError):
        return None


def committed_report_issues(
    payload: Mapping[str, object], state: Mapping[str, object], expected_spec: str,
) -> list[str]:
    """Bind a report to its start and commit under the execution lock."""

    runs = state.get("runs")
    if not isinstance(runs, list) or not runs or not isinstance(runs[-1], Mapping):
        return ["report has no committed run"]
    last = runs[-1]
    key = str(state.get("last_key") or "")
    parts = key.split("|")
    if (
        len(parts) not in (3, 4) or not all(parts) or parts[0] != expected_spec
        or parts[1] != payload.get("signal_date") or last.get("key") != key
        or last.get("mode") != payload.get("mode") or last.get("status") != payload.get("status")
    ):
        return ["report identity differs from the last committed run"]
    started = utc_timestamp(payload.get("run_at_utc"))
    committed = utc_timestamp(state.get("last_run_at"))
    if (
        started is None or committed is None or started > committed
        or committed != utc_timestamp(last.get("ran_at"))
        or ("run_at_utc" in last and started != utc_timestamp(last["run_at_utc"]))
    ):
        return ["report run_at_utc or state commit time is invalid"]
    if len(runs) > 1:
        prior = runs[-2]
        previous = utc_timestamp(prior.get("ran_at")) if isinstance(prior, Mapping) else None
        if previous is None or previous >= started:
            return ["report run_at_utc does not follow the preceding run"]
    # Failed history reads leave the previous checkpoint intact on partial runs.
    if payload.get("status") == "ok" and started != utc_timestamp(state.get("stop_reconciliation_through")):
        return ["report run_at_utc differs from the reconciled snapshot"]
    return []


def active_event_run_issue(event: Mapping[str, object], runs: Sequence[object]) -> str | None:
    """Compare recorded anchors for this exact event, before any risk overlay.

    Some legacy runs recorded neither map, others only the quantities. Check
    each recorded field against the original event, never the preceding run.
    """

    # The ledger reader imports this module's clock and profile definitions.
    from atlas20.derivatives.live_targets import float_mapping_close

    identity = [event.get("track_spec"), event.get("signal_date"), event.get("targets_sha256")]
    try:
        original = None
        if "target_quantities" in event or event.get("track_spec") == L106_PURELONG_G125_M090_SPEC:
            original = frozen_event_quantities(event.get("target_quantities"))
        for index, row in enumerate(runs):
            if not isinstance(row, Mapping) or row.get("status") not in ("ok", "partial"):
                continue
            parts = str(row.get("key") or "").split("|")
            if len(parts) != 4 or parts[:3] != identity:
                continue
            if "target_quantities" in row:
                recorded = frozen_event_quantities(row["target_quantities"])
                if original is None or not float_mapping_close(original, recorded):
                    return f"active_event target_quantities differ from runs[{index}]"
            if "target_weights" in row:
                weights = event.get("target_weights")
                if not isinstance(weights, Mapping) or not float_mapping_close(weights, row["target_weights"]):
                    return f"active_event target_weights differ from runs[{index}]"
    except ValueError as exc:
        return f"execution state {exc}"
    return None


def execution_state_track_issue(
    state: Mapping[str, object],
    expected_spec: str,
    *,
    empty_issue: str | None = None,
) -> str | None:
    """Validate every persisted execution identity against one frozen track."""

    if not state:
        return empty_issue
    expected = str(expected_spec)

    def key_issue(raw_key: object, label: str) -> str | None:
        if not isinstance(raw_key, str) or not raw_key.strip():
            return f"{label} has no track key"
        parts = raw_key.split("|")
        stored_track = parts[0]
        if stored_track != expected:
            return (
                f"{label} belongs to another track: "
                f"stored={stored_track!r}, expected={expected!r}"
            )
        if len(parts) not in (3, 4) or any(not part or part != part.strip() for part in parts):
            return f"{label} is malformed: {raw_key!r}"
        for date_part in (parts[1], parts[-1]):
            try:
                date.fromisoformat(date_part)
            except ValueError:
                return f"{label} has an invalid date: {raw_key!r}"
        return None

    last_key = state.get("last_key")
    if not isinstance(last_key, str) or not last_key.strip():
        return "execution state is non-empty but last_key is missing"
    issue = key_issue(last_key, "execution state last_key")
    if issue is not None:
        return issue

    runs = state.get("runs")
    if not isinstance(runs, list):
        return "execution state runs must be an array"
    for index, row in enumerate(runs):
        label = f"execution state runs[{index}]"
        if not isinstance(row, Mapping):
            return f"{label} is not an object"
        issue = key_issue(row.get("key"), label)
        if issue is not None:
            return issue

    active_event = state.get("active_event")
    if active_event is not None:
        if not isinstance(active_event, Mapping):
            return "execution state active_event must be an object"
        event_track = active_event.get("track_spec")
        if not isinstance(event_track, str) or not event_track.strip():
            return "execution state active_event has no track identity"
        if event_track != expected:
            return (
                "execution state active_event belongs to another track: "
                f"stored={event_track!r}, expected={expected!r}"
            )
        if expected == L106_PURELONG_G125_M090_SPEC:
            # A partial application can still buy. Bind its original quantities to
            # the recorded event, independently of any later risk-cap reductions.
            parts = last_key.split("|")
            if active_event.get("signal_date") != parts[1] or (
                len(parts) == 4 and active_event.get("targets_sha256") != parts[2]
            ):
                return "execution state active_event identity differs from last_key"
            if runs and runs[-1].get("key") != last_key:
                return "execution state last_key differs from the last run"
        return active_event_run_issue(active_event, runs)
    return None


def as_utc(moment: datetime) -> datetime:
    """Return ``moment`` in UTC, treating a naive value as already UTC."""

    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def last_completed_utc_day(now: datetime) -> date:
    """The newest day whose UTC bar has closed."""

    return as_utc(now).date() - timedelta(days=1)


def execution_utc_text() -> str:
    """Return the canonical ``HH:MM`` execution clock used in manifests."""

    return LIVE_EXECUTION_UTC.strftime("%H:%M")


def live_execution_hint_for_signal(
    signal_date: date | datetime,
    *,
    scheduled_utc: time = DEFAULT_SCHEDULED_UTC,
) -> datetime:
    """The UTC timestamp the automated live executor aims at for a signal day.

    The frozen target ledger and live execution share the same T+1 09:05
    Beijing (01:05 UTC) clock.  The schedule remains injectable for legacy
    reproductions, but new LS45 artifacts must use the canonical default.
    """

    day = signal_date.date() if isinstance(signal_date, datetime) else signal_date
    return datetime.combine(day + timedelta(days=1), scheduled_utc, tzinfo=timezone.utc)


_MISSING = object()


def _config_value_equal(actual: object, expected: object) -> bool:
    """Compare frozen JSON config values without hiding numeric type drift."""

    if actual is None or expected is None:
        return actual is None and expected is None
    if isinstance(actual, bool) or isinstance(expected, bool):
        return actual is expected
    if isinstance(actual, (int, float)) and isinstance(expected, (int, float)):
        actual_number = float(actual)
        expected_number = float(expected)
        return (
            math.isfinite(actual_number)
            and math.isfinite(expected_number)
            and math.isclose(actual_number, expected_number, rel_tol=1e-12, abs_tol=1e-12)
        )
    if isinstance(actual, Mapping) and isinstance(expected, Mapping):
        if set(actual) != set(expected):
            return False
        return all(
            _config_value_equal(actual[key], expected[key]) for key in expected
        )
    if isinstance(actual, (list, tuple)) and isinstance(expected, (list, tuple)):
        return len(actual) == len(expected) and all(
            _config_value_equal(left, right) for left, right in zip(actual, expected)
        )
    return actual == expected


def manifest_spec_issues(
    manifest: Mapping[str, Any],
    *,
    expected_spec: str,
    expected_frozen_config: Mapping[str, Any],
    expected_top_level: Mapping[str, Any] | None = None,
) -> list[str]:
    """Return every manifest field that does not match the live specification.

    The target ledger and manifest are written by the research wrapper.  A
    live run must never infer that a file belongs to the current track merely
    because it sits at the expected path: a stale L125 manifest, a changed
    profit-lock horizon, or a different gross cap must fail closed.
    """

    issues: list[str] = []
    actual_spec = str(manifest.get("tracked_spec") or "")
    if actual_spec != expected_spec:
        issues.append(
            f"tracked_spec={actual_spec!r}, expected {expected_spec!r}"
        )

    actual_config = manifest.get("frozen_config")
    if not isinstance(actual_config, Mapping):
        issues.append("frozen_config is missing or is not an object")
    else:
        for key, expected in expected_frozen_config.items():
            actual = actual_config.get(key, _MISSING)
            if actual is _MISSING:
                issues.append(f"frozen_config.{key} is missing")
            elif not _config_value_equal(actual, expected):
                issues.append(
                    f"frozen_config.{key}={actual!r}, expected {expected!r}"
                )

    for key, expected in (expected_top_level or {}).items():
        actual = manifest.get(key, _MISSING)
        if actual is _MISSING:
            issues.append(f"{key} is missing")
        elif not _config_value_equal(actual, expected):
            issues.append(f"{key}={actual!r}, expected {expected!r}")
    return issues


def manifest_staleness_hours(manifest: dict[str, Any], now: datetime) -> float:
    """Current mark age from the manifest's timestamp, not its build-time value.

    A recorded build-time staleness cannot prove how old the mark is *now*, so
    a missing or malformed live timestamp is unknown rather than fresh.
    """

    last_mark = manifest.get("last_mark")
    if last_mark not in (None, ""):
        try:
            stamp = pd.Timestamp(last_mark)
            if stamp.tzinfo is None:
                stamp = stamp.tz_localize("UTC")
            else:
                stamp = stamp.tz_convert("UTC")
            age_seconds = float(
                (as_utc(now) - stamp.to_pydatetime()).total_seconds()
            )
            # A small negative value is clock skew; a materially future mark is
            # corrupt data and must not be accepted as zero age.
            if not math.isfinite(age_seconds) or age_seconds < -60.0:
                return float("inf")
            return float(max(0.0, age_seconds / 3600.0))
        except (TypeError, ValueError, OverflowError):
            return float("inf")
    return float("inf")


def file_sha256(path: Path) -> str:
    """Return the SHA-256 of a local artifact without loading it into memory."""

    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def manifest_targets_hash_issue(
    manifest: Mapping[str, Any],
    targets_file: Path,
    *,
    content: bytes | None = None,
) -> str | None:
    """Check that the target CSV is the exact file covered by its manifest.

    A killed process can leave a newly written ``oos_targets.csv`` beside an
    older manifest.  The executor must not interpret that mixed snapshot as a
    valid target book, so the manifest commits to the target bytes.
    """

    expected = str(manifest.get("targets_sha256") or "")
    if not expected:
        return None
    path = Path(targets_file)
    if not path.is_file():
        return f"targets file is missing: {path}"
    actual = (
        hashlib.sha256(content).hexdigest()
        if content is not None
        else file_sha256(path)
    )
    if actual != expected:
        return (
            f"targets_sha256 mismatch: manifest={expected}, actual={actual}; "
            "rebuild the selected track signal"
        )
    recorded_name = str(manifest.get("targets_file") or "")
    if recorded_name and Path(recorded_name).name != path.name:
        return (
            f"targets_file={path.name!r} does not match manifest "
            f"{recorded_name!r}"
        )
    return None


def panel_end_date(panel_path: Path) -> date | None:
    """Newest date in a processed panel, or ``None`` when it cannot be read."""

    path = Path(panel_path)
    if not path.is_file():
        return None
    try:
        frame = pd.read_csv(path, usecols=["date"])
    except (OSError, ValueError, pd.errors.ParserError, pd.errors.EmptyDataError):
        return None
    if frame.empty:
        return None
    dates = pd.to_datetime(frame["date"], utc=True, format="mixed", errors="coerce").dropna()
    if dates.empty:
        return None
    return cast(date, pd.Timestamp(dates.max()).date())


def panel_lags_last_completed_day(panel_path: Path, now: datetime) -> bool:
    """True unless the panel ends exactly at the last completed UTC day.

    A future date is not treated as "ahead of schedule": it is corrupt or
    timezone-shifted data and must be rebuilt/fail closed before any trade.
    """

    end = panel_end_date(panel_path)
    if end is None:
        return True
    return end != last_completed_utc_day(now)


def panel_completeness(panel_path: Path) -> tuple[bool, str]:
    """Whether the newest panel day is finished, with a human-readable reason.

    A panel can carry the correct date and still be unsafe to trade: CMC
    publishes rows asset by asset, and a day whose volume or market-cap
    coverage is still incomplete must not move the Top20 or size an order.
    """

    path = Path(panel_path)
    if not path.is_file():
        return False, f"panel is missing: {path}"
    try:
        frame = pd.read_csv(path, usecols=["date", "coin_id", "volume_usd", "market_cap"])
    except (OSError, ValueError, pd.errors.ParserError, pd.errors.EmptyDataError) as exc:
        return False, f"panel could not be read: {exc}"
    try:
        verdict = assess_last_day(frame, min_assets=LIVE_PANEL_MIN_ASSETS)
    except (KeyError, ValueError, TypeError) as exc:
        return False, f"panel completeness check failed: {exc}"
    return bool(verdict.complete), verdict.describe()


def run_day_already_done(
    state_path: Path,
    run_day: date,
    *,
    target_identity: str | None = None,
) -> bool:
    """True when the executor already recorded a successful run for ``run_day``.

    The executor keys idempotency on
    ``spec|signal_date|targets_sha256|run_day``.  A successful no-op against an
    older target book must not suppress a later catch-up after the book is
    rebuilt.  Legacy three-part keys have no target identity and therefore
    cannot prove that the currently pending book was executed.
    """

    path = Path(state_path)
    if not path.is_file():
        return False
    try:
        state: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(state, dict) or state.get("last_status") != "ok":
        return False
    parts = str(state.get("last_key") or "").split("|")
    if len(parts) < 3:
        return False
    if parts[-1] != run_day.isoformat():
        return False
    if target_identity is None:
        return True
    recorded_identity = parts[-2] if len(parts) >= 4 else ""
    return recorded_identity == str(target_identity)


def within_run_window(
    now: datetime,
    *,
    scheduled_utc: time = DEFAULT_SCHEDULED_UTC,
    catchup_hours: float = DEFAULT_CATCHUP_HOURS,
) -> tuple[bool, str]:
    """Reject a future fill only; elapsed hours do not make current data stale.

    ``catchup_hours`` remains for call compatibility, but is deliberately not
    a trading deadline. Idempotency and current-input checks decide late runs.
    """

    moment = as_utc(now)
    opens = datetime.combine(moment.date(), scheduled_utc, tzinfo=timezone.utc)
    if moment < opens:
        return False, f"before the {scheduled_utc:%H:%M} UTC fill window"
    if moment == opens:
        return True, "at the scheduled run time"
    return True, "after the scheduled run time"
