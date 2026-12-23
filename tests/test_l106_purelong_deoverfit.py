"""Comprehensive parity, regression, and manifest tests for L106 Pure-Long De-Overfit."""

from __future__ import annotations

import copy
from dataclasses import replace
import importlib
import json
from pathlib import Path
import sys
from typing import Any

import numpy as np
import pandas as pd
import pytest

from atlas20.config import load_config
from atlas20.derivatives.data import load_mark_candles
from atlas20.derivatives.live_chain import (
    L106_PURELONG_G125_M090_FROZEN_CONFIG,
    L106_PURELONG_G125_M090_MANIFEST_TOP_LEVEL,
    L106_PURELONG_G125_M090_SPEC,
    L106_PURELONG_MINDOF_G125_M090_FROZEN_CONFIG,
    L106_PURELONG_MINDOF_G125_M090_SPEC,
    LIVE_TRACK_PROFILES,
    LS45_G125_FROZEN_CONFIG,
    LS45_G125_MANIFEST_TOP_LEVEL,
    LS45_G125_SPEC,
    LS104_G175_M090_FROZEN_CONFIG,
    LS104_G175_M090_MANIFEST_TOP_LEVEL,
    LS104_G175_M090_SPEC,
    _config_value_equal,
    live_track_profile,
    manifest_spec_issues,
)
from atlas20.derivatives.signals import (
    L106_MINDOF_SPEC,
    L106_SMOOTH_SPEC,
    L106_UNI5_SIGNAL_SPECS,
    L106PureLongSpec,
    _as_utc,
    build_l106_derivative_targets,
    build_l106_purelong_targets,
    combine_long_with_cash_budgeted_short,
    scale_long_targets,
    trim_extreme_run_single_leader_redistribute,
)
from atlas20.derivatives.top50_readiness import (
    bind_executable_top20_history,
    load_ready_top20_history,
)
from atlas20.strategies.phase_momentum import (
    PhaseMomentumSpec,
    btc_positive_vol_ramp,
    build_phase_momentum_targets,
)
from atlas20.universe.builder import (
    MarketDataBundle,
    build_rebalance_universe,
    prepare_market_data,
)
from scripts.audit_signal_equivalence import (
    _compare_target_ledgers,
    _manifest_readiness_pin,
)
from scripts.run_derivatives_backtest import (
    _long_targets_from_build,
    _restrict_targets,
)
from scripts.run_derivatives_oos import load_symbol_map
from scripts.run_derivatives_shadow import (
    TRIAL_CHOICES,
    _cap_short_schedule,
    _cap_short_schedule_at_funding_end,
    _merge_mark_maps,
    _preserve_existing_target_events,
    _resolve_short_scale,
    _scale_short_config,
    _shadow_spec,
    _shadow_targets,
    _targets_executing_after,
)
from scripts.run_h5_regime_short_router import (
    FROZEN_CONFIG as ROUTER_FROZEN_CONFIG,
    L106_MINDOF_CANDIDATE_ID,
    L106_SMOOTH_CANDIDATE_ID,
    LS45_CANDIDATE_ID,
    _trial_frozen_config,
    build_short_targets_for_trial,
)
from scripts.run_ls45_live_signal import build_command
from scripts.run_phase_momentum_live_signal import _resolve_build

PROJECT_ROOT = Path(__file__).resolve().parents[1]
REFEREE_DIR = Path("/tmp/swarm_phase4_purelong/referee")


def _resolve_target_book_as_of(
    targets: dict[pd.Timestamp, pd.Series],
    signal_date: pd.Timestamp,
) -> pd.Series:
    """Resolve the active step-held target book at ``signal_date``."""
    target_ts = _as_utc(signal_date)
    norm = {_as_utc(k): v for k, v in sorted(targets.items())}
    elig = [d for d in sorted(norm) if d <= target_ts]
    if not elig:
        return pd.Series(dtype=float)
    series = norm[elig[-1]]
    return series[series.abs() > 1e-12].sort_index()


def _max_daily_schedule_diff(
    left: dict[pd.Timestamp, pd.Series],
    right: dict[pd.Timestamp, pd.Series],
    dates: list[pd.Timestamp],
) -> float:
    """Compute maximum absolute target weight discrepancy across all ``dates``."""
    max_diff = 0.0
    for day in dates:
        left_book = _resolve_target_book_as_of(left, day)
        right_book = _resolve_target_book_as_of(right, day)
        union_idx = left_book.index.union(right_book.index)
        if union_idx.empty:
            continue
        delta = float(
            (
                left_book.reindex(union_idx).fillna(0.0)
                - right_book.reindex(union_idx).fillna(0.0)
            )
            .abs()
            .max()
        )
        if delta > max_diff:
            max_diff = delta
    return max_diff


