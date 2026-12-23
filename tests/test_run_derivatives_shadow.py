from pathlib import Path

import pandas as pd
import pytest

from scripts.run_derivatives_shadow import _shadow_targets


def test_shadow_targets_preserve_signed_long_and_short_weights() -> None:
    signal = pd.Timestamp("2026-09-22", tz="UTC")
    targets = {
        signal: pd.Series({"bitcoin": 0.5, "ethereum": -0.25}),
    }

    rows = _shadow_targets(targets, capital=1000.0)

    by_asset = rows.set_index("asset")
    assert by_asset.loc["bitcoin", "side"] == "long"
    assert by_asset.loc["bitcoin", "target_weight"] == 0.5
    assert by_asset.loc["bitcoin", "target_notional_per_1k"] == 500.0
    assert by_asset.loc["ethereum", "side"] == "short"
    assert by_asset.loc["ethereum", "target_weight"] == -0.25
    assert by_asset.loc["ethereum", "target_notional_per_1k"] == -250.0
    assert by_asset.loc["bitcoin", "execution_hint"] == signal + pd.Timedelta(
        days=1, hours=1, minutes=5
    )


def test_shadow_targets_can_use_the_single_0105_execution_clock() -> None:
    signal = pd.Timestamp("2026-11-13", tz="UTC")
    rows = _shadow_targets(
        {signal: pd.Series({"bitcoin": 0.5})},
        capital=1000.0,
        execution_hour=1,
        execution_minute=5,
    )

    assert rows.iloc[0]["execution_hint"] == pd.Timestamp("2026-11-14 01:05", tz="UTC")


def test_engine_end_includes_the_last_signals_0105_execution() -> None:
    from scripts.run_derivatives_shadow import _engine_end_for_signal_end

    signal_end = pd.Timestamp("2026-11-13", tz="UTC")

    engine_end = _engine_end_for_signal_end(
        signal_end,
        execution_hour=1,
        execution_minute=5,
    )

    assert engine_end == pd.Timestamp("2026-11-14 01:05:01", tz="UTC")


def test_last_signal_executes_before_the_engine_end() -> None:
    from atlas20.derivatives.engine import (
        DerivativeBacktestConfig,
        run_derivative_backtest,
    )
    from scripts.run_derivatives_shadow import _engine_end_for_signal_end

    signal = pd.Timestamp("2026-01-01", tz="UTC")
    frame = pd.DataFrame(
        {
            "open": [100.0, 100.0, 100.0],
            "high": [100.0] * 3,
            "low": [100.0] * 3,
            "close": [100.0] * 3,
        },
        index=pd.DatetimeIndex(
            ["2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z", "2026-01-02T01:00:00Z"]
        ),
    )
    result = run_derivative_backtest(
        {"bitcoin": frame},
        {signal: pd.Series({"bitcoin": 0.5})},
        config=DerivativeBacktestConfig(
            initial_capital=500.0,
            execution_hour=1,
            execution_minute=5,
            execution_price_snap="floor",
            max_gross_exposure=1.25,
        ),
        start_time=signal,
        end_time=_engine_end_for_signal_end(
            signal,
            execution_hour=1,
            execution_minute=5,
        ),
    )

    assert result.trades[["asset", "action"]].to_dict("records") == [
        {"asset": "bitcoin", "action": "open"}
    ]


def test_short_schedule_is_flattened_after_funding_history_ends() -> None:
    from scripts.run_derivatives_shadow import _cap_short_schedule_at_funding_end

    calendar = pd.date_range("2026-10-08", periods=4, freq="D", tz="UTC")
    schedule = {
        calendar[0]: pd.Series({"bitcoin": 0.0625}),
        calendar[2]: pd.Series({"ethereum": 0.0625}),
    }

    capped = _cap_short_schedule_at_funding_end(
        schedule,
        calendar=calendar,
        funding_last=pd.Timestamp("2026-10-09 08:00", tz="UTC"),
    )

    assert list(capped) == [calendar[0], calendar[2]]
    assert capped[calendar[2]].empty


def test_shadow_ledger_includes_signal_that_fills_inside_the_window() -> None:
    from scripts.run_derivatives_shadow import _targets_executing_after

    signal = pd.Timestamp("2026-09-21", tz="UTC")
    start = pd.Timestamp("2026-09-22", tz="UTC")
    targets = {signal: pd.Series({"bitcoin": 0.5})}

    selected = _targets_executing_after(targets, start)

    assert list(selected) == [signal]


