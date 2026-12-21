from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from atlas20.derivatives.signals import (
    bear_regime,
    build_derivative_targets,
    funding_filter,
    scale_long_targets,
    weakest_top20,
)


def test_scale_long_targets_applies_leverage_and_gross_cap() -> None:
    targets = {pd.Timestamp("2026-01-01", tz="UTC"): pd.Series({"BTC": 0.8, "ETH": 0.2})}

    scaled = scale_long_targets(targets, leverage=1.25, max_gross=1.25)

    assert scaled[pd.Timestamp("2026-01-01", tz="UTC")].sum() == pytest.approx(1.25)
    assert scaled[pd.Timestamp("2026-01-01", tz="UTC")]["BTC"] == pytest.approx(1.0)


def test_scale_long_targets_caps_above_max_gross() -> None:
    targets = {pd.Timestamp("2026-01-01", tz="UTC"): pd.Series({"BTC": 1.0})}

    scaled = scale_long_targets(targets, leverage=2.0, max_gross=1.25)

    assert scaled[pd.Timestamp("2026-01-01", tz="UTC")]["BTC"] == pytest.approx(1.25)


def test_bear_regime_requires_below_ma_and_negative_30d_return() -> None:
    index = pd.date_range("2025-01-01", periods=260, freq="D", tz="UTC")
    close = pd.Series(100.0, index=index)
    close.iloc[-30:] = 80.0

    regime = bear_regime(close, ma_window=200, return_window=30)

    assert bool(regime.iloc[-1]) is True
    assert bool(regime.iloc[210]) is False


def test_funding_filter_fails_closed_when_fewer_than_three_settlements() -> None:
    funding = pd.DataFrame(
        {"BTC": [0.0001, 0.0001]},
        index=pd.DatetimeIndex(["2026-01-01T00:00:00Z", "2026-01-01T08:00:00Z"]),
    )

    assert funding_filter(funding, "BTC", as_of=pd.Timestamp("2026-01-02T00:00:00Z")) is False


def test_funding_filter_uses_mean_of_last_three_settlements() -> None:
    funding = pd.DataFrame(
        {"BTC": [-0.00005, 0.0001, 0.0001]},
        index=pd.DatetimeIndex(
            [
                "2026-01-01T00:00:00Z",
                "2026-01-01T08:00:00Z",
                "2026-01-01T16:00:00Z",
            ]
        ),
    )

    assert funding_filter(
        funding,
        "BTC",
        as_of=pd.Timestamp("2026-01-02T00:00:00Z"),
        threshold=-0.0001,
    ) is True


def test_funding_filter_matches_a_coin_id_case_insensitively() -> None:
    funding = pd.DataFrame(
        {"bitcoin": [0.0001, 0.0001, 0.0001]},
        index=pd.DatetimeIndex(
            [
                "2026-01-01T00:00:00Z",
                "2026-01-01T08:00:00Z",
                "2026-01-01T16:00:00Z",
            ]
        ),
    )

    assert funding_filter(funding, "BITCOIN", as_of=pd.Timestamp("2026-01-02T00:00:00Z")) is True


def test_weakest_top20_uses_only_members_and_30d_return() -> None:
    index = pd.date_range("2026-01-01", periods=31, freq="D", tz="UTC")
    prices = pd.DataFrame(
        {
            "BTC": [100.0] * 31,
            "ETH": [100.0] * 31,
            "SOL": [100.0] * 31,
        },
        index=index,
    )
    prices.loc[index[-1], "ETH"] = 80.0
    prices.loc[index[-1], "SOL"] = 70.0
    universe = pd.DataFrame(
        {
            "rebalance_date": [index[-1]] * 2,
            "coin_id": ["BTC", "ETH"],
        }
    )

    assert weakest_top20(prices, universe, index[-1], eligible={"BTC", "ETH", "SOL"}) == "ETH"


def test_build_derivative_targets_adds_short_only_in_bear_regime() -> None:
    dates = pd.date_range("2025-01-01", periods=260, freq="D", tz="UTC")
    btc = pd.Series(100.0, index=dates)
    btc.iloc[-30:] = 80.0
    prices = pd.DataFrame({"BTC": btc, "ETH": btc}, index=dates)
    prices.loc[dates[-1], "ETH"] = 70.0
    universe = pd.DataFrame(
        {
            "rebalance_date": [dates[-1], dates[-1]],
            "coin_id": ["BTC", "ETH"],
        }
    )
    long_targets = {dates[-1]: pd.Series({"BTC": 0.5, "ETH": 0.5})}
    funding = pd.DataFrame(
        {"BTC": [0.0001] * 3, "ETH": [0.0001] * 3},
        index=pd.DatetimeIndex(
            [
                dates[-2].replace(hour=0),
                dates[-2].replace(hour=8),
                dates[-2].replace(hour=16),
            ]
        ),
    )

    combined = build_derivative_targets(
        long_targets,
        btc_close=btc,
        universe=universe,
        prices=prices,
        funding_rates=funding,
        leverage=1.25,
        max_gross=1.5,
        short_asset="weakest",
        short_weight=0.25,
        eligible={"BTC", "ETH"},
    )

    target = combined[dates[-1]]
    assert target["ETH"] == pytest.approx(0.5 * 1.25 - 0.25)
    assert target["BTC"] == pytest.approx(0.5 * 1.25)