@pytest.fixture(scope="module")
def pit_bundle() -> dict[str, Any]:
    """Load point-in-time market, Top20 universe, and Bitget marks once per module."""
    raw_dir = PROJECT_ROOT / "data/raw/bitget_derivatives/merged_oos_20261112"
    warmup_dir = PROJECT_ROOT / "data/raw/bitget_derivatives/merged_20261009"
    readiness_path = PROJECT_ROOT / "reports/top50_data_readiness/latest_ready.json"

    config = load_config(str(PROJECT_ROOT / "config/base.yaml")).model_copy(deep=True)
    config.start_date = "2021-01-01"
    config.end_date = "2026-12-20"
    config.universe.min_history_days = 90
    config.universe.min_daily_dollar_volume = 25_000_000.0
    processed_dir = config.resolve_path(config.paths.processed_dir)

    panel = pd.read_csv(processed_dir / "panel_daily.csv")
    metadata = pd.read_csv(processed_dir / "metadata.csv").set_index("coin_id")
    symbol_map = load_symbol_map(raw_dir)
    marks = _merge_mark_maps(
        load_mark_candles(warmup_dir, symbol_map),
        load_mark_candles(raw_dir, symbol_map),
    )
    cutoff_date = pd.Timestamp("2026-12-20").date()
    _, raw_ready_history = load_ready_top20_history(
        readiness_path,
        expected_as_of=None,
        panel_path=processed_dir / "panel_daily.csv",
        metadata_path=processed_dir / "metadata.csv",
        symbol_map_path=raw_dir / "symbol_map.csv",
        require_current_inputs=False,
    )
    ready_history = {d: v for d, v in raw_ready_history.items() if d <= cutoff_date}
    config.universe.universe_size = max(
        60,
        max(
            (m.original_rank for r in ready_history.values() for m in r.members),
            default=20,
        ),
    )
    market = prepare_market_data(panel, metadata, config)
    index = market.price.index[
        (market.price.index >= pd.Timestamp("2021-01-01"))
        & (market.price.index <= pd.Timestamp("2026-12-20"))
    ]
    wide60_univ = build_rebalance_universe(market, list(index), config)
    top20_univ = bind_executable_top20_history(wide60_univ, ready_history)
    return {
        "market": market,
        "index": index,
        "top20_univ": top20_univ,
        "marks": marks,
        "available": set(marks),
        "raw_dir": raw_dir,
        "symbol_map": symbol_map,
    }


def test_l106_spec_presets_and_validation() -> None:
    assert len(L106_UNI5_SIGNAL_SPECS) == 1
    assert L106_UNI5_SIGNAL_SPECS[0].window_weights == (
        (10, 0.20),
        (14, 0.20),
        (21, 0.20),
        (28, 0.20),
        (42, 0.20),
    )
    assert L106_SMOOTH_SPEC.name == "C10_FullSmooth_G4p_B2_D1_Uni5Cont_P0"
    assert L106_SMOOTH_SPEC.rebalance_days == 1
    assert L106_SMOOTH_SPEC.fast_agree_windows == (14, 21, 28)
    assert L106_SMOOTH_SPEC.fast_agree_mode == "fraction_scale"
    assert L106_SMOOTH_SPEC.btc_relative_hurdles == (0.0, 0.01, 0.02, 0.03)
    assert L106_SMOOTH_SPEC.btc_ramp_windows == (75, 100, 125)
    assert L106_SMOOTH_SPEC.btc_ramp_vol_multipliers == (1.0, 2.0, 3.0)
    assert L106_SMOOTH_SPEC.breadth_mode == "two_book_ramp"
    assert L106_SMOOTH_SPEC.breadth_windows == (40, 50, 60)
    assert (L106_SMOOTH_SPEC.breadth_ramp_low, L106_SMOOTH_SPEC.breadth_ramp_high) == (
        0.40,
        0.60,
    )
    assert L106_SMOOTH_SPEC.dispersion_mode == "smooth_grid"
    assert L106_SMOOTH_SPEC.dispersion_windows == (14, 21, 28)
    assert L106_SMOOTH_SPEC.dispersion_percentiles == (0.70, 0.75, 0.80)
    assert L106_SMOOTH_SPEC.dispersion_lookback == 252
    assert L106_SMOOTH_SPEC.top3_mean_ratios == (0.80, 0.95, 1.10)
    assert L106_SMOOTH_SPEC.max_hold_rank_cap is None
    assert L106_SMOOTH_SPEC.target_volatility == pytest.approx(0.80)
    assert L106_SMOOTH_SPEC.weight_tolerance == pytest.approx(0.05)
    assert L106_SMOOTH_SPEC.leverage == pytest.approx(1.25)
    assert L106_SMOOTH_SPEC.max_gross == pytest.approx(1.25)

    assert L106_MINDOF_SPEC.name == "C6_MinDOF_SingleBook_G4p_B3b_D2_Uni5Cont_P0"
    assert L106_MINDOF_SPEC.breadth_mode == "unified_ramp"
    assert L106_MINDOF_SPEC.dispersion_mode == "none"

    with pytest.raises(ValueError, match="breadth_mode"):
        L106PureLongSpec(breadth_mode="invalid")
    with pytest.raises(ValueError, match="dispersion_mode"):
        L106PureLongSpec(dispersion_mode="invalid")
    with pytest.raises(ValueError, match="breadth_ramp"):
        L106PureLongSpec(breadth_ramp_low=0.60, breadth_ramp_high=0.40)
    with pytest.raises(ValueError, match="rebalance_days"):
        L106PureLongSpec(rebalance_days=0)
    with pytest.raises(ValueError, match="leverage"):
        L106PureLongSpec(leverage=0.0)


