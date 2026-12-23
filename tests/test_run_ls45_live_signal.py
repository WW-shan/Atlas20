import json
from pathlib import Path

import pytest

from atlas20.derivatives.live_chain import (
    LS45_G125_FROZEN_CONFIG,
    LS45_G125_MANIFEST_TOP_LEVEL,
    LS45_G125_SPEC,
    manifest_spec_issues,
)
from scripts.run_h5_regime_short_router import LS45_CANDIDATE_ID
from scripts.run_ls45_live_signal import build_command


def test_build_command_pins_ls45_and_g125() -> None:
    command = build_command(end_date="2026-11-13")

    assert command[0].endswith("python")
    assert "scripts/run_derivatives_shadow.py" in command
    assert command[command.index("--trial-id") + 1] == LS45_CANDIDATE_ID
    assert command[command.index("--max-total-gross") + 1] == "1.25"
    assert command[command.index("--funding-source") + 1] == "bitget-exact"
    assert command[command.index("--funding-missing-policy") + 1] == "error"
    assert command[command.index("--output-dir") + 1] == "reports/ls45_live_g125"
    assert command[command.index("--end-date") + 1] == "2026-11-13"


def test_build_command_pins_the_single_0105_execution_clock() -> None:
    command = build_command(end_date="2026-11-13", track="ls45-g125")

    assert command[command.index("--execution-hour") + 1] == "1"
    assert command[command.index("--execution-minute") + 1] == "5"
    assert command[command.index("--execution-price-snap") + 1] == "floor"
    assert command[command.index("--normalize-isolated-margin") + 1] == "daily"
    assert command[command.index("--min-rebalance-usdt") + 1] == "5"
    assert command[command.index("--engine-capital") + 1] == "500"
    assert "--contract-specs-from-symbol-map" in command
    assert "--warmup-raw-dir" in command
    assert "--market-raw-dir" not in command
    assert "--warmup-market-raw-dir" not in command
    assert "--require-market-fills" not in command


@pytest.mark.parametrize("track", ["ls104-g175-m090", "l106-purelong-g125-m090"])
def test_market_profiles_require_both_market_candle_trees(track: str) -> None:
    command = build_command(track=track)
    assert command[command.index("--execution-price-snap") + 1] == "floor"
    assert command[command.index("--market-raw-dir") + 1] == (
        "data/raw/bitget_derivatives/merged_oos_20261112"
    )
    assert command[command.index("--warmup-market-raw-dir") + 1] == (
        "data/raw/bitget_derivatives/merged_market_20261009"
    )
    assert "--require-market-fills" in command


def test_build_command_rejects_invalid_end_date() -> None:
    with pytest.raises(ValueError, match="end_date"):
        build_command(end_date="not-a-date")


def test_committed_manifest_carries_every_audit_freshness_field() -> None:
    path = Path("reports/ls45_live_g125/manifest.json")
    payload = json.loads(path.read_text(encoding="utf-8"))

    for key in (
        "tracked_spec",
        "execution_utc",
        "execution_price_model",
        "end_date",
        "last_mark",
        "staleness_hours",
        "index_end_date",
        "signal_end_date",
        "max_total_gross",
        "research_only",
        "frozen_config",
    ):
        assert key in payload
    assert payload["max_total_gross"] == 1.25
    assert payload["execution_utc"] == "01:05"
    assert payload["execution_price_model"] == "mark_1h_open_floor"
    assert payload["frozen_config"]["max_total_gross"] == 1.25


def test_committed_manifest_matches_the_live_spec_pin() -> None:
    path = Path("reports/ls45_live_g125/manifest.json")
    payload = json.loads(path.read_text(encoding="utf-8"))

    assert LS45_G125_SPEC == LS45_CANDIDATE_ID
    assert manifest_spec_issues(
        payload,
        expected_spec=LS45_G125_SPEC,
        expected_frozen_config=LS45_G125_FROZEN_CONFIG,
        expected_top_level=LS45_G125_MANIFEST_TOP_LEVEL,
    ) == []


def test_build_command_can_pin_the_ls104_aggressive_profile() -> None:
    command = build_command(end_date="2026-11-13", track="ls104-g175-m090")

    assert command[command.index("--trial-id") + 1] == LS45_CANDIDATE_ID
    assert command[command.index("--short-scale") + 1] == "2.0"
    assert command[command.index("--max-total-gross") + 1] == "1.75"
    assert command[command.index("--max-margin-utilization") + 1] == "0.90"
    assert command[command.index("--venue-leverage") + 1] == "4.0"
    assert command[command.index("--output-dir") + 1] == "reports/ls45_live_g175"


def test_ls104_signal_consumes_the_current_ready_top20_by_default() -> None:
    command = build_command(end_date="2026-11-13", track="ls104-g175-m090")

    assert command[command.index("--top50-readiness") + 1] == (
        "reports/top50_data_readiness/latest_ready.json"
    )
    assert "--require-top50-current-inputs" in command

    ls45 = build_command(end_date="2026-11-13", track="ls45-g125")
    assert "--top50-readiness" not in ls45
    assert "--require-top50-current-inputs" not in ls45


def test_signal_replay_can_pin_the_archived_ready_payload_without_current_hash_check() -> None:
    command = build_command(
        end_date="2026-11-13",
        track="ls104-g175-m090",
        top50_readiness="reports/top50_data_readiness/ready/2026-11-13.json",
        top50_fingerprint="sha256:" + "a" * 64,
        require_top50_current_inputs=False,
    )

    assert command[command.index("--top50-readiness") + 1] == (
        "reports/top50_data_readiness/ready/2026-11-13.json"
    )
    assert command[command.index("--expected-top50-fingerprint") + 1] == (
        "sha256:" + "a" * 64
    )
    assert "--require-top50-current-inputs" not in command


def test_build_command_requests_append_only_target_events() -> None:
    command = build_command(end_date="2026-11-13", track="ls104-g175-m090")

    assert "--preserve-existing-target-events" in command


@pytest.mark.parametrize("track", ["ls45-g125", "ls104-g175-m090", "l106-purelong-g125-m090"])
def test_command_fill_model_matches_executor_manifest_validation(track):
    from atlas20.derivatives.live_chain import LIVE_TRACK_PROFILES
    from scripts.run_derivatives_shadow import _execution_price_model
    from scripts.execute_live_plan import _manifest_spec_issues, parse_args

    profile = LIVE_TRACK_PROFILES[track]
    command = build_command(track=track)

    def option(flag):
        return command[command.index(flag) + 1]

    use_market = "--market-raw-dir" in command
    assert command.count("--market-raw-dir") == int(track != "ls45-g125")
    assert use_market == ("--require-market-fills" in command) == ("--warmup-market-raw-dir" in command)
    manifest = dict(profile.manifest_top_level, tracked_spec=option("--tracked-spec"),
                    frozen_config=profile.frozen_config,
                    execution_price_model=("market_1h_open_" + option("--execution-price-snap")
                                           if use_market else _execution_price_model(option("--execution-price-snap"))))
    args = parse_args(["--spec", profile.spec, "--leverage", option("--venue-leverage"),
                       "--max-margin-utilization", option("--max-margin-utilization"),
                       "--max-gross-multiple", option("--max-total-gross")])
    assert not _manifest_spec_issues(manifest, args)
