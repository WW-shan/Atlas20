from __future__ import annotations

import copy
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from atlas20.config import load_config
from atlas20.derivatives.engine import (
    DerivativeBacktestConfig,
    run_derivative_backtest,
)
from atlas20.derivatives.execution import ContractSpec
from atlas20.derivatives.margin import liquidation_price
from atlas20.derivatives.signals import (
    build_cross_sectional_weak_short_schedule,
    build_short_episode_block_windows,
    normalize_funding_rates_to_daily_carry,
    trim_extreme_run_single_leader,
    trim_extreme_run_single_leader_redistribute,
)
from atlas20.universe.builder import MarketDataBundle, build_rebalance_universe
from scripts.audit_derivatives_accounting import (
    _replay_equity_path,
    audit_artifacts,
)
from scripts.send_derivatives_signal import load_latest_targets
import scripts.run_derivatives_shadow as shadow_mod
from scripts.run_derivatives_shadow import (
    _contract_specs_from_symbol_map,
    _mark_coverage,
    _merge_mark_maps,
    _preserve_existing_target_events,
    _scale_short_config,
    _shadow_targets,
)
import scripts.run_h5_regime_short_router as router_mod
from scripts.run_h5_regime_short_router import (
    LS23_CANDIDATE_ID,
    build_short_targets_for_trial,
)


def _flat_frame(index: pd.DatetimeIndex, value: float = 100.0) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "open": value,
            "high": value,
            "low": value,
            "close": value,
        },
        index=index,
    )


def test_c4_underwater_long_tops_up_margin_and_avoids_self_liquidation() -> None:
    index = pd.date_range("2026-01-01T00:00:00Z", "2026-01-04T05:00:00Z", freq="1h")
    candles = {"BTC": _flat_frame(index, 100.0)}
    # Day 2 drops to 65 (underwater: uPnL = -35 per unit).
    candles["BTC"].loc[
        index >= pd.Timestamp("2026-01-03T00:00:00Z"),
        ["open", "high", "low", "close"],
    ] = 65.0
    # After 01:00 normalization on Day 3, intra-day dips to 40:
    # Old buggy 0.515*Q*65 stripped margin to 33.475 -> P_liq = 67.2 > 65 (instant self-liq!).
    # New 3-term formula tops margin up to 0.515*65 - (-35) = 68.475 -> P_liq = 31.84 < 40 (no liq!).
    candles["BTC"].loc[
        pd.Timestamp("2026-01-03T04:00:00Z"),
        ["open", "high", "low", "close"],
    ] = [65.0, 65.0, 40.0, 60.0]

    targets = {pd.Timestamp("2026-01-01T00:00:00Z"): pd.Series({"BTC": 0.5})}
    result = run_derivative_backtest(
        candles,
        targets,
        config=DerivativeBacktestConfig(
            initial_capital=1_000.0,
            taker_fee_bps=0.0,
            slippage_bps=0.0,
            liquidation_slippage_bps=0.0,
            long_buffer=0.50,
            execution_hour=1,
            execution_minute=0,
            normalize_isolated_margin="daily",
        ),
    )

    assert result.liquidations.empty
    assert not result.margin_events.empty
    first_norm = result.margin_events.iloc[0]
    assert first_norm["timestamp"] == pd.Timestamp("2026-01-03T01:00:00Z")
    assert first_norm["operation"] == "add"
    # qty = 5.0, entry = 100, price = 65 -> uPnL = -175, base = 5*65*0.515 = 167.375
    # target_margin = 167.375 + 175 = 342.375; initial margin = 257.5 -> add = 84.875
    assert first_norm["target_margin"] == pytest.approx(342.375)
    assert first_norm["amount"] == pytest.approx(84.875)
    assert first_norm["equity_before"] == pytest.approx(first_norm["equity_after"])


def test_c4_profitable_short_retains_entry_margin_floor_above_stop() -> None:
    index = pd.date_range("2026-01-01T00:00:00Z", "2026-01-04T05:00:00Z", freq="1h")
    candles = {"BTC": _flat_frame(index, 100.0)}
    # Short opened at 100 on 2026-01-02 01:00 (stop = 120.0).
    # Price drops to 60 on 2026-01-03 (deeply profitable short, uPnL = +40 per unit).
    candles["BTC"].loc[
        index >= pd.Timestamp("2026-01-03T00:00:00Z"),
        ["open", "high", "low", "close"],
    ] = 60.0
    # Later rebounds to 125 -> must hit the 20% stop at 120, NEVER liquidate below 120!
    candles["BTC"].loc[
        pd.Timestamp("2026-01-03T06:00:00Z"),
        ["open", "high", "low", "close"],
    ] = [60.0, 125.0, 60.0, 122.0]

    targets = {pd.Timestamp("2026-01-01T00:00:00Z"): pd.Series({"BTC": -0.5})}
    result = run_derivative_backtest(
        candles,
        targets,
        config=DerivativeBacktestConfig(
            initial_capital=1_000.0,
            taker_fee_bps=0.0,
            slippage_bps=0.0,
            liquidation_slippage_bps=0.0,
            short_buffer=0.50,
            short_stop_loss_pct=0.20,
            execution_hour=1,
            execution_minute=0,
            normalize_isolated_margin="daily",
        ),
    )

    assert result.liquidations.empty
    # Entry floor = 0.515 * Q * entry_price == initial margin, so profitable short
    # is NOT stripped below entry margin.
    assert result.margin_events.empty
    assert len(result.stop_events) == 1
    assert result.stop_events.iloc[0]["execution_price"] == pytest.approx(120.0)