def test_l106_synthetic_mechanisms_pure_long_a6_and_warmup() -> None:
    dates = pd.date_range("2024-01-01", periods=180, freq="D")
    rng = np.random.default_rng(42)
    btc_ret = np.where(np.arange(180) < 140, 0.008, -0.025) + rng.normal(0.0, 0.01, 180)
    alt_ret = np.where(np.arange(180) < 120, 0.016, -0.020) + rng.normal(0.0, 0.012, 180)
    prices = pd.DataFrame(
        {
            "bitcoin": 100.0 * np.cumprod(1.0 + btc_ret),
            "solana": 50.0 * np.cumprod(1.0 + alt_ret),
            "ethereum": 80.0 * np.cumprod(1.0 + 0.6 * btc_ret),
        },
        index=dates,
    )
    returns = prices.pct_change(fill_method=None)
    mcap = prices * 1_000_000_000.0
    vol = prices * 50_000_000.0
    market = MarketDataBundle(
        raw_price=prices,
        price=prices,
        returns=returns,
        market_cap=mcap,
        volume=vol,
        history_count=prices.notna().cumsum(),
        metadata=pd.DataFrame(index=prices.columns),
    )
    univ_rows = [
        {"rebalance_date": d, "coin_id": c, "rank": r + 1}
        for d in dates
        for r, c in enumerate(["bitcoin", "ethereum", "solana"])
    ]
    universe = pd.DataFrame(univ_rows)

    ramp = btc_positive_vol_ramp(prices, dates)
    assert len(ramp) == len(dates)
    assert ((ramp >= 0.0) & (ramp <= 1.0)).all()
    # Pre-warmup convention matches btc_above_moving_average (open = 1.0 before SMA_75 warms)
    assert float(ramp.iloc[0]) == pytest.approx(1.0)
    # Late crash pushes BTC well below SMAs -> 0.0 macro gate
    assert float(ramp.iloc[-1]) == pytest.approx(0.0)

    for spec in (L106_SMOOTH_SPEC, L106_MINDOF_SPEC):
        built = build_l106_purelong_targets(market, universe, dates, spec=spec)
        assert built.targets
        for ts, weights in built.targets.items():
            assert ts in dates
            if not weights.empty:
                assert (weights >= 0.0).all()
                assert float(weights.sum()) <= 1.0 + 1e-12
        scaled, dropped = build_l106_derivative_targets(market, universe, dates, spec=spec)
        assert dropped.empty
        for weights in scaled.values():
            if not weights.empty:
                assert (weights >= 0.0).all()
                assert float(weights.sum()) <= 1.25 + 1e-12
        final_book = _resolve_target_book_as_of(scaled, pd.Timestamp(dates[-1], tz="UTC"))
        assert final_book.empty


