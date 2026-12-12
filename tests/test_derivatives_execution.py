from __future__ import annotations

import pytest

from atlas20.derivatives.execution import (
    AccountState,
    ContractSpec,
    PositionState,
    build_execution_plan,
)

DEFAULT_MARGIN = 0.515


def _spec(symbol: str = "NEARUSDT", **kwargs) -> ContractSpec:
    payload = {
        "min_order_qty": 1.0,
        "quantity_multiplier": 1.0,
        "min_order_usdt": 5.0,
        "quantity_precision": 0,
        "price_multiplier": 0.01,
        "price_precision": 2,
    }
    payload.update(kwargs)
    return ContractSpec(symbol=symbol, **payload)


def _position(asset: str = "near", *, size: float, entry: float, mark: float, margin: float) -> PositionState:
    return PositionState(
        asset=asset,
        symbol=f"{asset.upper()}USDT",
        side="long",
        size=size,
        entry_price=entry,
        mark_price=mark,
        margin=margin,
    )


def test_empty_account_opens_the_target_sized_from_live_equity() -> None:
    plan = build_execution_plan(
        AccountState(equity=500.0, available_margin=500.0),
        {"near": 1.25 * 0.4},
        {"near": _spec()},
        {"near": 2.0},
    )

    assert len(plan.orders) == 1
    order = plan.orders[0]
    assert order.action == "OPEN"
    assert order.size == 125.0  # 0.5 weight x 500 equity / 2.0 price
    assert plan.expected_gross_notional == pytest.approx(250.0)
    assert plan.expected_margin == pytest.approx(250.0 * DEFAULT_MARGIN)


def test_dynamic_balance_halves_the_order_when_equity_halves() -> None:
    spec, price = {"near": _spec()}, {"near": 2.0}
    rich = build_execution_plan(
        AccountState(equity=1000.0, available_margin=1000.0), {"near": 0.5}, spec, price
    )
    poor = build_execution_plan(
        AccountState(equity=500.0, available_margin=500.0), {"near": 0.5}, spec, price
    )

    assert rich.orders[0].size == pytest.approx(2.0 * poor.orders[0].size)


def test_quantity_is_floored_to_the_contract_step() -> None:
    plan = build_execution_plan(
        AccountState(equity=100.0, available_margin=100.0),
        {"doge": 0.5},
        {"doge": _spec("DOGEUSDT", quantity_multiplier=10.0, min_order_qty=10.0, quantity_precision=0)},
        {"doge": 0.1234},
    )

    order = plan.orders[0]
    assert order.size % 10.0 == 0.0
    assert order.size * 0.1234 <= 100.0 * 0.5


def test_order_below_venue_minimum_is_skipped_with_a_warning() -> None:
    plan = build_execution_plan(
        AccountState(equity=100.0, available_margin=100.0),
        {"near": 0.02},
        {"near": _spec(min_order_usdt=50.0)},
        {"near": 2.0},
    )

    assert plan.orders == []
    assert any("below venue minimum" in warning for warning in plan.warnings)


def test_reduce_below_venue_minimum_keeps_the_position() -> None:
    position = _position(size=100.0, entry=2.0, mark=2.0, margin=100.0 * 2.0 * DEFAULT_MARGIN)
    plan = build_execution_plan(
        AccountState(equity=200.0, available_margin=0.0, positions={"near": position}),
        {"near": 0.999},
        {"near": _spec(min_order_usdt=5.0)},
        {"near": 2.0},
    )

    assert plan.orders == []
    assert any("kept for now" in warning for warning in plan.warnings)


def test_skipped_reduce_blocks_other_opens_in_the_same_rotation() -> None:
    position = _position(size=175.0, entry=2.0, mark=2.0, margin=180.25)
    plan = build_execution_plan(
        AccountState(equity=200.0, available_margin=100.0, positions={"near": position}),
        {"near": 1.74, "bch": 0.01},
        {"near": _spec(), "bch": _spec("BCHUSDT", min_order_usdt=1.0)},
        {"near": 2.0, "bch": 2.0},
        max_gross_exposure=350.0,
        max_margin_utilization=1.0,
    )

    assert all(order.symbol != "BCHUSDT" for order in plan.orders)
    assert any("open skipped" in warning for warning in plan.warnings)


def test_non_event_maintenance_preserves_same_side_drift() -> None:
    position = PositionState(
        asset="near",
        symbol="NEARUSDT",
        side="short",
        size=10.0,
        entry_price=5.0,
        mark_price=5.0,
        margin=25.75,
    )
    plan = build_execution_plan(
        AccountState(equity=500.0, available_margin=0.0, positions={"near": position}),
        {"near": -0.05},
        {"near": _spec()},
        {"near": 5.0},
        rebalance_to_target=False,
    )

    assert plan.orders == []
    assert plan.margin_intents == []
    assert plan.expected_gross_notional == pytest.approx(50.0)