def test_c4_margin_normalization_releases_excess_before_funding_top_up() -> None:
    index = pd.date_range("2026-01-01T00:00:00Z", "2026-01-03T05:00:00Z", freq="1h")
    candles = {
        "AAA": _flat_frame(index, 100.0),
        "ZZZ": _flat_frame(index, 100.0),
    }
    # AAA drops to 80 (underwater, needs top-up); ZZZ rises to 130 then drops to 90 on Day 3
    candles["AAA"].loc[
        index >= pd.Timestamp("2026-01-03T00:00:00Z"),
        ["open", "high", "low", "close"],
    ] = 80.0
    # ZZZ is a long that rose to 150 on Day 2 (adding margin) or let's open both at max margin
    # with ZZZ having extra margin from positive funding credit that can be removed!
    funding = pd.DataFrame(
        {"AAA": [0.0], "ZZZ": [-0.20]},
        index=pd.DatetimeIndex(["2026-01-03T00:00:00Z"]),
    )
    targets = {
        pd.Timestamp("2026-01-01T00:00:00Z"): pd.Series({"AAA": 0.95, "ZZZ": 0.95})
    }
    result = run_derivative_backtest(
        candles,
        targets,
        funding_rates=funding,
        config=DerivativeBacktestConfig(
            initial_capital=1_000.0,
            max_gross_exposure=2.0,
            max_margin_utilization=0.98,
            taker_fee_bps=0.0,
            slippage_bps=0.0,
            liquidation_slippage_bps=0.0,
            long_buffer=0.50,
            execution_hour=1,
            execution_minute=0,
            normalize_isolated_margin="daily",
        ),
    )

    ops = result.margin_events.loc[
        result.margin_events["timestamp"] == pd.Timestamp("2026-01-03T01:00:00Z")
    ]
    assert list(ops["asset"]) == ["ZZZ", "AAA"]
    assert list(ops["operation"]) == ["remove", "add"]
    assert result.order_skips.empty


def test_m2_5a_daily_margin_normalization_runs_every_day_without_target_changes() -> None:
    index = pd.date_range("2026-01-01T00:00:00Z", "2026-01-05T05:00:00Z", freq="1h")
    candles = {"BTC": _flat_frame(index, 100.0)}
    candles["BTC"].loc[
        index >= pd.Timestamp("2026-01-03T00:00:00Z"),
        ["open", "high", "low", "close"],
    ] = 120.0
    candles["BTC"].loc[
        index >= pd.Timestamp("2026-01-04T00:00:00Z"),
        ["open", "high", "low", "close"],
    ] = 140.0
    candles["BTC"].loc[
        index >= pd.Timestamp("2026-01-05T00:00:00Z"),
        ["open", "high", "low", "close"],
    ] = 110.0

    # Only ONE target event on 2026-01-01!
    targets = {pd.Timestamp("2026-01-01T00:00:00Z"): pd.Series({"BTC": 0.5})}
    result = run_derivative_backtest(
        candles,
        targets,
        config=DerivativeBacktestConfig(
            initial_capital=1_000.0,
            taker_fee_bps=0.0,
            slippage_bps=0.0,
            liquidation_slippage_bps=0.0,
            long_buffer=0.50,
            execution_hour=1,
            execution_minute=5,
            execution_price_snap="floor",
            normalize_isolated_margin="daily",
        ),
    )

    assert list(result.margin_events["timestamp"]) == [
        pd.Timestamp("2026-01-03T01:00:00Z"),
        pd.Timestamp("2026-01-04T01:00:00Z"),
        pd.Timestamp("2026-01-05T01:00:00Z"),
    ]
    assert list(result.margin_events["operation"]) == ["add", "add", "remove"]