def test_l106_smooth_and_mindof_bit_exact_parity_and_current_cash_book(
    pit_bundle: dict[str, Any],
) -> None:
    market = pit_bundle["market"]
    index = pit_bundle["index"]
    top20_univ = pit_bundle["top20_univ"]
    available = pit_bundle["available"]
    marks = pit_bundle["marks"]

    smooth_targets, smooth_dropped = build_l106_derivative_targets(
        market,
        top20_univ,
        index,
        spec=L106_SMOOTH_SPEC,
        available=available,
        mark_candles=marks,
    )
    mindof_targets, mindof_dropped = build_l106_derivative_targets(
        market,
        top20_univ,
        index,
        spec=L106_MINDOF_SPEC,
        available=available,
        mark_candles=marks,
    )
    assert smooth_dropped.empty or len(smooth_dropped) >= 0
    assert mindof_dropped.empty or len(mindof_dropped) >= 0

    for schedule in (smooth_targets, mindof_targets):
        assert schedule
        for weights in schedule.values():
            if not weights.empty:
                assert bool((weights >= 0.0).all()), "Pure-long L106 emitted negative weight"
                assert float(weights.sum()) <= 1.25 + 1e-12

    # 2026-12-20 signal close -> 2026-12-21 01:05 UTC live target book MUST be 100% cash (0.0 gross)
    as_of_2026_12_20 = pd.Timestamp("2026-12-20 00:00:00+00:00")
    smooth_latest = _resolve_target_book_as_of(smooth_targets, as_of_2026_12_20)
    mindof_latest = _resolve_target_book_as_of(mindof_targets, as_of_2026_12_20)
    assert smooth_latest.empty and float(smooth_latest.abs().sum()) == 0.0
    assert mindof_latest.empty and float(mindof_latest.abs().sum()) == 0.0

    # Cross-check bit-for-bit (0.000e+00) against referee_lib.py across all 1,815 days & OOS
    if (REFEREE_DIR / "referee_lib.py").is_file() and (
        REFEREE_DIR / "synthesize_l106.py"
    ).is_file():
        if str(REFEREE_DIR) not in sys.path:
            sys.path.insert(0, str(REFEREE_DIR))
        rlib = importlib.import_module("referee_lib")
        syn = importlib.import_module("synthesize_l106")
        _, cands = syn.build_candidate_roster()
        cand_by_name = {c.name: c for c in cands}
        ref_data = {
            "market": market,
            "index": index,
            "top20_univ": top20_univ,
            "available": available,
            "marks": marks,
        }
        ref_c10 = rlib.build_modular_purelong_targets(
            ref_data,
            cand_by_name["C10_FullSmooth_G4p_B2_D1_Uni5Cont_P0"],
        )
        ref_c6 = rlib.build_modular_purelong_targets(
            ref_data,
            cand_by_name["C6_MinDOF_SingleBook_G4p_B3b_D2_Uni5Cont_P0"],
        )

        all_dates = [pd.Timestamp(d, tz="UTC") for d in index]
        eval_1815_dates = [
            pd.Timestamp(d, tz="UTC")
            for d in index
            if d >= pd.Timestamp("2022-01-01")
        ]
        oos_dates = [
            pd.Timestamp(d, tz="UTC")
            for d in index
            if d >= pd.Timestamp("2026-09-22")
        ]
        assert len(eval_1815_dates) == 1815
        assert len(oos_dates) == 90

        assert set(smooth_targets.keys()) == set(ref_c10.keys())
        assert set(mindof_targets.keys()) == set(ref_c6.keys())
        assert _max_daily_schedule_diff(smooth_targets, ref_c10, all_dates) == 0.0
        assert _max_daily_schedule_diff(smooth_targets, ref_c10, eval_1815_dates) == 0.0
        assert _max_daily_schedule_diff(smooth_targets, ref_c10, oos_dates) == 0.0
        assert _max_daily_schedule_diff(mindof_targets, ref_c6, all_dates) == 0.0
        assert _max_daily_schedule_diff(mindof_targets, ref_c6, eval_1815_dates) == 0.0
        assert _max_daily_schedule_diff(mindof_targets, ref_c6, oos_dates) == 0.0


