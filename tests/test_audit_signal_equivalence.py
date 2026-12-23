from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from atlas20.derivatives.live_chain import LIVE_TRACK_PROFILES
from scripts.audit_signal_equivalence import (
    _compare_target_ledgers,
    _execution_state_restatement_issues,
    _latest_action_execution_issues,
    _manifest_readiness_pin,
    _manifest_execution_model_issues,
)


def _ledger(weight: float = -0.25) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "signal_date": "2026-11-06 00:00:00+00:00",
                "execution_hint": "2026-11-07 03:00:00+00:00",
                "asset": "ethereum",
                "side": "short",
                "target_weight": weight,
                "change_weight": weight,
                "action": "OPEN",
            }
        ]
    )


def test_manifest_execution_model_requires_market_fills() -> None:
    manifest = {
        "live_parity": True,
        "execution_price_model": "market_1h_open_floor",
        "fill_price_source": "bitget_market_1h_open",
        "fill_downgrade_count": 0,
        "market_fill_fingerprint": "sha256:" + "a" * 64,
    }

    assert _manifest_execution_model_issues(manifest) == []

    manifest["fill_price_source"] = "bitget_mark_1h_open"
    manifest["execution_price_model"] = "mark_1h_open_floor"
    issues = _manifest_execution_model_issues(manifest)

    assert any("fill_price_source" in issue for issue in issues)
    assert any("execution_price_model" in issue for issue in issues)


@pytest.mark.parametrize("track", list(LIVE_TRACK_PROFILES))
def test_execution_model_uses_the_selected_profile_and_its_fingerprint(track: str) -> None:
    profile = LIVE_TRACK_PROFILES[track]
    mark = track == "ls45-g125"
    fingerprint = "warmup_data_fingerprint" if mark else "market_fill_fingerprint"
    manifest = {
        **profile.manifest_top_level, "tracked_spec": profile.spec, "live_parity": True,
        fingerprint: "sha256:" + "b" * 64, "fill_downgrade_count": 0, "stop_event_count": 0,
    }

    def issues(**overrides: object) -> list[str]:
        return _manifest_execution_model_issues({**manifest, **overrides}, profile=profile)

    assert issues() == []
    for bad in (None, "", "sha256:", "sha256:bad", "sha256:" + "z" * 64):
        assert any(fingerprint in issue for issue in issues(**{fingerprint: bad}))
    if mark:
        assert issues(fill_price_source="bitget_mark_1h_open") == []
        assert issues(fill_price_source="bitget_market_1h_open")
        assert issues(execution_price_model="market_1h_open_floor")
        assert issues(execution_price_model="mark_1h_open_ceil")
    else:
        assert issues(fill_price_source=None)
        assert issues(fill_price_source="bitget_mark_1h_open")
        assert issues(execution_price_model="mark_1h_open_floor")
        assert issues(execution_price_model="market_1h_open_ceil")
    assert issues(live_parity=False)
    assert issues(fill_downgrade_count=1)
    assert issues(stop_event_count=-1)
    assert issues(stop_event_count=1, stop_fill_model=None)
    invalid_counts: tuple[object, ...] = (False, None, [], {}, "", 0.5)
    for invalid_count in invalid_counts:
        assert issues(fill_downgrade_count=invalid_count)
        assert issues(stop_event_count=invalid_count)


def test_signal_equivalence_accepts_an_identical_signed_ledger() -> None:
    result = _compare_target_ledgers(_ledger(), _ledger())

    assert result["passed"] is True
    assert result["differing_rows"] == 0
    assert result["events_only_in_frozen"] == []
    assert result["events_only_in_replay"] == []


def test_signal_equivalence_rejects_a_changed_short_weight() -> None:
    result = _compare_target_ledgers(_ledger(), _ledger(-0.20))

    assert result["passed"] is False
    assert result["differing_rows"] == 1
    differences = result["differences"]
    assert isinstance(differences, list)
    assert differences[0]["asset"] == "ethereum"
    assert differences[0]["max_weight_delta"] == pytest.approx(0.05)