def test_shadow_ledger_window_filter_uses_the_0105_clock() -> None:
    from scripts.run_derivatives_shadow import _targets_executing_after

    signal = pd.Timestamp("2026-09-21", tz="UTC")
    targets = {signal: pd.Series({"bitcoin": 0.5})}

    included = _targets_executing_after(
        targets,
        pd.Timestamp("2026-09-22 01:00", tz="UTC"),
        execution_hour=1,
        execution_minute=5,
    )
    excluded = _targets_executing_after(
        targets,
        pd.Timestamp("2026-09-22 01:06", tz="UTC"),
        execution_hour=1,
        execution_minute=5,
    )

    assert list(included) == [signal]
    assert excluded == {}


def test_shadow_ledger_marks_a_close_as_flat() -> None:
    from scripts.run_derivatives_shadow import _shadow_targets

    first = pd.Timestamp("2026-09-22", tz="UTC")
    second = pd.Timestamp("2026-09-23", tz="UTC")
    rows = _shadow_targets(
        {
            first: pd.Series({"bitcoin": 0.5}),
            second: pd.Series(dtype=float),
        }
    )

    close = rows.loc[rows["signal_date"] == second].iloc[0]
    assert close["asset"] == "bitcoin"
    assert close["side"] == "flat"
    assert close["target_weight"] == 0.0
    assert close["action"] == "CLOSE"


def test_mark_coverage_detects_hourly_page_boundary_gaps() -> None:
    from scripts.run_derivatives_shadow import _mark_coverage

    start = pd.Timestamp("2026-01-01", tz="UTC")
    end = start + pd.Timedelta(hours=4)
    full = pd.DataFrame(
        {"close": [1.0, 1.0, 1.0, 1.0]}, index=pd.date_range(start, periods=4, freq="h")
    )
    gapped = full.drop(full.index[2])

    coverage = _mark_coverage({"full": full, "gapped": gapped}, start=start, end=end)

    assert coverage["expected_hours"] == 4
    assert coverage["missing_hours"] == 1
    assert coverage["max_gap_hours"] == 2.0
    assert coverage["gap_event_count"] == 1
    assert coverage["two_hour_gap_count"] == 1
    assert coverage["assets_with_observations"] == 2
    assert coverage["assets_with_gaps"] == 1


def test_mark_coverage_does_not_count_pre_listing_history_as_a_gap() -> None:
    from scripts.run_derivatives_shadow import _mark_coverage

    start = pd.Timestamp("2026-01-01", tz="UTC")
    end = start + pd.Timedelta(hours=6)
    late = pd.DataFrame(
        {"close": [1.0, 1.0, 1.0, 1.0]},
        index=pd.date_range(start + pd.Timedelta(hours=2), periods=4, freq="h"),
    )

    coverage = _mark_coverage({"late": late}, start=start, end=end)

    assert coverage["missing_hours"] == 0
    assert coverage["assets_with_gaps"] == 0
    assert coverage["expected_hours"] == 4


def test_mark_coverage_does_not_count_post_delisting_history_as_a_gap() -> None:
    from scripts.run_derivatives_shadow import _mark_coverage

    start = pd.Timestamp("2026-01-01", tz="UTC")
    end = start + pd.Timedelta(hours=6)
    ended = pd.DataFrame(
        {"close": [1.0, 1.0]},
        index=pd.date_range(start + pd.Timedelta(hours=2), periods=2, freq="h"),
    )

    coverage = _mark_coverage({"ended": ended}, start=start, end=end)

    assert coverage["missing_hours"] == 0
    assert coverage["expected_hours"] == 2
    assert coverage["assets_with_gaps"] == 0


def test_execution_mark_availability_uses_the_0105_floor_clock() -> None:
    from scripts.run_derivatives_backtest import _has_execution_mark

    signal = pd.Timestamp("2026-01-01", tz="UTC")
    frame = pd.DataFrame(
        {"open": [100.0], "high": [100.0], "low": [100.0], "close": [100.0]},
        index=pd.DatetimeIndex(["2026-01-02T01:00:00Z"]),
    )
    candles = {"bitcoin": frame}

    assert _has_execution_mark(
        candles,
        "bitcoin",
        signal,
        execution_hour=1,
        execution_minute=5,
        execution_price_snap="floor",
    )
    assert not _has_execution_mark(candles, "bitcoin", signal)