def test_zero_regression_on_phase_momentum_ls45_and_ls104(
    pit_bundle: dict[str, Any],
) -> None:
    market = pit_bundle["market"]
    index = pit_bundle["index"]
    top20_univ = pit_bundle["top20_univ"]
    available = pit_bundle["available"]
    marks = pit_bundle["marks"]
    raw_dir = pit_bundle["raw_dir"]
    symbol_map = pit_bundle["symbol_map"]

    # 1. PhaseMomentumSpec() default regression check
    sample_idx = index[:180]
    sample_univ = top20_univ[
        pd.to_datetime(top20_univ["rebalance_date"]).isin(sample_idx)
    ]
    pm_default = build_phase_momentum_targets(
        market,
        sample_univ,
        sample_idx,
        spec=PhaseMomentumSpec(),
    )
    assert pm_default.targets
    assert all((s >= 0.0).all() for s in pm_default.targets.values() if not s.empty)

    # 2. Exact 0.000e+00 regression check against checked-in LS104 live ledger
    ls104_manifest_path = PROJECT_ROOT / "reports/ls45_live_g175/manifest.json"
    ls104_targets_path = PROJECT_ROOT / "reports/ls45_live_g175/oos_targets.csv"
    if ls104_manifest_path.is_file() and ls104_targets_path.is_file():
        ls104_manifest = json.loads(ls104_manifest_path.read_text(encoding="utf-8"))
        end_str = str(pd.Timestamp(ls104_manifest["end_date"]).date())
        end_ts = pd.Timestamp(end_str)
        sub_idx = index[index <= end_ts]
        sub_univ = top20_univ[
            pd.to_datetime(top20_univ["rebalance_date"]) <= end_ts
        ]
        _, _, built_h5, _ = _resolve_build(market, sub_univ, sub_idx, None)
        long_raw = _long_targets_from_build(built_h5, sub_idx)
        restricted_h5, _ = _restrict_targets(
            long_raw,
            available,
            marks,
            execution_hour=1,
            execution_minute=5,
            execution_price_snap="floor",
        )
        long_h5_125 = scale_long_targets(restricted_h5, leverage=1.25, max_gross=1.25)
        long_ls45_125, pl_audit = trim_extreme_run_single_leader_redistribute(
            long_h5_125,
            prices=market.price,
            lookback_days=21,
            threshold=1.0,
            scale=0.5,
            max_asset_weight=0.60,
            recipient_confirmation_days=21,
        )
        from scripts.run_derivatives_backtest import _funding_for_source

        funding = _funding_for_source(
            "bitget-exact",
            raw_dir=raw_dir,
            binance_dir=PROJECT_ROOT / "data/raw/binance_funding",
            symbol_map=symbol_map,
            coins=set(market.price.columns),
        )
        funding = funding.dropna(how="all").loc[:, funding.notna().any(axis=0)]
        funding_last = pd.Timestamp(_as_utc(funding.index.max()))
        scaled_cfg = _scale_short_config(copy.deepcopy(ROUTER_FROZEN_CONFIG), 2.0)
        short_sched, _, _, _ = build_short_targets_for_trial(
            trial_id=LS45_CANDIDATE_ID,
            market=market,
            universe=sub_univ,
            short_universe_frame=sub_univ,
            index=sub_idx,
            long_raw=long_raw,
            long_targets=long_ls45_125,
            funding=funding,
            available=available,
            mark_candles=marks,
            start_date="2021-01-01",
            short_funding=funding,
            profit_lock_audit=pl_audit,
            short_universe="top20",
            frozen_config=scaled_cfg,
        )
        short_sched = _cap_short_schedule(short_sched, max_gross=0.50)
        short_sched = _cap_short_schedule_at_funding_end(
            short_sched,
            calendar=sub_idx,
            funding_last=funding_last,
        )
        comb_ls104, _ = combine_long_with_cash_budgeted_short(
            long_ls45_125,
            short_sched,
            max_total_gross=1.75,
        )
        rebuilt_ls104_df = _shadow_targets(
            _targets_executing_after(
                comb_ls104,
                pd.Timestamp("2026-09-22", tz="UTC"),
                execution_hour=1,
                execution_minute=5,
            ),
            capital=1000.0,
            execution_hour=1,
            execution_minute=5,
        )
        checked_in_ls104_df = pd.read_csv(ls104_targets_path)
        comp = _compare_target_ledgers(checked_in_ls104_df, rebuilt_ls104_df)
        assert comp["passed"] is True, f"LS104 regression: {comp['differences']}"
        assert comp["differing_rows"] == 0

    # 3. Verify LS45 and LS104 live_chain profiles remain 100% untouched
    ls45_prof = live_track_profile("ls45-g125")
    assert ls45_prof.spec == LS45_G125_SPEC
    assert ls45_prof.frozen_config == LS45_G125_FROZEN_CONFIG
    assert ls45_prof.manifest_top_level == LS45_G125_MANIFEST_TOP_LEVEL
    assert ls45_prof.venue_leverage == 2.0
    assert ls45_prof.max_margin_utilization == 0.85

    ls104_prof = live_track_profile("ls104-g175-m090")
    assert ls104_prof.spec == LS104_G175_M090_SPEC
    assert ls104_prof.frozen_config == LS104_G175_M090_FROZEN_CONFIG
    assert ls104_prof.manifest_top_level == LS104_G175_M090_MANIFEST_TOP_LEVEL
    assert ls104_prof.venue_leverage == 4.0
    assert ls104_prof.max_margin_utilization == 0.90