def test_signal_equivalence_rejects_a_non_finite_frozen_weight() -> None:
    frozen = _ledger()
    frozen.loc[0, "target_weight"] = float("nan")

    with pytest.raises(ValueError, match="non-finite target_weight"):
        _compare_target_ledgers(frozen, _ledger(-0.20))


def test_latest_signal_actions_must_reach_the_replay_trade_ledger() -> None:
    targets = _ledger()
    trades = pd.DataFrame(
        [
            {
                "timestamp": "2026-11-07 02:00:00+00:00",
                "asset": "ethereum",
                "side": "short",
                "action": "open",
            }
        ]
    )
    positions = pd.DataFrame(
        [
            {
                "timestamp": "2026-11-07 02:00:00+00:00",
                "asset": "ethereum",
                "side": "short",
            }
        ]
    )

    assert _latest_action_execution_issues(targets, trades, positions=positions) == []

    missing = _latest_action_execution_issues(
        targets,
        pd.DataFrame(columns=["timestamp", "asset", "side", "action"]),
        positions=pd.DataFrame(),
    )

    assert missing
    assert "ethereum" in missing[0]


def test_latest_close_rejects_a_non_position_trade_side() -> None:
    targets = _ledger()
    targets.loc[0, "execution_hint"] = "2026-11-07 01:05:00+00:00"
    targets.loc[0, "side"] = "flat"
    targets.loc[0, "target_weight"] = 0.0
    targets.loc[0, "change_weight"] = 0.25
    targets.loc[0, "action"] = "CLOSE"
    trades = pd.DataFrame(
        [
            {
                "timestamp": "2026-11-07 01:00:00+00:00",
                "asset": "ethereum",
                "side": "flat",
                "action": "close",
            }
        ]
    )

    issues = _latest_action_execution_issues(
        targets,
        trades,
        positions=pd.DataFrame(),
    )

    assert issues
    assert "not a position side" in issues[0]


def test_latest_close_accepts_the_actual_exit_side() -> None:
    targets = _ledger()
    targets.loc[0, "execution_hint"] = "2026-11-07 01:05:00+00:00"
    targets.loc[0, "side"] = "flat"
    targets.loc[0, "target_weight"] = 0.0
    targets.loc[0, "change_weight"] = 0.25
    targets.loc[0, "action"] = "CLOSE"
    trades = pd.DataFrame(
        [
            {
                "timestamp": "2026-11-07 01:00:00+00:00",
                "asset": "ethereum",
                "side": "long",
                "action": "close",
            }
        ]
    )

    assert _latest_action_execution_issues(
        targets,
        trades,
        positions=pd.DataFrame(),
    ) == []


def test_latest_signal_action_can_be_an_explicit_venue_minimum_skip() -> None:
    targets = _ledger()
    skips = pd.DataFrame(
        [
            {
                "timestamp": "2026-11-07 02:00:00+00:00",
                "asset": "ethereum",
                "action": "open",
                "reason": "below_venue_minimum",
            }
        ]
    )

    assert (
        _latest_action_execution_issues(
            targets,
            pd.DataFrame(columns=["timestamp", "asset", "side", "action"]),
            positions=pd.DataFrame(),
            order_skips=skips,
        )
        == []
    )


def test_latest_action_execution_matches_the_0100_floor_bar() -> None:
    targets = _ledger()
    targets.loc[0, "execution_hint"] = "2026-11-07 01:05:00+00:00"
    trades = pd.DataFrame(
        [
            {
                "timestamp": "2026-11-07 01:00:00+00:00",
                "asset": "ethereum",
                "side": "short",
                "action": "open",
            }
        ]
    )
    positions = pd.DataFrame(
        [
            {
                "timestamp": "2026-11-07 01:00:00+00:00",
                "asset": "ethereum",
                "side": "short",
            }
        ]
    )

    assert _latest_action_execution_issues(targets, trades, positions) == []