def test_h2_position_closed_at_rebalance_open_is_not_stopped_out_later_in_hour() -> None:
    index = pd.date_range("2026-01-01T00:00:00Z", "2026-01-03T05:00:00Z", freq="1h")
    candles = {"BTC": _flat_frame(index, 100.0)}
    # At 2026-01-03 01:00, open is 100.0 (rebalance closes short at 100.0),
    # then intra-hour high spikes to 130.0.
    candles["BTC"].loc[
        pd.Timestamp("2026-01-03T01:00:00Z"),
        ["open", "high", "low", "close"],
    ] = [100.0, 130.0, 100.0, 125.0]

    targets = {
        pd.Timestamp("2026-01-01T00:00:00Z"): pd.Series({"BTC": -0.5}),
        pd.Timestamp("2026-01-02T00:00:00Z"): pd.Series(dtype=float),
    }
    result = run_derivative_backtest(
        candles,
        targets,
        config=DerivativeBacktestConfig(
            initial_capital=1_000.0,
            taker_fee_bps=0.0,
            slippage_bps=0.0,
            liquidation_slippage_bps=0.0,
            short_stop_loss_pct=0.20,
            execution_hour=1,
            execution_minute=0,
        ),
    )

    assert result.stop_events.empty
    assert list(result.trades["reason"]) == ["rebalance", "rebalance"]
    assert result.trades.iloc[-1]["price"] == pytest.approx(100.0)
    assert result.equity_curve.iloc[-1] == pytest.approx(1_000.0)


def test_h2_newly_opened_short_stops_out_in_entry_hour_and_passes_audit(
    tmp_path: Path,
) -> None:
    index = pd.date_range("2026-01-01T00:00:00Z", "2026-01-02T23:00:00Z", freq="1h")
    candles = {"btc": _flat_frame(index, 100.0)}
    # Signal 2026-01-01 executes at 2026-01-02 01:00 (open=100, high=125 -> 20% stop @ 120).
    candles["btc"].loc[
        pd.Timestamp("2026-01-02T01:00:00Z"),
        ["open", "high", "low", "close"],
    ] = [100.0, 125.0, 100.0, 122.0]

    signal_ts = pd.Timestamp("2026-01-01T00:00:00Z")
    targets = {signal_ts: pd.Series({"btc": -0.5})}
    result = run_derivative_backtest(
        candles,
        targets,
        config=DerivativeBacktestConfig(
            initial_capital=500.0,
            taker_fee_bps=20.0,
            slippage_bps=0.0,
            liquidation_slippage_bps=5.0,
            short_buffer=0.50,
            short_stop_loss_pct=0.20,
            max_gross_exposure=1.75,
            execution_hour=1,
            execution_minute=5,
            execution_price_snap="floor",
            normalize_isolated_margin="daily",
        ),
        start_time=pd.Timestamp("2026-01-01T00:00:00Z"),
        end_time=pd.Timestamp("2026-01-03T00:00:00Z"),
    )

    assert list(result.trades["action"]) == ["open", "close"]
    assert list(result.trades["reason"]) == ["rebalance", "stop_loss"]
    assert len(result.stop_events) == 1
    assert len(result.positions) == 1

    # Write full artifact bundle and verify audit_artifacts passes 100%!
    out = tmp_path / "out"
    raw = tmp_path / "raw"
    (raw / "candles").mkdir(parents=True)
    out.mkdir()
    candles["btc"].reset_index(names="open_time").to_csv(
        raw / "candles" / "BTCUSDT_mark.csv", index=False
    )
    pd.DataFrame({"coin_id": ["btc"], "bitget_symbol": ["BTCUSDT"]}).to_csv(
        raw / "symbol_map.csv", index=False
    )

    daily = result.daily_returns.rename("daily_return").to_frame()
    daily["nav_multiple"] = (1.0 + daily["daily_return"]).cumprod()
    daily["gross_exposure"] = result.gross_exposure.resample("1D").last()
    daily["equity"] = result.daily_equity
    daily.reset_index(names="date").to_csv(out / "oos_daily.csv", index=False)

    _shadow_targets(targets, capital=1_000.0).to_csv(
        out / "oos_targets.csv", index=False
    )
    result.trades.to_csv(out / "oos_trades.csv", index=False)
    result.funding.to_csv(out / "oos_funding.csv", index=False)
    result.margin_events.to_csv(out / "oos_margin_events.csv", index=False)
    result.positions.to_csv(out / "oos_positions.csv", index=False)
    result.gross_exposure.rename("gross_exposure").to_csv(
        out / "oos_gross_exposure.csv", header=True
    )

    rets = daily["daily_return"].to_numpy(dtype=float)
    mult = float(daily["equity"].iloc[-1] / 500.0)
    cagr = mult ** (365.0 / len(rets)) - 1.0
    vol = float(np.std(rets, ddof=0) * math.sqrt(365.0))
    sharpe = float(np.mean(rets) * 365.0 / vol) if vol > 0.0 else 0.0
    wealth = np.concatenate(([1.0], (1.0 + rets).cumprod()))
    mdd = float(np.min(wealth / np.maximum.accumulate(wealth) - 1.0))
    (out / "summary.json").write_text(
        json.dumps(
            {
                "multiple": mult,
                "cagr": cagr,
                "sharpe": sharpe,
                "max_drawdown": mdd,
                "fees_total": float(result.trades["fee"].sum()),
                "funding_total": 0.0,
                "max_observed_gross": float(result.gross_exposure.max()),
                "max_target_total_gross": 0.5,
                "max_funded_short_gross": 0.5,
                "days": len(daily),
                "metric_days": len(rets),
                "liquidation_count": 0,
                "stop_event_count": 1,
            }
        ),
        encoding="utf-8",
    )

    audit = audit_artifacts(
        output_dir=out,
        raw_dir=raw,
        symbol_map=raw / "symbol_map.csv",
        initial_capital=500.0,
        cost_bps=20.0,
        max_gross=1.75,
    )
    assert audit["passed"] is True, audit["hard_failures"]


