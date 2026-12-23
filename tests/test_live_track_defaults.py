from pathlib import Path

from scripts import execute_live_plan, plan_live_execution, send_derivatives_signal
from scripts.run_h5_regime_short_router import LS45_CANDIDATE_ID


def test_live_defaults_are_pinned_to_ls45_g125() -> None:
    assert plan_live_execution.TRACKED_SPEC == LS45_CANDIDATE_ID
    assert send_derivatives_signal.TRACKED_SPEC == LS45_CANDIDATE_ID
    assert plan_live_execution.DEFAULT_TARGETS_FILE == Path(
        "reports/ls45_live_g125/oos_targets.csv"
    )
    assert execute_live_plan.DEFAULT_MANIFEST_FILE == Path(
        "reports/ls45_live_g125/manifest.json"
    )
    assert plan_live_execution.DEFAULT_SYMBOL_MAP == Path(
        "data/raw/bitget_derivatives/merged_oos_20261112/symbol_map.csv"
    )


def test_ls45_live_books_do_not_reuse_the_old_l125_ledger() -> None:
    assert "derivatives_track_oos_2026" not in str(execute_live_plan.DEFAULT_JOURNAL_FILE)
    assert "derivatives_track_oos_2026" not in str(execute_live_plan.DEFAULT_JSON_OUT)
    assert execute_live_plan.DEFAULT_STATE_FILE != Path(
        "data/derivatives_execution_state.json"
    )


def test_implicit_cli_uses_the_active_pure_long_configuration(monkeypatch) -> None:
    from atlas20.derivatives.live_chain import L106_PURELONG_G125_M090_SPEC
    from scripts import monitor_live_track

    monkeypatch.delenv("ATLAS20_TRACK_PROFILE", raising=False)
    execute = execute_live_plan.parse_args(["--live", "--require-isolated"])
    monitor = monitor_live_track.parse_args([])
    assert execute.spec == monitor.spec == L106_PURELONG_G125_M090_SPEC
    assert execute.short_stop_loss_pct is None
    assert execute.require_prepared and execute.leverage == 4
    assert execute.targets_file == monitor.targets_file == Path("reports/l106_live_g125/oos_targets.csv")
    assert execute.journal_file == monitor.journal_file == Path("reports/l106_live_g125_live/journal.csv")
    assert execute.kill_switch == Path("data/l106_g125_execution.KILL")


def test_configured_profile_does_not_guess_at_missing_or_ambiguous_config(monkeypatch, tmp_path):
    import pytest
    from atlas20.derivatives.live_chain import configured_live_profile

    monkeypatch.delenv("ATLAS20_TRACK_PROFILE", raising=False)
    path = tmp_path / "track.env"
    with pytest.raises(ValueError):
        configured_live_profile(path)
    for value in ("", "ATLAS20_TRACK_PROFILE=bad", "ATLAS20_TRACK_PROFILE=ls45-g125\n" * 2):
        path.write_text(value)
        with pytest.raises(ValueError):
            configured_live_profile(path)
    path.write_text('ATLAS20_TRACK_PROFILE="l106-purelong-g125-m090"\n')
    assert configured_live_profile(path).long_only
    monkeypatch.setenv("ATLAS20_TRACK_PROFILE", "ls45-g125")
    assert configured_live_profile(path).spec == LS45_CANDIDATE_ID
    monkeypatch.setenv("ATLAS20_TRACK_PROFILE", "")
    with pytest.raises(ValueError):
        configured_live_profile(path)


def test_canonical_rollback_monitor_binds_only_its_own_receipts(tmp_path, monkeypatch):
    from scripts import monitor_live_track
    from atlas20.derivatives.live_chain import LIVE_TRACK_PROFILES

    profile = LIVE_TRACK_PROFILES["ls104-g175-m090"]
    monkeypatch.setenv("ATLAS20_TRACK_PROFILE", profile.name)
    for argv in ([], ["--state-file", str(profile.state_path("execution_state.json").resolve()),
                      "--journal-file", str((profile.live_dir / "journal.csv").resolve())]):
        parsed = monitor_live_track.parse_args(argv)
        assert parsed.acknowledged_restatements == profile.live_dir / "acknowledged_restatements.json"
        assert parsed.prior_track_registry == profile.live_dir / "prior_track_order_registry.json"
    custom = monitor_live_track.parse_args(["--journal-file", str(tmp_path / "journal.csv")])
    assert custom.acknowledged_restatements is custom.prior_track_registry is None