def test_non_event_maintenance_margin_uses_actual_position_not_frozen_target() -> None:
    """A held leg unchanged by maintenance must not preview a margin top-up."""

    position = PositionState(
        asset="near",
        symbol="NEARUSDT",
        side="short",
        size=10.0,
        entry_price=5.0,
        mark_price=5.0,
        margin=25.75,
    )
    plan = build_execution_plan(
        AccountState(equity=500.0, available_margin=0.0, positions={"near": position}),
        # The stale event asks for 62.50 USDT, but maintenance preserves the
        # actual 50 USDT leg and its existing 25.75 USDT margin.
        {"near": -0.125},
        {"near": _spec()},
        {"near": 5.0},
        rebalance_to_target=False,
    )

    assert plan.orders == []
    assert plan.margin_intents == []
    assert plan.target_notional == {"near": pytest.approx(50.0)}
    assert plan.signed_target_notional == {"near": pytest.approx(-50.0)}
    assert plan.expected_margin == pytest.approx(25.75)


def test_frozen_target_quantities_override_current_equity_weight_sizing() -> None:
    """A partial event retry must finish the event, not resize to today's equity."""

    plan = build_execution_plan(
        AccountState(equity=1_000.0, available_margin=1_000.0),
        {"near": 0.1},
        {"near": _spec()},
        {"near": 5.0},
        target_quantities={"near": -10.0},
    )

    assert len(plan.orders) == 1
    assert plan.orders[0].action == "OPEN"
    assert plan.orders[0].size == pytest.approx(10.0)
    assert plan.signed_target_notional == {"near": pytest.approx(-50.0)}


def test_maintenance_closes_a_residual_stopped_leg_and_never_reopens_it() -> None:
    residual = PositionState(
        asset="near",
        symbol="NEARUSDT",
        side="short",
        size=4.0,
        entry_price=5.0,
        mark_price=5.0,
        margin=10.3,
    )
    plan = build_execution_plan(
        AccountState(equity=500.0, available_margin=0.0, positions={"near": residual}),
        {"near": -0.05},
        {"near": _spec()},
        {"near": 5.0},
        rebalance_to_target=False,
        target_quantities={"near": 0.0},
    )
    missing = build_execution_plan(
        AccountState(equity=500.0, available_margin=500.0),
        {"near": -0.05},
        {"near": _spec()},
        {"near": 5.0},
        rebalance_to_target=True,
        target_quantities={"near": 0.0},
    )

    assert [(order.action, order.reduce_only) for order in plan.orders] == [
        ("CLOSE", True)
    ]
    assert missing.orders == []


def test_non_event_maintenance_reduces_gross_when_it_breaches_the_hard_cap() -> None:
    position = PositionState(
        asset="near",
        symbol="NEARUSDT",
        side="short",
        size=100.0,
        entry_price=2.0,
        mark_price=2.0,
        margin=120.0,
    )
    plan = build_execution_plan(
        AccountState(equity=100.0, available_margin=0.0, positions={"near": position}),
        {"near": -1.0},
        {"near": _spec()},
        {"near": 2.0},
        max_gross_exposure=125.0,
        rebalance_to_target=False,
    )

    assert len(plan.orders) == 1
    assert plan.orders[0].action == "REDUCE"
    assert plan.orders[0].size == pytest.approx(38.0)
    assert plan.expected_gross_notional <= 125.0 + 1e-9
    assert any("gross" in warning and "risk" in warning for warning in plan.warnings)


def test_gross_cap_uses_the_minimum_tradeable_reduction_instead_of_closing_all() -> None:
    position = PositionState(
        asset="near",
        symbol="NEARUSDT",
        side="short",
        size=100.0,
        entry_price=2.0,
        mark_price=2.0,
        margin=120.0,
    )
    plan = build_execution_plan(
        AccountState(equity=1_000.0, available_margin=0.0, positions={"near": position}),
        {"near": -0.2},
        {"near": _spec()},
        {"near": 2.0},
        max_gross_exposure=199.5,
        rebalance_to_target=False,
    )

    assert len(plan.orders) == 1
    assert plan.orders[0].action == "REDUCE"
    assert plan.orders[0].size == pytest.approx(3.0)
    assert plan.expected_gross_notional <= 199.5 + 1e-9