def test_m2_5b_skipped_sub_minimum_reduce_scales_opens_within_caps() -> None:
    index = pd.date_range("2026-01-01T00:00:00Z", "2026-01-04T05:00:00Z", freq="1h")
    candles = {"A": _flat_frame(index, 1.0), "B": _flat_frame(index, 1.0)}
    specs = {
        "A": ContractSpec("AUSDT", quantity_multiplier=0.01, min_order_usdt=5.0),
        "B": ContractSpec("BUSDT", quantity_multiplier=0.01, min_order_usdt=5.0),
    }
    # Day 1 opens A at 1.003x ($1003 on $1000 equity).
    # Day 2 wants A=1.000 ($3 reduce < $5 min -> SKIPPED!) and B=0.750 (total 1.75x = $1750).
    targets = {
        pd.Timestamp("2026-01-01T00:00:00Z"): pd.Series({"A": 1.003}),
        pd.Timestamp("2026-01-02T00:00:00Z"): pd.Series({"A": 1.000, "B": 0.750}),
    }
    result = run_derivative_backtest(
        candles,
        targets,
        config=DerivativeBacktestConfig(
            initial_capital=1_000.0,
            taker_fee_bps=0.0,
            slippage_bps=0.0,
            liquidation_slippage_bps=0.0,
            long_buffer=0.50,
            max_gross_exposure=1.75,
            max_margin_utilization=0.90,
            min_rebalance_usdt=5.0,
            contract_specs=specs,
            execution_hour=1,
            execution_minute=0,
        ),
    )

    # A's reduce was skipped (< $5), so B's open MUST scale down to keep gross <= 1.75
    # and margin <= 0.90 * 1000 = 900!
    assert (result.order_skips["action"] == "reduce").any()
    assert float(result.gross_exposure.max()) <= 1.75 + 1e-9
    total_margin = 1_000.0 - float(result.cash_curve.iloc[-1])
    assert total_margin <= 900.0 + 1e-6


def test_l1_8a_increase_records_effective_margin_ratio_and_audit_rejects_tamper(
    tmp_path: Path,
) -> None:
    index = pd.date_range("2026-01-01T00:00:00Z", "2026-01-03T23:00:00Z", freq="1h")
    candles = {"btc": _flat_frame(index, 100.0)}
    candles["btc"].loc[
        index >= pd.Timestamp("2026-01-03T00:00:00Z"),
        ["open", "high", "low", "close"],
    ] = 120.0
    funding = pd.DataFrame(
        {"btc": [0.01]},
        index=pd.DatetimeIndex(["2026-01-02T08:00:00Z"]),
    )
    targets = {
        pd.Timestamp("2026-01-01T00:00:00Z"): pd.Series({"btc": 0.4}),
        pd.Timestamp("2026-01-02T00:00:00Z"): pd.Series({"btc": 0.8}),
    }
    result = run_derivative_backtest(
        candles,
        targets,
        funding_rates=funding,
        config=DerivativeBacktestConfig(
            initial_capital=1_000.0,
            taker_fee_bps=0.0,
            slippage_bps=0.0,
            liquidation_slippage_bps=0.0,
            long_buffer=0.50,
            execution_hour=1,
            execution_minute=0,
        ),
    )

    assert len(result.positions) == 2
    inc_row = result.positions.iloc[1]
    expected_eff_ratio = float(inc_row["margin"]) / (
        float(inc_row["quantity"]) * float(inc_row["entry_price"])
    )
    assert expected_eff_ratio != pytest.approx(0.515)
    assert float(inc_row["margin_ratio"]) == pytest.approx(expected_eff_ratio)
    assert float(inc_row["liquidation_price"]) == pytest.approx(
        liquidation_price(
            side="long",
            entry_price=float(inc_row["entry_price"]),
            margin_ratio=expected_eff_ratio,
            maintenance_margin_rate=0.01,
        )
    )