def _short_overlay_fixture() -> tuple[pd.Timestamp, pd.Series, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    dates = pd.date_range("2025-01-01", periods=260, freq="D", tz="UTC")
    btc = pd.Series(100.0, index=dates)
    btc.iloc[-30:] = 80.0
    prices = pd.DataFrame({"BTC": btc, "ETH": btc}, index=dates)
    prices.loc[dates[-1], "ETH"] = 70.0
    universe = pd.DataFrame(
        {"rebalance_date": [dates[-1], dates[-1]], "coin_id": ["BTC", "ETH"]}
    )
    funding = pd.DataFrame(
        {"BTC": [0.0001] * 3, "ETH": [0.0001] * 3},
        index=pd.DatetimeIndex(
            [
                dates[-2].replace(hour=0),
                dates[-2].replace(hour=8),
                dates[-2].replace(hour=16),
            ]
        ),
    )
    return dates[-1], btc, prices, universe, funding


def test_build_derivative_targets_replace_mode_goes_cash_plus_short_in_bear() -> None:
    date, btc, prices, universe, funding = _short_overlay_fixture()
    long_targets = {date: pd.Series({"BTC": 0.5, "ETH": 0.5})}

    combined = build_derivative_targets(
        long_targets,
        btc_close=btc,
        universe=universe,
        prices=prices,
        funding_rates=funding,
        leverage=1.25,
        max_gross=1.5,
        short_asset="weakest",
        short_weight=0.25,
        eligible={"BTC", "ETH"},
        short_mode="replace",
    )

    target = combined[date]
    assert target["ETH"] == pytest.approx(-0.25)
    assert target.get("BTC", 0.0) == pytest.approx(0.0)
    assert target.abs().sum() == pytest.approx(0.25)


def test_build_derivative_targets_flat_only_does_not_short_a_live_long_book() -> None:
    date, btc, prices, universe, funding = _short_overlay_fixture()
    long_targets = {date: pd.Series({"BTC": 0.5, "ETH": 0.5})}

    combined = build_derivative_targets(
        long_targets,
        btc_close=btc,
        universe=universe,
        prices=prices,
        funding_rates=funding,
        leverage=1.25,
        max_gross=1.5,
        short_asset="weakest",
        short_weight=0.25,
        eligible={"BTC", "ETH"},
        short_mode="flat-only",
    )

    target = combined[date]
    assert target["ETH"] == pytest.approx(0.5 * 1.25)
    assert target["BTC"] == pytest.approx(0.5 * 1.25)


def test_build_derivative_targets_flat_only_shorts_when_the_book_is_cash() -> None:
    date, btc, prices, universe, funding = _short_overlay_fixture()
    long_targets = {date: pd.Series(dtype=float)}

    combined = build_derivative_targets(
        long_targets,
        btc_close=btc,
        universe=universe,
        prices=prices,
        funding_rates=funding,
        leverage=1.25,
        max_gross=1.5,
        short_asset="weakest",
        short_weight=0.25,
        eligible={"BTC", "ETH"},
        short_mode="flat-only",
    )

    assert combined[date]["ETH"] == pytest.approx(-0.25)


def test_build_derivative_targets_rejects_an_unknown_short_mode() -> None:
    date, btc, prices, universe, funding = _short_overlay_fixture()

    with pytest.raises(ValueError, match="short_mode"):
        build_derivative_targets(
            {date: pd.Series({"BTC": 0.5})},
            btc_close=btc,
            universe=universe,
            prices=prices,
            funding_rates=funding,
            leverage=1.25,
            max_gross=1.5,
            short_asset="BTC",
            short_weight=0.25,
            short_mode="unknown",
        )


def test_build_derivative_targets_skips_a_fixed_short_outside_eligible_universe() -> None:
    date, btc, prices, universe, funding = _short_overlay_fixture()

    combined = build_derivative_targets(
        {date: pd.Series(dtype=float)},
        btc_close=btc,
        universe=universe,
        prices=prices,
        funding_rates=funding,
        leverage=1.25,
        max_gross=1.25,
        short_asset="BTC",
        short_weight=0.25,
        eligible={"ETH"},
        short_mode="flat-only",
    )

    assert combined[date].empty


def test_build_derivative_targets_requires_fixed_short_to_be_a_pit_top20_member() -> None:
    date, btc, prices, universe, funding = _short_overlay_fixture()
    # BTC is tradeable but the point-in-time universe contains only ETH.
    universe = universe.loc[universe["coin_id"].eq("ETH")].copy()

    combined = build_derivative_targets(
        {date: pd.Series(dtype=float)},
        btc_close=btc,
        universe=universe,
        prices=prices,
        funding_rates=funding,
        leverage=1.25,
        max_gross=1.25,
        short_asset="BTC",
        short_weight=0.25,
        eligible={"BTC", "ETH"},
        short_mode="flat-only",
    )

    assert combined[date].empty


def test_build_derivative_targets_can_evaluate_short_regime_on_every_calendar_day() -> None:
    dates = pd.date_range("2025-01-01", periods=260, freq="D", tz="UTC")
    btc = pd.Series(100.0, index=dates)
    btc.iloc[-30:] = 80.0
    prices = pd.DataFrame({"BTC": btc, "ETH": btc}, index=dates)
    prices.loc[dates[-1], "ETH"] = 70.0
    universe = pd.DataFrame(
        {"rebalance_date": [dates[-1], dates[-1]], "coin_id": ["BTC", "ETH"]}
    )
    funding = pd.DataFrame(
        {"BTC": [0.0001] * 3, "ETH": [0.0001] * 3},
        index=pd.DatetimeIndex(
            [
                dates[-2].replace(hour=0),
                dates[-2].replace(hour=8),
                dates[-2].replace(hour=16),
            ]
        ),
    )
    # The H5 long book only has an event on the first day. The short regime
    # starts later, so the short must still be evaluated on the later date.
    long_targets = {dates[0]: pd.Series({"ETH": 1.0})}

    combined = build_derivative_targets(
        long_targets,
        btc_close=btc,
        universe=universe,
        prices=prices,
        funding_rates=funding,
        leverage=1.25,
        max_gross=1.5,
        short_asset="BTC",
        short_weight=0.25,
        eligible={"BTC", "ETH"},
        short_mode="additive",
        calendar=dates,
    )

    assert combined[dates[-1]]["BTC"] == pytest.approx(-0.25)
    assert combined[dates[-1]]["ETH"] == pytest.approx(1.25)


def test_build_derivative_targets_does_not_short_during_h5_warmup() -> None:
    dates = pd.date_range("2025-01-01", periods=260, freq="D", tz="UTC")
    btc = pd.Series(100.0, index=dates)
    btc.iloc[-30:] = 80.0
    prices = pd.DataFrame({"BTC": btc, "ETH": btc}, index=dates)
    universe = pd.DataFrame(
        {"rebalance_date": [dates[-1], dates[-1]], "coin_id": ["BTC", "ETH"]}
    )
    funding = pd.DataFrame(
        {"BTC": [0.0001] * 3, "ETH": [0.0001] * 3},
        index=pd.DatetimeIndex(
            [
                dates[-2].replace(hour=0),
                dates[-2].replace(hour=8),
                dates[-2].replace(hour=16),
            ]
        ),
    )
    long_targets = {dates[-1]: pd.Series(dtype=float)}

    combined = build_derivative_targets(
        long_targets,
        btc_close=btc,
        universe=universe,
        prices=prices,
        funding_rates=funding,
        leverage=1.25,
        max_gross=1.25,
        short_asset="BTC",
        short_weight=0.25,
        eligible={"BTC", "ETH"},
        short_mode="flat-only",
        calendar=dates,
    )

    assert combined[dates[0]].empty


def test_build_derivative_targets_cross_sectional_short_excludes_long_book() -> None:
    dates = pd.date_range("2024-12-01", periods=45, freq="D", tz="UTC")
    signal_date = dates[21]
    btc = pd.Series(100.0, index=dates)
    prices = pd.DataFrame({"BTC": btc, "ETH": btc, "SOL": btc}, index=dates)
    prices.loc[signal_date, "BTC"] = 70.0
    prices.loc[signal_date, "SOL"] = 80.0
    universe = pd.DataFrame(
        {
            "rebalance_date": [dates[0]] * 3,
            "coin_id": ["BTC", "ETH", "SOL"],
        }
    )
    funding = pd.DataFrame(
        {"BTC": [0.0001] * 3, "ETH": [0.0001] * 3, "SOL": [0.0001] * 3},
        index=pd.DatetimeIndex(
            [
                dates[20].replace(hour=0),
                dates[20].replace(hour=8),
                dates[20].replace(hour=16),
            ]
        ),
    )
    long_targets = {dates[0]: pd.Series({"BTC": 0.5, "ETH": 0.5})}

    combined = build_derivative_targets(
        long_targets,
        btc_close=btc,
        universe=universe,
        prices=prices,
        funding_rates=funding,
        leverage=1.25,
        max_gross=1.5,
        short_asset="weakest",
        short_weight=0.25,
        eligible={"BTC", "ETH", "SOL"},
        short_mode="cross-sectional",
        calendar=dates,
        cross_sectional_lookback=14,
        cross_sectional_rebalance_days=7,
        cross_sectional_anchor=dates[0],
    )

    target = combined[signal_date]
    assert target["BTC"] == pytest.approx(0.625)
    assert target["ETH"] == pytest.approx(0.625)
    assert target["SOL"] == pytest.approx(-0.25)


def test_build_derivative_targets_cross_sectional_entry_gate_keeps_book_long_only() -> None:
    dates = pd.date_range("2024-12-01", periods=45, freq="D", tz="UTC")
    signal_date = dates[21]
    prices = pd.DataFrame(
        {"BTC": 100.0, "ETH": 100.0, "SOL": 100.0, "ADA": 100.0},
        index=dates,
    )
    prices.loc[signal_date, "SOL"] = 70.0
    prices.loc[signal_date, "ADA"] = 75.0
    universe = pd.DataFrame(
        {"rebalance_date": [dates[0]] * 4, "coin_id": ["BTC", "ETH", "SOL", "ADA"]}
    )
    funding = pd.DataFrame(
        {coin: [0.0001] * 3 for coin in prices.columns},
        index=pd.DatetimeIndex(
            [
                dates[20].replace(hour=0),
                dates[20].replace(hour=8),
                dates[20].replace(hour=16),
            ]
        ),
    )

    combined = build_derivative_targets(
        {dates[0]: pd.Series({"ETH": 1.0})},
        btc_close=prices["BTC"],
        universe=universe,
        prices=prices,
        funding_rates=funding,
        leverage=1.25,
        max_gross=1.5,
        short_asset="weakest",
        short_weight=0.25,
        eligible=set(prices.columns),
        short_mode="cross-sectional",
        calendar=dates,
        cross_sectional_lookback=14,
        cross_sectional_rebalance_days=7,
        cross_sectional_short_count=2,
        cross_sectional_anchor=dates[0],
        cross_sectional_entry_allowed=lambda date: False,
    )

    assert combined
    assert all((target >= 0.0).all() for target in combined.values())


def test_build_derivative_targets_cross_sectional_basket_splits_total_weight() -> None:
    dates = pd.date_range("2024-12-01", periods=45, freq="D", tz="UTC")
    signal_date = dates[21]
    prices = pd.DataFrame(
        {
            "BTC": 100.0,
            "ETH": 100.0,
            "SOL": 100.0,
            "ADA": 100.0,
        },
        index=dates,
    )
    prices.loc[signal_date, "BTC"] = 80.0
    prices.loc[signal_date, "SOL"] = 70.0
    prices.loc[signal_date, "ADA"] = 75.0
    universe = pd.DataFrame(
        {
            "rebalance_date": [dates[0]] * 4,
            "coin_id": ["BTC", "ETH", "SOL", "ADA"],
        }
    )
    funding = pd.DataFrame(
        {coin: [0.0001] * 3 for coin in ["BTC", "ETH", "SOL", "ADA"]},
        index=pd.DatetimeIndex(
            [
                dates[20].replace(hour=0),
                dates[20].replace(hour=8),
                dates[20].replace(hour=16),
            ]
        ),
    )

    combined = build_derivative_targets(
        {dates[0]: pd.Series({"ETH": 1.0})},
        btc_close=prices["BTC"],
        universe=universe,
        prices=prices,
        funding_rates=funding,
        leverage=1.25,
        max_gross=1.5,
        short_asset="weakest",
        short_weight=0.25,
        eligible={"BTC", "ETH", "SOL", "ADA"},
        short_mode="cross-sectional",
        calendar=dates,
        cross_sectional_lookback=14,
        cross_sectional_rebalance_days=7,
        cross_sectional_short_count=2,
        cross_sectional_anchor=dates[0],
    )

    target = combined[signal_date]
    assert target["SOL"] == pytest.approx(-0.125)
    assert target["ADA"] == pytest.approx(-0.125)
    assert "BTC" not in target.index


def _cross_sectional_hold_band_fixture(
    second_current: dict[str, float],
) -> tuple[
    pd.DatetimeIndex,
    pd.Timestamp,
    pd.Timestamp,
    pd.DataFrame,
    pd.DataFrame,
    pd.DataFrame,
    pd.DataFrame,
]:
    dates = pd.date_range("2025-01-01", periods=20, freq="D", tz="UTC")
    first_signal = dates[7]
    second_signal = dates[14]
    assets = ["LONG", "A", "B", "C", "D", "E", "F"]
    prices = pd.DataFrame(100.0, index=dates, columns=assets)
    prices.loc[first_signal, ["A", "B", "C", "D", "E", "F"]] = [
        50.0,
        60.0,
        70.0,
        80.0,
        90.0,
        100.0,
    ]
    prices.loc[second_signal, list(second_current)] = list(second_current.values())
    universe = pd.DataFrame(
        {
            "rebalance_date": [dates[0]] * len(assets),
            "coin_id": assets,
        }
    )
    funding = pd.DataFrame(
        {asset: [0.0001] * 3 for asset in assets},
        index=pd.DatetimeIndex(
            [
                dates[0].replace(hour=0),
                dates[0].replace(hour=8),
                dates[0].replace(hour=16),
            ]
        ),
    )
    long_targets = {dates[0]: pd.Series({"LONG": 1.0})}
    return (
        dates,
        first_signal,
        second_signal,
        prices,
        universe,
        funding,
        long_targets,
    )


def test_cross_sectional_hold_band_retains_incumbents_inside_bottom_four_of_eight() -> None:
    (
        dates,
        first_signal,
        second_signal,
        prices,
        universe,
        funding,
        long_targets,
    ) = _cross_sectional_hold_band_fixture(
        {"A": 55.0, "B": 70.0, "C": 80.0, "D": 82.0, "E": 110.0, "F": 120.0}
    )

    combined = build_derivative_targets(
        long_targets,
        btc_close=prices["LONG"],
        universe=universe,
        prices=prices,
        funding_rates=funding,
        leverage=1.25,
        max_gross=1.5,
        short_asset="weakest",
        short_weight=0.25,
        eligible=set(prices.columns),
        short_mode="cross-sectional",
        calendar=dates,
        cross_sectional_lookback=7,
        cross_sectional_rebalance_days=7,
        cross_sectional_short_count=2,
        cross_sectional_hold_rank=4,
        cross_sectional_anchor=dates[0],
    )

    assert combined[first_signal]["A"] == pytest.approx(-0.125)
    assert combined[first_signal]["B"] == pytest.approx(-0.125)
    assert second_signal not in combined


def test_cross_sectional_hold_band_replaces_incumbents_outside_bottom_four_of_eight() -> None:
    (
        dates,
        first_signal,
        second_signal,
        prices,
        universe,
        funding,
        long_targets,
    ) = _cross_sectional_hold_band_fixture(
        {"A": 70.0, "B": 90.0, "C": 80.0, "D": 82.0, "E": 100.0, "F": 105.0}
    )

    combined = build_derivative_targets(
        long_targets,
        btc_close=prices["LONG"],
        universe=universe,
        prices=prices,
        funding_rates=funding,
        leverage=1.25,
        max_gross=1.5,
        short_asset="weakest",
        short_weight=0.25,
        eligible=set(prices.columns),
        short_mode="cross-sectional",
        calendar=dates,
        cross_sectional_lookback=7,
        cross_sectional_rebalance_days=7,
        cross_sectional_short_count=2,
        cross_sectional_hold_rank=4,
        cross_sectional_anchor=dates[0],
    )

    assert combined[first_signal]["A"] == pytest.approx(-0.125)
    assert combined[first_signal]["B"] == pytest.approx(-0.125)
    target = combined[second_signal]
    assert target["D"] == pytest.approx(-0.125)
    assert target["F"] == pytest.approx(-0.125)
    assert "A" not in target.index
    assert "B" not in target.index


def test_cross_sectional_hold_rank_cannot_be_smaller_than_entry_count() -> None:
    (
        dates,
        _,
        _,
        prices,
        universe,
        funding,
        long_targets,
    ) = _cross_sectional_hold_band_fixture(
        {"A": 55.0, "B": 70.0, "C": 80.0, "D": 82.0, "E": 110.0, "F": 120.0}
    )

    with pytest.raises(ValueError, match="cross_sectional_hold_rank"):
        build_derivative_targets(
            long_targets,
            btc_close=prices["LONG"],
            universe=universe,
            prices=prices,
            funding_rates=funding,
            leverage=1.25,
            max_gross=1.5,
            short_asset="weakest",
            short_weight=0.25,
            eligible=set(prices.columns),
            short_mode="cross-sectional",
            calendar=dates,
            cross_sectional_lookback=7,
            cross_sectional_rebalance_days=7,
            cross_sectional_short_count=2,
            cross_sectional_hold_rank=1,
            cross_sectional_anchor=dates[0],
        )


def test_combine_sleeve_targets_forward_fills_and_scales_all_sleeves() -> None:
    from atlas20.derivatives.signals import combine_sleeve_targets

    d1 = pd.Timestamp("2026-01-01", tz="UTC")
    d2 = pd.Timestamp("2026-01-02", tz="UTC")
    h5 = {d1: pd.Series({"bitcoin": 0.40})}
    h4 = {d1: pd.Series({"ethereum": 0.50})}
    short = {d2: pd.Series({"solana": 1.00})}

    combined = combine_sleeve_targets(
        {
            "h5": (h5, 1.0),
            "h4": (h4, 0.2),
            "sector_short": (short, -0.2),
        },
        max_gross=0.50,
    )

    assert combined[d1]["bitcoin"] == pytest.approx(0.40)
    assert combined[d1]["ethereum"] == pytest.approx(0.10)
    target = combined[d2]
    assert target["bitcoin"] == pytest.approx(0.40 * 0.50 / 0.70)
    assert target["ethereum"] == pytest.approx(0.10 * 0.50 / 0.70)
    assert target["solana"] == pytest.approx(-0.20 * 0.50 / 0.70)
    assert target.abs().sum() == pytest.approx(0.50)


def test_build_cash_sleeve_targets_uses_frozen_weights() -> None:
    from atlas20.derivatives.signals import build_cash_sleeve_targets

    date = pd.Timestamp("2026-01-01", tz="UTC")
    combined = build_cash_sleeve_targets(
        {date: pd.Series({"bitcoin": 0.30})},
        {date: pd.Series({"ethereum": 0.50})},
        {date: pd.Series({"solana": 1.00})},
    )

    target = combined[date]
    assert target["bitcoin"] == pytest.approx(0.30)
    assert target["ethereum"] == pytest.approx(0.10)
    assert target["solana"] == pytest.approx(-0.20)
    assert target.abs().sum() == pytest.approx(0.60)


def test_combine_sleeve_targets_by_total_gross_counts_both_sides_before_netting() -> None:
    from atlas20.derivatives.signals import combine_sleeve_targets_by_total_gross

    date = pd.Timestamp("2026-01-01", tz="UTC")
    combined = combine_sleeve_targets_by_total_gross(
        {
            "long": ({date: pd.Series({"bitcoin": 0.80})}, 1.0),
            "short": ({date: pd.Series({"bitcoin": 0.40})}, -1.0),
        },
        max_gross=0.60,
    )

    assert combined[date]["bitcoin"] == pytest.approx(0.20)
    assert combined[date].abs().sum() == pytest.approx(0.20)


def test_build_monthly_sector_short_targets_uses_frozen_one_x_short() -> None:
    from atlas20.derivatives.signals import build_monthly_sector_short_targets

    date = pd.Timestamp("2026-01-01", tz="UTC")
    combined = build_monthly_sector_short_targets(
        {date: pd.Series({"bitcoin": 0.40})},
        {date: pd.Series({"ethereum": 1.00})},
    )

    target = combined[date]
    scale = 0.95 / 1.40
    assert target["bitcoin"] == pytest.approx(0.40 * scale)
    assert target["ethereum"] == pytest.approx(-1.00 * scale)
    assert target.abs().sum() == pytest.approx(0.95)


def test_total_gross_composition_exposes_unscaled_sleeve_audit() -> None:
    from atlas20.derivatives.signals import combine_sleeve_targets_by_total_gross_with_audit

    date = pd.Timestamp("2026-01-01", tz="UTC")
    targets, audit = combine_sleeve_targets_by_total_gross_with_audit(
        {
            "long": ({date: pd.Series({"bitcoin": 0.80})}, 1.0),
            "short": ({date: pd.Series({"bitcoin": 0.40})}, -1.0),
        },
        max_gross=0.60,
    )

    assert targets[date]["bitcoin"] == pytest.approx(0.20)
    row = audit.loc[date]
    assert row["long_gross"] == pytest.approx(0.80)
    assert row["short_gross"] == pytest.approx(0.40)
    assert row["total_gross"] == pytest.approx(1.20)
    assert row["scale"] == pytest.approx(0.50)
    assert row["scaled_total_gross"] == pytest.approx(0.60)


def test_build_exit_short_schedule_holds_and_expires_exited_assets() -> None:
    from atlas20.derivatives.signals import build_exit_short_schedule

    d1 = pd.Timestamp("2026-01-01", tz="UTC")
    d2 = pd.Timestamp("2026-01-02", tz="UTC")
    d7 = pd.Timestamp("2026-01-07", tz="UTC")
    h5 = {
        d1: pd.Series({"bitcoin": 0.5, "ethereum": 0.5}),
        d2: pd.Series({"bitcoin": 0.5}),
        d7: pd.Series({"bitcoin": 0.5}),
    }
    eligible = {d1: {"bitcoin", "ethereum"}, d2: {"bitcoin", "ethereum"}, d7: {"bitcoin"}}

    short = build_exit_short_schedule(
        h5,
        holding_days=5,
        eligible_by_date=eligible,
    )

    assert short[d2]["ethereum"] == pytest.approx(1.0)
    assert d7 in short
    assert short[d7].empty


def test_build_exit_short_schedule_closes_on_reentry() -> None:
    from atlas20.derivatives.signals import build_exit_short_schedule

    d1 = pd.Timestamp("2026-01-01", tz="UTC")
    d2 = pd.Timestamp("2026-01-02", tz="UTC")
    d3 = pd.Timestamp("2026-01-03", tz="UTC")
    h5 = {
        d1: pd.Series({"bitcoin": 0.5, "ethereum": 0.5}),
        d2: pd.Series({"bitcoin": 0.5}),
        d3: pd.Series({"bitcoin": 0.5, "ethereum": 0.5}),
    }
    eligible = {date: {"bitcoin", "ethereum"} for date in (d1, d2, d3)}

    short = build_exit_short_schedule(
        h5,
        holding_days=5,
        eligible_by_date=eligible,
    )

    assert short[d2]["ethereum"] == pytest.approx(1.0)
    assert short[d3].empty


def test_cash_budgeted_short_never_reduces_the_long_book() -> None:
    from atlas20.derivatives.signals import combine_long_with_cash_budgeted_short

    date = pd.Timestamp("2026-01-01", tz="UTC")
    combined, audit = combine_long_with_cash_budgeted_short(
        {date: pd.Series({"bitcoin": 0.80})},
        {date: pd.Series({"ethereum": 0.50})},
        max_total_gross=0.95,
    )

    target = combined[date]
    assert target["bitcoin"] == pytest.approx(0.80)
    assert target["ethereum"] == pytest.approx(-0.15)
    row = audit.loc[date]
    assert row["long_gross"] == pytest.approx(0.80)
    assert row["requested_short_gross"] == pytest.approx(0.50)
    assert row["funded_short_gross"] == pytest.approx(0.15)
    assert row["total_gross"] == pytest.approx(0.95)


def test_cash_budgeted_short_scales_only_when_long_alone_exceeds_cap() -> None:
    from atlas20.derivatives.signals import combine_long_with_cash_budgeted_short

    date = pd.Timestamp("2026-01-01", tz="UTC")
    combined, audit = combine_long_with_cash_budgeted_short(
        {date: pd.Series({"bitcoin": 0.98})},
        {date: pd.Series({"ethereum": 0.50})},
        max_total_gross=0.95,
    )

    assert combined[date]["bitcoin"] == pytest.approx(0.95)
    assert "ethereum" not in combined[date]
    row = audit.loc[date]
    assert row["long_scale"] == pytest.approx(0.95 / 0.98)
    assert row["funded_short_gross"] == pytest.approx(0.0)
    assert row["total_gross"] == pytest.approx(0.95)


def test_build_exit_short_schedule_can_use_fixed_per_asset_weight() -> None:
    from atlas20.derivatives.signals import build_exit_short_schedule

    d1 = pd.Timestamp("2026-01-01", tz="UTC")
    d2 = pd.Timestamp("2026-01-02", tz="UTC")
    h5 = {
        d1: pd.Series({"bitcoin": 0.5, "ethereum": 0.5}),
        d2: pd.Series({"bitcoin": 0.5}),
    }
    eligible = {d1: {"bitcoin", "ethereum"}, d2: {"bitcoin", "ethereum"}}

    short = build_exit_short_schedule(
        h5,
        holding_days=5,
        eligible_by_date=eligible,
        per_asset_weight=0.025,
    )

    assert short[d2]["ethereum"] == pytest.approx(0.025)
    assert short[d2].sum() == pytest.approx(0.025)


def test_weak_short_schedule_selects_bottom_four_on_fixed_weekly_grid() -> None:
    from atlas20.derivatives.signals import build_cross_sectional_weak_short_schedule

    dates = pd.date_range("2026-01-01", periods=22, freq="D", tz="UTC")
    slopes = {"a": 0.0, "b": 2.0, "c": -1.0, "d": -2.0, "e": -3.0, "f": -4.0}
    prices = pd.DataFrame(
        {name: [100.0 + slope * i for i in range(len(dates))] for name, slope in slopes.items()},
        index=dates,
    )
    anchor = dates[14]
    universe = pd.DataFrame(
        {"rebalance_date": [anchor] * 6, "coin_id": list(prices.columns)}
    )
    h5 = {anchor: pd.Series({"a": 0.5})}
    funding = pd.DataFrame(
        0.0,
        index=dates[11:15],
        columns=prices.columns,
    )

    schedule = build_cross_sectional_weak_short_schedule(
        prices,
        universe,
        h5,
        calendar=dates,
        funding_rates=funding,
        eligible=set(prices.columns),
        short_available=lambda asset, date: True,
        anchor=anchor,
    )

    assert sorted(schedule) == [anchor, dates[21]]
    assert set(schedule[anchor].index) == {"c", "d", "e", "f"}
    assert schedule[anchor].sum() == pytest.approx(0.10)
    assert "a" not in schedule[anchor].index


def test_weak_short_schedule_excludes_missing_funding() -> None:
    from atlas20.derivatives.signals import build_cross_sectional_weak_short_schedule

    dates = pd.date_range("2026-01-01", periods=22, freq="D", tz="UTC")
    slopes = {"a": 0.0, "b": 2.0, "c": -1.0, "d": -2.0, "e": -4.0}
    prices = pd.DataFrame(
        {name: [100.0 + slope * i for i in range(len(dates))] for name, slope in slopes.items()},
        index=dates,
    )
    anchor = dates[14]
    universe = pd.DataFrame(
        {"rebalance_date": [anchor] * 5, "coin_id": list(prices.columns)}
    )
    funding = pd.DataFrame(
        0.0,
        index=dates[11:15],
        columns=["a", "b", "c", "d"],
    )

    schedule = build_cross_sectional_weak_short_schedule(
        prices,
        universe,
        {anchor: pd.Series({"a": 0.5})},
        calendar=dates,
        funding_rates=funding,
        eligible=set(prices.columns),
        short_available=lambda asset, date: True,
        anchor=anchor,
    )

    assert "e" not in schedule[anchor].index
    assert len(schedule[anchor]) == 3
    assert schedule[anchor].sum() == pytest.approx(0.075)


def test_combine_fixed_risk_short_schedules_uses_max_not_sum() -> None:
    from atlas20.derivatives.signals import combine_fixed_risk_short_schedules

    d1 = pd.Timestamp("2026-01-01", tz="UTC")
    d2 = pd.Timestamp("2026-01-02", tz="UTC")
    combined = combine_fixed_risk_short_schedules(
        {
            "exit": {
                d1: pd.Series({"ethereum": 0.025, "solana": 0.025}),
                d2: pd.Series({"ethereum": 0.025}),
            },
            "weak": {d1: pd.Series({"ethereum": 0.025, "cardano": 0.025})},
        },
        per_asset_weight=0.025,
    )

    assert combined[d1]["ethereum"] == pytest.approx(0.025)
    assert combined[d1]["solana"] == pytest.approx(0.025)
    assert combined[d1]["cardano"] == pytest.approx(0.025)
    assert combined[d1].sum() == pytest.approx(0.075)
    assert set(combined[d2].index) == {"ethereum", "cardano"}


def test_combine_fixed_risk_short_schedules_emits_empty_close_event() -> None:
    from atlas20.derivatives.signals import combine_fixed_risk_short_schedules

    d1 = pd.Timestamp("2026-01-01", tz="UTC")
    d2 = pd.Timestamp("2026-01-02", tz="UTC")
    combined = combine_fixed_risk_short_schedules(
        {"exit": {d1: pd.Series({"ethereum": 0.025}), d2: pd.Series(dtype=float)}},
        per_asset_weight=0.025,
    )

    assert combined[d2].empty


def test_funding_rank_percentile_uses_pit_top20_cross_section() -> None:
    from atlas20.derivatives.signals import funding_rank_percentile

    date = pd.Timestamp("2026-01-10", tz="UTC")
    funding = pd.DataFrame(
        {
            "a": [0.0001],
            "b": [0.0002],
            "c": [0.0003],
            "d": [0.0004],
            "e": [0.0005],
        },
        index=[date],
    )
    universe = pd.DataFrame(
        {"rebalance_date": [date] * 5, "coin_id": list(funding.columns)}
    )

    rank = funding_rank_percentile(
        funding,
        universe,
        "e",
        as_of=date,
        eligible=set(funding.columns),
    )

    assert rank == pytest.approx(1.0)


def test_funding_rank_percentile_fails_closed_below_min_assets() -> None:
    from atlas20.derivatives.signals import funding_rank_percentile

    date = pd.Timestamp("2026-01-10", tz="UTC")
    funding = pd.DataFrame({"a": [0.0001], "b": [0.0002]}, index=[date])
    universe = pd.DataFrame(
        {"rebalance_date": [date] * 2, "coin_id": ["a", "b"]}
    )

    rank = funding_rank_percentile(
        funding,
        universe,
        "b",
        as_of=date,
        eligible={"a", "b"},
    )

    assert rank is None


def test_build_exit_short_schedule_applies_entry_predicate() -> None:
    from atlas20.derivatives.signals import build_exit_short_schedule

    d1 = pd.Timestamp("2026-01-01", tz="UTC")
    d2 = pd.Timestamp("2026-01-02", tz="UTC")
    h5 = {
        d1: pd.Series({"bitcoin": 0.5, "ethereum": 0.5}),
        d2: pd.Series({"bitcoin": 0.5}),
    }
    eligible = {d1: {"bitcoin", "ethereum"}, d2: {"bitcoin", "ethereum"}}

    short = build_exit_short_schedule(
        h5,
        holding_days=5,
        eligible_by_date=eligible,
        per_asset_weight=0.025,
        entry_allowed=lambda asset, date: False,
    )

    assert short[d2].empty


def test_funding_mean_uses_only_the_point_in_time_lookback_window() -> None:
    from atlas20.derivatives.signals import funding_mean

    as_of = pd.Timestamp("2026-01-10T00:00:00Z")
    funding = pd.DataFrame(
        {"ASSET": [0.0001, 0.0003, 0.0005]},
        index=pd.DatetimeIndex(
            [
                "2026-01-02T00:00:00Z",
                "2026-01-08T00:00:00Z",
                "2026-01-09T00:00:00Z",
            ]
        ),
    )

    mean = funding_mean(funding, "asset", as_of=as_of, lookback_days=7)

    assert mean == pytest.approx(0.0004)


def test_high_funding_short_schedule_selects_positive_non_h5_names() -> None:
    from atlas20.derivatives.signals import build_cross_sectional_funding_short_schedule

    date = pd.Timestamp("2026-01-10T00:00:00Z")
    assets = ["BTC", "ETH", "SOL", "ADA", "XRP", "DOGE"]
    funding = pd.DataFrame(
        {
            "BTC": [0.0005, 0.0005],
            "ETH": [0.0006, 0.0006],
            "SOL": [0.0004, 0.0004],
            "ADA": [0.0003, 0.0003],
            "XRP": [0.0002, 0.0002],
            "DOGE": [-0.0001, -0.0001],
        },
        index=pd.DatetimeIndex(["2026-01-08T00:00:00Z", "2026-01-09T00:00:00Z"]),
    )
    universe = pd.DataFrame({"rebalance_date": [date] * len(assets), "coin_id": assets})
    h5 = {date: pd.Series({"BTC": 0.5})}

    schedule = build_cross_sectional_funding_short_schedule(
        universe,
        h5,
        calendar=[date],
        funding_rates=funding,
        eligible=set(assets),
        lookback_days=7,
        rebalance_days=7,
        short_count=4,
        per_asset_weight=0.0625,
        min_assets=5,
        anchor=date,
    )

    assert schedule[date].to_dict() == {
        "ETH": pytest.approx(0.0625),
        "SOL": pytest.approx(0.0625),
        "ADA": pytest.approx(0.0625),
        "XRP": pytest.approx(0.0625),
    }


def test_funding_tilt_halves_crowded_h5_leg_and_redistributes_to_other_holdings() -> None:
    from atlas20.derivatives.signals import tilt_long_targets_away_from_crowded_funding

    date = pd.Timestamp("2026-01-10T00:00:00Z")
    assets = ["A", "B", "C", "D", "E"]
    funding = pd.DataFrame(
        {
            "A": [0.0005],
            "B": [0.0001],
            "C": [0.0002],
            "D": [0.0003],
            "E": [0.0004],
        },
        index=[date],
    )
    universe = pd.DataFrame({"rebalance_date": [date] * 5, "coin_id": assets})
    long_targets = {date: pd.Series({"A": 0.5, "B": 0.3, "C": 0.2})}

    tilted, audit = tilt_long_targets_away_from_crowded_funding(
        long_targets,
        funding_rates=funding,
        universe=universe,
        eligible=set(assets),
        lookback_days=7,
        rank_min=2.0 / 3.0,
        min_assets=5,
        crowded_weight_scale=0.5,
        max_asset_weight=0.60,
    )

    assert tilted[date].to_dict() == {
        "A": pytest.approx(0.25),
        "B": pytest.approx(0.45),
        "C": pytest.approx(0.30),
    }
    assert audit.iloc[0]["crowded_assets"] == "A"
    assert audit.iloc[0]["freed_weight"] == pytest.approx(0.25)
    assert audit.iloc[0]["redistributed_weight"] == pytest.approx(0.25)
    assert audit.iloc[0]["cash_weight"] == pytest.approx(0.0)


def test_funding_tilt_keeps_unallocatable_weight_in_cash_when_recipient_caps_bind() -> None:
    from atlas20.derivatives.signals import tilt_long_targets_away_from_crowded_funding

    date = pd.Timestamp("2026-01-10T00:00:00Z")
    assets = ["A", "B", "C", "D", "E"]
    funding = pd.DataFrame(
        {"A": [0.0005], "B": [0.0001], "C": [0.0002], "D": [0.0003], "E": [0.0004]},
        index=[date],
    )
    universe = pd.DataFrame({"rebalance_date": [date] * 5, "coin_id": assets})
    long_targets = {date: pd.Series({"A": 0.5, "B": 0.3, "C": 0.2})}

    tilted, audit = tilt_long_targets_away_from_crowded_funding(
        long_targets,
        funding_rates=funding,
        universe=universe,
        eligible=set(assets),
        max_asset_weight=0.35,
    )

    assert tilted[date].to_dict() == {
        "A": pytest.approx(0.25),
        "B": pytest.approx(0.35),
        "C": pytest.approx(0.35),
    }
    assert audit.iloc[0]["cash_weight"] == pytest.approx(0.05)


def test_cross_sectional_reversal_pair_selects_four_losers_and_four_winners() -> None:
    from atlas20.derivatives.signals import build_cross_sectional_reversal_pair_schedule

    date = pd.Timestamp("2026-02-01T00:00:00Z")
    base = date - pd.Timedelta(days=28)
    assets = ["BTC", "A", "B", "C", "D", "E", "F", "G", "H", "I"]
    current = {"BTC": 100, "A": 70, "B": 80, "C": 90, "D": 95, "E": 100, "F": 105, "G": 110, "H": 120, "I": 130}
    prices = pd.DataFrame(
        {asset: [100.0, float(current[asset])] for asset in assets},
        index=pd.DatetimeIndex([base, date]),
    )
    universe = pd.DataFrame({"rebalance_date": [date] * len(assets), "coin_id": assets})
    h5 = {date: pd.Series({"BTC": 0.5})}

    schedule = build_cross_sectional_reversal_pair_schedule(
        prices,
        universe,
        h5,
        calendar=[date],
        eligible=set(assets),
        lookback=28,
        rebalance_days=28,
        count=4,
        per_asset_weight=0.025,
        min_assets=8,
        anchor=date,
    )

    assert schedule[date].to_dict() == {
        "A": pytest.approx(0.025),
        "B": pytest.approx(0.025),
        "C": pytest.approx(0.025),
        "D": pytest.approx(0.025),
        "F": pytest.approx(-0.025),
        "G": pytest.approx(-0.025),
        "H": pytest.approx(-0.025),
        "I": pytest.approx(-0.025),
    }


def test_preserve_relative_weights_skips_same_set_tilts_but_keeps_gross_and_selection_changes() -> None:
    from atlas20.derivatives.signals import preserve_relative_weights_on_same_selection

    d1 = pd.Timestamp("2026-01-01T00:00:00Z")
    d2 = pd.Timestamp("2026-01-02T00:00:00Z")
    d3 = pd.Timestamp("2026-01-03T00:00:00Z")
    d4 = pd.Timestamp("2026-01-04T00:00:00Z")
    targets = {
        d1: pd.Series({"A": 0.6, "B": 0.4}),
        d2: pd.Series({"A": 0.7, "B": 0.3}),
        d3: pd.Series({"A": 0.3, "B": 0.3, "C": 0.4}),
        d4: pd.Series({"A": 0.25, "B": 0.10, "C": 0.15}),
    }

    adjusted, audit = preserve_relative_weights_on_same_selection(targets)

    assert adjusted[d1].to_dict() == {"A": pytest.approx(0.6), "B": pytest.approx(0.4)}
    assert adjusted[d2].to_dict() == {"A": pytest.approx(0.6), "B": pytest.approx(0.4)}
    assert adjusted[d3].to_dict() == {
        "A": pytest.approx(0.3),
        "B": pytest.approx(0.3),
        "C": pytest.approx(0.4),
    }
    assert adjusted[d4].to_dict() == {
        "A": pytest.approx(0.15),
        "B": pytest.approx(0.15),
        "C": pytest.approx(0.20),
    }
    assert audit["set_changed"].tolist() == [True, False, True, False]


def test_trim_extreme_single_leader_scales_only_the_largest_leg() -> None:
    from atlas20.derivatives.signals import trim_extreme_run_single_leader

    date = pd.Timestamp("2026-02-01T00:00:00Z")
    base = date - pd.Timedelta(days=21)
    prices = pd.DataFrame(
        {"A": [100.0, 220.0], "B": [100.0, 120.0]},
        index=pd.DatetimeIndex([base, date]),
    )
    targets = {date: pd.Series({"A": 0.60, "B": 0.40})}

    adjusted, audit = trim_extreme_run_single_leader(
        targets,
        prices,
        lookback_days=21,
        threshold=1.0,
        scale=0.5,
    )

    assert adjusted[date].to_dict() == {
        "A": pytest.approx(0.30),
        "B": pytest.approx(0.40),
    }
    assert audit.iloc[0]["leader"] == "A"
    assert audit.iloc[0]["trailing_return"] == pytest.approx(1.20)
    assert bool(audit.iloc[0]["trimmed"]) is True


def test_trim_extreme_single_leader_keeps_targets_when_leader_is_below_threshold() -> None:
    from atlas20.derivatives.signals import trim_extreme_run_single_leader

    date = pd.Timestamp("2026-02-01T00:00:00Z")
    base = date - pd.Timedelta(days=21)
    prices = pd.DataFrame(
        {"A": [100.0, 180.0], "B": [100.0, 120.0]},
        index=pd.DatetimeIndex([base, date]),
    )
    targets = {date: pd.Series({"A": 0.60, "B": 0.40})}

    adjusted, audit = trim_extreme_run_single_leader(
        targets,
        prices,
        lookback_days=21,
        threshold=1.0,
        scale=0.5,
    )

    assert adjusted[date].to_dict() == {"A": pytest.approx(0.60), "B": pytest.approx(0.40)}
    assert bool(audit.iloc[0]["trimmed"]) is False


def test_trim_extreme_single_leader_skips_when_7d_confirmation_is_negative() -> None:
    from atlas20.derivatives.signals import trim_extreme_run_single_leader

    date = pd.Timestamp("2026-02-01T00:00:00Z")
    prices = pd.DataFrame(
        {"A": [100.0, 240.0, 220.0], "B": [100.0, 100.0, 100.0]},
        index=pd.DatetimeIndex(
            [date - pd.Timedelta(days=21), date - pd.Timedelta(days=7), date]
        ),
    )
    targets = {date: pd.Series({"A": 0.60, "B": 0.40})}

    adjusted, audit = trim_extreme_run_single_leader(
        targets,
        prices,
        lookback_days=21,
        threshold=1.0,
        scale=0.5,
        skip_if_confirmation_negative_days=7,
    )

    assert adjusted[date].to_dict() == {"A": pytest.approx(0.60), "B": pytest.approx(0.40)}
    assert bool(audit.iloc[0]["trimmed"]) is False
    assert bool(audit.iloc[0]["skipped_negative_confirmation"]) is True
    assert audit.iloc[0]["confirmation_return"] < 0.0


def test_trim_extreme_single_leader_skip_requires_bull_regime() -> None:
    from atlas20.derivatives.signals import trim_extreme_run_single_leader

    date = pd.Timestamp("2026-02-01T00:00:00Z")
    prices = pd.DataFrame(
        {"A": [100.0, 240.0, 220.0], "B": [100.0, 100.0, 100.0]},
        index=pd.DatetimeIndex(
            [date - pd.Timedelta(days=21), date - pd.Timedelta(days=7), date]
        ),
    )
    targets = {date: pd.Series({"A": 0.60, "B": 0.40})}
    regime = pd.Series({date: False}, dtype=bool)

    adjusted, audit = trim_extreme_run_single_leader(
        targets,
        prices,
        lookback_days=21,
        threshold=1.0,
        scale=0.5,
        skip_if_confirmation_negative_days=7,
        skip_negative_confirmation_regime=regime,
    )

    assert adjusted[date]["A"] == pytest.approx(0.30)
    assert bool(audit.iloc[0]["trimmed"]) is True
    assert bool(audit.iloc[0]["skip_negative_confirmation_regime_active"]) is False


def test_trim_extreme_single_leader_skip_requires_leader_above_ma21() -> None:
    from atlas20.derivatives.signals import trim_extreme_run_single_leader

    date = pd.Timestamp("2026-02-01T00:00:00Z")
    prices = pd.DataFrame(
        {"A": [100.0, 240.0, 220.0], "B": [100.0, 100.0, 100.0]},
        index=pd.DatetimeIndex(
            [date - pd.Timedelta(days=21), date - pd.Timedelta(days=7), date]
        ),
    )
    targets = {date: pd.Series({"A": 0.60, "B": 0.40})}

    adjusted, audit = trim_extreme_run_single_leader(
        targets,
        prices,
        lookback_days=21,
        threshold=1.0,
        scale=0.5,
        skip_if_confirmation_negative_days=7,
        skip_negative_confirmation_above_ma_days=21,
    )

    # With only three price points, the 21D MA is not defined, so the
    # conservative path keeps the original half-trim.
    assert adjusted[date]["A"] == pytest.approx(0.30)
    assert bool(audit.iloc[0]["trimmed"]) is True
    assert bool(audit.iloc[0]["skip_negative_confirmation_above_ma_active"]) is False


def test_skip_and_redistribute_keeps_full_leader_when_ma21_confirmation_is_true() -> None:
    from atlas20.derivatives.signals import (
        trim_extreme_run_single_leader_skip_and_redistribute,
    )

    index = pd.date_range("2026-01-01", periods=30, freq="D", tz="UTC")
    prices = pd.DataFrame(
        {
            "A": [100.0] * 29 + [220.0],
            "B": [100.0] * 30,
        },
        index=index,
    )
    # The latest price at or before the exact 7-calendar-day cutoff is
    # index[-8]; index[-7] is only six days before the evaluation date.
    prices.loc[index[-8], "A"] = 240.0
    date = index[-1]
    targets = {date: pd.Series({"A": 0.60, "B": 0.40})}

    adjusted, audit = trim_extreme_run_single_leader_skip_and_redistribute(
        targets,
        prices,
        lookback_days=21,
        threshold=1.0,
        scale=0.5,
        max_asset_weight=0.60,
        recipient_confirmation_days=21,
        skip_if_confirmation_negative_days=7,
        skip_negative_confirmation_above_ma_days=21,
    )

    assert adjusted[date].to_dict() == {
        "A": pytest.approx(0.60),
        "B": pytest.approx(0.40),
    }
    assert bool(audit.iloc[0]["skipped_negative_confirmation"]) is True
    assert audit.iloc[0]["confirmation_return"] < 0.0


def test_skip_negative_confirmation_can_retain_a_partial_leader_weight() -> None:
    from atlas20.derivatives.signals import trim_extreme_run_single_leader

    index = pd.date_range("2026-01-01", periods=30, freq="D", tz="UTC")
    prices = pd.DataFrame(
        {"A": [100.0] * 29 + [220.0], "B": [100.0] * 30},
        index=index,
    )
    prices.loc[index[-8], "A"] = 240.0
    date = index[-1]
    targets = {date: pd.Series({"A": 0.60, "B": 0.40})}

    adjusted, audit = trim_extreme_run_single_leader(
        targets,
        prices,
        lookback_days=21,
        threshold=1.0,
        scale=0.5,
        skip_scale=0.75,
        skip_if_confirmation_negative_days=7,
        skip_negative_confirmation_above_ma_days=21,
    )

    assert adjusted[date].to_dict() == {
        "A": pytest.approx(0.45),
        "B": pytest.approx(0.40),
    }
    assert bool(audit.iloc[0]["skipped_negative_confirmation"]) is True
    assert bool(audit.iloc[0]["trimmed"]) is True
    assert audit.iloc[0]["leader_weight_after"] == pytest.approx(0.45)
    assert audit.iloc[0]["skip_scale"] == pytest.approx(0.75)


def test_skip_and_redistribute_uses_partial_skip_without_redistribution() -> None:
    from atlas20.derivatives.signals import (
        trim_extreme_run_single_leader_skip_and_redistribute,
    )

    index = pd.date_range("2026-01-01", periods=30, freq="D", tz="UTC")
    prices = pd.DataFrame(
        {"A": [100.0] * 29 + [220.0], "B": [100.0] * 30},
        index=index,
    )
    prices.loc[index[-8], "A"] = 240.0
    date = index[-1]
    targets = {date: pd.Series({"A": 0.60, "B": 0.40})}

    adjusted, audit = trim_extreme_run_single_leader_skip_and_redistribute(
        targets,
        prices,
        lookback_days=21,
        threshold=1.0,
        scale=0.5,
        skip_scale=0.75,
        max_asset_weight=0.60,
        recipient_confirmation_days=21,
        skip_if_confirmation_negative_days=7,
        skip_negative_confirmation_above_ma_days=21,
    )

    assert adjusted[date].to_dict() == {
        "A": pytest.approx(0.45),
        "B": pytest.approx(0.40),
    }
    row = audit.iloc[0]
    assert bool(row["skipped_negative_confirmation"]) is True
    assert bool(row["trimmed"]) is True
    assert row["applied_rule"] == "partial_skip_negative_confirmation"
    assert row["leader_weight_after"] == pytest.approx(0.45)
    assert row["gross_after"] == pytest.approx(0.85)
    assert row["redistributed_weight"] == pytest.approx(0.0)
    assert row["cash_weight"] == pytest.approx(0.15)


@pytest.mark.parametrize("skip_scale", [0.0, -0.1, 1.01])
def test_skip_scale_must_be_in_unit_interval(skip_scale: float) -> None:
    from atlas20.derivatives.signals import trim_extreme_run_single_leader

    date = pd.Timestamp("2026-01-30", tz="UTC")
    with pytest.raises(ValueError, match="skip_scale"):
        trim_extreme_run_single_leader(
            {date: pd.Series({"A": 1.0})},
            pd.DataFrame({"A": [100.0, 200.0]}, index=[date - pd.Timedelta(days=21), date]),
            lookback_days=21,
            threshold=1.0,
            scale=0.5,
            skip_scale=skip_scale,
        )


def test_skip_negative_confirmation_requires_nonnegative_daily_return() -> None:
    from atlas20.derivatives.signals import trim_extreme_run_single_leader

    index = pd.date_range("2026-01-01", periods=30, freq="D", tz="UTC")
    prices = pd.DataFrame(
        {"A": [100.0] * 29 + [220.0], "B": [100.0] * 30},
        index=index,
    )
    prices.loc[index[-8], "A"] = 240.0
    prices.loc[index[-2], "A"] = 230.0
    date = index[-1]
    targets = {date: pd.Series({"A": 0.60, "B": 0.40})}

    adjusted, audit = trim_extreme_run_single_leader(
        targets,
        prices,
        lookback_days=21,
        threshold=1.0,
        scale=0.5,
        skip_if_confirmation_negative_days=7,
        skip_negative_confirmation_above_ma_days=21,
        skip_negative_confirmation_min_daily_return=0.0,
    )

    assert adjusted[date]["A"] == pytest.approx(0.30)
    row = audit.iloc[0]
    assert bool(row["skipped_negative_confirmation"]) is False
    assert bool(row["trimmed"]) is True
    assert row["confirmation_daily_return"] == pytest.approx(220.0 / 230.0 - 1.0)


def test_skip_negative_confirmation_allows_stabilizing_daily_return() -> None:
    from atlas20.derivatives.signals import trim_extreme_run_single_leader

    index = pd.date_range("2026-01-01", periods=30, freq="D", tz="UTC")
    prices = pd.DataFrame(
        {"A": [100.0] * 29 + [220.0], "B": [100.0] * 30},
        index=index,
    )
    prices.loc[index[-8], "A"] = 240.0
    prices.loc[index[-2], "A"] = 210.0
    date = index[-1]
    targets = {date: pd.Series({"A": 0.60, "B": 0.40})}

    adjusted, audit = trim_extreme_run_single_leader(
        targets,
        prices,
        lookback_days=21,
        threshold=1.0,
        scale=0.5,
        skip_if_confirmation_negative_days=7,
        skip_negative_confirmation_above_ma_days=21,
        skip_negative_confirmation_min_daily_return=0.0,
    )

    assert adjusted[date]["A"] == pytest.approx(0.60)
    row = audit.iloc[0]
    assert bool(row["skipped_negative_confirmation"]) is True
    assert bool(row["trimmed"]) is False
    assert row["confirmation_daily_return"] == pytest.approx(220.0 / 210.0 - 1.0)


def test_stateful_profit_lock_holds_half_until_leader_changes() -> None:
    from atlas20.derivatives.signals import trim_extreme_run_single_leader_stateful

    d1 = pd.Timestamp("2026-02-01T00:00:00Z")
    d2 = d1 + pd.Timedelta(days=21)
    d3 = d2 + pd.Timedelta(days=21)
    base = d1 - pd.Timedelta(days=21)
    prices = pd.DataFrame(
        {
            "A": [100.0, 220.0, 230.0, 240.0],
            "B": [100.0, 120.0, 130.0, 300.0],
        },
        index=pd.DatetimeIndex([base, d1, d2, d3]),
    )
    targets = {
        d1: pd.Series({"A": 0.60, "B": 0.40}),
        d2: pd.Series({"A": 0.70, "B": 0.30}),
        d3: pd.Series({"B": 0.60, "A": 0.20}),
    }

    adjusted, audit = trim_extreme_run_single_leader_stateful(
        targets,
        prices,
        lookback_days=21,
        threshold=1.0,
        scale=0.5,
    )

    assert adjusted[d1].to_dict() == {
        "A": pytest.approx(0.30),
        "B": pytest.approx(0.40),
    }
    assert adjusted[d2].to_dict() == {
        "A": pytest.approx(0.35),
        "B": pytest.approx(0.30),
    }
    assert adjusted[d3].to_dict() == {
        "B": pytest.approx(0.30),
        "A": pytest.approx(0.20),
    }
    assert audit["leader"].tolist() == ["A", "A", "B"]
    assert audit["trimmed"].tolist() == [True, False, True]
    assert audit["locked"].tolist() == [True, True, True]
    assert audit["leader_changed"].tolist() == [True, False, True]


def test_rearming_profit_lock_releases_below_threshold_and_retriggers() -> None:
    from atlas20.derivatives.signals import trim_extreme_run_single_leader_stateful

    d1 = pd.Timestamp("2026-02-01T00:00:00Z")
    dates = [d1 + pd.Timedelta(days=21 * index) for index in range(4)]
    base = d1 - pd.Timedelta(days=21)
    prices = pd.DataFrame(
        {"A": [100.0, 220.0, 450.0, 180.0, 400.0], "B": [100.0, 100.0, 100.0, 100.0, 100.0]},
        index=pd.DatetimeIndex([base, *dates]),
    )
    targets = {
        date: pd.Series({"A": 0.60, "B": 0.40})
        for date in dates
    }

    adjusted, audit = trim_extreme_run_single_leader_stateful(
        targets,
        prices,
        lookback_days=21,
        threshold=1.0,
        scale=0.5,
        release_at_threshold=True,
    )

    assert [adjusted[date]["A"] for date in dates] == pytest.approx([0.30, 0.30, 0.60, 0.30])
    assert audit["trimmed"].tolist() == [True, False, False, True]
    assert audit["released"].tolist() == [False, False, True, False]
    assert audit["locked"].tolist() == [True, True, False, True]


def test_rearming_profit_lock_matches_ls22_on_same_target_schedule() -> None:
    from atlas20.derivatives.signals import (
        trim_extreme_run_single_leader,
        trim_extreme_run_single_leader_stateful,
    )

    d1 = pd.Timestamp("2026-02-01T00:00:00Z")
    dates = [d1 + pd.Timedelta(days=21 * index) for index in range(4)]
    base = d1 - pd.Timedelta(days=21)
    prices = pd.DataFrame(
        {"A": [100.0, 220.0, 450.0, 180.0, 400.0], "B": [100.0] * 5},
        index=pd.DatetimeIndex([base, *dates]),
    )
    targets = {date: pd.Series({"A": 0.60, "B": 0.40}) for date in dates}

    ls22, _ = trim_extreme_run_single_leader(
        targets,
        prices,
        lookback_days=21,
        threshold=1.0,
        scale=0.5,
    )
    ls26, _ = trim_extreme_run_single_leader_stateful(
        targets,
        prices,
        lookback_days=21,
        threshold=1.0,
        scale=0.5,
        release_at_threshold=True,
    )

    for date in dates:
        pd.testing.assert_series_equal(ls22[date], ls26[date])


def test_short_schedule_route_drops_legs_that_enter_the_long_book() -> None:
    from atlas20.derivatives.signals import route_short_schedule_with_long_exclusions

    dates = pd.date_range("2026-01-01", periods=5, freq="D", tz="UTC")
    universe = pd.DataFrame(
        {
            "rebalance_date": [dates[0]] * 4,
            "coin_id": ["a", "b", "c", "d"],
        }
    )
    schedule = {
        dates[0]: pd.Series({"a": 0.0625, "b": 0.0625, "c": 0.0625, "d": 0.0625}),
        dates[3]: pd.Series({"a": 0.0625, "b": 0.0625, "c": 0.0625, "d": 0.0625}),
    }
    long_targets = {
        dates[1]: pd.Series({"a": 1.0}),
        dates[2]: pd.Series({"b": 1.0}),
        dates[4]: pd.Series(dtype=float),
    }

    routed = route_short_schedule_with_long_exclusions(
        schedule,
        long_targets=long_targets,
        universe=universe,
        calendar=dates,
    )

    assert set(routed[dates[0]].index) == {"a", "b", "c", "d"}
    assert set(routed[dates[1]].index) == {"b", "c", "d"}
    assert set(routed[dates[2]].index) == {"c", "d"}
    assert set(routed[dates[3]].index) == {"a", "c", "d"}
    assert dates[4] not in routed


def test_priority_short_combiner_funds_ls12_before_residual_bottom4() -> None:
    from atlas20.derivatives.signals import combine_long_with_priority_short_sleeves

    d1 = pd.Timestamp("2026-01-01", tz="UTC")
    d2 = pd.Timestamp("2026-01-02", tz="UTC")
    long_targets = {
        d1: pd.Series({"a": 1.25}),
        d2: pd.Series({"a": 1.10}),
    }
    priority = {d1: pd.Series({"b": 0.25})}
    extra = {d1: pd.Series({"c": 0.25})}

    combined, audit = combine_long_with_priority_short_sleeves(
        long_targets,
        priority,
        extra,
        max_total_gross=1.50,
    )

    assert combined[d1]["a"] == pytest.approx(1.25)
    assert combined[d1]["b"] == pytest.approx(-0.25)
    assert "c" not in combined[d1].index
    assert audit.loc[d1, "funded_extra_gross"] == pytest.approx(0.0)
    assert audit.loc[d1, "total_gross"] == pytest.approx(1.50)

    assert combined[d2]["a"] == pytest.approx(1.10)
    assert combined[d2]["b"] == pytest.approx(-0.25)
    assert combined[d2]["c"] == pytest.approx(-0.15)
    assert audit.loc[d2, "funded_extra_gross"] == pytest.approx(0.15)
    assert audit.loc[d2, "total_gross"] == pytest.approx(1.50)


def test_trim_extreme_single_leader_respects_minimum_leader_weight() -> None:
    from atlas20.derivatives.signals import trim_extreme_run_single_leader

    date = pd.Timestamp("2026-02-01T00:00:00Z")
    base = date - pd.Timedelta(days=21)
    prices = pd.DataFrame(
        {"A": [100.0, 220.0], "B": [100.0, 120.0]},
        index=pd.DatetimeIndex([base, date]),
    )
    targets = {date: pd.Series({"A": 0.20, "B": 0.80})}

    adjusted, audit = trim_extreme_run_single_leader(
        targets,
        prices,
        lookback_days=21,
        threshold=1.0,
        scale=0.5,
        min_leader_weight=0.25,
    )

    assert adjusted[date]["A"] == pytest.approx(0.20)
    assert bool(audit.iloc[0]["trimmed"]) is False
    assert audit.iloc[0]["min_leader_weight"] == pytest.approx(0.25)


def test_trim_extreme_single_leader_trims_at_minimum_leader_weight() -> None:
    from atlas20.derivatives.signals import trim_extreme_run_single_leader

    date = pd.Timestamp("2026-02-01T00:00:00Z")
    base = date - pd.Timedelta(days=21)
    prices = pd.DataFrame(
        {"A": [100.0, 220.0], "B": [100.0, 120.0], "C": [100.0, 110.0]},
        index=pd.DatetimeIndex([base, date]),
    )
    targets = {date: pd.Series({"A": 0.25, "B": 0.20, "C": 0.10})}

    adjusted, audit = trim_extreme_run_single_leader(
        targets,
        prices,
        lookback_days=21,
        threshold=1.0,
        scale=0.5,
        min_leader_weight=0.25,
    )

    assert adjusted[date]["A"] == pytest.approx(0.125)
    assert bool(audit.iloc[0]["trimmed"]) is True


def test_funding_carry_schedule_longs_lowest_and_shorts_highest_funding() -> None:
    from atlas20.derivatives.signals import build_cross_sectional_funding_carry_schedule

    dates = pd.date_range("2026-01-01", periods=15, freq="D", tz="UTC")
    anchor = dates[7]
    assets = list("abcdefgh")
    universe = pd.DataFrame(
        {"rebalance_date": [anchor] * len(assets), "coin_id": assets}
    )
    rates = [-0.0004, -0.0002, -0.0001, 0.0, 0.00005, 0.0001, 0.0002, 0.0004]
    funding = pd.DataFrame(
        {asset: [rate] * len(dates) for asset, rate in zip(assets, rates)},
        index=dates,
    )

    schedule = build_cross_sectional_funding_carry_schedule(
        universe,
        {anchor: pd.Series({"z": 1.25})},
        calendar=dates,
        funding_rates=funding,
        eligible=set(assets),
        market_available=lambda asset, date: True,
        count=2,
        per_asset_weight=0.0625,
        min_assets=8,
        anchor=anchor,
    )

    target = schedule[anchor]
    assert target["a"] == pytest.approx(0.0625)
    assert target["b"] == pytest.approx(0.0625)
    assert target["g"] == pytest.approx(-0.0625)
    assert target["h"] == pytest.approx(-0.0625)
    assert target.abs().sum() == pytest.approx(0.25)


def _funding_carry_hold_band_inputs(
    weekly_rates: list[dict[str, float]],
) -> tuple[pd.DatetimeIndex, pd.DataFrame, pd.DataFrame]:
    assets = list(weekly_rates[0])
    anchor = pd.Timestamp("2026-01-01T00:00:00Z")
    rebalance_dates = [anchor + pd.Timedelta(days=7 * index) for index in range(len(weekly_rates))]
    calendar = pd.date_range(rebalance_dates[0], rebalance_dates[-1], freq="D", tz="UTC")
    universe = pd.DataFrame(
        {"rebalance_date": [anchor] * len(assets), "coin_id": assets}
    )
    funding = pd.DataFrame(weekly_rates, index=pd.DatetimeIndex(rebalance_dates))
    return calendar, universe, funding


def test_funding_carry_hold_band_retains_incumbents_inside_top_or_bottom_four() -> None:
    from atlas20.derivatives.signals import build_cross_sectional_funding_carry_schedule

    calendar, universe, funding = _funding_carry_hold_band_inputs(
        [
            {
                "a": -0.0008,
                "b": -0.0004,
                "c": -0.0002,
                "d": -0.0001,
                "e": 0.0,
                "f": 0.0001,
                "g": 0.0004,
                "h": 0.0008,
            },
            {
                "a": -0.0008,
                "b": -0.0007,
                "c": -0.0010,
                "d": -0.0009,
                "e": -0.0003,
                "f": 0.0,
                "g": 0.0004,
                "h": 0.0008,
            },
        ]
    )
    anchor = calendar[0]
    second = pd.Timestamp("2026-01-08T00:00:00Z")

    schedule = build_cross_sectional_funding_carry_schedule(
        universe,
        {anchor: pd.Series(dtype=float)},
        calendar=calendar,
        funding_rates=funding,
        eligible=set("abcdefgh"),
        market_available=lambda asset, date: True,
        lookback_days=1,
        rebalance_days=7,
        count=2,
        hold_count=4,
        per_asset_weight=0.0625,
        min_assets=8,
        min_settlements=1,
        anchor=anchor,
    )

    assert schedule[anchor].to_dict() == {
        "a": pytest.approx(0.0625),
        "b": pytest.approx(0.0625),
        "g": pytest.approx(-0.0625),
        "h": pytest.approx(-0.0625),
    }
    assert schedule[second].to_dict() == {
        "a": pytest.approx(0.0625),
        "b": pytest.approx(0.0625),
        "g": pytest.approx(-0.0625),
        "h": pytest.approx(-0.0625),
    }


def test_funding_carry_hold_band_replaces_only_incumbents_outside_top_or_bottom_four() -> None:
    from atlas20.derivatives.signals import build_cross_sectional_funding_carry_schedule

    calendar, universe, funding = _funding_carry_hold_band_inputs(
        [
            {
                "a": -0.0008,
                "b": -0.0004,
                "c": -0.0002,
                "d": -0.0001,
                "e": 0.0,
                "f": 0.0001,
                "g": 0.0004,
                "h": 0.0008,
            },
            {
                "a": -0.0008,
                "b": -0.0007,
                "c": -0.0010,
                "d": -0.0009,
                "e": -0.0003,
                "f": 0.0,
                "g": 0.0004,
                "h": 0.0008,
            },
            {
                "a": -0.0005,
                "b": -0.0008,
                "c": -0.0010,
                "d": -0.0009,
                "e": -0.0007,
                "f": -0.0006,
                "g": 0.0004,
                "h": 0.0008,
            },
        ]
    )
    anchor = calendar[0]
    third = pd.Timestamp("2026-01-15T00:00:00Z")

    schedule = build_cross_sectional_funding_carry_schedule(
        universe,
        {anchor: pd.Series(dtype=float)},
        calendar=calendar,
        funding_rates=funding,
        eligible=set("abcdefgh"),
        market_available=lambda asset, date: True,
        lookback_days=1,
        rebalance_days=7,
        count=2,
        hold_count=4,
        per_asset_weight=0.0625,
        min_assets=8,
        min_settlements=1,
        anchor=anchor,
    )

    target = schedule[third]
    assert target["b"] == pytest.approx(0.0625)
    assert target["c"] == pytest.approx(0.0625)
    assert "a" not in target.index
    assert target["g"] == pytest.approx(-0.0625)
    assert target["h"] == pytest.approx(-0.0625)


def test_funding_carry_can_run_short_only() -> None:
    from atlas20.derivatives.signals import build_cross_sectional_funding_carry_schedule

    calendar, universe, funding = _funding_carry_hold_band_inputs(
        [
            {
                "a": -0.0008,
                "b": -0.0004,
                "c": -0.0002,
                "d": -0.0001,
                "e": 0.0,
                "f": 0.0001,
                "g": 0.0004,
                "h": 0.0008,
            }
        ]
    )
    anchor = calendar[0]

    schedule = build_cross_sectional_funding_carry_schedule(
        universe,
        {anchor: pd.Series(dtype=float)},
        calendar=calendar,
        funding_rates=funding,
        eligible=set("abcdefgh"),
        market_available=lambda asset, date: True,
        lookback_days=1,
        rebalance_days=7,
        count=2,
        long_enabled=False,
        short_enabled=True,
        per_asset_weight=0.0625,
        min_assets=8,
        min_settlements=1,
        anchor=anchor,
    )

    target = schedule[anchor]
    assert target.to_dict() == {
        "g": pytest.approx(-0.0625),
        "h": pytest.approx(-0.0625),
    }


def test_funding_carry_sign_filter_keeps_only_true_carry_legs() -> None:
    from atlas20.derivatives.signals import build_cross_sectional_funding_carry_schedule

    calendar, universe, funding = _funding_carry_hold_band_inputs(
        [
            {
                "a": -0.0008,
                "b": -0.0004,
                "c": 0.0002,
                "d": 0.0001,
                "e": 0.0,
                "f": -0.0001,
                "g": 0.0004,
                "h": 0.0008,
            }
        ]
    )
    anchor = calendar[0]

    schedule = build_cross_sectional_funding_carry_schedule(
        universe,
        {anchor: pd.Series(dtype=float)},
        calendar=calendar,
        funding_rates=funding,
        eligible=set("abcdefgh"),
        market_available=lambda asset, date: True,
        lookback_days=1,
        rebalance_days=7,
        count=2,
        carry_sign_only=True,
        per_asset_weight=0.0625,
        min_assets=8,
        min_settlements=1,
        anchor=anchor,
    )

    target = schedule[anchor]
    assert target["a"] == pytest.approx(0.0625)
    assert target["b"] == pytest.approx(0.0625)
    assert "c" not in target.index
    assert "d" not in target.index
    assert target["g"] == pytest.approx(-0.0625)
    assert target["h"] == pytest.approx(-0.0625)


def test_funding_carry_can_apply_hold_band_only_to_short_legs() -> None:
    from atlas20.derivatives.signals import build_cross_sectional_funding_carry_schedule

    calendar, universe, funding = _funding_carry_hold_band_inputs(
        [
            {
                "a": -0.0008,
                "b": -0.0004,
                "c": -0.0002,
                "d": -0.0001,
                "e": 0.0,
                "f": 0.0001,
                "g": 0.0004,
                "h": 0.0008,
            },
            {
                "a": -0.0008,
                "b": -0.0007,
                "c": -0.0010,
                "d": -0.0009,
                "e": -0.0003,
                "g": 0.0004,
                "f": 0.0008,
                "h": 0.0010,
            },
        ]
    )
    anchor = calendar[0]
    second = pd.Timestamp("2026-01-08T00:00:00Z")

    schedule = build_cross_sectional_funding_carry_schedule(
        universe,
        {anchor: pd.Series(dtype=float)},
        calendar=calendar,
        funding_rates=funding,
        eligible=set("abcdefgh"),
        market_available=lambda asset, date: True,
        lookback_days=1,
        rebalance_days=7,
        count=2,
        hold_count=4,
        hold_long=False,
        hold_short=True,
        per_asset_weight=0.0625,
        min_assets=8,
        min_settlements=1,
        anchor=anchor,
    )

    target = schedule[second]
    assert target["c"] == pytest.approx(0.0625)
    assert target["d"] == pytest.approx(0.0625)
    assert "a" not in target.index
    assert "b" not in target.index
    assert target["g"] == pytest.approx(-0.0625)
    assert target["h"] == pytest.approx(-0.0625)
    assert "f" not in target.index


def test_funding_carry_hold_count_must_cover_entry_count() -> None:
    from atlas20.derivatives.signals import build_cross_sectional_funding_carry_schedule

    calendar, universe, funding = _funding_carry_hold_band_inputs(
        [
            {
                "a": -0.0008,
                "b": -0.0004,
                "c": -0.0002,
                "d": -0.0001,
                "e": 0.0,
                "f": 0.0001,
                "g": 0.0004,
                "h": 0.0008,
            }
        ]
    )
    anchor = calendar[0]

    with pytest.raises(ValueError, match="hold_count"):
        build_cross_sectional_funding_carry_schedule(
            universe,
            {anchor: pd.Series(dtype=float)},
            calendar=calendar,
            funding_rates=funding,
            eligible=set("abcdefgh"),
            market_available=lambda asset, date: True,
            lookback_days=1,
            rebalance_days=7,
            count=2,
            hold_count=1,
            min_assets=8,
            min_settlements=1,
            anchor=anchor,
        )


def test_combine_signed_book_with_residual_sleeve_excludes_overlap_and_caps_gross() -> None:
    from atlas20.derivatives.signals import combine_signed_book_with_residual_sleeve

    d1 = pd.Timestamp("2026-01-01T00:00:00Z")
    d2 = pd.Timestamp("2026-01-02T00:00:00Z")
    base = {
        d1: pd.Series({"a": 1.35, "b": -0.10}),
        d2: pd.Series({"b": -0.25}),
    }
    sleeve = {
        d1: pd.Series({"a": 0.0625, "c": 0.0625, "d": -0.0625, "e": 0.0625}),
        d2: pd.Series({"a": 0.0625, "c": 0.0625, "d": -0.0625, "e": 0.0625}),
    }

    combined, audit = combine_signed_book_with_residual_sleeve(
        base,
        sleeve,
        max_total_gross=1.50,
    )

    assert combined[d1]["a"] == pytest.approx(1.35)
    assert combined[d1]["b"] == pytest.approx(-0.10)
    assert combined[d1]["c"] == pytest.approx(0.05 / 3.0)
    assert combined[d1]["d"] == pytest.approx(-0.05 / 3.0)
    assert combined[d1]["e"] == pytest.approx(0.05 / 3.0)
    assert audit.loc[d1, "base_gross"] == pytest.approx(1.45)
    assert audit.loc[d1, "requested_sleeve_gross"] == pytest.approx(0.1875)
    assert audit.loc[d1, "sleeve_scale"] == pytest.approx(0.05 / 0.1875)
    assert audit.loc[d1, "total_gross"] == pytest.approx(1.50)

    assert combined[d2]["a"] == pytest.approx(0.0625)
    assert combined[d2]["b"] == pytest.approx(-0.25)
    assert combined[d2]["c"] == pytest.approx(0.0625)
    assert combined[d2]["d"] == pytest.approx(-0.0625)
    assert combined[d2]["e"] == pytest.approx(0.0625)
    assert audit.loc[d2, "sleeve_scale"] == pytest.approx(1.0)
    assert audit.loc[d2, "total_gross"] == pytest.approx(0.50)


def test_signed_sleeve_route_drops_a_leg_that_enters_the_long_book() -> None:
    from atlas20.derivatives.signals import route_signed_sleeve_with_long_exclusions

    dates = pd.date_range("2026-01-01", periods=3, freq="D", tz="UTC")
    universe = pd.DataFrame(
        {"rebalance_date": [dates[0]] * 4, "coin_id": ["a", "b", "c", "d"]}
    )
    schedule = {
        dates[0]: pd.Series({"a": 0.0625, "b": -0.0625}),
        dates[2]: pd.Series({"a": 0.0625, "c": -0.0625}),
    }
    long_targets = {dates[1]: pd.Series({"a": 1.25})}

    routed = route_signed_sleeve_with_long_exclusions(
        schedule,
        long_targets=long_targets,
        universe=universe,
        calendar=dates,
    )

    assert routed[dates[0]].to_dict() == {
        "a": pytest.approx(0.0625),
        "b": pytest.approx(-0.0625),
    }
    assert routed[dates[1]].to_dict() == {"b": pytest.approx(-0.0625)}
    assert routed[dates[2]].to_dict() == {"c": pytest.approx(-0.0625)}


def test_combine_long_with_signed_sleeve_scales_into_unused_gross() -> None:
    from atlas20.derivatives.signals import combine_long_with_signed_sleeve

    date = pd.Timestamp("2026-01-01", tz="UTC")
    long_targets = {date: pd.Series({"a": 1.35})}
    sleeve = {date: pd.Series({"b": 0.125, "c": -0.125})}

    combined, audit = combine_long_with_signed_sleeve(
        long_targets,
        sleeve,
        max_total_gross=1.50,
    )

    assert combined[date]["a"] == pytest.approx(1.35)
    assert combined[date]["b"] == pytest.approx(0.075)
    assert combined[date]["c"] == pytest.approx(-0.075)
    assert audit.loc[date, "funded_sleeve_gross"] == pytest.approx(0.15)
    assert audit.loc[date, "total_gross"] == pytest.approx(1.50)


def test_cross_sectional_volatility_pair_longs_low_vol_and_shorts_high_vol() -> None:
    import numpy as np

    from atlas20.derivatives.signals import build_cross_sectional_volatility_pair_schedule

    date = pd.Timestamp("2026-04-01T00:00:00Z")
    index = pd.date_range(end=date, periods=61, freq="D", tz="UTC")
    assets = ["BTC", "A", "B", "C", "D", "E", "F", "G", "H"]
    amplitudes = {
        "A": 0.10,
        "B": 0.20,
        "C": 0.30,
        "D": 0.40,
        "E": 0.60,
        "F": 0.70,
        "G": 0.80,
        "H": 0.90,
        "BTC": 0.50,
    }
    pattern = np.tile(np.array([0.02, -0.02]), len(index) // 2 + 1)[: len(index)]
    prices = pd.DataFrame(
        {
            asset: 100.0 * np.exp(np.cumsum(amplitudes[asset] * pattern))
            for asset in assets
        },
        index=index,
    )
    universe = pd.DataFrame({"rebalance_date": [date] * len(assets), "coin_id": assets})
    h5 = {date: pd.Series({"BTC": 0.5})}

    schedule = build_cross_sectional_volatility_pair_schedule(
        prices,
        universe,
        h5,
        calendar=[date],
        eligible=set(assets),
        lookback_days=60,
        min_observations=45,
        rebalance_days=28,
        count=4,
        per_asset_weight=0.025,
        min_assets=8,
        anchor=date,
    )

    assert schedule[date].to_dict() == {
        "A": pytest.approx(0.025),
        "B": pytest.approx(0.025),
        "C": pytest.approx(0.025),
        "D": pytest.approx(0.025),
        "E": pytest.approx(-0.025),
        "F": pytest.approx(-0.025),
        "G": pytest.approx(-0.025),
        "H": pytest.approx(-0.025),
    }


def test_cross_sectional_volatility_pair_clears_when_history_or_members_are_insufficient() -> None:
    from atlas20.derivatives.signals import build_cross_sectional_volatility_pair_schedule

    date = pd.Timestamp("2026-04-01T00:00:00Z")
    index = pd.date_range(end=date, periods=20, freq="D", tz="UTC")
    assets = ["A", "B", "C", "D", "E", "F", "G", "H"]
    prices = pd.DataFrame(
        {asset: [100.0 + i + j for j in range(len(index))] for i, asset in enumerate(assets)},
        index=index,
    )
    universe = pd.DataFrame({"rebalance_date": [date] * len(assets), "coin_id": assets})

    schedule = build_cross_sectional_volatility_pair_schedule(
        prices,
        universe,
        {},
        calendar=[date],
        eligible=set(assets),
        lookback_days=60,
        min_observations=45,
        rebalance_days=28,
        count=4,
        per_asset_weight=0.025,
        min_assets=8,
        anchor=date,
    )

    assert schedule[date].empty


def test_inverse_volatility_reweight_preserves_multi_asset_event_gross() -> None:
    import numpy as np

    from atlas20.derivatives.signals import inverse_volatility_reweight_long_targets

    date = pd.Timestamp("2026-04-01T00:00:00Z")
    index = pd.date_range(end=date, periods=61, freq="D", tz="UTC")
    assets = ["A", "B", "C"]
    amplitudes = {"A": 0.10, "B": 0.20, "C": 0.30}
    pattern = np.tile(np.array([0.02, -0.02]), len(index) // 2 + 1)[: len(index)]
    prices = pd.DataFrame(
        {asset: 100.0 * np.exp(np.cumsum(amplitudes[asset] * pattern)) for asset in assets},
        index=index,
    )
    targets = {date: pd.Series({"A": 0.30, "B": 0.30, "C": 0.30})}

    adjusted, audit = inverse_volatility_reweight_long_targets(
        targets,
        prices=prices,
        lookback_days=60,
        min_observations=45,
    )

    weights = adjusted[date]
    expected_raw = {"A": 10.0, "B": 5.0, "C": 10.0 / 3.0}
    expected_total = sum(expected_raw.values())
    assert float(weights.sum()) == pytest.approx(0.90)
    for asset, score in expected_raw.items():
        assert float(weights[asset]) == pytest.approx(0.90 * score / expected_total)
    assert bool(audit.loc[0, "changed"])
    assert not bool(audit.loc[0, "missing_volatility"])


def test_inverse_volatility_reweight_leaves_single_asset_or_missing_history_unchanged() -> None:
    from atlas20.derivatives.signals import inverse_volatility_reweight_long_targets

    date = pd.Timestamp("2026-04-01T00:00:00Z")
    index = pd.date_range(end=date, periods=20, freq="D", tz="UTC")
    prices = pd.DataFrame({"A": [100.0 + i for i in range(20)], "B": [50.0 + i for i in range(20)]}, index=index)
    single = {date: pd.Series({"A": 0.75})}
    multi = {date: pd.Series({"A": 0.40, "B": 0.35})}

    adjusted_single, audit_single = inverse_volatility_reweight_long_targets(
        single,
        prices=prices,
        lookback_days=60,
        min_observations=45,
    )
    adjusted_multi, audit_multi = inverse_volatility_reweight_long_targets(
        multi,
        prices=prices,
        lookback_days=60,
        min_observations=45,
    )

    pd.testing.assert_series_equal(adjusted_single[date], single[date])
    pd.testing.assert_series_equal(adjusted_multi[date], multi[date])
    assert not bool(audit_single.loc[0, "changed"])
    assert not bool(audit_single.loc[0, "missing_volatility"])
    assert not bool(audit_multi.loc[0, "changed"])
    assert bool(audit_multi.loc[0, "missing_volatility"])


def test_profit_lock_redistribution_preserves_gross_across_existing_holdings() -> None:
    from atlas20.derivatives.signals import trim_extreme_run_single_leader_redistribute

    date = pd.Timestamp("2026-03-01T00:00:00Z")
    base = date - pd.Timedelta(days=21)
    prices = pd.DataFrame(
        {"A": [100.0, 250.0], "B": [100.0, 100.0], "C": [100.0, 100.0]},
        index=pd.DatetimeIndex([base, date]),
    )
    targets = {date: pd.Series({"A": 0.50, "B": 0.25, "C": 0.15})}

    adjusted, audit = trim_extreme_run_single_leader_redistribute(
        targets,
        prices=prices,
        lookback_days=21,
        threshold=1.0,
        scale=0.5,
        max_asset_weight=0.60,
    )

    weights = adjusted[date]
    assert float(weights.sum()) == pytest.approx(0.90)
    assert float(weights["A"]) == pytest.approx(0.25)
    assert float(weights["B"]) == pytest.approx(0.40625)
    assert float(weights["C"]) == pytest.approx(0.24375)
    assert audit.loc[0, "trimmed"]
    assert audit.loc[0, "redistributed_weight"] == pytest.approx(0.25)
    assert audit.loc[0, "cash_weight"] == pytest.approx(0.0)


def test_profit_lock_redistribution_leaves_unallocatable_weight_in_cash() -> None:
    from atlas20.derivatives.signals import trim_extreme_run_single_leader_redistribute

    date = pd.Timestamp("2026-03-01T00:00:00Z")
    base = date - pd.Timedelta(days=21)
    prices = pd.DataFrame(
        {"A": [100.0, 250.0], "B": [100.0, 100.0]},
        index=pd.DatetimeIndex([base, date]),
    )
    targets = {date: pd.Series({"A": 0.60, "B": 0.55})}

    adjusted, audit = trim_extreme_run_single_leader_redistribute(
        targets,
        prices=prices,
        lookback_days=21,
        threshold=1.0,
        scale=0.5,
        max_asset_weight=0.60,
    )

    assert float(adjusted[date]["A"]) == pytest.approx(0.30)
    assert float(adjusted[date]["B"]) == pytest.approx(0.60)
    assert audit.loc[0, "redistributed_weight"] == pytest.approx(0.05)
    assert audit.loc[0, "cash_weight"] == pytest.approx(0.25)


def test_profit_lock_redistribution_requires_stronger_recipient_momentum() -> None:
    from atlas20.derivatives.signals import trim_extreme_run_single_leader_redistribute

    date = pd.Timestamp("2026-03-01T00:00:00Z")
    base21 = date - pd.Timedelta(days=21)
    base7 = date - pd.Timedelta(days=7)
    prices = pd.DataFrame(
        {
            "A": [100.0, 200.0, 250.0],
            "B": [100.0, 100.0, 160.0],
            "C": [100.0, 100.0, 105.0],
        },
        index=pd.DatetimeIndex([base21, base7, date]),
    )
    targets = {date: pd.Series({"A": 0.50, "B": 0.25, "C": 0.15})}

    adjusted, audit = trim_extreme_run_single_leader_redistribute(
        targets,
        prices=prices,
        lookback_days=21,
        threshold=1.0,
        scale=0.5,
        max_asset_weight=0.60,
        recipient_confirmation_days=7,
    )

    weights = adjusted[date]
    assert float(weights["A"]) == pytest.approx(0.25)
    assert float(weights["B"]) == pytest.approx(0.50)
    assert float(weights["C"]) == pytest.approx(0.15)
    assert audit.loc[0, "eligible_recipient_count"] == 1
    assert audit.loc[0, "leader_confirmation_return"] == pytest.approx(0.25)
    assert audit.loc[0, "redistributed_weight"] == pytest.approx(0.25)
    assert audit.loc[0, "cash_weight"] == pytest.approx(0.0)


def test_profit_lock_redistribution_keeps_cash_without_confirmed_recipient() -> None:
    from atlas20.derivatives.signals import trim_extreme_run_single_leader_redistribute

    date = pd.Timestamp("2026-03-01T00:00:00Z")
    base21 = date - pd.Timedelta(days=21)
    base7 = date - pd.Timedelta(days=7)
    prices = pd.DataFrame(
        {
            "A": [100.0, 200.0, 250.0],
            "B": [100.0, 100.0, 105.0],
            "C": [100.0, 100.0, 103.0],
        },
        index=pd.DatetimeIndex([base21, base7, date]),
    )
    targets = {date: pd.Series({"A": 0.50, "B": 0.25, "C": 0.15})}

    adjusted, audit = trim_extreme_run_single_leader_redistribute(
        targets,
        prices=prices,
        lookback_days=21,
        threshold=1.0,
        scale=0.5,
        max_asset_weight=0.60,
        recipient_confirmation_days=7,
    )

    weights = adjusted[date]
    assert float(weights["A"]) == pytest.approx(0.25)
    assert float(weights["B"]) == pytest.approx(0.25)
    assert float(weights["C"]) == pytest.approx(0.15)
    assert audit.loc[0, "eligible_recipient_count"] == 0
    assert audit.loc[0, "redistributed_weight"] == pytest.approx(0.0)
    assert audit.loc[0, "cash_weight"] == pytest.approx(0.25)


def test_profit_lock_breakdown_exit_closes_leader_when_short_momentum_is_negative() -> None:
    from atlas20.derivatives.signals import trim_extreme_run_single_leader_breakdown_exit

    date = pd.Timestamp("2026-03-01T00:00:00Z")
    base21 = date - pd.Timedelta(days=21)
    base7 = date - pd.Timedelta(days=7)
    prices = pd.DataFrame(
        {"A": [100.0, 300.0, 250.0], "B": [100.0, 100.0, 110.0]},
        index=pd.DatetimeIndex([base21, base7, date]),
    )
    targets = {date: pd.Series({"A": 0.50, "B": 0.25})}

    adjusted, audit = trim_extreme_run_single_leader_breakdown_exit(
        targets,
        prices=prices,
        lookback_days=21,
        threshold=1.0,
        scale=0.5,
        confirmation_days=7,
    )

    assert float(adjusted[date]["A"]) == pytest.approx(0.0)
    assert float(adjusted[date]["B"]) == pytest.approx(0.25)
    assert audit.loc[0, "full_exit"]
    assert audit.loc[0, "confirmation_return"] == pytest.approx(-1.0 / 6.0)
    assert audit.loc[0, "freed_weight"] == pytest.approx(0.50)


def test_profit_lock_breakdown_exit_keeps_half_when_short_momentum_is_positive() -> None:
    from atlas20.derivatives.signals import trim_extreme_run_single_leader_breakdown_exit

    date = pd.Timestamp("2026-03-01T00:00:00Z")
    base21 = date - pd.Timedelta(days=21)
    base7 = date - pd.Timedelta(days=7)
    prices = pd.DataFrame(
        {"A": [100.0, 200.0, 250.0], "B": [100.0, 100.0, 110.0]},
        index=pd.DatetimeIndex([base21, base7, date]),
    )
    targets = {date: pd.Series({"A": 0.50, "B": 0.25})}

    adjusted, audit = trim_extreme_run_single_leader_breakdown_exit(
        targets,
        prices=prices,
        lookback_days=21,
        threshold=1.0,
        scale=0.5,
        confirmation_days=7,
    )

    assert float(adjusted[date]["A"]) == pytest.approx(0.25)
    assert float(adjusted[date]["B"]) == pytest.approx(0.25)
    assert not bool(audit.loc[0, "full_exit"])
    assert audit.loc[0, "confirmation_return"] == pytest.approx(0.25)
    assert audit.loc[0, "freed_weight"] == pytest.approx(0.25)


def test_profit_lock_redistribution_21d_confirmation_uses_21d_strength() -> None:
    from atlas20.derivatives.signals import trim_extreme_run_single_leader_redistribute

    date = pd.Timestamp("2026-03-01T00:00:00Z")
    base21 = date - pd.Timedelta(days=21)
    base7 = date - pd.Timedelta(days=7)
    prices = pd.DataFrame(
        {
            "A": [100.0, 200.0, 200.0],
            "B": [100.0, 100.0, 150.0],
            "C": [100.0, 100.0, 250.0],
        },
        index=pd.DatetimeIndex([base21, base7, date]),
    )
    targets = {date: pd.Series({"A": 0.50, "B": 0.25, "C": 0.15})}

    adjusted, audit = trim_extreme_run_single_leader_redistribute(
        targets,
        prices=prices,
        lookback_days=21,
        threshold=1.0,
        scale=0.5,
        max_asset_weight=0.60,
        recipient_confirmation_days=21,
    )

    weights = adjusted[date]
    assert float(weights["A"]) == pytest.approx(0.25)
    assert float(weights["B"]) == pytest.approx(0.25)
    assert float(weights["C"]) == pytest.approx(0.40)
    assert audit.loc[0, "eligible_recipient_count"] == 1
    assert audit.loc[0, "redistributed_weight"] == pytest.approx(0.25)
    assert audit.loc[0, "cash_weight"] == pytest.approx(0.0)


def test_cross_sectional_residual_momentum_selects_high_residual_winners() -> None:
    from atlas20.derivatives.signals import build_cross_sectional_residual_momentum_schedule

    index = pd.date_range("2025-01-01", periods=75, freq="D", tz="UTC")
    market_log_returns = pd.Series(
        0.002 + 0.008 * np.sin(np.arange(len(index))), index=index, dtype=float
    )
    residual_log_returns = {
        "bitcoin": 0.0,
        "A": 0.006,
        "B": 0.004,
        "C": 0.003,
        "D": 0.002,
        "E": 0.001,
        "F": 0.0,
        "G": -0.002,
        "H": -0.004,
    }
    growth = list(residual_log_returns)
    prices = pd.DataFrame(
        {
            asset: 100.0
            * np.exp((market_log_returns + residual).cumsum())
            for asset, residual in residual_log_returns.items()
        },
        index=index,
    )
    universe = pd.DataFrame(
        {"rebalance_date": [index[-1]] * len(growth), "coin_id": growth}
    )
    h5 = {index[-1]: pd.Series({"bitcoin": 0.5})}

    schedule = build_cross_sectional_residual_momentum_schedule(
        prices,
        universe,
        h5,
        calendar=[index[-1]],
        eligible=set(growth),
        beta_lookback_days=60,
        min_beta_observations=45,
        momentum_lookback_days=28,
        rebalance_days=28,
        count=2,
        per_asset_weight=0.05,
        min_assets=4,
        anchor=index[-1],
    )

    assert schedule[index[-1]].to_dict() == {
        "A": pytest.approx(0.05),
        "B": pytest.approx(0.05),
        "G": pytest.approx(-0.05),
        "H": pytest.approx(-0.05),
    }


def test_cross_sectional_residual_momentum_fails_closed_without_market_factor() -> None:
    from atlas20.derivatives.signals import build_cross_sectional_residual_momentum_schedule

    index = pd.date_range("2025-01-01", periods=75, freq="D", tz="UTC")
    prices = pd.DataFrame(
        {
            "A": np.linspace(100.0, 120.0, len(index)),
            "B": np.linspace(100.0, 90.0, len(index)),
        },
        index=index,
    )
    universe = pd.DataFrame(
        {"rebalance_date": [index[-1], index[-1]], "coin_id": ["A", "B"]}
    )

    schedule = build_cross_sectional_residual_momentum_schedule(
        prices,
        universe,
        {},
        calendar=[index[-1]],
        eligible={"A", "B"},
        count=1,
        min_assets=2,
        anchor=index[-1],
    )

    assert schedule[index[-1]].empty


def test_cross_sectional_residual_reversal_flips_the_signed_sleeve() -> None:
    from atlas20.derivatives.signals import build_cross_sectional_residual_momentum_schedule

    index = pd.date_range("2025-01-01", periods=75, freq="D", tz="UTC")
    market_log_returns = pd.Series(
        0.002 + 0.008 * np.sin(np.arange(len(index))), index=index, dtype=float
    )
    residual_log_returns = {
        "bitcoin": 0.0,
        "A": 0.006,
        "B": 0.004,
        "C": 0.003,
        "D": 0.002,
        "E": 0.001,
        "F": 0.0,
        "G": -0.002,
        "H": -0.004,
    }
    prices = pd.DataFrame(
        {
            asset: 100.0 * np.exp((market_log_returns + residual).cumsum())
            for asset, residual in residual_log_returns.items()
        },
        index=index,
    )
    universe = pd.DataFrame(
        {
            "rebalance_date": [index[-1]] * len(residual_log_returns),
            "coin_id": list(residual_log_returns),
        }
    )

    schedule = build_cross_sectional_residual_momentum_schedule(
        prices,
        universe,
        {},
        calendar=[index[-1]],
        eligible=set(residual_log_returns),
        count=2,
        min_assets=4,
        anchor=index[-1],
        direction=-1,
    )

    assert schedule[index[-1]].to_dict() == {
        "A": pytest.approx(-0.025),
        "B": pytest.approx(-0.025),
        "G": pytest.approx(0.025),
        "H": pytest.approx(0.025),
    }


def test_cross_sectional_residual_momentum_can_skip_recent_observations() -> None:
    from atlas20.derivatives.signals import build_cross_sectional_residual_momentum_schedule

    index = pd.date_range("2025-01-01", periods=160, freq="D", tz="UTC")
    market_log_returns = pd.Series(
        0.001 * np.sin(np.arange(len(index)) * 0.37),
        index=index,
        dtype=float,
    )
    residual_a = np.full(len(index), 0.005)
    residual_b = np.full(len(index), -0.005)
    residual_a[-21:] = -0.02
    residual_b[-21:] = 0.02
    prices = pd.DataFrame(
        {
            "bitcoin": 100.0 * np.exp(market_log_returns.cumsum()),
            "A": 100.0 * np.exp((market_log_returns + residual_a).cumsum()),
            "B": 100.0 * np.exp((market_log_returns + residual_b).cumsum()),
        },
        index=index,
    )
    universe = pd.DataFrame(
        {"rebalance_date": [index[-1], index[-1]], "coin_id": ["A", "B"]}
    )

    common = dict(
        calendar=[index[-1]],
        eligible={"A", "B"},
        beta_lookback_days=120,
        min_beta_observations=90,
        momentum_lookback_days=63,
        count=1,
        per_asset_weight=0.1,
        min_assets=2,
        anchor=index[-1],
    )
    with_skip = build_cross_sectional_residual_momentum_schedule(
        prices, universe, {}, skip_days=21, **common
    )
    without_skip = build_cross_sectional_residual_momentum_schedule(
        prices, universe, {}, skip_days=0, **common
    )

    assert with_skip[index[-1]]["A"] == pytest.approx(0.1)
    assert with_skip[index[-1]]["B"] == pytest.approx(-0.1)
    assert without_skip[index[-1]]["A"] == pytest.approx(-0.1)
    assert without_skip[index[-1]]["B"] == pytest.approx(0.1)


def _wide_weak_short_fixture() -> tuple[
    pd.DatetimeIndex,
    pd.Timestamp,
    pd.DataFrame,
    pd.DataFrame,
    pd.DataFrame,
]:
    dates = pd.date_range("2026-01-01", periods=22, freq="D", tz="UTC")
    assets = ["held", "top-weak", "outer-weak", "outer-next", "strong"]
    slopes = [0.0, -1.0, -4.0, -3.0, 3.0]
    prices = pd.DataFrame(
        {
            asset: [100.0 + slope * i for i in range(len(dates))]
            for asset, slope in zip(assets, slopes, strict=True)
        },
        index=dates,
    )
    anchor = dates[14]
    universe = pd.DataFrame(
        {
            "rebalance_date": [anchor] * len(assets),
            "coin_id": assets,
            # Executable final ranks do not redefine original CMC ranks
            # for the 21-50 mechanism control.
            "universe_rank": [1, 2, 1, 2, 51],
            "original_rank": [1, 2, 21, 22, 51],
        }
    )
    funding = pd.DataFrame(0.0, index=dates[11:15], columns=assets)
    return dates, anchor, prices, universe, funding


def test_weak_short_top50_can_select_an_outer_weak_asset_without_shorting_a_long() -> None:
    from atlas20.derivatives.signals import build_cross_sectional_weak_short_schedule

    dates, anchor, prices, universe, funding = _wide_weak_short_fixture()
    schedule = build_cross_sectional_weak_short_schedule(
        prices,
        universe,
        {anchor: pd.Series({"held": 0.5})},
        calendar=dates,
        funding_rates=funding,
        eligible=set(prices.columns),
        short_count=2,
        anchor=anchor,
        short_universe="top50",
    )

    assert schedule[anchor].to_dict() == {
        "outer-weak": pytest.approx(0.025),
        "outer-next": pytest.approx(0.025),
    }


def test_weak_short_21_to_50_rejects_top20_and_keeps_the_long_exclusion() -> None:
    from atlas20.derivatives.signals import build_cross_sectional_weak_short_schedule

    dates, anchor, prices, universe, funding = _wide_weak_short_fixture()
    schedule = build_cross_sectional_weak_short_schedule(
        prices,
        universe,
        {anchor: pd.Series({"outer-weak": 0.5})},
        calendar=dates,
        funding_rates=funding,
        eligible=set(prices.columns),
        short_count=2,
        anchor=anchor,
        short_universe="21-50",
    )

    assert schedule[anchor].to_dict() == {"outer-next": pytest.approx(0.025)}


def test_weak_short_21_to_50_supports_an_unbound_pit_universe() -> None:
    from atlas20.derivatives.signals import build_cross_sectional_weak_short_schedule

    dates, anchor, prices, universe, funding = _wide_weak_short_fixture()
    universe = universe.drop(columns="original_rank")
    universe["universe_rank"] = [1, 2, 21, 22, 51]
    schedule = build_cross_sectional_weak_short_schedule(
        prices, universe, {}, calendar=dates, funding_rates=funding,
        eligible=set(prices.columns), short_count=2, anchor=anchor,
        short_universe="21-50",
    )
    assert schedule[anchor].to_dict() == {
        "outer-weak": pytest.approx(0.025),
        "outer-next": pytest.approx(0.025),
    }


def test_weak_short_rejects_an_unknown_universe_instead_of_silently_using_top20() -> None:
    from atlas20.derivatives.signals import build_cross_sectional_weak_short_schedule

    dates, anchor, prices, universe, funding = _wide_weak_short_fixture()
    with pytest.raises(ValueError, match="short_universe"):
        build_cross_sectional_weak_short_schedule(
            prices,
            universe,
            {},
            calendar=dates,
            funding_rates=funding,
            eligible=set(prices.columns),
            anchor=anchor,
            short_universe="top100",
        )


def test_funding_rank_excludes_ineligible_assets_from_the_cross_section() -> None:
    from atlas20.derivatives.signals import funding_rank_percentile

    day = pd.Timestamp("2026-01-10", tz="UTC")
    assets = ["a", "b", "c", "d", "e", "ineligible"]
    funding = pd.DataFrame(
        {asset: [0.0001 * (i + 1)] for i, asset in enumerate(assets)},
        index=pd.DatetimeIndex(["2026-01-08T00:00:00Z", "2026-01-09T00:00:00Z"]),
    )
    universe = pd.DataFrame({"rebalance_date": [day] * len(assets), "coin_id": assets})

    assert funding_rank_percentile(
        funding, universe, "a", as_of=day, eligible=set(assets[:-1]), lookback_days=7
    ) == pytest.approx(0.2)