def test_merge_mark_maps_lets_oos_marks_override_warmup_overlap() -> None:
    from scripts.run_derivatives_shadow import _merge_mark_maps

    index = pd.date_range("2026-01-01", periods=3, freq="h", tz="UTC")
    warmup = {"A": pd.DataFrame({"close": [1.0, 2.0]}, index=index[:2])}
    execution = {"A": pd.DataFrame({"close": [20.0, 3.0]}, index=index[1:])}

    merged = _merge_mark_maps(warmup, execution)

    assert merged["A"]["close"].tolist() == [1.0, 20.0, 3.0]


def test_shadow_spec_selects_ls42_and_rejects_unknown_trials() -> None:
    from scripts.run_derivatives_shadow import _shadow_spec
    from scripts.run_h5_regime_short_router import (
        LS42_CANDIDATE_ID,
        LS42_SPEC_PATH,
        LS43_CANDIDATE_ID,
        LS43_SPEC_PATH,
    )

    assert _shadow_spec(LS42_CANDIDATE_ID) == LS42_SPEC_PATH
    assert _shadow_spec(LS43_CANDIDATE_ID) == LS43_SPEC_PATH
    with pytest.raises(ValueError, match="unsupported shadow trial"):
        _shadow_spec("not-a-trial")


def test_shadow_spec_selects_ls49_ma21_rearm() -> None:
    from scripts.run_derivatives_shadow import _shadow_spec
    from scripts.run_h5_regime_short_router import LS49_CANDIDATE_ID, LS49_SPEC_PATH

    assert _shadow_spec(LS49_CANDIDATE_ID) == LS49_SPEC_PATH


def test_shadow_spec_selects_ls50_below_stop_rearm() -> None:
    from scripts.run_derivatives_shadow import _shadow_spec
    from scripts.run_h5_regime_short_router import LS50_CANDIDATE_ID, LS50_SPEC_PATH

    assert _shadow_spec(LS50_CANDIDATE_ID) == LS50_SPEC_PATH


def test_zero_funding_shadow_keeps_short_schedule() -> None:
    from scripts.run_derivatives_shadow import _cap_short_schedule_at_funding_end

    calendar = pd.date_range("2026-10-08", periods=3, freq="D", tz="UTC")
    schedule = {calendar[0]: pd.Series({"bitcoin": 0.20})}

    kept = _cap_short_schedule_at_funding_end(
        schedule,
        calendar=calendar,
        funding_last=None,
    )

    assert list(kept) == [calendar[0]]
    assert kept[calendar[0]].to_dict() == {"bitcoin": pytest.approx(0.20)}


def test_max_total_gross_override_is_validated() -> None:
    from scripts.run_derivatives_shadow import _resolve_max_total_gross
    from scripts.run_h5_regime_short_router import FROZEN_CONFIG

    assert _resolve_max_total_gross(None) == pytest.approx(
        float(FROZEN_CONFIG["max_total_gross"])
    )
    assert _resolve_max_total_gross(1.25) == pytest.approx(1.25)
    with pytest.raises(ValueError, match="max_total_gross"):
        _resolve_max_total_gross(0.0)


def test_mark_tree_provenance_hashes_each_symbol_file(tmp_path: Path) -> None:
    from scripts.run_derivatives_shadow import _mark_tree_provenance

    candles = tmp_path / "candles"
    candles.mkdir()
    for symbol in ("BTCUSDT", "ETHUSDT"):
        (candles / f"{symbol}_mark.csv").write_text(
            "open_time,open,high,low,close\n2026-01-01T00:00:00Z,1,1,1,1\n",
            encoding="utf-8",
        )
    symbol_map = pd.DataFrame(
        {
            "coin_id": ["bitcoin", "ethereum", "missing", "unmapped"],
            "bitget_symbol": ["BTCUSDT", "ETHUSDT", "MISSINGUSDT", float("nan")],
        }
    )

    provenance = _mark_tree_provenance(tmp_path, symbol_map)

    assert provenance["mark_file_count"] == 2
    assert provenance["missing_symbols"] == ["MISSINGUSDT"]
    assert set(provenance["files"]) == {
        "candles/BTCUSDT_mark.csv",
        "candles/ETHUSDT_mark.csv",
    }
    assert provenance["fingerprint"].startswith("sha256:")