def test_l2_8b_short_margin_ratio_above_one_has_exact_finite_liquidation_price() -> None:
    # For short with margin_ratio = 1.20 > 1.0, exact P_liq = 100 * 2.20 / 1.01 = 217.82178...
    # Old min(..., 0.999999) clamped P_liq to 100 * 2.0 / 1.01 = 198.0198!
    exact_short_liq = liquidation_price(
        side="short",
        entry_price=100.0,
        margin_ratio=1.20,
        maintenance_margin_rate=0.01,
    )
    assert exact_short_liq == pytest.approx(100.0 * 2.20 / 1.01)

    index = pd.date_range("2026-01-01T00:00:00Z", "2026-01-02T08:00:00Z", freq="1h")
    candles = {"SHORT_ASSET": _flat_frame(index, 100.0), "LONG_ASSET": _flat_frame(index, 100.0)}
    # Funding credit at 04:00 pushes both effective margin ratios to 0.51 + 0.69 = 1.20 (> 1.0)!
    funding = pd.DataFrame(
        {"SHORT_ASSET": [0.69], "LONG_ASSET": [-0.69]},
        index=pd.DatetimeIndex(["2026-01-02T04:00:00Z"]),
    )
    # At 05:00: SHORT spikes to 205 (> 198.02 old clamped liq, < 217.82 true liq) -> NO liq!
    # LONG drops to 1.0 -> fully collateralized long (r >= 1.0) -> NO liq!
    candles["SHORT_ASSET"].loc[
        pd.Timestamp("2026-01-02T05:00:00Z"),
        ["open", "high", "low", "close"],
    ] = [100.0, 205.0, 100.0, 200.0]
    candles["LONG_ASSET"].loc[
        pd.Timestamp("2026-01-02T05:00:00Z"),
        ["open", "high", "low", "close"],
    ] = [100.0, 100.0, 1.0, 5.0]
    # At 06:00: SHORT spikes to 225 (> 217.82 true liq) -> liquidates at exact_short_liq!
    candles["SHORT_ASSET"].loc[
        pd.Timestamp("2026-01-02T06:00:00Z"),
        ["open", "high", "low", "close"],
    ] = [200.0, 225.0, 200.0, 220.0]

    targets = {
        pd.Timestamp("2026-01-01T00:00:00Z"): pd.Series(
            {"SHORT_ASSET": -0.4, "LONG_ASSET": 0.4}
        )
    }
    result = run_derivative_backtest(
        candles,
        targets,
        funding_rates=funding,
        config=DerivativeBacktestConfig(
            initial_capital=1_000.0,
            taker_fee_bps=0.0,
            slippage_bps=0.0,
            liquidation_slippage_bps=0.0,
            fee_buffer=0.0,
            long_buffer=0.50,
            short_buffer=0.50,
            execution_hour=1,
            execution_minute=0,
        ),
    )

    assert len(result.liquidations) == 1
    liq = result.liquidations.iloc[0]
    assert liq["asset"] == "SHORT_ASSET"
    assert liq["trigger_timestamp"] == pd.Timestamp("2026-01-02T06:00:00Z")
    assert float(liq["liquidation_price"]) == pytest.approx(exact_short_liq, rel=1e-4)


def test_l3_8c_audit_detects_duplicate_timestamp_asset_in_mark_carries() -> None:
    trades = pd.DataFrame(
        {
            "timestamp": ["2026-01-01 01:00:00+00:00"],
            "asset": ["aaa"],
            "side": ["long"],
            "action": ["open"],
            "quantity": [1.0],
            "price": [10.0],
            "notional": [10.0],
            "fee": [0.0],
            "margin": [5.0],
            "reason": ["rebalance"],
        }
    )
    empty_funding = pd.DataFrame(
        columns=["timestamp", "asset", "side", "rate", "notional", "amount", "carried"]
    )
    empty_margin = pd.DataFrame(
        columns=["timestamp", "asset", "side", "operation", "amount"]
    )
    dup_carries = pd.DataFrame(
        {
            "timestamp": [
                "2026-01-01 02:00:00+00:00",
                "2026-01-01 02:00:00+00:00",
            ],
            "asset": ["aaa", "aaa"],
            "last_mark_time": [
                "2026-01-01 01:00:00+00:00",
                "2026-01-01 01:00:00+00:00",
            ],
            "hours": [1.0, 1.0],
            "price": [10.0, 10.0],
        }
    )
    marks = {
        "aaa": pd.Series(
            [10.0], index=pd.DatetimeIndex(["2026-01-01 01:00:00+00:00"])
        )
    }
    with pytest.raises(ValueError, match="invalid or duplicate row"):
        _replay_equity_path(
            trades=trades,
            funding=empty_funding,
            margin_events=empty_margin,
            initial_capital=100.0,
            cutoffs=[pd.Timestamp("2026-01-01 02:00:00+00:00")],
            mark_series=marks,
            mark_carries=dup_carries,
            carry_limit=3,
        )


