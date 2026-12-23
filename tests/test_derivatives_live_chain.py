"""Preflight gates that keep the daily live chain honest.

Two failure modes motivated these helpers:

* a shutdown or reboot in the middle of the 10:30 panel refresh leaves
  ``data/processed/panel_daily.csv`` a day behind while the Bitget mark tree
  keeps moving, so the executor's freshness guard fails closed and the day's
  rebalance is silently skipped (this happened on 2026-10-16);
* the machine may be off at the scheduled fire time, so the day's rebalance
  is never attempted at all.

The gates answer "is the panel current?" and "should the chain run at all
right now?" so the wrapper can self-heal the first and catch up the second.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
import json
from pathlib import Path

import pandas as pd
import pytest

from atlas20.derivatives.live_chain import (
    DEFAULT_CATCHUP_HOURS,
    DEFAULT_SCHEDULED_UTC,
    LIVE_EXECUTION_UTC,
    L106_PURELONG_G125_M090_SPEC,
    execution_state_track_issue,
    execution_utc_text,
    last_completed_utc_day,
    live_execution_hint_for_signal,
    manifest_spec_issues,
    manifest_staleness_hours,
    panel_end_date,
    panel_lags_last_completed_day,
    run_day_already_done,
    within_run_window,
)

NOW = datetime(2026, 10, 16, 3, 5, tzinfo=timezone.utc)


@pytest.mark.parametrize('status', ['partial', 'ok'])
def test_l106_frozen_quantities_cannot_be_replaced_during_maintenance(status) -> None:
    spec = L106_PURELONG_G125_M090_SPEC
    key = f'{spec}|2026-12-20|book|2026-12-21'
    event = {
        'track_spec': spec, 'signal_date': '2026-12-20', 'targets_sha256': 'book',
        'target_quantities': {'BTCUSDT': .1}, 'target_weights': {'bitcoin': .5},
        'position_status': status,
    }
    row = {'key': key, 'status': status, 'target_quantities': {'BTCUSDT': .1}}
    state = {'last_key': key, 'active_event': event, 'runs': [row]}
    assert execution_state_track_issue(state, spec) is None
    event['risk_overlay'] = {'reason': 'risk_cap_scaled', 'target_quantities': {'BTCUSDT': .05}}
    assert execution_state_track_issue(state, spec) is None
    event['target_quantities'] = {'BTCUSDT': .2}
    assert 'target_quantities' in str(execution_state_track_issue(state, spec))
    event['target_quantities'] = {'BTCUSDT': .1}
    row['target_quantities'] = {'BTCUSDT': .1, 'btcusdt': .1}
    assert 'target_quantities' in str(execution_state_track_issue(state, spec))


def test_l106_empty_book_has_an_explicit_anchor_and_respects_legacy_rows() -> None:
    spec = L106_PURELONG_G125_M090_SPEC
    key = f'{spec}|2026-12-20|book|2026-12-21'
    event = {'track_spec': spec, 'signal_date': '2026-12-20', 'targets_sha256': 'book',
             'target_weights': {}, 'target_quantities': {}}
    state = {'last_key': key, 'active_event': event,
             'runs': [{'key': key, 'status': 'ok'}, {'key': key, 'status': 'ok', 'target_quantities': {}}]}
    assert execution_state_track_issue(state, spec) is None
    del event['target_quantities']
    assert execution_state_track_issue(state, spec)


def _write_panel(path: Path, days: list[str]) -> Path:
    pd.DataFrame(
        {"date": days, "coin_id": [f"coin-{index}" for index in range(len(days))]}
    ).to_csv(path, index=False)
    return path


def _write_state(path: Path, key: str, status: str) -> Path:
    path.write_text(json.dumps({"last_key": key, "last_status": status}), encoding="utf-8")
    return path


def test_last_completed_utc_day_is_yesterday() -> None:
    assert last_completed_utc_day(NOW) == date(2026, 10, 15)


def test_last_completed_utc_day_ignores_a_still_forming_bar() -> None:
    # 2026-10-15 23:00 UTC: the 10-15 bar has not closed yet, so the newest
    # day a signal may use is 10-14.
    assert last_completed_utc_day(datetime(2026, 10, 15, 23, 0, tzinfo=timezone.utc)) == date(
        2026, 10, 14
    )


def test_panel_end_date_reads_the_newest_row(tmp_path: Path) -> None:
    panel = _write_panel(tmp_path / "panel_daily.csv", ["2026-10-13", "2026-10-15", "2026-10-14"])
    assert panel_end_date(panel) == date(2026, 10, 15)


def test_panel_end_date_is_none_when_the_panel_is_missing(tmp_path: Path) -> None:
    assert panel_end_date(tmp_path / "absent.csv") is None


def test_panel_that_stops_at_the_previous_day_lags(tmp_path: Path) -> None:
    panel = _write_panel(tmp_path / "panel_daily.csv", ["2026-10-13", "2026-10-14"])
    assert panel_lags_last_completed_day(panel, NOW) is True


def test_panel_that_carries_the_last_completed_day_is_current(tmp_path: Path) -> None:
    panel = _write_panel(tmp_path / "panel_daily.csv", ["2026-10-14", "2026-10-15"])
    assert panel_lags_last_completed_day(panel, NOW) is False


def test_panel_ahead_of_the_last_completed_day_is_treated_as_stale(tmp_path: Path) -> None:
    panel = _write_panel(tmp_path / "panel_daily.csv", ["2026-10-15", "2026-10-16"])

    assert panel_lags_last_completed_day(panel, NOW) is True


def test_missing_panel_counts_as_lagging(tmp_path: Path) -> None:
    assert panel_lags_last_completed_day(tmp_path / "absent.csv", NOW) is True


def test_run_day_already_done_matches_the_executor_state_key(tmp_path: Path) -> None:
    state = _write_state(
        tmp_path / "state.json",
        "PR2026-10-D-L125-V2|2026-10-14|2026-10-16",
        "ok",
    )
    assert run_day_already_done(state, date(2026, 10, 16)) is True
    assert run_day_already_done(state, date(2026, 10, 17)) is False


def test_run_day_already_done_is_false_after_a_failed_run(tmp_path: Path) -> None:
    state = _write_state(
        tmp_path / "state.json",
        "PR2026-10-D-L125-V2|2026-10-14|2026-10-16",
        "failed",
    )
    assert run_day_already_done(state, date(2026, 10, 16)) is False


def test_run_day_already_done_is_false_without_a_state_file(tmp_path: Path) -> None:
    assert run_day_already_done(tmp_path / "absent.json", date(2026, 10, 16)) is False


def test_run_day_already_done_ignores_a_key_without_a_run_day(tmp_path: Path) -> None:
    state = _write_state(tmp_path / "state.json", "PR2026-10-D-L125-V2|2026-10-14", "ok")
    assert run_day_already_done(state, date(2026, 10, 16)) is False


def test_run_day_already_done_requires_the_same_target_identity(tmp_path: Path) -> None:
    state = _write_state(
        tmp_path / "state.json",
        "spec|2026-10-14|target-a|2026-10-16",
        "ok",
    )

    assert (
        run_day_already_done(
            state,
            date(2026, 10, 16),
            target_identity="target-a",
        )
        is True
    )
    assert (
        run_day_already_done(
            state,
            date(2026, 10, 16),
            target_identity="target-b",
        )
        is False
    )


def test_legacy_success_without_target_identity_cannot_block_a_new_book(
    tmp_path: Path,
) -> None:
    state = _write_state(
        tmp_path / "state.json",
        "spec|2026-10-14|2026-10-16",
        "ok",
    )

    assert (
        run_day_already_done(
            state,
            date(2026, 10, 16),
            target_identity="target-b",
        )
        is False
    )


def test_preflight_uses_the_ls45_execution_state() -> None:
    from scripts import live_chain_preflight

    assert live_chain_preflight.DEFAULT_STATE_FILE.name == "ls45_g125_execution_state.json"


def test_manifest_staleness_recomputes_from_last_mark() -> None:
    manifest = {
        "last_mark": "2026-11-13 14:00:00+00:00",
        "staleness_hours": 2.4,
    }

    hours = manifest_staleness_hours(
        manifest,
        datetime(2026, 11, 14, 0, 0, tzinfo=timezone.utc),
    )

    assert hours == pytest.approx(10.0)


def test_manifest_staleness_fails_closed_on_an_invalid_last_mark() -> None:
    hours = manifest_staleness_hours(
        {"last_mark": "not-a-timestamp", "staleness_hours": 1.0},
        datetime(2026, 11, 14, 0, 0, tzinfo=timezone.utc),
    )

    assert hours == float("inf")


def test_manifest_staleness_rejects_a_future_mark() -> None:
    now = datetime(2026, 11, 14, 0, 0, tzinfo=timezone.utc)

    hours = manifest_staleness_hours(
        {"last_mark": "2026-11-14 01:00:00+00:00"},
        now,
    )

    assert hours == float("inf")


def test_manifest_spec_issues_accepts_the_frozen_ls45_contract() -> None:
    manifest = {
        "tracked_spec": "PR2026-11-LS45-H5-LS23-PROFITLOCK-STRONGER21",
        "max_total_gross": 1.25,
        "cost_bps": 20.0,
        "funding_source": "bitget-exact",
        "research_only": True,
        "frozen_config": {
            "h5_leverage": 1.25,
            "max_total_gross": 1.25,
            "long_buffer": 0.50,
            "short_buffer": 0.50,
            "short_stop_loss_pct": 0.20,
            "rebalance_no_trade_band": 0.0,
            "profit_lock_redistribution": {
                "lookback_days": 21,
                "threshold": 1.0,
                "scale": 0.5,
                "max_asset_weight": 0.6,
                "recipient_confirmation_days": 21,
            },
        },
    }

    issues = manifest_spec_issues(
        manifest,
        expected_spec="PR2026-11-LS45-H5-LS23-PROFITLOCK-STRONGER21",
        expected_frozen_config=manifest["frozen_config"],
        expected_top_level={
            "max_total_gross": 1.25,
            "cost_bps": 20.0,
            "funding_source": "bitget-exact",
            "research_only": True,
        },
    )

    assert issues == []


def test_manifest_spec_issues_rejects_a_changed_profit_lock_horizon() -> None:
    manifest = {
        "tracked_spec": "PR2026-11-LS45-H5-LS23-PROFITLOCK-STRONGER21",
        "frozen_config": {
            "profit_lock_redistribution": {
                "lookback_days": 7,
                "threshold": 1.0,
                "scale": 0.5,
                "max_asset_weight": 0.6,
                "recipient_confirmation_days": 7,
            }
        },
    }

    issues = manifest_spec_issues(
        manifest,
        expected_spec="PR2026-11-LS45-H5-LS23-PROFITLOCK-STRONGER21",
        expected_frozen_config={
            "profit_lock_redistribution": {
                "lookback_days": 21,
                "threshold": 1.0,
                "scale": 0.5,
                "max_asset_weight": 0.6,
                "recipient_confirmation_days": 21,
            }
        },
    )

    assert any("profit_lock_redistribution" in issue for issue in issues)


def test_manifest_spec_issues_rejects_a_different_spec() -> None:
    issues = manifest_spec_issues(
        {"tracked_spec": "PR2026-10-D-L125-V2", "frozen_config": {}},
        expected_spec="PR2026-11-LS45-H5-LS23-PROFITLOCK-STRONGER21",
        expected_frozen_config={},
    )

    assert any("tracked_spec" in issue for issue in issues)


def test_manifest_staleness_fails_closed_without_a_live_mark_timestamp() -> None:
    now = datetime(2026, 11, 14, 0, 0, tzinfo=timezone.utc)

    assert manifest_staleness_hours({}, now) == float("inf")
    assert manifest_staleness_hours({"staleness_hours": "not-a-number"}, now) == float("inf")


def test_window_opens_at_the_fill_time() -> None:
    before = datetime(2026, 10, 16, 1, 4, tzinfo=timezone.utc)
    ok, reason = within_run_window(before)
    assert ok is False
    assert "before" in reason

    ok, _ = within_run_window(datetime(2026, 10, 16, 1, 5, tzinfo=timezone.utc))
    assert ok is True


def test_live_execution_hint_uses_the_ls45_schedule() -> None:
    hint = live_execution_hint_for_signal(datetime(2026, 10, 16, 0, 0, tzinfo=timezone.utc))

    assert hint == datetime(2026, 10, 17, 1, 5, tzinfo=timezone.utc)


def test_live_execution_clock_is_the_single_0105_utc_contract() -> None:
    assert LIVE_EXECUTION_UTC == time(1, 5)
    assert DEFAULT_SCHEDULED_UTC == LIVE_EXECUTION_UTC
    assert execution_utc_text() == "01:05"


def test_window_does_not_close_after_the_short_operational_grace() -> None:
    opened = datetime(2026, 10, 16, 1, 5, tzinfo=timezone.utc)
    inside = opened + timedelta(hours=DEFAULT_CATCHUP_HOURS - 0.01)
    assert within_run_window(inside)[0] is True

    outside = opened + timedelta(hours=DEFAULT_CATCHUP_HOURS + 0.01)
    ok, reason = within_run_window(outside)
    assert ok is True
    assert "after" in reason


def test_window_honours_a_shifted_schedule() -> None:
    moment = datetime(2026, 10, 16, 3, 10, tzinfo=timezone.utc)
    assert within_run_window(moment, scheduled_utc=time(4, 0))[0] is False
    assert within_run_window(moment, scheduled_utc=time(3, 0))[0] is True


@pytest.mark.parametrize(
    ("hour", "minute"),
    [(DEFAULT_SCHEDULED_UTC.hour, DEFAULT_SCHEDULED_UTC.minute)],
)
def test_default_schedule_matches_the_launchd_job(hour: int, minute: int) -> None:
    # ops/com.atlas20.derivatives-execute.plist fires at 09:05 Beijing = 01:05
    # UTC; the gate must not open before the LS45 execution window.
    assert (hour, minute) == (1, 5)


def test_manifest_target_hash_detects_a_partial_target_rewrite(tmp_path: Path) -> None:
    from atlas20.derivatives.live_chain import (
        file_sha256,
        manifest_targets_hash_issue,
    )

    targets = tmp_path / "oos_targets.csv"
    targets.write_text("asset,target_weight\nnear,0.25\n", encoding="utf-8")
    manifest = {
        "targets_file": targets.name,
        "targets_sha256": file_sha256(targets),
    }

    assert manifest_targets_hash_issue(manifest, targets) is None

    targets.write_text("asset,target_weight\nnear,0.25\nzcash,0.25\n", encoding="utf-8")

    issue = manifest_targets_hash_issue(manifest, targets)
    assert issue is not None
    assert "targets_sha256" in issue


def test_manifest_target_hash_can_validate_one_in_memory_snapshot(tmp_path: Path) -> None:
    import hashlib

    from atlas20.derivatives.live_chain import manifest_targets_hash_issue

    targets = tmp_path / "oos_targets.csv"
    snapshot = b"asset,target_weight\nnear,0.25\n"
    targets.write_bytes(b"asset,target_weight\nnear,-0.25\n")
    manifest = {
        "targets_file": targets.name,
        "targets_sha256": hashlib.sha256(snapshot).hexdigest(),
    }

    assert manifest_targets_hash_issue(manifest, targets, content=snapshot) is None


def test_ls104_profile_pins_aggressive_sizing_and_margin_budget() -> None:
    from atlas20.derivatives.live_chain import (
        LS104_G175_M090_FROZEN_CONFIG,
        LS104_G175_M090_MANIFEST_TOP_LEVEL,
        LS104_G175_M090_SPEC,
        LIVE_TRACK_PROFILES,
    )

    profile = LIVE_TRACK_PROFILES["ls104-g175-m090"]
    assert profile.spec == LS104_G175_M090_SPEC
    assert profile.venue_leverage == 4.0
    assert profile.max_margin_utilization == 0.90
    assert profile.frozen_config == LS104_G175_M090_FROZEN_CONFIG
    assert profile.manifest_top_level == LS104_G175_M090_MANIFEST_TOP_LEVEL
    assert profile.frozen_config["h5_leverage"] == 1.25
    assert profile.frozen_config["bear_per_asset_weight"] == 0.125
    assert profile.frozen_config["exit_per_asset_weight"] == 0.05
    assert profile.frozen_config["max_total_gross"] == 1.75
    assert profile.frozen_config["long_buffer"] == 0.50
    assert profile.frozen_config["short_buffer"] == 0.50
    assert profile.frozen_config["short_stop_loss_pct"] == 0.20
    assert profile.manifest_top_level["max_total_gross"] == 1.75
    assert profile.manifest_top_level["venue_leverage"] == 4.0
    assert profile.manifest_top_level["max_margin_utilization"] == 0.90


def test_ls45_profile_remains_the_default_without_aggressive_overrides() -> None:
    from atlas20.derivatives.live_chain import (
        LS45_G125_FROZEN_CONFIG,
        LS45_G125_SPEC,
        LIVE_TRACK_PROFILES,
    )

    profile = LIVE_TRACK_PROFILES["ls45-g125"]
    assert profile.spec == LS45_G125_SPEC
    assert profile.venue_leverage == 2.0
    assert profile.max_margin_utilization == 0.85
    assert profile.frozen_config == LS45_G125_FROZEN_CONFIG
    assert profile.frozen_config["max_total_gross"] == 1.25
    assert profile.frozen_config["bear_per_asset_weight"] == 0.0625
    assert profile.frozen_config["exit_per_asset_weight"] == 0.025


def test_live_track_profile_lookup_accepts_name_or_spec() -> None:
    from atlas20.derivatives.live_chain import (
        LS104_G175_M090_SPEC,
        live_track_profile,
    )

    by_name = live_track_profile("ls104-g175-m090")
    by_spec = live_track_profile(LS104_G175_M090_SPEC)
    assert by_name == by_spec
    with pytest.raises(ValueError, match="unknown live track"):
        live_track_profile("not-a-track")


def test_manifest_staleness_rejects_nat() -> None:
    now = datetime(2026, 12, 22, 1, 5, tzinfo=timezone.utc)
    assert manifest_staleness_hours({"last_mark": "NaT"}, now) == float("inf")