def test_market_fill_candles_merge_warmup_and_oos_trees(tmp_path: Path) -> None:
    from scripts.run_derivatives_shadow import _load_market_fill_candles

    symbol_map = pd.DataFrame(
        [{"coin_id": "near", "bitget_symbol": "NEARUSDT", "contract_status": "normal"}]
    )
    warmup = tmp_path / "warmup"
    execution = tmp_path / "execution"
    for directory, stamp, value in (
        (warmup, "2026-01-01T00:00:00Z", 1.0),
        (execution, "2026-01-02T00:00:00Z", 2.0),
    ):
        (directory / "candles").mkdir(parents=True)
        pd.DataFrame(
            [
                {
                    "open_time": stamp,
                    "open": value,
                    "high": value + 0.1,
                    "low": value - 0.1,
                    "close": value,
                }
            ]
        ).to_csv(directory / "candles" / "NEARUSDT_market.csv", index=False)

    candles, provenance = _load_market_fill_candles(
        execution_dir=execution,
        warmup_dir=warmup,
        symbol_map=symbol_map,
        require_all_mapped=True,
    )

    assert list(candles["near"]["open"]) == [1.0, 2.0]
    assert provenance["file_count"] == 2
    assert provenance["missing_symbols"] == []
    assert str(provenance["fingerprint"]).startswith("sha256:")


def test_market_fill_candles_fail_closed_for_a_mapped_asset(tmp_path: Path) -> None:
    from scripts.run_derivatives_shadow import _load_market_fill_candles

    symbol_map = pd.DataFrame(
        [{"coin_id": "near", "bitget_symbol": "NEARUSDT", "contract_status": "normal"}]
    )

    with pytest.raises(ValueError, match="missing market fill candles"):
        _load_market_fill_candles(
            execution_dir=tmp_path / "execution",
            warmup_dir=tmp_path / "warmup",
            symbol_map=symbol_map,
            require_all_mapped=True,
        )


def test_market_fill_requirements_ignore_warmup_only_assets() -> None:
    from scripts.run_derivatives_shadow import _fill_required_assets

    targets = {
        pd.Timestamp("2021-01-01", tz="UTC"): pd.Series({"old": 1.0}),
        pd.Timestamp("2026-09-22", tz="UTC"): pd.Series({"near": -0.25}),
        pd.Timestamp("2026-09-23", tz="UTC"): pd.Series({"zcash": -0.25}),
    }

    assert _fill_required_assets(
        targets,
        start=pd.Timestamp("2026-09-22", tz="UTC"),
    ) == {"near", "zcash"}


def test_execution_mark_audit_records_a_missing_0100_floor_bar() -> None:
    from scripts.run_derivatives_shadow import _execution_mark_audit

    first_signal = pd.Timestamp("2026-01-01", tz="UTC")
    second_signal = pd.Timestamp("2026-01-03", tz="UTC")
    frame = pd.DataFrame(
        {"open": [100.0], "high": [100.0], "low": [100.0], "close": [100.0]},
        index=pd.DatetimeIndex(["2026-01-02T01:00:00Z"]),
    )

    audit = _execution_mark_audit(
        {
            first_signal: pd.Series({"bitcoin": 0.5}),
            second_signal: pd.Series({"bitcoin": -0.25}),
        },
        {"bitcoin": frame},
        execution_hour=1,
        execution_minute=5,
        execution_price_snap="floor",
    )

    assert audit["required_pair_count"] == 2
    assert audit["resolved_pair_count"] == 1
    assert audit["floor_resolved_count"] == 1
    assert audit["exact_bar_count"] == 0
    assert audit["missing_pair_count"] == 1
    assert audit["missing"][0]["signal_date"] == str(second_signal)
    assert audit["missing"][0]["asset"] == "bitcoin"


def test_short_scale_rejects_non_positive_values() -> None:
    from scripts.run_derivatives_shadow import _resolve_short_scale

    assert _resolve_short_scale(2.0) == pytest.approx(2.0)
    with pytest.raises(ValueError, match="short_scale"):
        _resolve_short_scale(0.0)


def test_short_config_scale_doubles_bear_and_exit_weights_without_mutation() -> None:
    from scripts.run_derivatives_shadow import _scale_short_config

    original = {
        "bear_per_asset_weight": 0.0625,
        "exit_per_asset_weight": 0.025,
        "other": 1,
    }
    scaled = _scale_short_config(original, 2.0)

    assert scaled["bear_per_asset_weight"] == pytest.approx(0.125)
    assert scaled["exit_per_asset_weight"] == pytest.approx(0.05)
    assert scaled["other"] == 1
    assert original["bear_per_asset_weight"] == pytest.approx(0.0625)


def test_short_schedule_is_capped_at_the_requested_gross() -> None:
    from scripts.run_derivatives_shadow import _cap_short_schedule

    signal = pd.Timestamp("2026-11-13", tz="UTC")
    capped = _cap_short_schedule(
        {signal: pd.Series({"bitcoin": 0.25, "ethereum": 0.25, "solana": 0.25})},
        max_gross=0.50,
    )

    assert float(capped[signal].sum()) == pytest.approx(0.50)
    assert capped[signal].to_dict() == pytest.approx(
        {"bitcoin": 1 / 6, "ethereum": 1 / 6, "solana": 1 / 6}
    )