def test_non_event_maintenance_still_closes_out_of_book_risk() -> None:
    position = _position("cardano", size=100.0, entry=0.5, mark=0.6, margin=30.9)
    plan = build_execution_plan(
        AccountState(equity=200.0, available_margin=0.0, positions={"cardano": position}),
        {"near": 0.5},
        {"near": _spec(), "cardano": _spec("ADAUSDT")},
        {"near": 2.0, "cardano": 0.6},
        rebalance_to_target=False,
    )

    assert [(order.asset, order.action) for order in plan.orders] == [("cardano", "CLOSE")]


def test_drift_position_outside_the_target_book_is_closed() -> None:
    position = _position("cardano", size=100.0, entry=0.5, mark=0.6, margin=100.0 * 0.6 * DEFAULT_MARGIN)
    plan = build_execution_plan(
        AccountState(equity=200.0, available_margin=0.0, positions={"cardano": position}),
        {"near": 0.5},
        {"near": _spec(), "cardano": _spec("ADAUSDT")},
        {"near": 2.0, "cardano": 0.6},
    )

    close = next(order for order in plan.orders if order.asset == "cardano")
    assert close.action == "CLOSE"
    assert close.side == "sell"
    assert close.reduce_only is True


def test_manual_close_is_reopened_by_the_next_plan() -> None:
    plan = build_execution_plan(
        AccountState(equity=1000.0, available_margin=1000.0),
        {"near": 0.6},
        {"near": _spec()},
        {"near": 2.0},
    )

    assert [order.action for order in plan.orders] == ["OPEN"]


def test_missing_price_drops_the_target_and_warns() -> None:
    plan = build_execution_plan(
        AccountState(equity=1000.0, available_margin=1000.0),
        {"near": 0.6, "sol": 0.4},
        {"near": _spec(), "sol": _spec("SOLUSDT")},
        {"near": 2.0},
    )

    assert [order.asset for order in plan.orders] == ["near"]
    assert any("sol" in warning and "no usable price" in warning for warning in plan.warnings)


def test_missing_contract_spec_drops_the_target_and_warns() -> None:
    plan = build_execution_plan(
        AccountState(equity=1000.0, available_margin=1000.0),
        {"near": 0.6},
        {},
        {"near": 2.0},
    )

    assert plan.orders == []
    assert any("no contract spec" in warning for warning in plan.warnings)


def test_margin_intent_tops_up_to_51_5_percent_of_notional() -> None:
    # A 2x isolated position posts 50%; the spec wants 51.5%.
    position = _position(size=500.0, entry=2.0, mark=2.0, margin=1000.0 * 0.50)
    plan = build_execution_plan(
        AccountState(equity=1000.0, available_margin=100.0, positions={"near": position}),
        {"near": 1.0},
        {"near": _spec()},
        {"near": 2.0},
    )

    assert plan.orders == []  # already at target size
    intent = next(item for item in plan.margin_intents if item.asset == "near")
    assert intent.operation == "add"
    assert intent.amount == pytest.approx(1000.0 * (0.515 - 0.50))


def test_margin_intent_removes_excess_margin_after_a_reduce() -> None:
    # Over-margined leg: 60% posted, target notional cuts the leg by a third.
    position = _position(size=300.0, entry=2.0, mark=2.0, margin=600.0 * 0.60)
    plan = build_execution_plan(
        AccountState(equity=1000.0, available_margin=0.0, positions={"near": position}),
        {"near": 0.4},
        {"near": _spec()},
        {"near": 2.0},
    )

    reduce = next(order for order in plan.orders if order.action == "REDUCE")
    assert reduce.size == pytest.approx(300.0 - 1000.0 * 0.4 / 2.0)
    intent = next(item for item in plan.margin_intents if item.asset == "near")
    assert intent.operation == "remove"
    # 400 USDT final notional wants 206 of margin; the reduce releases
    # margin proportionally, leaving 240.
    assert intent.amount == pytest.approx(240.0 - 400.0 * 0.515)


def test_available_margin_shrinks_an_open_instead_of_failing() -> None:
    plan = build_execution_plan(
        AccountState(equity=1000.0, available_margin=60.0),
        {"near": 1.0},
        {"near": _spec()},
        {"near": 2.0},
    )

    order = plan.orders[0]
    assert order.notional <= 60.0 / (DEFAULT_MARGIN + 0.0006) + 2.0
    assert order.notional >= 100.0
    assert any("scaled" in warning for warning in plan.warnings)