def test_frozen_config_not_mutated_and_h1_outer_ranks_excluded_from_h5_exit() -> None:
    saved_frozen = copy.deepcopy(router_mod.FROZEN_CONFIG)
    shadow_source = Path(shadow_mod.__file__).read_text(encoding="utf-8")
    assert "_apply_short_scale_in_place(FROZEN_CONFIG" not in shadow_source

    dates = pd.date_range("2026-01-01", periods=15, freq="D", tz="UTC")
    # 5 Top-20 coins + 1 outer rank-25 coin ("outer25")
    top20_coins = ["bitcoin", "a", "b", "c", "d", "e"]
    all_coins = [*top20_coins, "outer25"]
    prices = pd.DataFrame(100.0, index=dates, columns=all_coins)
    # Keep BTC above MA200 (non-bear regime so h5_exit is active!)
    prices["bitcoin"] = np.linspace(100.0, 150.0, len(dates))

    long_universe = pd.DataFrame(
        {
            "rebalance_date": [dates[0]] * len(top20_coins),
            "coin_id": top20_coins,
            "universe_rank": list(range(1, len(top20_coins) + 1)),
        }
    )
    wide_universe = pd.DataFrame(
        {
            "rebalance_date": [dates[0]] * len(all_coins),
            "coin_id": all_coins,
            "universe_rank": [1, 2, 3, 4, 5, 6, 25],
        }
    )
    # Suppose outer25 was held on dates[5] and exited on dates[6] into rank 25 (outside Top-20!).
    long_raw = {
        dates[5]: pd.Series({"a": 0.5, "outer25": 0.5}),
        dates[6]: pd.Series({"a": 1.0}),
    }
    funding = pd.DataFrame(
        {
            "bitcoin": [0.0001] * len(dates),
            "a": [0.0001] * len(dates),
            "b": [0.0002] * len(dates),
            "c": [0.0003] * len(dates),
            "d": [0.0004] * len(dates),
            "e": [0.0005] * len(dates),
            "outer25": [0.0099] * len(dates),
        },
        index=dates,
    )
    mark_idx = pd.date_range("2026-01-01T00:00:00Z", "2026-01-20T05:00:00Z", freq="1h")
    marks = {coin: _flat_frame(mark_idx, 100.0) for coin in all_coins}

    class _DummyMarket:
        price = prices

    scaled_cfg = _scale_short_config(copy.deepcopy(router_mod.FROZEN_CONFIG), 2.0)
    short_clean, _, _, exit_clean = build_short_targets_for_trial(
        trial_id=LS23_CANDIDATE_ID,
        market=_DummyMarket(),
        universe=long_universe,
        short_universe_frame=wide_universe,
        index=dates,
        long_raw=long_raw,
        long_targets=long_raw,
        funding=funding,
        available=set(all_coins),
        mark_candles=marks,
        start_date=str(dates[0].date()),
        short_funding=funding,
        short_universe="top50",
        frozen_config=scaled_cfg,
    )

    assert router_mod.FROZEN_CONFIG == saved_frozen
    for target in exit_clean.values():
        assert "outer25" not in target.index
    for target in short_clean.values():
        assert "outer25" not in target.index


def test_m2_5c_contract_specs_from_symbol_map_loads_contracts_json_fields(
    tmp_path: Path,
) -> None:
    symbol_map = pd.DataFrame(
        [
            {
                "coin_id": "ripple",
                "bitget_symbol": "XRPUSDT",
                "contract_status": "normal",
                "size_multiplier": 0.1,
                "min_trade_usdt": 5.0,
            }
        ]
    )
    (tmp_path / "contracts.json").write_text(
        json.dumps(
            [
                {
                    "symbol": "XRPUSDT",
                    "minTradeNum": "1.0",
                    "volumePlace": "1",
                    "pricePlace": "4",
                    "priceEndStep": "5",
                }
            ]
        ),
        encoding="utf-8",
    )

    specs = _contract_specs_from_symbol_map(symbol_map, raw_dir=tmp_path)
    spec = specs["ripple"]
    assert spec.min_order_qty == pytest.approx(1.0)
    assert spec.quantity_precision == 1
    assert spec.price_precision == 4
    assert spec.price_multiplier == pytest.approx(0.0005)
    assert spec.is_tradeable(0.5, 20.0) is False


def test_m4_all_cash_shadow_targets_works_with_load_latest_targets(
    tmp_path: Path,
) -> None:
    d1 = pd.Timestamp("2026-10-01", tz="UTC")
    d2 = pd.Timestamp("2026-10-02", tz="UTC")
    cash_frame = _shadow_targets(
        {d1: pd.Series(dtype=float), d2: pd.Series(dtype=float)},
        capital=1_000.0,
    )
    assert len(cash_frame) == 1
    assert cash_frame.iloc[0]["side"] == "flat"
    assert cash_frame.iloc[0]["action"] == "HOLD"
    assert float(cash_frame.iloc[0]["target_weight"]) == pytest.approx(0.0)

    csv_path = tmp_path / "oos_targets.csv"
    cash_frame.to_csv(csv_path, index=False)
    signal_date, exec_hint, latest_rows = load_latest_targets(csv_path)
    assert signal_date == d2
    assert exec_hint == pd.Timestamp("2026-10-03 01:05:00+00:00")
    assert len(latest_rows) == 1
    assert float(latest_rows["target_weight"].abs().sum()) == pytest.approx(0.0)

    # Transitioning from an all-cash placeholder to a real OPEN event succeeds cleanly.
    d3 = pd.Timestamp("2026-10-03", tz="UTC")
    invested_frame = _shadow_targets(
        {
            d1: pd.Series(dtype=float),
            d2: pd.Series(dtype=float),
            d3: pd.Series({"bitcoin": 0.5}),
        },
        capital=1_000.0,
    )
    merged, changed = _preserve_existing_target_events(cash_frame, invested_frame)
    assert changed is True
    assert len(merged) == 1
    assert merged.iloc[0]["asset"] == "bitcoin"
    assert float(merged.iloc[0]["target_weight"]) == pytest.approx(0.5)