def test_latest_action_execution_rejects_a_previous_hour_trade() -> None:
    targets = _ledger()
    targets.loc[0, "execution_hint"] = "2026-11-07 01:05:00+00:00"
    trades = pd.DataFrame(
        [
            {
                "timestamp": "2026-11-07 00:00:00+00:00",
                "asset": "ethereum",
                "side": "short",
                "action": "open",
            }
        ]
    )
    positions = pd.DataFrame(
        [
            {
                "timestamp": "2026-11-07 00:00:00+00:00",
                "asset": "ethereum",
                "side": "short",
            }
        ]
    )

    issues = _latest_action_execution_issues(targets, trades, positions)

    assert issues
    assert "no replay trade" in issues[0]


def test_latest_provisional_close_accepts_the_previous_hour_fill_bar() -> None:
    """The final T+1 close may use the last published provisional bar."""

    targets = _ledger()
    targets.loc[0, "execution_hint"] = "2026-11-07 01:05:00+00:00"
    targets.loc[0, "side"] = "flat"
    targets.loc[0, "target_weight"] = 0.0
    targets.loc[0, "change_weight"] = 0.25
    targets.loc[0, "action"] = "CLOSE"
    trades = pd.DataFrame(
        [
            {
                "timestamp": "2026-11-07 00:00:00+00:00",
                "asset": "ethereum",
                "side": "short",
                "action": "close",
            }
        ]
    )

    assert _latest_action_execution_issues(
        targets,
        trades,
        positions=pd.DataFrame(),
    )
    assert (
        _latest_action_execution_issues(
            targets,
            trades,
            positions=pd.DataFrame(),
            allow_provisional_final=True,
        )
        == []
    )


def test_latest_action_execution_rejects_a_later_trade() -> None:
    targets = _ledger()
    targets.loc[0, "execution_hint"] = "2026-11-07 01:05:00+00:00"
    trades = pd.DataFrame(
        [
            {
                "timestamp": "2026-11-07 02:00:00+00:00",
                "asset": "ethereum",
                "side": "short",
                "action": "open",
            }
        ]
    )
    positions = pd.DataFrame(
        [
            {
                "timestamp": "2026-11-07 02:00:00+00:00",
                "asset": "ethereum",
                "side": "short",
            }
        ]
    )

    issues = _latest_action_execution_issues(targets, trades, positions)

    assert issues
    assert "no replay trade" in issues[0]


def test_signal_replay_uses_the_archived_ready_universe_from_the_manifest(
    tmp_path: Path,
) -> None:
    ready = tmp_path / "reports" / "top50_data_readiness" / "ready" / "2026-11-13.json"
    ready.parent.mkdir(parents=True)
    ready.write_text("{}", encoding="utf-8")
    manifest = {
        "executable_universe": {
            "source": "reports/top50_data_readiness/latest_ready.json",
            "fingerprint": "sha256:" + "a" * 64,
            "as_of": "2026-11-13",
        }
    }

    path, fingerprint = _manifest_readiness_pin(
        manifest,
        end_date="2026-11-13",
        project_root=tmp_path,
    )

    assert path == ready
    assert fingerprint == "sha256:" + "a" * 64


def test_ls104_signal_replay_requires_a_pinned_ready_universe() -> None:
    with pytest.raises(ValueError, match="executable_universe"):
        _manifest_readiness_pin({}, end_date="2026-11-13", project_root=".")


def _state_with_runs(*keys: str) -> dict[str, object]:
    return {
        "last_status": "ok",
        "runs": [{"key": key, "status": "ok"} for key in keys],
    }


def test_signal_equivalence_rejects_an_unregistered_restated_event() -> None:
    """The signal audit must catch a restated event the live audit would catch.

    Ledger equality only proves the checked-in book is reproducible from today's
    inputs.  It cannot prove the book is the same one that was executed.  A
    signal date that already carries two successful target identities in the
    execution state must fail here too, otherwise the signal node reports green
    while the live audit has a hard failure.
    """
    spec = "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090"
    state = _state_with_runs(
        f"{spec}|2026-11-27|old-hash|2026-11-28",
        f"{spec}|2026-11-27|new-hash|2026-11-29",
    )

    issues, notes = _execution_state_restatement_issues(state, spec, None)

    assert any("2026-11-27" in issue for issue in issues)
    assert notes == []