def test_no_available_margin_skips_the_open() -> None:
    plan = build_execution_plan(
        AccountState(equity=1000.0, available_margin=0.0),
        {"near": 1.0},
        {"near": _spec()},
        {"near": 2.0},
    )

    assert plan.orders == []
    assert any("no available margin" in warning for warning in plan.warnings)


def test_margin_utilization_cap_scales_the_whole_book() -> None:
    plan = build_execution_plan(
        AccountState(equity=1000.0, available_margin=1000.0),
        {"near": 1.25},
        {"near": _spec()},
        {"near": 2.0},
        leverage=2.0,
        max_margin_utilization=0.60,
    )

    capped = 0.60 * 1000.0 / DEFAULT_MARGIN
    # Flooring to the quantity step can only pull the book slightly below the cap.
    assert capped - 2.0 <= plan.expected_gross_notional <= capped + 1e-9
    assert any("margin-utilization cap" in warning for warning in plan.warnings)


def test_all_cash_target_closes_every_leg() -> None:
    positions = {
        "near": _position(size=100.0, entry=2.0, mark=2.0, margin=103.0),
        "sol": _position("sol", size=10.0, entry=100.0, mark=90.0, margin=515.0),
    }
    plan = build_execution_plan(
        AccountState(equity=1000.0, available_margin=100.0, positions=positions),
        {},
        {"near": _spec(), "sol": _spec("SOLUSDT")},
        {"near": 2.0, "sol": 90.0},
    )

    assert {order.action for order in plan.orders} == {"CLOSE"}
    assert len(plan.orders) == 2


def test_close_loss_larger_than_released_margin_does_not_credit_cash() -> None:
    loss_making_long = _position(
        size=100.0,
        entry=2.0,
        mark=1.0,
        margin=10.0,
    )

    plan = build_execution_plan(
        AccountState(
            equity=500.0,
            available_margin=100.0,
            positions={"near": loss_making_long},
        ),
        {"near": -0.4},
        {"near": _spec()},
        {"near": 1.0},
        taker_fee_rate=0.0,
    )

    close, open_short = plan.orders
    assert close.action == "CLOSE"
    # Closing releases 10 margin but realises a 100 loss: only 10 USDT remains.
    # The old cash-delta branch erased that negative settlement and sized the
    # opposite leg from 100 USDT instead.
    assert open_short.action == "OPEN"
    assert open_short.size == pytest.approx(19.0)


def test_zero_equity_suppresses_new_targets_and_closes_the_held_leg() -> None:
    position = _position(size=100.0, entry=2.0, mark=2.0, margin=100.0)
    plan = build_execution_plan(
        AccountState(equity=0.0, available_margin=0.0, positions={"near": position}),
        {"near": 0.5},
        {"near": _spec()},
        {"near": 2.0},
    )

    assert [(order.action, order.reduce_only) for order in plan.orders] == [("CLOSE", True)]
    assert plan.signed_target_notional == {}
    assert any("risk-reducing" in warning.lower() for warning in plan.warnings)


def test_non_finite_equity_is_rejected() -> None:
    with pytest.raises(ValueError, match="finite"):
        build_execution_plan(
            AccountState(equity=float("nan"), available_margin=0.0), {}, {}, {}
        )


def test_non_finite_available_margin_is_rejected() -> None:
    with pytest.raises(ValueError, match="available margin"):
        build_execution_plan(
            AccountState(equity=100.0, available_margin=float("nan")), {}, {}, {}
        )


def test_non_finite_leverage_is_rejected() -> None:
    with pytest.raises(ValueError, match="leverage"):
        build_execution_plan(
            AccountState(equity=100.0, available_margin=100.0),
            {},
            {},
            {},
            leverage=float("nan"),
        )


def test_non_finite_max_gross_exposure_is_rejected() -> None:
    with pytest.raises(ValueError, match="max_gross_exposure"):
        build_execution_plan(
            AccountState(equity=100.0, available_margin=100.0),
            {},
            {},
            {},
            max_gross_exposure=float("nan"),
        )


def test_negative_fee_and_minimum_rebalance_are_rejected() -> None:
    with pytest.raises(ValueError, match="taker_fee_rate"):
        build_execution_plan(
            AccountState(equity=100.0, available_margin=100.0),
            {},
            {},
            {},
            taker_fee_rate=-0.001,
        )
    with pytest.raises(ValueError, match="min_rebalance_usdt"):
        build_execution_plan(
            AccountState(equity=100.0, available_margin=100.0),
            {},
            {},
            {},
            min_rebalance_usdt=-1.0,
        )