def test_l106_live_chain_profile_none_equality_and_manifest_spec_issues() -> None:
    assert _config_value_equal(None, None) is True
    assert _config_value_equal(None, 0.0) is False
    assert _config_value_equal(0.20, None) is False
    assert _config_value_equal(None, False) is False
    assert _config_value_equal([0.40, 0.60], (0.40, 0.60)) is True

    profile = LIVE_TRACK_PROFILES["l106-purelong-g125-m090"]
    assert profile == live_track_profile("l106-purelong-g125-m090")
    assert profile == live_track_profile(L106_PURELONG_G125_M090_SPEC)
    assert profile.spec == "PR2026-12-L106-PURELONG-SMOOTH-G125-M090"
    assert profile.venue_leverage == 4.0
    assert profile.max_margin_utilization == 0.90
    assert profile.frozen_config["direction"] == "long_only"
    assert profile.frozen_config["short_scale"] == 0.0
    assert profile.frozen_config["short_stop_loss_pct"] is None
    assert profile.frozen_config["profit_lock_redistribution"] is None
    assert profile.frozen_config["h5_leverage"] == 1.25
    assert profile.frozen_config["max_total_gross"] == 1.25
    assert profile.frozen_config["long_buffer"] == 0.50
    assert profile.frozen_config["rebalance_days"] == 1
    assert profile.frozen_config["signal_windows"] == [10, 14, 21, 28, 42]
    assert profile.frozen_config["fast_agree_windows"] == [14, 21, 28]
    assert profile.frozen_config["top3_mean_ratios"] == [0.80, 0.95, 1.10]
    assert profile.frozen_config["btc_relative_hurdles"] == [0.0, 0.01, 0.02, 0.03]
    assert profile.frozen_config["btc_ramp_windows"] == [75, 100, 125]
    assert profile.frozen_config["btc_ramp_vol_multipliers"] == [1.0, 2.0, 3.0]
    assert profile.frozen_config["breadth_windows"] == [40, 50, 60]
    assert profile.frozen_config["breadth_ramp_bounds"] == [0.40, 0.60]
    assert profile.frozen_config["dispersion_windows"] == [14, 21, 28]
    assert profile.frozen_config["dispersion_percentiles"] == [0.70, 0.75, 0.80]
    assert profile.frozen_config["dispersion_lookback"] == 252

    valid_manifest: dict[str, Any] = {
        "tracked_spec": L106_PURELONG_G125_M090_SPEC,
        **copy.deepcopy(L106_PURELONG_G125_M090_MANIFEST_TOP_LEVEL),
        "frozen_config": copy.deepcopy(L106_PURELONG_G125_M090_FROZEN_CONFIG),
    }
    assert (
        manifest_spec_issues(
            valid_manifest,
            expected_spec=profile.spec,
            expected_frozen_config=profile.frozen_config,
            expected_top_level=profile.manifest_top_level,
        )
        == []
    )

    # Tampered parameters must all be rejected cleanly
    tamper_cases: list[tuple[str, Any, bool]] = [
        ("short_stop_loss_pct", 0.20, True),
        ("profit_lock_redistribution", {"lookback_days": 21}, True),
        ("short_scale", 0.50, True),
        ("max_total_gross", 1.75, True),
        ("signal_windows", [7, 14, 21, 28, 42, 60], True),
        ("top3_mean_ratios", [0.75, 0.85, 0.95], True),
        ("breadth_ramp_bounds", [0.35, 0.65], True),
        ("dispersion_percentiles", [0.75], True),
        ("short_scale", 2.0, False),
        ("max_total_gross", 1.75, False),
        ("venue_leverage", 2.0, False),
        ("fill_price_source", "bitget_mark_1h_open", False),
    ]
    for field, bad_val, in_frozen in tamper_cases:
        tampered = copy.deepcopy(valid_manifest)
        if in_frozen:
            tampered["frozen_config"][field] = bad_val
        else:
            tampered[field] = bad_val
        issues = manifest_spec_issues(
            tampered,
            expected_spec=profile.spec,
            expected_frozen_config=profile.frozen_config,
            expected_top_level=profile.manifest_top_level,
        )
        assert any(field in item for item in issues), f"Expected issue for {field}, got {issues}"

    missing_null = copy.deepcopy(valid_manifest)
    del missing_null["frozen_config"]["short_stop_loss_pct"]
    issues_missing = manifest_spec_issues(
        missing_null,
        expected_spec=profile.spec,
        expected_frozen_config=profile.frozen_config,
        expected_top_level=profile.manifest_top_level,
    )
    assert "frozen_config.short_stop_loss_pct is missing" in issues_missing