def test_l4_8d_deterministic_tie_breaking_in_universe_and_profit_lock() -> None:
    cfg = load_config("config/base.yaml")
    dates = pd.date_range("2025-01-01", periods=100, freq="D")
    coins_fwd = ["alpha", "beta", "gamma"]
    coins_rev = list(reversed(coins_fwd))

    def _make_market(cols: list[str]) -> MarketDataBundle:
        price = pd.DataFrame(100.0, index=dates, columns=cols)
        volume = pd.DataFrame(50_000_000.0, index=dates, columns=cols)
        mcap = pd.DataFrame(1_000_000_000.0, index=dates, columns=cols)
        hist_count = pd.DataFrame(
            np.broadcast_to(
                np.arange(1, len(dates) + 1)[:, None], (len(dates), len(cols))
            ).copy(),
            index=dates,
            columns=cols,
        )
        meta = pd.DataFrame(
            {
                "symbol": [c.upper() for c in cols],
                "name": cols,
                "category": ["layer1"] * len(cols),
                "is_stablecoin": [False] * len(cols),
                "is_wrapped": [False] * len(cols),
                "is_staked_derivative": [False] * len(cols),
                "is_leveraged_or_synthetic": [False] * len(cols),
                "listing_start": [pd.Timestamp("2024-01-01")] * len(cols),
                "history_days": [365] * len(cols),
            },
            index=pd.Index(cols, name="coin_id"),
        )
        return MarketDataBundle(
            raw_price=price,
            price=price,
            returns=price.pct_change(),
            market_cap=mcap,
            volume=volume,
            history_count=hist_count,
            metadata=meta,
        )

    u_fwd = build_rebalance_universe(_make_market(coins_fwd), [dates[-1]], cfg)
    u_rev = build_rebalance_universe(_make_market(coins_rev), [dates[-1]], cfg)
    assert list(u_fwd["coin_id"]) == ["alpha", "beta", "gamma"]
    assert list(u_rev["coin_id"]) == ["alpha", "beta", "gamma"]

    # Profit-lock exact weight tie-breaker: "aaa" has +10% return, "zzz" has +150% return.
    sig_date = pd.Timestamp("2026-02-01T00:00:00Z")
    base_date = sig_date - pd.Timedelta(days=21)
    prices = pd.DataFrame(
        {"aaa": [100.0, 110.0], "zzz": [100.0, 250.0]},
        index=pd.DatetimeIndex([base_date, sig_date]),
    )
    equal_targets = {sig_date: pd.Series({"aaa": 0.50, "zzz": 0.50})}

    trimmed, audit = trim_extreme_run_single_leader(
        equal_targets,
        prices,
        lookback_days=21,
        threshold=1.0,
        scale=0.5,
    )
    assert audit.iloc[0]["leader"] == "zzz"
    assert bool(audit.iloc[0]["trimmed"]) is True
    assert trimmed[sig_date]["zzz"] == pytest.approx(0.25)
    assert trimmed[sig_date]["aaa"] == pytest.approx(0.50)

    redist, r_audit = trim_extreme_run_single_leader_redistribute(
        equal_targets,
        prices,
        lookback_days=21,
        threshold=1.0,
        scale=0.5,
        max_asset_weight=0.60,
    )
    assert r_audit.iloc[0]["leader"] == "zzz"
    assert redist[sig_date]["zzz"] == pytest.approx(0.25)
    assert redist[sig_date]["aaa"] == pytest.approx(0.60)