def test_mirror_engine_reproduces_an_engine_style_rebalance() -> None:
    # Engine-style state: 1.0 equity, one leg at 0.5 weight, price 2.0.
    position = _position(size=0.5, entry=2.0, mark=2.0, margin=1.0 * DEFAULT_MARGIN)
    plan = build_execution_plan(
        AccountState(equity=1.0, available_margin=1.0 - position.margin, positions={"near": position}),
        {"near": 0.25},
        {},
        {"near": 2.0},
        mirror_engine=True,
    )

    reduce = plan.orders[0]
    assert reduce.action == "REDUCE"
    assert reduce.size == pytest.approx(0.5 - 0.25 * 1.0 / 2.0)


def _short_position(
    asset: str = "near",
    *,
    size: float,
    entry: float,
    mark: float,
    margin: float,
) -> PositionState:
    return PositionState(
        asset=asset,
        symbol=f"{asset.upper()}USDT",
        side="short",
        size=size,
        entry_price=entry,
        mark_price=mark,
        margin=margin,
    )


def test_empty_account_opens_a_signed_short_with_short_side() -> None:
    plan = build_execution_plan(
        AccountState(equity=1000.0, available_margin=1000.0),
        {"near": -0.25},
        {"near": _spec()},
        {"near": 2.0},
    )

    assert len(plan.orders) == 1
    order = plan.orders[0]
    assert order.action == "OPEN"
    assert order.side == "sell"
    assert order.pos_side == "short"
    assert order.size == 125.0
    assert plan.signed_target_notional["near"] == pytest.approx(-250.0)
    assert plan.target_notional["near"] == pytest.approx(250.0)
    assert plan.expected_gross_notional == pytest.approx(250.0)


def test_all_cash_target_closes_a_short_with_a_buy_and_short_position_side() -> None:
    position = _short_position(size=100.0, entry=2.0, mark=2.0, margin=103.0)
    plan = build_execution_plan(
        AccountState(equity=1000.0, available_margin=100.0, positions={"near": position}),
        {},
        {"near": _spec()},
        {"near": 2.0},
    )

    assert len(plan.orders) == 1
    order = plan.orders[0]
    assert order.action == "CLOSE"
    assert order.side == "buy"
    assert order.pos_side == "short"
    assert order.size == 100.0
    assert order.reduce_only is True


def test_long_to_short_flip_closes_then_opens_the_opposite_side() -> None:
    position = _position(size=100.0, entry=2.0, mark=2.0, margin=103.0)
    plan = build_execution_plan(
        AccountState(equity=1000.0, available_margin=100.0, positions={"near": position}),
        {"near": -0.2},
        {"near": _spec()},
        {"near": 2.0},
    )

    assert [(order.action, order.side, order.pos_side) for order in plan.orders] == [
        ("CLOSE", "sell", "long"),
        ("OPEN", "sell", "short"),
    ]
    assert [order.size for order in plan.orders] == [100.0, 100.0]
    assert plan.signed_target_notional["near"] == pytest.approx(-200.0)


def test_short_open_carries_the_configured_mark_price_stop() -> None:
    plan = build_execution_plan(
        AccountState(equity=1000.0, available_margin=1000.0),
        {"near": -0.25},
        {"near": _spec()},
        {"near": 2.0},
        short_stop_loss_pct=0.20,
    )

    order = plan.orders[0]
    assert order.stop_loss == pytest.approx(2.40)
    assert order.as_dict()["stop_loss"] == pytest.approx(2.40)


def test_short_stop_price_is_rounded_up_to_the_instrument_tick() -> None:
    plan = build_execution_plan(
        AccountState(equity=1000.0, available_margin=1000.0),
        {"near": -0.25},
        {"near": _spec()},
        {"near": 2.01},
        short_stop_loss_pct=0.20,
    )

    assert plan.orders[0].stop_loss == pytest.approx(2.42)


def test_short_increase_stop_tracks_weighted_entry_price() -> None:
    position = _short_position(size=50.0, entry=1.8, mark=2.0, margin=51.5)
    plan = build_execution_plan(
        AccountState(equity=1000.0, available_margin=1000.0, positions={"near": position}),
        {"near": -0.25},
        {"near": _spec()},
        {"near": 2.0},
        short_stop_loss_pct=0.20,
    )

    order = next(item for item in plan.orders if item.action == "INCREASE")
    expected_entry = (50.0 * 1.8 + 75.0 * 2.0) / 125.0
    assert order.stop_loss == pytest.approx(2.31)
    assert order.stop_loss >= expected_entry * 1.20