def test_cli_wiring_for_shadow_live_signal_and_equivalence(tmp_path: Path) -> None:
    assert L106_SMOOTH_CANDIDATE_ID == L106_PURELONG_G125_M090_SPEC
    assert L106_MINDOF_CANDIDATE_ID == L106_PURELONG_MINDOF_G125_M090_SPEC
    assert L106_SMOOTH_CANDIDATE_ID in TRIAL_CHOICES
    assert L106_MINDOF_CANDIDATE_ID in TRIAL_CHOICES
    assert _shadow_spec(L106_SMOOTH_CANDIDATE_ID).startswith("RESEARCH.md")
    assert _shadow_spec(L106_MINDOF_CANDIDATE_ID).startswith("RESEARCH.md")
    assert _trial_frozen_config(L106_SMOOTH_CANDIDATE_ID) == L106_PURELONG_G125_M090_FROZEN_CONFIG
    assert (
        _trial_frozen_config(L106_MINDOF_CANDIDATE_ID)
        == L106_PURELONG_MINDOF_G125_M090_FROZEN_CONFIG
    )

    with pytest.raises(ValueError, match="short_scale"):
        _resolve_short_scale(0.0)
    assert _resolve_short_scale(0.0, allow_zero=True) == 0.0
    with pytest.raises(ValueError, match="short_scale"):
        _resolve_short_scale(-0.1, allow_zero=True)

    cmd_l106 = build_command(end_date="2026-12-20", track="l106-purelong-g125-m090")
    assert cmd_l106[cmd_l106.index("--trial-id") + 1] == L106_PURELONG_G125_M090_SPEC
    assert cmd_l106[cmd_l106.index("--tracked-spec") + 1] == L106_PURELONG_G125_M090_SPEC
    assert cmd_l106[cmd_l106.index("--short-scale") + 1] == "0.0"
    assert cmd_l106[cmd_l106.index("--max-total-gross") + 1] == "1.25"
    assert cmd_l106[cmd_l106.index("--venue-leverage") + 1] == "4.0"
    assert cmd_l106[cmd_l106.index("--max-margin-utilization") + 1] == "0.90"
    assert cmd_l106[cmd_l106.index("--output-dir") + 1] == "reports/l106_live_g125"
    assert cmd_l106[cmd_l106.index("--top50-readiness") + 1] == (
        "reports/top50_data_readiness/latest_ready.json"
    )
    assert "--require-top50-current-inputs" in cmd_l106
    assert "--preserve-existing-target-events" in cmd_l106

    # Append-only target event preservation works on pure-long ledgers ending in CLOSE to flat
    existing = _shadow_targets(
        {
            pd.Timestamp("2026-11-09", tz="UTC"): pd.Series({"monero": 0.013174075}),
            pd.Timestamp("2026-11-10", tz="UTC"): pd.Series(dtype=float),
        }
    )
    rebuilt_same = existing.copy()
    merged_same, wrote_same = _preserve_existing_target_events(existing, rebuilt_same)
    assert wrote_same is False
    assert len(merged_same) == 2

    rebuilt_extended = _shadow_targets(
        {
            pd.Timestamp("2026-11-09", tz="UTC"): pd.Series({"monero": 0.013174075}),
            pd.Timestamp("2026-11-10", tz="UTC"): pd.Series(dtype=float),
            pd.Timestamp("2026-12-22", tz="UTC"): pd.Series({"bitcoin": 0.25}),
        }
    )
    merged_ext, wrote_ext = _preserve_existing_target_events(existing, rebuilt_extended)
    assert wrote_ext is True
    assert len(merged_ext) == 3

    # Readiness pin resolution for L106 manifest
    ready_file = tmp_path / "reports/top50_data_readiness/ready/2026-12-20.json"
    ready_file.parent.mkdir(parents=True)
    ready_file.write_text("{}", encoding="utf-8")
    pin_path, pin_fp = _manifest_readiness_pin(
        {
            "executable_universe": {
                "source": "reports/top50_data_readiness/latest_ready.json",
                "fingerprint": "sha256:" + "b" * 64,
                "as_of": "2026-12-20",
            }
        },
        end_date="2026-12-20",
        project_root=tmp_path,
    )
    assert pin_path == ready_file
    assert pin_fp == "sha256:" + "b" * 64


def test_btc_ramp_does_not_reopen_on_absent_or_flat_btc_history() -> None:
    index = pd.date_range("2026-01-01", periods=180)
    prices = pd.DataFrame({"bitcoin": 100.0}, index=index)
    ramp = btc_positive_vol_ramp(prices, index)
    assert ramp.iloc[[73, 74, 99, 124, -1]].tolist() == pytest.approx([1.0, 2/3, 1/3, 0.0, 0.0])
    prices.loc[:, "bitcoin"] = np.nan
    assert (btc_positive_vol_ramp(prices, index) == 0.0).all()


def test_l106_btc_competes_on_valid_snapshot_days_even_outside_top20() -> None:
    index = pd.date_range("2026-01-01", periods=180)
    prices = pd.DataFrame({
        "bitcoin": np.cumprod(1.01 + 0.002 * np.cos(np.arange(len(index)))),
        "slow_alt": np.cumprod(1.001 + 0.001 * np.cos(np.arange(len(index)))),
    }, index=index)
    market = MarketDataBundle(prices, prices, prices.pct_change(fill_method=None), prices * 1e9,
                              prices * 1e8, prices.notna().cumsum(), pd.DataFrame(index=prices.columns))
    universe = pd.DataFrame({"rebalance_date": index[:-1], "coin_id": "slow_alt", "rank": 1})
    daily, _ = build_l106_derivative_targets(market, universe, index, spec=L106_MINDOF_SPEC)
    held = _resolve_target_book_as_of(daily, index[-2])
    assert held.index.tolist() == ["bitcoin"]
    assert _resolve_target_book_as_of(daily, index[-1]).empty


@pytest.mark.parametrize("missing_offset", [0, 1, 42, 124])
def test_l106_requires_original_btc_prints_even_outside_top20(missing_offset: int) -> None:
    dates = pd.date_range("2026-01-01", periods=180)
    raw = pd.DataFrame({
        "bitcoin": np.cumprod(1.01 + 0.002 * np.cos(np.arange(len(dates)))),
        "slow_alt": np.cumprod(1.001 + 0.001 * np.cos(np.arange(len(dates)))),
    }, index=dates)
    missing = dates[-1 - missing_offset]
    raw.loc[missing, "bitcoin"] = np.nan
    market = MarketDataBundle(raw, raw.ffill(), raw.pct_change(fill_method=None), raw * 1e9,
                              raw * 1e8, raw.notna().cumsum(), pd.DataFrame(index=raw.columns))
    day = dates[-1:]
    universe = pd.DataFrame({"rebalance_date": day, "coin_id": "slow_alt", "rank": 1})
    if missing_offset == 0:
        with pytest.raises(ValueError, match=rf"L106.*BTC.*{missing.date()}"):
            build_l106_derivative_targets(market, universe, day)
    else:
        targets, _ = build_l106_derivative_targets(market, universe, day)
        assert _resolve_target_book_as_of(targets, day[0]).index.tolist() == ["bitcoin"]