def test_max_margin_utilization_is_bounded() -> None:
    from scripts.run_derivatives_shadow import _resolve_max_margin_utilization

    assert _resolve_max_margin_utilization(0.90) == pytest.approx(0.90)
    with pytest.raises(ValueError, match="max_margin_utilization"):
        _resolve_max_margin_utilization(0.0)
    with pytest.raises(ValueError, match="max_margin_utilization"):
        _resolve_max_margin_utilization(1.01)


def test_venue_leverage_is_positive_and_finite() -> None:
    from scripts.run_derivatives_shadow import _resolve_venue_leverage

    assert _resolve_venue_leverage(4.0) == pytest.approx(4.0)
    with pytest.raises(ValueError, match="venue_leverage"):
        _resolve_venue_leverage(0.0)


def test_apply_short_scale_in_place_preserves_existing_keys() -> None:
    from scripts.run_derivatives_shadow import _apply_short_scale_in_place

    config = {
        "bear_per_asset_weight": 0.0625,
        "exit_per_asset_weight": 0.025,
        "max_total_gross": 1.50,
    }
    _apply_short_scale_in_place(config, 2.0)

    assert config["bear_per_asset_weight"] == pytest.approx(0.125)
    assert config["exit_per_asset_weight"] == pytest.approx(0.05)
    assert config["max_total_gross"] == pytest.approx(1.50)


def test_ls104_manifest_pins_the_aggressive_track_design_not_the_ls45_baseline() -> (
    None
):
    from scripts.run_derivatives_shadow import _track_spec_for

    assert (
        _track_spec_for("PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090")
        == "docs/superpowers/specs/2026-11-15-ls104-g175-m090-live-design.md"
    )


def test_execution_mark_audit_counts_a_future_fill_bar_as_unavailable() -> None:
    from scripts.run_derivatives_shadow import _execution_mark_audit

    signal = pd.Timestamp("2026-11-14", tz="UTC")
    frame = pd.DataFrame(
        {"open": [1.0], "high": [1.0], "low": [1.0], "close": [1.0]},
        index=pd.DatetimeIndex(["2026-11-14T23:00:00Z"]),
    )

    audit = _execution_mark_audit(
        {signal: pd.Series({"bitcoin": -0.125})},
        {"bitcoin": frame},
        execution_hour=1,
        execution_minute=5,
        execution_price_snap="floor",
    )

    assert audit["unavailable_pair_count"] == 1
    assert audit["missing_pair_count"] == 1
    assert audit["missing"][0]["signal_date"] == str(signal)


def test_execution_mark_audit_marks_only_the_final_pre_0100_delay_as_provisional() -> (
    None
):
    from scripts.run_derivatives_shadow import _execution_mark_audit

    frame_index = pd.DatetimeIndex(["2026-11-15T00:00:00Z"])
    frame = pd.DataFrame(
        {"open": [1.0], "high": [1.0], "low": [1.0], "close": [1.0]},
        index=frame_index,
    )

    audit = _execution_mark_audit(
        {pd.Timestamp("2026-11-14", tz="UTC"): pd.Series({"bitcoin": -0.125})},
        {"bitcoin": frame},
        execution_hour=1,
        execution_minute=5,
        execution_price_snap="floor",
        max_lag_minutes=66.0,
    )

    assert audit["missing_pair_count"] == 0
    assert audit["provisional_resolved_count"] == 1
    assert audit["floor_resolved_count"] == 0


def test_signal_receipt_metadata_is_initialized_before_it_is_written() -> None:
    """The receipt must not reference locals assigned after the write."""

    source = (
        Path(__file__)
        .resolve()
        .parents[1]
        .joinpath("scripts", "run_derivatives_shadow.py")
        .read_text(encoding="utf-8")
    )
    receipt_write = source.index('output_dir / "signal_receipt.csv"')
    assert source.index("execution_price_model = (") < receipt_write
    assert source.index("live_parity = bool(") < receipt_write


def test_contract_spec_provenance_names_the_snapshot_without_claiming_history() -> None:
    from scripts.run_derivatives_shadow import _contract_spec_provenance

    provenance = _contract_spec_provenance(True)

    assert provenance["contract_spec_source"] == "bitget_contract_snapshot_symbol_map"
    assert provenance["contract_spec_coverage"] == "point_in_time_snapshots_not_daily_history"
    assert _contract_spec_provenance(False) == {
        "contract_spec_source": "ideal_unquantized",
        "contract_spec_coverage": "not_quantized",
    }