def test_short_close_does_not_submit_a_new_stop() -> None:
    position = _short_position(size=100.0, entry=2.0, mark=2.0, margin=103.0)
    plan = build_execution_plan(
        AccountState(equity=1000.0, available_margin=100.0, positions={"near": position}),
        {},
        {"near": _spec()},
        {"near": 2.0},
        short_stop_loss_pct=0.20,
    )

    assert plan.orders[0].action == "CLOSE"
    assert plan.orders[0].stop_loss is None


def test_short_stop_loss_rejects_invalid_percentage() -> None:
    with pytest.raises(ValueError, match="short_stop_loss_pct"):
        build_execution_plan(
            AccountState(equity=1000.0, available_margin=1000.0),
            {"near": -0.25},
            {"near": _spec()},
            {"near": 2.0},
            short_stop_loss_pct=1.0,
        )


def test_max_gross_exposure_scales_signed_long_short_book() -> None:
    plan = build_execution_plan(
        AccountState(equity=1000.0, available_margin=1000.0),
        {"near": -0.8, "sol": 0.8},
        {"near": _spec(), "sol": _spec("SOLUSDT")},
        {"near": 2.0, "sol": 20.0},
        leverage=2.0,
        max_margin_utilization=1.0,
        max_gross_exposure=1250.0,
    )

    assert plan.expected_gross_notional <= 1250.0 + 1e-9
    assert plan.expected_gross_notional >= 1240.0
    assert any("gross" in warning.lower() for warning in plan.warnings)


def test_short_margin_intent_uses_short_position_side() -> None:
    position = _short_position(size=500.0, entry=2.0, mark=2.0, margin=1000.0 * 0.50)
    plan = build_execution_plan(
        AccountState(equity=1000.0, available_margin=100.0, positions={"near": position}),
        {"near": -1.0},
        {"near": _spec()},
        {"near": 2.0},
    )

    intent = next(item for item in plan.margin_intents if item.asset == "near")
    assert intent.pos_side == "short"
    assert intent.operation == "add"
    assert intent.amount == pytest.approx(1000.0 * (0.515 - 0.50))


def test_margin_utilization_cap_must_be_a_fraction() -> None:
    with pytest.raises(ValueError, match="max_margin_utilization"):
        build_execution_plan(
            AccountState(equity=1000.0, available_margin=1000.0),
            {"near": 0.5},
            {"near": _spec()},
            {"near": 2.0},
            max_margin_utilization=1.01,
        )


def test_maintenance_gross_cap_also_obeys_the_portfolio_margin_cap() -> None:
    """A 1.749x book must be reduced even though it is below the 1.75x label.

    0.90 * 100 / 0.515 = 174.76 USDT of gross is the executable margin ceiling;
    a 174.9 USDT leg is above it.  The maintenance planner must not leave the
    book untouched just because the raw gross multiple is still below 1.75.
    """

    position = PositionState(
        asset="near",
        symbol="NEARUSDT",
        side="short",
        size=87.45,
        entry_price=2.0,
        mark_price=2.0,
        margin=45.0,
    )
    plan = build_execution_plan(
        AccountState(equity=100.0, available_margin=0.0, positions={"near": position}),
        {"near": -0.5},
        {"near": _spec()},
        {"near": 2.0},
        max_gross_exposure=175.0,
        max_margin_utilization=0.90,
        rebalance_to_target=False,
    )

    assert len(plan.orders) == 1
    assert plan.orders[0].action == "REDUCE"
    assert plan.expected_gross_notional <= 100.0 * 0.90 / 0.515 + 1e-9
    assert any("hard cap" in warning for warning in plan.warnings)


def test_bitget_instrument_uses_the_real_price_step_fields() -> None:
    """Stop prices must be rounded onto Bitget's actual price grid.

    Bitget exposes ``priceEndStep`` and ``pricePlace``; ``priceMultiplier`` is
    absent, so the parsed spec carried a zero step and no precision and
    ``round_up_price`` returned the raw value.  The venue then rejected the stop
    with code 45115: the 2026-12-06 BTC open failed for exactly this reason
    while BNB passed only because its price already happened to be on-grid.
    """
    spec = ContractSpec.from_bitget_instrument(
        {
            "symbol": "BTCUSDT",
            "minOrderQty": "0.0001",
            "quantityMultiplier": "0.0001",
            "minOrderAmount": "5",
            "priceEndStep": "1",
            "pricePlace": "1",
        }
    )

    assert spec.price_precision == 1
    # 88000 * 1.20 = 105600.0; on a 0.1 grid this must stay exact.
    assert spec.round_up_price(105600.04) == pytest.approx(105600.1)