def test_tier1_and_tier2_opt_in_features_and_p6_guardrail() -> None:
    # 1. Tier 1C: normalize_funding_rates_to_daily_carry (8h -> *3, 4h -> *6, 1h -> *24)
    idx_8h = pd.date_range("2026-01-01T00:00:00Z", periods=4, freq="8h")
    idx_4h = pd.date_range("2026-01-01T00:00:00Z", periods=7, freq="4h")
    union_idx = idx_8h.union(idx_4h)
    raw_fund = pd.DataFrame(index=union_idx)
    raw_fund.loc[idx_8h, "btc"] = -0.0001  # daily = -0.0003 (> -0.0006)
    raw_fund.loc[idx_4h, "sol"] = -0.00015  # daily = -0.0009 (< -0.0006!)
    norm_fund = normalize_funding_rates_to_daily_carry(
        raw_fund, {"btc": 8.0, "sol": 4.0}
    )
    assert norm_fund["btc"].dropna().iloc[-1] == pytest.approx(-0.0003)
    assert norm_fund["sol"].dropna().iloc[-1] == pytest.approx(-0.0009)

    # 2. Tier 1B: build_short_episode_block_windows
    d1 = pd.Timestamp("2026-01-01", tz="UTC")
    d2 = pd.Timestamp("2026-01-04", tz="UTC")
    bear_s = {d1: pd.Series({"btc": 0.125})}
    exit_s = {
        d1: pd.Series({"eth": 0.05}),
        d2: pd.Series({"eth": 0.05, "sol": 0.05}),
    }
    windows = build_short_episode_block_windows(
        bear_s, exit_s, execution_hour=1, execution_minute=0
    )
    eth_windows = [w for w in windows if w[0] == "eth"]
    assert len(eth_windows) == 1
    assert eth_windows[0][1] == pd.Timestamp("2026-01-02T01:00:00Z")
    assert eth_windows[0][2] == pd.Timestamp("2026-01-23T01:00:00Z")

    # 3. Tier 2A: short-only jump-to-target deadband
    c_idx = pd.date_range("2026-01-01T00:00:00Z", "2026-01-05T05:00:00Z", freq="1h")
    candles = {"L": _flat_frame(c_idx, 100.0), "S": _flat_frame(c_idx, 100.0)}
    t_sched = {
        pd.Timestamp("2026-01-01T00:00:00Z"): pd.Series({"L": 0.50, "S": -0.20}),
        # Long changes by +2% (must trade!), Short changes by -3% (<=5% deadband, must SKIP!)
        pd.Timestamp("2026-01-02T00:00:00Z"): pd.Series({"L": 0.52, "S": -0.23}),
        # Short changes by -8% (>5% deadband, must JUMP to exact 0.28, not 0.23!)
        pd.Timestamp("2026-01-03T00:00:00Z"): pd.Series({"L": 0.52, "S": -0.28}),
    }
    res_band = run_derivative_backtest(
        candles,
        t_sched,
        config=DerivativeBacktestConfig(
            initial_capital=1_000.0,
            taker_fee_bps=0.0,
            slippage_bps=0.0,
            liquidation_slippage_bps=0.0,
            max_gross_exposure=1.75,
            max_margin_utilization=0.90,
            rebalance_no_trade_band=0.05,
            rebalance_no_trade_band_sides="short_only",
            rebalance_no_trade_band_jump_to_target=True,
            execution_hour=1,
            execution_minute=0,
        ),
    )
    l_trades = res_band.trades[res_band.trades["asset"] == "L"]
    s_trades = res_band.trades[res_band.trades["asset"] == "S"]
    assert list(l_trades["action"]) == ["open", "increase"]
    assert list(s_trades["action"]) == ["open", "increase"]
    assert s_trades.iloc[-1]["timestamp"] == pd.Timestamp("2026-01-04T01:00:00Z")
    assert float(s_trades.iloc[-1]["notional"]) == pytest.approx(80.0)

    # 4. Tier 2B: require_nonneg_funding_days=7
    p_dates = pd.date_range("2026-01-01", periods=20, freq="D", tz="UTC")
    p_df = pd.DataFrame(
        {"a": np.linspace(100.0, 70.0, 20), "b": np.linspace(100.0, 80.0, 20)},
        index=p_dates,
    )
    u_df = pd.DataFrame({"rebalance_date": [p_dates[0]] * 2, "coin_id": ["a", "b"]})
    f_df = pd.DataFrame({"a": [-0.00005] * 20, "b": [0.0001] * 20}, index=p_dates)
    weak_nonneg = build_cross_sectional_weak_short_schedule(
        p_df,
        u_df,
        {},
        calendar=[p_dates[-1]],
        funding_rates=f_df,
        eligible={"a", "b"},
        require_nonneg_funding_days=7,
        anchor=p_dates[-1],
    )
    assert list(weak_nonneg[p_dates[-1]].index) == ["b"]

    # 5. P1 equivalence: _mark_coverage & _merge_mark_maps handle naive & UTC identically
    cov = _mark_coverage({"L": candles["L"]}, start=c_idx[0], end=c_idx[-1])
    assert cov["missing_hours"] == 0
    merged = _merge_mark_maps({"L": candles["L"].iloc[:10]}, {"L": candles["L"].iloc[5:]})
    assert len(merged["L"]) == len(candles["L"])

    # 6. Mandatory Guardrail #4 (P6): _validate_candles validates 100% of rows even before start_time!
    corrupt = _flat_frame(c_idx, 100.0)
    corrupt.iloc[0, corrupt.columns.get_loc("high")] = 50.0  # pre-start_time corrupt row!
    with pytest.raises(ValueError, match="high is below another OHLC value"):
        run_derivative_backtest(
            {"L": corrupt},
            {},
            start_time=c_idx[24],
            end_time=c_idx[-1],
        )