def test_preserve_existing_target_events_rejects_a_restated_historical_row() -> None:
    from scripts.run_derivatives_shadow import _preserve_existing_target_events

    old = pd.DataFrame(
        [
            {
                "signal_date": "2026-11-27T00:00:00Z",
                "execution_hint": "2026-11-28T01:05:00Z",
                "asset": "avalanche-2",
                "side": "short",
                "target_weight": -0.125,
                "target_notional_per_1k": -125.0,
                "change_weight": -0.125,
                "change_notional_per_1k": -125.0,
                "action": "OPEN",
            }
        ]
    )
    changed = old.copy()
    changed.loc[0, "target_weight"] = -0.25

    with pytest.raises(ValueError, match="restat|changed|changed"):
        _preserve_existing_target_events(old, changed)


def test_preserve_existing_target_events_appends_only_new_signal_dates() -> None:
    from scripts.run_derivatives_shadow import _preserve_existing_target_events

    old = pd.DataFrame(
        [
            {
                "signal_date": "2026-11-27T00:00:00Z",
                "execution_hint": "2026-11-28T01:05:00Z",
                "asset": "avalanche-2",
                "side": "short",
                "target_weight": -0.125,
                "target_notional_per_1k": -125.0,
                "change_weight": -0.125,
                "change_notional_per_1k": -125.0,
                "action": "OPEN",
            }
        ]
    )
    new = old.copy()
    new.loc[len(new)] = {
        "signal_date": "2026-11-28T00:00:00Z",
        "execution_hint": "2026-11-29T01:05:00Z",
        "asset": "monero",
        "side": "short",
        "target_weight": -0.125,
        "target_notional_per_1k": -125.0,
        "change_weight": -0.125,
        "change_notional_per_1k": -125.0,
        "action": "OPEN",
    }

    merged, appended = _preserve_existing_target_events(old, new)

    assert appended is True
    assert merged.loc[0, "target_weight"] == pytest.approx(-0.125)
    assert set(merged["signal_date"].astype(str)) == {
        "2026-11-27T00:00:00Z",
        "2026-11-28T00:00:00Z",
    }


def test_wide_short_pool_requires_an_explicit_opt_in() -> None:
    from scripts.run_derivatives_shadow import validate_short_universe

    assert validate_short_universe("top20") == "top20"
    assert validate_short_universe("top50") == "top50"
    assert validate_short_universe("21-50") == "21-50"
    with pytest.raises(ValueError, match="short universe"):
        validate_short_universe("top100")


def test_weak_short_lookback_is_an_explicit_research_override() -> None:
    from scripts.run_derivatives_shadow import validate_bear_lookback

    assert validate_bear_lookback(None) is None
    assert validate_bear_lookback(7) == 7
    with pytest.raises(ValueError, match="bear lookback"):
        validate_bear_lookback(0)


def test_auxiliary_market_data_is_resolved_from_the_selected_config() -> None:
    from scripts.run_derivatives_shadow import resolve_auxiliary_data_path

    assert resolve_auxiliary_data_path(
        "/tmp/atlas/config/base.yaml", "data/raw/binance_funding"
    ) == Path("/tmp/atlas/data/raw/binance_funding").resolve()


def test_short_schedule_survives_a_funding_tail_on_the_next_day() -> None:
    """A signal day must not be flattened by funding published after its close.

    This is the exact 2026-11-27 shape that produced the live restatement: the
    schedule held four shorts, the newest settlement was stamped 2026-11-28
    00:00, and the cap's ``funding_last.normalize()`` cutoff treated the signal
    day itself as stale.  The signal day is still fully covered by the
    settlements published up to its own close, so its target must survive.
    """
    from scripts.run_derivatives_shadow import _cap_short_schedule_at_funding_end

    calendar = pd.date_range("2026-11-26", periods=4, freq="D", tz="UTC")
    signal_day = calendar[1]  # 2026-11-27
    schedule = {
        signal_day: pd.Series(
            {
                "avalanche-2": 0.125,
                "monero": 0.125,
                "uniswap": 0.125,
                "zcash": 0.125,
            }
        )
    }

    capped = _cap_short_schedule_at_funding_end(
        schedule,
        calendar=calendar,
        funding_last=pd.Timestamp("2026-11-28 00:00", tz="UTC"),
    )

    assert signal_day in capped
    assert not capped[signal_day].empty
    assert capped[signal_day].sum() == pytest.approx(0.5)