def test_signal_equivalence_accepts_a_registered_restatement() -> None:
    """A reasoned, hash-bound registration downgrades the note, not the check."""
    spec = "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090"
    state = _state_with_runs(
        f"{spec}|2026-11-27|old-hash|2026-11-28",
        f"{spec}|2026-11-27|new-hash|2026-11-29",
    )
    registry = {
        "restatements": [
            {
                "signal_date": "2026-11-27",
                "superseded_targets_sha256": "old-hash",
                "authoritative_targets_sha256": "new-hash",
                "reason": "known historical restatement",
            }
        ]
    }

    issues, notes = _execution_state_restatement_issues(state, spec, registry)

    assert issues == []
    assert len(notes) == 1


def test_signal_equivalence_accepts_a_single_identity_per_date() -> None:
    """The ordinary append-only history must stay clean."""
    spec = "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090"
    state = _state_with_runs(
        f"{spec}|2026-11-13|hash-a|2026-11-14",
        f"{spec}|2026-11-20|hash-b|2026-11-21",
        f"{spec}|2026-11-27|hash-c|2026-11-28",
    )

    issues, notes = _execution_state_restatement_issues(state, spec, None)

    assert issues == []
    assert notes == []


def test_signal_equivalence_ignores_other_tracks_and_bad_keys() -> None:
    """Cross-track and malformed keys must not create false restatements."""
    spec = "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090"
    state = _state_with_runs(
        "PR2026-11-LS45-H5-LS23-PROFITLOCK-STRONGER21|2026-11-27|a|2026-11-28",
        "PR2026-11-LS45-H5-LS23-PROFITLOCK-STRONGER21|2026-11-27|b|2026-11-29",
        "not-a-four-part-key",
    )

    issues, notes = _execution_state_restatement_issues(state, spec, None)

    assert issues == []
    assert notes == []


def test_signal_equivalence_rejects_duplicate_signal_asset_rows() -> None:
    ledger = _ledger()
    with pytest.raises(ValueError, match="duplicate"):
        _compare_target_ledgers(pd.concat([ledger, ledger]), ledger)


def test_latest_decrease_matches_a_partial_reduce_without_a_new_position_entry() -> None:
    frozen = _ledger()
    frozen.loc[0, "action"] = "DECREASE"
    frozen.loc[0, "change_weight"] = 0.125
    trades = pd.DataFrame([{"timestamp": "2026-11-07 03:00:00+00:00", "asset": "ethereum",
                           "side": "short", "action": "reduce"}])
    assert _latest_action_execution_issues(frozen, trades, pd.DataFrame()) == []


def test_replay_can_defer_only_the_known_unpublished_final_signal() -> None:
    earlier = _ledger()
    final = _ledger()
    final.loc[0, "signal_date"] = "2026-11-07 00:00:00+00:00"
    final.loc[0, "execution_hint"] = "2026-11-08 01:05:00+00:00"
    both = pd.concat([earlier, final], ignore_index=True)
    empty = pd.DataFrame()
    assert _latest_action_execution_issues(final, empty, empty, deferred_signal_date="2026-11-07") == []
    issues = _latest_action_execution_issues(both, empty, empty, deferred_signal_date="2026-11-07")
    assert any("2026-11-07 03:00" in issue for issue in issues)


def test_mark_only_rollback_does_not_claim_market_parity() -> None:
    profile = LIVE_TRACK_PROFILES["ls45-g125"]
    manifest = {
        "execution_price_model": "mark_1h_open_floor",
        "fill_price_source": "bitget_mark_1h_open",
        "warmup_data_fingerprint": "sha256:" + "a" * 64,
        "live_parity": True,
    }
    assert not _manifest_execution_model_issues(manifest, profile=profile)
    assert _manifest_execution_model_issues(manifest)
    manifest["fill_price_source"] = "bitget_market_1h_open"
    assert _manifest_execution_model_issues(manifest, profile=profile)