def test_price_grid_rounding_is_applied_when_only_price_place_is_given() -> None:
    """XRP has pricePlace=4, so a stop must be rounded to four decimals."""
    spec = ContractSpec.from_bitget_instrument(
        {
            "symbol": "XRPUSDT",
            "quantityMultiplier": "1",
            "priceEndStep": "1",
            "pricePlace": "4",
        }
    )

    assert spec.price_precision == 4
    assert spec.round_up_price(1.23456789) == pytest.approx(1.2346)


def test_round_up_price_is_a_no_op_when_no_price_fields_exist() -> None:
    """An instrument without price metadata must not silently corrupt a stop."""
    spec = ContractSpec.from_bitget_instrument({"symbol": "UNKNOWNUSDT"})

    assert spec.round_up_price(123.456789) == pytest.approx(123.456789)


def test_skipped_reduce_allows_unrelated_opens_when_risk_cap_has_headroom() -> None:
    """Reproduces 2026-12-12: a sub-minimum BTC reduce must not block new shorts.

    BTC needed a 0.0001 BTC (~4.74 USDT) reduce below Bitget's 5 USDT minimum,
    while post-rotation gross (~265 USDT) and margin (~26%) were far below the
    1.75x gross cap and 90% margin-utilization cap.
    """
    equity = 518.41
    positions = {
        "ripple": _short_position(
            "ripple", size=92.0, entry=0.7756, mark=0.7756, margin=36.75
        ),
        "monero": _short_position(
            "monero", size=0.26, entry=335.4, mark=335.4, margin=44.91
        ),
        "binancecoin": _short_position(
            "binancecoin", size=0.15, entry=448.24, mark=448.24, margin=34.63
        ),
        "bitcoin": _short_position(
            "bitcoin", size=0.0015, entry=44367.9, mark=47386.1, margin=36.55
        ),
    }
    specs = {
        "ripple": _spec("XRPUSDT", min_order_qty=1.0, quantity_multiplier=1.0, quantity_precision=0),
        "monero": _spec("XMRUSDT", min_order_qty=0.01, quantity_multiplier=0.01, quantity_precision=2),
        "binancecoin": _spec("BNBUSDT", min_order_qty=0.01, quantity_multiplier=0.01, quantity_precision=2),
        "bitcoin": _spec("BTCUSDT", min_order_qty=0.0001, quantity_multiplier=0.0001, quantity_precision=4, price_multiplier=0.1, price_precision=1),
        "chainlink": _spec("LINKUSDT", min_order_qty=0.1, quantity_multiplier=0.1, quantity_precision=1, price_multiplier=0.001, price_precision=3),
        "the-open-network": _spec("GRAMUSDT", min_order_qty=0.1, quantity_multiplier=0.1, quantity_precision=1, price_multiplier=0.0001, price_precision=4),
        "uniswap": _spec("UNIUSDT", min_order_qty=0.1, quantity_multiplier=0.1, quantity_precision=1, price_multiplier=0.001, price_precision=3),
    }
    prices = {
        "ripple": 0.7756,
        "monero": 335.4,
        "binancecoin": 448.24,
        "bitcoin": 47386.1,
        "chainlink": 7.217,
        "the-open-network": 0.7725,
        "uniswap": 3.784,
    }
    targets = {
        "bitcoin": -0.125,
        "chainlink": -0.125,
        "the-open-network": -0.125,
        "uniswap": -0.125,
    }

    plan = build_execution_plan(
        AccountState(equity=equity, available_margin=365.0, positions=positions),
        targets,
        specs,
        prices,
        leverage=4.0,
        max_gross_exposure=1.75 * equity,
        max_margin_utilization=0.90,
        short_stop_loss_pct=0.20,
    )

    closes = [order.asset for order in plan.orders if order.action == "CLOSE"]
    opens = [order for order in plan.orders if order.action == "OPEN"]
    assert set(closes) == {"ripple", "monero", "binancecoin"}
    assert {order.asset for order in opens} == {
        "chainlink",
        "the-open-network",
        "uniswap",
    }
    assert all(order.side == "sell" and order.pos_side == "short" for order in opens)
    assert all(order.stop_loss is not None and order.stop_loss > order.price for order in opens)
    assert any(
        "bitcoin: reduce of 0.0001 below venue minimum; kept for now" in warning
        for warning in plan.warnings
    )
    assert not any("open skipped" in warning for warning in plan.warnings)
    assert plan.expected_gross_notional <= 1.75 * equity + 1e-9
    assert plan.expected_margin <= 0.90 * equity + 1e-9