def test_short_schedule_is_still_flattened_when_funding_truly_ends() -> None:
    """The stale-funding guard must keep working for a genuinely old tail.

    The 2026-11-27 fix must not weaken the original protection: once the last
    settlement is older than the signal day itself, carrying a short on stale
    funding is still wrong and the first later day must flatten.
    """
    from scripts.run_derivatives_shadow import _cap_short_schedule_at_funding_end

    calendar = pd.date_range("2026-11-26", periods=4, freq="D", tz="UTC")
    signal_day = calendar[1]  # 2026-11-27
    schedule = {signal_day: pd.Series({"avalanche-2": 0.125})}

    capped = _cap_short_schedule_at_funding_end(
        schedule,
        calendar=calendar,
        funding_last=pd.Timestamp("2026-11-26 00:00", tz="UTC"),
    )

    # 2026-11-27 is the first day past the funding tail, so it becomes the
    # flatten day: the key exists but the short book must be empty.
    assert signal_day in capped
    assert capped[signal_day].empty
    assert calendar[2] not in capped


def _run_synthetic_l106(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    final_bar: str,
    targets: dict[pd.Timestamp, pd.Series],
    provisional: bool = True,
    missing_market_bar: str | None = None,
    panel_end: str = "2026-09-24",
) -> Path:
    """Use local hourly bars and a controlled sparse book for the report and replay path."""
    import sys
    from types import SimpleNamespace

    from scripts import run_derivatives_shadow as runner

    raw = tmp_path / "raw"
    out = tmp_path / "out"
    warm = tmp_path / "market-warmup"
    (raw / "candles").mkdir(parents=True, exist_ok=True)
    (warm / "candles").mkdir(parents=True, exist_ok=True)
    pd.DataFrame([{"coin_id": "bitcoin", "bitget_symbol": "BTCUSDT"}]).to_csv(
        raw / "symbol_map.csv", index=False
    )
    index = pd.date_range("2026-09-21", final_bar, freq="h", tz="UTC")
    bars = pd.DataFrame(100.0, index=index, columns=["open", "high", "low", "close"])
    bars.to_csv(raw / "candles/BTCUSDT_mark.csv", index_label="open_time")
    if missing_market_bar:
        bars = bars.drop(pd.Timestamp(missing_market_bar, tz="UTC"))
    bars.to_csv(raw / "candles/BTCUSDT_market.csv", index_label="open_time")
    bars.iloc[:1].to_csv(warm / "candles/BTCUSDT_market.csv", index_label="open_time")
    days = pd.date_range("2026-01-01", panel_end)
    market = SimpleNamespace(price=pd.DataFrame({"bitcoin": 100.0}, index=days))
    monkeypatch.setattr(runner, "_load_market", lambda *a, **k: (None, market, pd.DataFrame(), days))
    monkeypatch.setattr(runner, "build_l106_derivative_targets", lambda *a, **k: (targets, pd.DataFrame()))
    audit = SimpleNamespace(passed=True, provenance={}, warnings=[], hard_failures=[])
    monkeypatch.setattr(runner, "audit_derivatives_data", lambda *a, **k: audit)
    monkeypatch.setattr(sys, "argv", [
        "run_derivatives_shadow.py", "--trial-id", runner.L106_MINDOF_CANDIDATE_ID,
        "--raw-dir", str(raw), "--market-raw-dir", str(raw), "--warmup-market-raw-dir", str(warm),
        "--start-date", "2026-09-22", "--end-date", "2026-09-24", "--allow-stale",
        "--require-market-fills", "--output-dir", str(out),
        *(["--allow-final-provisional-fill"] if provisional else []),
    ])
    runner.main()
    return out


def test_shadow_manifest_binds_actual_warmup_and_execution_market_trees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    out = _run_synthetic_l106(tmp_path, monkeypatch, final_bar="2026-09-25 01:00",
                              targets={pd.Timestamp("2026-09-24", tz="UTC"): pd.Series({"bitcoin": 0.5})})
    manifest = json.loads((out / "manifest.json").read_text())
    assert manifest["market_raw_dir"] == str(tmp_path / "raw")
    assert manifest["warmup_market_raw_dir"] == str(tmp_path / "market-warmup")
    assert not manifest["final_execution_provisional"]
    assert pd.read_csv(out / "oos_trades.csv")["timestamp"].tolist() == ["2026-09-25 01:00:00+00:00"]