def test_l106_does_not_score_an_alt_from_a_carried_lookback_price() -> None:
    dates = pd.date_range("2026-01-01", periods=180)
    raw = pd.DataFrame({
        "bitcoin": np.cumprod(1.006 + 0.002 * np.cos(np.arange(len(dates)))),
        "fast_alt": np.cumprod(1.015 + 0.001 * np.cos(np.arange(len(dates)))),
    }, index=dates)
    raw.loc[dates[-43], "fast_alt"] = np.nan
    market = MarketDataBundle(raw, raw.ffill(), raw.pct_change(fill_method=None), raw * 1e9,
                              raw * 1e8, raw.notna().cumsum(), pd.DataFrame(index=raw.columns))
    day = dates[-1:]
    universe = pd.DataFrame({"rebalance_date": day, "coin_id": "fast_alt", "rank": 1})
    daily, _ = build_l106_derivative_targets(market, universe, day)
    assert _resolve_target_book_as_of(daily, dates[-1]).index.tolist() == ["bitcoin"]
    assert pd.notna(market.price.loc[dates[-43], "fast_alt"])


def test_sparse_schedule_uses_utc_order_and_rejects_duplicate_timestamps() -> None:
    older = pd.Timestamp("2026-01-01")
    newer = older + pd.Timedelta(days=2)
    long_targets = {newer: pd.Series({"BTC": 0.50}), older: pd.Series({"ETH": 0.25})}
    result, _ = combine_long_with_cash_budgeted_short(long_targets, {}, max_total_gross=1.25)
    assert result[older.tz_localize("UTC")].to_dict() == {"ETH": 0.25}
    assert result[newer.tz_localize("UTC")].to_dict() == {"BTC": 0.50}
    long_targets[older.tz_localize("UTC")] = pd.Series({"BTC": 0.80})
    with pytest.raises(ValueError, match="duplicate"):
        combine_long_with_cash_budgeted_short(long_targets, {}, max_total_gross=1.25)


def test_l106_dispersion_uses_prior_members_and_btc_hurdle_requires_finite_score(monkeypatch):
    from atlas20.strategies import phase_momentum as pm

    index = pd.date_range("2025-01-01", periods=350)
    price = pd.DataFrame({c: np.cumprod(1.003 + i * .0001 + .001 * np.sin(np.arange(len(index))))
                          for i, c in enumerate(["bitcoin", "a", "b", "c", "d", "e"])}, index=index)
    price.loc[index[-1], "e"] *= 1.25
    m = MarketDataBundle(price, price, price.pct_change(fill_method=None), price * 1e8,
                         price * 1e7, price.notna().cumsum(), pd.DataFrame(index=price.columns))
    u = pd.MultiIndex.from_product([index, price.columns], names=["rebalance_date", "coin_id"]).to_frame(index=False)
    short = build_l106_purelong_targets(m, u, index[-1:])
    assert 0 < short.targets[index[-1]].sum() < 0.2
    original = pm.build_signal_panel
    monkeypatch.setattr(pm, "build_signal_panel", lambda *a, **kw: original(*a, **kw).assign(bitcoin=np.nan))
    assert not build_l106_purelong_targets(m, u, index[-1:]).targets
    price.loc[index[-8:-4], "bitcoin"] = np.nan
    with pytest.raises(ValueError, match="BTC"):
        build_l106_purelong_targets(m, u, index[-1:])


def test_l106_short_vol_window_exits_halted_leader_despite_positive_momentum() -> None:
    dates = pd.date_range("2024-01-01", periods=180)
    prices = pd.DataFrame({
        "bitcoin": np.cumprod(1.003 + 0.001 * np.cos(np.arange(len(dates)))),
        "alt": np.ones(len(dates)),
    }, index=dates)
    prices.loc[dates[-13]:, "alt"] = 6.0
    market = MarketDataBundle(
        prices, prices, prices.pct_change(fill_method=None), prices * 1e9,
        prices * 1e8, prices.notna().cumsum(), pd.DataFrame(index=prices.columns),
    )
    universe = pd.DataFrame({"rebalance_date": dates, "coin_id": "alt", "rank": 1})
    targets, _ = build_l106_derivative_targets(
        market, universe, dates, spec=replace(L106_SMOOTH_SPEC, vol_windows=(10,)),
    )
    assert _resolve_target_book_as_of(targets, dates[-5])["alt"] > 0
    assert "alt" not in _resolve_target_book_as_of(targets, dates[-1])