def test_skipped_reduce_scales_new_opens_to_respect_remaining_cap_headroom() -> None:
    """When a skipped reduce leaves partial cap headroom, new opens scale down to fit."""
    equity = 500.0
    max_gross = 875.0
    max_margin_util = 0.90
    btc = _position("btc", size=111.5, entry=2.0, mark=2.0, margin=114.845)
    specs = {
        "btc": _spec("BTCUSDT", min_order_qty=0.5, quantity_multiplier=0.5, quantity_precision=1, min_order_usdt=5.0),
        "link": _spec("LINKUSDT", min_order_qty=0.1, quantity_multiplier=0.1, quantity_precision=1, min_order_usdt=5.0),
        "uni": _spec("UNIUSDT", min_order_qty=0.1, quantity_multiplier=0.1, quantity_precision=1, min_order_usdt=5.0),
    }
    prices = {"btc": 2.0, "link": 2.0, "uni": 2.0}
    # BTC target is 219 USDT (4 USDT reduce < 5 USDT minimum -> kept at 223 USDT).
    # Remaining opens request 654 USDT total, which would push total gross to 877 > 875
    # and total margin to 451.655 > 450.0.
    targets = {"btc": 219.0 / equity, "link": 327.0 / equity, "uni": 327.0 / equity}

    plan = build_execution_plan(
        AccountState(equity=equity, available_margin=400.0, positions={"btc": btc}),
        targets,
        specs,
        prices,
        leverage=4.0,
        max_gross_exposure=max_gross,
        max_margin_utilization=max_margin_util,
    )

    opens = {order.asset: order for order in plan.orders if order.action == "OPEN"}
    assert set(opens) == {"link", "uni"}
    assert plan.expected_gross_notional <= max_gross + 1e-9
    assert plan.expected_margin <= max_margin_util * equity + 1e-9
    assert any(
        warning.startswith(("gross exposure scaled to", "gross margin scaled to"))
        for warning in plan.warnings
    )


def test_skipped_reduce_blocks_opens_when_margin_cap_has_no_headroom() -> None:
    """Even with gross headroom left, a skipped reduce filling the margin cap blocks opens."""
    equity = 200.0
    # 0.90 * 200 / 0.515 = 349.51456 USDT gross is the margin cap.
    position = _position("near", size=174.76, entry=2.0, mark=2.0, margin=180.0)
    plan = build_execution_plan(
        AccountState(equity=equity, available_margin=100.0, positions={"near": position}),
        {"near": 347.5 / equity, "bch": 2.0 / equity},
        {
            "near": _spec("NEARUSDT", min_order_qty=0.01, quantity_multiplier=0.01, quantity_precision=2, min_order_usdt=5.0),
            "bch": _spec("BCHUSDT", min_order_qty=0.1, quantity_multiplier=0.1, quantity_precision=1, min_order_usdt=1.0),
        },
        {"near": 2.0, "bch": 2.0},
        max_gross_exposure=400.0,
        max_margin_utilization=0.90,
    )

    assert all(order.symbol != "BCHUSDT" for order in plan.orders)
    assert any("open skipped" in warning for warning in plan.warnings)


def test_unclosed_dust_flip_blocks_only_that_asset_not_unrelated_opens() -> None:
    """An uncloseable opposite-side dust leg blocks its own flip, not unrelated legs."""
    dust = _position("near", size=0.4, entry=2.0, mark=2.0, margin=0.412)
    plan = build_execution_plan(
        AccountState(equity=500.0, available_margin=400.0, positions={"near": dust}),
        {"near": -0.1, "sol": -0.1},
        {
            "near": _spec("NEARUSDT", min_order_qty=1.0, quantity_multiplier=1.0, quantity_precision=0),
            "sol": _spec("SOLUSDT", min_order_qty=1.0, quantity_multiplier=1.0, quantity_precision=0),
        },
        {"near": 2.0, "sol": 2.0},
        leverage=4.0,
        max_gross_exposure=1.75 * 500.0,
        max_margin_utilization=0.90,
    )

    assert [order.asset for order in plan.orders] == ["sol"]
    assert any("near: open skipped" in warning for warning in plan.warnings)


def test_available_margin_scale_below_venue_minimum_is_skipped() -> None:
    """Shrinking an open by available margin must not emit a sub-minimum venue order."""
    plan = build_execution_plan(
        AccountState(equity=500.0, available_margin=2.0),
        {"near": -0.2},
        {"near": _spec("NEARUSDT", min_order_qty=1.0, quantity_multiplier=1.0, min_order_usdt=5.0)},
        {"near": 2.0},
        leverage=4.0,
    )

    assert plan.orders == []
    assert any("below venue minimum; skipped" in warning for warning in plan.warnings)