@pytest.mark.parametrize("final_bar", ["2026-09-24 23:00", "2026-09-25 00:00"])
def test_prepare_keeps_latest_target_but_never_books_a_pre_signal_fill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, final_bar: str,
) -> None:
    import json

    out = _run_synthetic_l106(tmp_path, monkeypatch, final_bar=final_bar,
                              targets={pd.Timestamp("2026-09-24", tz="UTC"): pd.Series({"bitcoin": 0.5})})
    assert pd.read_csv(out / "oos_targets.csv")["target_weight"].tolist() == [0.5]
    assert pd.read_csv(out / "oos_trades.csv").empty
    assert pd.read_csv(out / "oos_daily.csv")["daily_return"].tolist() == [0.0, 0.0, 0.0]
    manifest = json.loads((out / "manifest.json").read_text())
    assert manifest["final_execution_deferred"] is True
    assert manifest["final_execution_provisional"] is True
    assert manifest["target_symbols"] == {"bitcoin": "BTCUSDT"}


def test_shadow_missing_final_bar_without_explicit_permission_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(SystemExit, match="mark"):
        _run_synthetic_l106(tmp_path, monkeypatch, final_bar="2026-09-24 23:00", provisional=False,
                            targets={pd.Timestamp("2026-09-24", tz="UTC"): pd.Series({"bitcoin": 0.5})})


def test_earlier_market_fill_gap_cannot_use_provisional_final_bar_allowance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ValueError, match="missing market candle for fill"):
        _run_synthetic_l106(tmp_path, monkeypatch, final_bar="2026-09-24 23:00",
                            missing_market_bar="2026-09-23 01:00", targets={
                                pd.Timestamp("2026-09-22", tz="UTC"): pd.Series({"bitcoin": 0.5}),
                                pd.Timestamp("2026-09-24", tz="UTC"): pd.Series(dtype=float),
                            })


def test_all_cash_l106_can_publish_without_any_target_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    out = _run_synthetic_l106(tmp_path, monkeypatch, final_bar="2026-09-24 23:00", targets={})
    assert pd.read_csv(out / "oos_targets.csv").empty
    assert pd.read_csv(out / "oos_trades.csv").empty
    assert json.loads((out / "manifest.json").read_text())["signal_end_date"] == "2026-09-24"
    assert pd.read_csv(out / "oos_daily.csv")["daily_return"].tolist() == [0.0, 0.0, 0.0]


def test_l106_does_not_stamp_a_stale_signal_panel_with_a_later_mark_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(SystemExit, match="panel"):
        _run_synthetic_l106(tmp_path, monkeypatch, final_bar="2026-09-25 01:00", panel_end="2026-09-23",
                            targets={pd.Timestamp("2026-09-22", tz="UTC"): pd.Series({"bitcoin": 0.5})})


def test_ledger_preservation_disallows_inserting_or_backdating_prior_events() -> None:
    from scripts.run_derivatives_shadow import _preserve_existing_target_events

    a, b, c = pd.date_range("2026-09-11", periods=3, tz="UTC")
    existing = _shadow_targets({a: pd.Series({"bitcoin": 1.0}), c: pd.Series(dtype=float)})
    extra = _shadow_targets({b: pd.Series({"ethereum": 0.3})})
    with pytest.raises(ValueError, match="historical"):
        _preserve_existing_target_events(existing, pd.concat([existing, extra], ignore_index=True))


def test_ledger_preservation_accepts_csv_round_trip_datetimes() -> None:
    from io import StringIO
    from scripts.run_derivatives_shadow import _preserve_existing_target_events

    day = pd.Timestamp("2026-09-22", tz="UTC")
    rebuilt = _shadow_targets({day: pd.Series({"bitcoin": 0.3})})
    old = pd.read_csv(StringIO(rebuilt.to_csv(index=False)))
    assert _preserve_existing_target_events(old, rebuilt)[1] is False


def test_sparse_oos_synthesizes_carry_only_without_cash_reset_or_locked_ledger():
    from scripts.run_derivatives_shadow import _targets_executing_after

    days = pd.date_range("2026-01-01", periods=7, tz="UTC")
    targets = {days[0]: pd.Series({"BTC": .5}), days[6]: pd.Series(dtype=float)}
    out = _targets_executing_after(targets, days[4])
    assert list(out) == [days[3], days[6]]
    assert out[days[3]].to_dict() == {"BTC": .5}
    assert list(_targets_executing_after(targets, days[4], preserve_existing_target_events=True)) == [days[6]]
    targets[days[2]] = pd.Series(dtype=float)
    assert list(_targets_executing_after(targets, days[4])) == [days[6]]
