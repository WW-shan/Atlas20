from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from atlas20.derivatives.bitget import BitgetAPIError
from atlas20.derivatives.execution import (
    AccountState,
    ContractSpec,
    ExecutionPlan,
    MarginIntent,
    OrderIntent,
    PositionState,
    build_execution_plan,
)
from atlas20.derivatives.live_executor import (
    ExecutionReport,
    MakerExecutionConfig,
    OrderFill,
    _check_planned_positions,
    _fee_from_detail,
    execute_plan,
    format_execution_report,
    is_isolated_unsupported,
    match_venue_stop_fills,
    wait_for_fill,
)


def test_fee_detail_sums_usdt_fees() -> None:
    fee, coin = _fee_from_detail(
        {
            "feeDetail": [
                {"fee": "0.01", "feeCoin": "USDT"},
                {"fee": "0.02", "feeCoin": "USDT"},
            ]
        }
    )

    assert fee == pytest.approx(0.03)
    assert coin == "USDT"


def test_fee_uses_strict_top_level_fallback_when_fee_detail_is_absent() -> None:
    fee, coin = _fee_from_detail({"fee": "0.04", "feeCoin": "USDT"})

    assert fee == pytest.approx(0.04)
    assert coin == "USDT"


def test_fee_rejects_conflicting_fee_detail_and_top_level_total() -> None:
    with pytest.raises(ValueError, match="conflicts"):
        _fee_from_detail(
            {
                "feeDetail": [{"fee": "0.01", "feeCoin": "USDT"}],
                "fee": "0.02",
                "feeCoin": "USDT",
            }
        )


def test_filled_order_requires_some_fee_evidence() -> None:
    with pytest.raises(ValueError, match="no fee evidence"):
        _fee_from_detail({"cumExecQty": "1", "feeDetail": []})
    with pytest.raises(ValueError, match="no fee evidence"):
        _fee_from_detail({"cumExecQty": "1"})


def test_unfilled_order_may_report_no_fee() -> None:
    fee, coin = _fee_from_detail({"cumExecQty": "0", "feeDetail": []})

    assert fee == 0.0
    assert coin == ""


@pytest.mark.parametrize(
    "payload",
    [
        {"feeDetail": "oops"},
        {"feeDetail": ["oops"]},
        {"feeDetail": [{"fee": "oops", "feeCoin": "USDT"}]},
        {"feeDetail": [{"fee": "0.01", "feeCoin": "BGB"}]},
        {"feeDetail": [{"fee": "0.01", "feeCoin": "USDT"}, {"fee": "0.02", "feeCoin": "BGB"}]},
        {"fee": "0.01"},
        {"fee": "0.01", "feeCoin": "BGB"},
        {"fee": "oops", "feeCoin": "USDT"},
    ],
)
def test_fee_detail_rejects_malformed_or_mixed_coin_fees(
    payload: dict[str, Any],
) -> None:
    with pytest.raises(ValueError):
        _fee_from_detail(payload)


def _spec(symbol: str = "NEARUSDT", **kwargs: Any) -> ContractSpec:
    payload = {
        "min_order_qty": 1.0,
        "quantity_multiplier": 1.0,
        "min_order_usdt": 5.0,
        "quantity_precision": 0,
    }
    payload.update(kwargs)
    return ContractSpec(symbol=symbol, **payload)


def _plan(*, equity: float = 100.0, weight: float = 0.6, price: float = 5.0, position: PositionState | None = None):
    account = AccountState(
        equity=equity,
        available_margin=equity,
        positions={} if position is None else {position.asset: position},
    )
    return build_execution_plan(
        account,
        {"near": weight},
        {"near": _spec()},
        {"near": price},
    )


class _FakeLiveClient:
    """Records calls and replays canned venue answers."""

    def __init__(
        self,
        *,
        hold_mode: str = "hedge_mode",
        assets: dict[str, Any] | None = None,
        positions: list[dict[str, Any]] | None = None,
        order_infos: dict[str, dict[str, Any]] | None = None,
        reject_isolated_orders: bool = True,
        reject_isolated_leverage: bool = False,
        crossed_leverage_error: str | None = None,
        margin_error: str | None = None,
        place_error: str | None = None,
        echo_stop_loss: bool = True,
        stop_loss_override: float | None = None,
        stop_trigger_by_override: str | None = None,
        stop_order_type_override: str | None = None,
        unfilled: list[dict[str, Any]] | None = None,
        cancel_error: str | None = None,
        strategy_orders: list[dict[str, Any]] | None = None,
        order_history_rows: list[dict[str, Any]] | None = None,
        account_info_value: dict[str, Any] | None = None,
    ) -> None:
        self.hold_mode_value = hold_mode
        self.assets = assets or {
            "usdtEquity": "100",
            "assets": [{"coin": "USDT", "available": "25.0", "balance": "100"}],
        }
        self.positions = positions or []
        self.order_infos = order_infos or {}
        self.reject_isolated_orders = reject_isolated_orders
        self.reject_isolated_leverage = reject_isolated_leverage
        self.crossed_leverage_error = crossed_leverage_error
        self.margin_error = margin_error
        self.place_error = place_error
        self.echo_stop_loss = echo_stop_loss
        self.stop_loss_override = stop_loss_override
        self.stop_trigger_by_override = stop_trigger_by_override
        self.stop_order_type_override = stop_order_type_override
        self.pending_orders = list(unfilled or [])
        self.cancel_error = cancel_error
        self.strategy_orders = list(strategy_orders or [])
        self.order_history_rows = list(order_history_rows or [])
        self.account_info_value = account_info_value or {
            "permType": "read_and_write",
            "permissions": ["uta_trade", "uta_mgt"],
            "traderType": "user",
        }
        self.placed: list[dict[str, Any]] = []
        self.cancelled: list[dict[str, Any]] = []
        self.symbol_configs: dict[tuple[str, str], dict[str, Any]] = {}
        self.leverage_calls: list[dict[str, Any]] = []
        self.margin_calls: list[dict[str, Any]] = []
        self._next_id = 1000

    # -- protocol -----------------------------------------------------
    def account_assets(self) -> dict[str, Any]:
        return self.assets

    def account_info(self) -> dict[str, Any]:
        return dict(self.account_info_value)

    def current_positions(self, **kwargs: Any) -> list[dict[str, Any]]:
        return list(self.positions)

    def hold_mode(self) -> str:
        return self.hold_mode_value

    def account_settings(self) -> dict[str, Any]:
        return {
            "holdMode": self.hold_mode_value,
            "symbolConfigList": [dict(row) for row in self.symbol_configs.values()],
        }

    def set_leverage(self, symbol: str, leverage: float, **kwargs: Any) -> Any:
        self.leverage_calls.append({"symbol": symbol, "leverage": leverage, **kwargs})
        if kwargs.get("margin_mode") == "crossed" and self.crossed_leverage_error:
            raise BitgetAPIError(self.crossed_leverage_error)
        if kwargs.get("margin_mode") == "isolated" and self.reject_isolated_leverage:
            raise BitgetAPIError("Bitget set-leverage HTTP 400: 25200 fixedMargin not support")
        mode = str(kwargs.get("margin_mode") or "crossed")
        self.symbol_configs[(symbol, mode)] = {
            "category": "USDT-FUTURES",
            "symbol": symbol,
            "marginMode": mode,
            "leverage": str(leverage),
            "longLeverage": str(leverage) if mode == "isolated" else None,
            "shortLeverage": str(leverage) if mode == "isolated" else None,
        }
        for row in self.positions:
            if str(row.get("symbol") or "").upper() == symbol.upper():
                row["leverage"] = str(leverage)
                row["marginMode"] = mode
        return "success"

    def set_margin(self, symbol: str, amount: float, **kwargs: Any) -> Any:
        self.margin_calls.append({"symbol": symbol, "amount": amount, **kwargs})
        if self.margin_error:
            raise BitgetAPIError(self.margin_error)
        delta = float(amount) * (
            1.0 if kwargs.get("operation") == "add" else -1.0
        )
        for row in self.positions:
            if str(row.get("symbol") or "").upper() != symbol.upper():
                continue
            current = row.get("positionBalance", row.get("marginSize", 0.0))
            row["positionBalance"] = str(float(current) + delta)
        return "success"

    def place_order(self, **kwargs: Any) -> dict[str, Any]:
        if self.place_error:
            raise BitgetAPIError(self.place_error)
        if kwargs.get("margin_mode") == "isolated" and self.reject_isolated_orders:
            raise BitgetAPIError(
                "Bitget /api/v3/trade/place-order HTTP 400: "
                '{"code":"25200","msg":"fixedMargin not support  validation error"}'
            )
        self._next_id += 1
        order_id = str(self._next_id)
        self.placed.append({**kwargs, "orderId": order_id})
        self.order_infos.setdefault(
            order_id,
            {
                "orderId": order_id,
                "symbol": kwargs["symbol"],
                "side": kwargs["side"],
                "posSide": str(kwargs.get("pos_side") or ""),
                "orderStatus": "filled",
                "cumExecQty": str(kwargs["qty"]),
                "cumExecValue": str(round(float(kwargs["qty"]) * 5.0, 4)),
                "avgPrice": "5.0",
                "feeDetail": [{"feeCoin": "USDT", "fee": "0.03"}],
                "marginMode": "crossed" if kwargs.get("margin_mode") is None else "isolated",
                "stopLoss": str(
                    self.stop_loss_override
                    if self.stop_loss_override is not None
                    else (kwargs.get("stop_loss") or "")
                )
                if self.echo_stop_loss
                else "",
                "slTriggerBy": self.stop_trigger_by_override
                if self.stop_trigger_by_override is not None
                else str(kwargs.get("sl_trigger_by") or ""),
                "slOrderType": self.stop_order_type_override
                if self.stop_order_type_override is not None
                else str(kwargs.get("sl_order_type") or ""),
            },
        )
        return {"orderId": order_id, "clientOid": kwargs.get("client_oid")}

    def unfilled_orders(self, **kwargs: Any) -> list[dict[str, Any]]:
        symbol = str(kwargs.get("symbol") or "").upper()
        return [
            dict(row)
            for row in self.pending_orders
            if not symbol or str(row.get("symbol") or "").upper() == symbol
        ]

    def unfilled_strategy_orders(self, **kwargs: Any) -> list[dict[str, Any]]:
        return [dict(row) for row in self.strategy_orders]

    def modify_strategy_order(self, **kwargs: Any) -> dict[str, Any]:
        order_id = str(kwargs.get("order_id") or "")
        for row in self.strategy_orders:
            if str(row.get("orderId") or "") != order_id:
                continue
            if kwargs.get("qty") is not None:
                row["qty"] = f"{float(kwargs['qty']):.12g}"
            if kwargs.get("stop_loss") is not None:
                row["stopLoss"] = f"{float(kwargs['stop_loss']):.12g}"
            row["slTriggerBy"] = str(kwargs.get("sl_trigger_by") or row.get("slTriggerBy") or "")
            row["slOrderType"] = str(kwargs.get("sl_order_type") or row.get("slOrderType") or "")
            return {"orderId": order_id}
        raise BitgetAPIError(f"strategy order {order_id} not found")

    def cancel_strategy_order(self, **kwargs: Any) -> dict[str, Any]:
        order_id = str(kwargs.get("order_id") or "")
        for index, row in enumerate(self.strategy_orders):
            if str(row.get("orderId") or "") == order_id:
                self.strategy_orders.pop(index)
                return {"orderId": order_id}
        raise BitgetAPIError(f"strategy order {order_id} not found")

    def order_history(self, **kwargs: Any) -> list[dict[str, Any]]:
        return [dict(row) for row in self.order_history_rows]

    def cancel_order(self, **kwargs: Any) -> dict[str, Any]:
        if self.cancel_error:
            raise BitgetAPIError(self.cancel_error)
        self.cancelled.append(dict(kwargs))
        order_id = str(kwargs.get("order_id") or "")
        for index, row in enumerate(self.pending_orders):
            if str(row.get("orderId") or "") == order_id:
                cancelled = self.pending_orders.pop(index)
                self.order_infos.setdefault(order_id, dict(cancelled))
                break
        if order_id in self.order_infos:
            self.order_infos[order_id]["orderStatus"] = "cancelled"
        return {"orderId": order_id, "status": "cancelled"}

    def order_info(self, **kwargs: Any) -> dict[str, Any]:
        order_id = str(kwargs.get("order_id") or "")
        if order_id:
            return dict(self.order_infos.get(order_id, {}))
        client_oid = str(kwargs.get("client_oid") or "")
        for placed in reversed(self.placed):
            if str(placed.get("client_oid") or "") == client_oid:
                return dict(self.order_infos.get(str(placed["orderId"]), {}))
        return {}


def _run(client: _FakeLiveClient, plan, **kwargs: Any) -> ExecutionReport:
    return execute_plan(
        client,
        plan,
        signal_date="2026-10-08",
        sleep=lambda _: None,
        clock=lambda: 0.0,
        **kwargs,
    )


def test_require_isolated_blocks_an_elite_copy_trader_before_placing_an_open() -> None:
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        account_info_value={
            "permType": "read_and_write",
            "permissions": [
                "copy_futures_order",
                "copy_futures_position",
                "uta_trade",
                "uta_mgt",
            ],
            "traderType": "trader",
        },
    )

    report = _run(
        client,
        _signed_plan(target_weight=0.4),
        require_isolated=True,
        margin_mode="isolated",
    )

    assert client.placed == []
    assert any("copy-trading/elite" in row["error"] for row in report.failures)


def test_elite_copy_trader_block_does_not_prevent_a_risk_reducing_close() -> None:
    position = PositionState(
        asset="near",
        symbol="NEARUSDT",
        side="long",
        size=20.0,
        entry_price=5.0,
        mark_price=5.0,
        margin=51.5,
    )
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        account_info_value={
            "permType": "read_and_write",
            "permissions": ["copy_futures_order", "uta_trade", "uta_mgt"],
            "traderType": "trader",
        },
        positions=[
            {
                "symbol": "NEARUSDT",
                "total": "20",
                "posSide": "long",
                "marginMode": "isolated",
                "avgPrice": "5",
                "markPrice": "5",
                "positionBalance": "51.5",
            }
        ],
    )

    report = _run(
        client,
        _signed_plan(target_weight=0.0, position=position),
        require_isolated=True,
        margin_mode="isolated",
    )

    assert report.failures == []
    assert len(client.placed) == 1
    assert client.placed[0]["side"] == "sell"


def test_execute_plan_reports_the_venue_fill_and_the_real_book() -> None:
    client = _FakeLiveClient(
        positions=[
            {
                "symbol": "NEARUSDT",
                "posSide": "long",
                "marginMode": "crossed",
                "total": "12",
                "avgPrice": "5.0",
                "markPrice": "5.1",
                "positionBalance": "3.0",
            }
        ]
    )
    plan = _plan()

    report = _run(client, plan)

    assert len(client.placed) == 1
    order = client.placed[0]
    assert order["pos_side"] == "long"  # hedge mode
    assert order["reduce_only"] is False
    assert len(report.fills) == 1
    fill = report.fills[0]
    assert fill.filled_size == pytest.approx(12.0)
    assert fill.notional == pytest.approx(60.0)
    assert fill.fee == pytest.approx(0.03)
    assert report.positions_after[0]["symbol"] == "NEARUSDT"
    assert report.available_after == pytest.approx(25.0)
    assert report.margin_mode == "isolated"


def test_isolated_rejection_falls_back_to_cross_and_says_so() -> None:
    client = _FakeLiveClient()
    plan = _plan()

    report = _run(client, plan)

    assert len(client.placed) == 1
    assert "margin_mode" not in client.placed[0]
    assert any("逐仓" in note for note in report.margin_notes)
    assert report.fills[0].status == "filled"


def test_leverage_is_capped_in_crossed_mode_even_when_isolated_is_accepted() -> None:
    client = _FakeLiveClient(reject_isolated_orders=False)
    plan = _plan()

    _run(client, plan)

    modes = [call["margin_mode"] for call in client.leverage_calls]
    assert modes[0] == "crossed"
    assert "isolated" in modes
    assert all(call["long_leverage"] == 2.0 for call in client.leverage_calls)


def test_one_way_accounts_close_with_reduce_only_and_no_pos_side() -> None:
    position = PositionState(
        asset="near",
        symbol="NEARUSDT",
        side="long",
        size=10.0,
        entry_price=5.0,
        mark_price=5.0,
        margin=2.5,
    )
    client = _FakeLiveClient(
        hold_mode="one_way_mode",
        positions=[
            {
                "symbol": "NEARUSDT",
                "total": "10",
                "marginMode": "isolated",
                "markPrice": "5",
                "avgPrice": "5",
                "positionBalance": "2.5",
            }
        ],
    )
    plan = _plan(weight=0.0, position=position)

    _run(client, plan)

    order = client.placed[0]
    assert order["pos_side"] is None
    assert order["reduce_only"] is True


def test_margin_failure_becomes_a_note_not_a_crash() -> None:
    client = _FakeLiveClient(
        margin_error='Bitget HTTP 400: {"code":"40731","msg":"This product does not support copy trading"}'
    )
    plan = _plan()

    report = _run(client, plan)

    assert report.fills  # trading still happened
    assert any("40731" in note for note in report.margin_notes)


def test_margin_failure_marks_the_run_partial_for_same_day_retry() -> None:
    client = _FakeLiveClient(margin_error="margin adjustment rejected")
    plan = _plan()

    report = _run(client, plan)

    assert report.fills
    assert any(
        failure["action"] == "MARGIN" and "margin adjustment rejected" in failure["error"]
        for failure in report.failures
    )


def test_a_rejected_order_is_recorded_and_does_not_stop_the_run() -> None:
    client = _FakeLiveClient(place_error="Bitget HTTP 400: insufficient funds")
    plan = _plan()

    report = _run(client, plan)

    assert not report.fills
    assert len(report.failures) == 1
    assert "insufficient funds" in report.failures[0]["error"]


def test_an_accepted_order_with_a_lost_response_is_reconciled_by_client_oid() -> None:
    class _AcceptedButTimedOut(_FakeLiveClient):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self.timed_out = False

        def place_order(self, **kwargs: Any) -> dict[str, Any]:
            result = super().place_order(**kwargs)
            if not self.timed_out:
                self.timed_out = True
                raise BitgetAPIError("request timed out after submission")
            return result

    client = _AcceptedButTimedOut(reject_isolated_orders=False)
    plan = _signed_plan(target_weight=-0.4, short_stop_loss_pct=0.20)

    report = _run(client, plan, client_oid_prefix="a20stable")

    assert not report.failures
    assert len(report.fills) == 1
    assert report.fills[0].client_oid == client.placed[0]["client_oid"]
    assert report.fills[0].client_oid.startswith("a20stableo")
    assert any("clientOid" in note for note in report.margin_notes)


def test_a_stable_client_oid_prefix_makes_retries_venue_idempotent() -> None:
    plan = _signed_plan(target_weight=-0.4, short_stop_loss_pct=0.20)
    first = _FakeLiveClient(reject_isolated_orders=False)
    second = _FakeLiveClient(reject_isolated_orders=False)

    _run(first, plan, client_oid_prefix="a20daily")
    _run(second, plan, client_oid_prefix="a20daily")

    assert first.placed[0]["client_oid"] == second.placed[0]["client_oid"]


def test_recovered_client_oid_order_must_match_the_current_order_size() -> None:
    class _StaleRecoveredOrder(_FakeLiveClient):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self.timed_out = False

        def place_order(self, **kwargs: Any) -> dict[str, Any]:
            result = super().place_order(**kwargs)
            if not self.timed_out:
                self.timed_out = True
                order = self.order_infos[str(result["orderId"])]
                order["cumExecQty"] = "7"
                raise BitgetAPIError("request timed out after submission")
            return result

    client = _StaleRecoveredOrder(reject_isolated_orders=False)

    report = _run(
        client,
        _signed_plan(target_weight=-0.4, short_stop_loss_pct=0.20),
        client_oid_prefix="a20stale",
    )

    assert any("different quantity" in item["error"] for item in report.failures)


def test_recovered_client_oid_order_must_match_the_current_side() -> None:
    class _WrongSideRecoveredOrder(_FakeLiveClient):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self.timed_out = False

        def place_order(self, **kwargs: Any) -> dict[str, Any]:
            result = super().place_order(**kwargs)
            if not self.timed_out:
                self.timed_out = True
                order = self.order_infos[str(result["orderId"])]
                order["side"] = "buy"
                raise BitgetAPIError("request timed out after submission")
            return result

    client = _WrongSideRecoveredOrder(reject_isolated_orders=False)

    report = _run(
        client,
        _signed_plan(target_weight=-0.4, short_stop_loss_pct=0.20),
        client_oid_prefix="a20wrongside",
    )

    assert not report.fills
    assert any("timed out" in item["error"] for item in report.failures)


def test_an_unfilled_order_is_a_failure_and_must_not_mark_the_run_ok() -> None:
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        order_infos={"1001": {"orderStatus": "live", "cumExecQty": "0"}},
    )

    report = _run(client, _plan(), fill_timeout_seconds=0)

    assert report.fills[0].status == "cancelled"
    assert report.fills[0].filled_size == 0.0
    assert len(report.failures) == 1
    assert "cancelled" in report.failures[0]["error"]


def test_a_missing_order_id_is_a_failure_without_a_fake_fill() -> None:
    class _MissingOrderId(_FakeLiveClient):
        def place_order(self, **kwargs: Any) -> dict[str, Any]:
            return {}

    client = _MissingOrderId(reject_isolated_orders=False)

    report = _run(client, _plan())

    assert report.fills == []
    assert len(report.failures) == 1
    assert "orderId" in report.failures[0]["error"]


def test_crossed_leverage_failure_blocks_the_order() -> None:
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        crossed_leverage_error="Bitget set-leverage HTTP 400: permission denied",
    )

    report = _run(client, _plan())

    assert client.placed == []
    assert len(report.failures) == 1
    assert "leverage" in report.failures[0]["error"].lower()


def test_is_isolated_unsupported_matches_the_live_error_shapes() -> None:
    assert is_isolated_unsupported(BitgetAPIError("... 25200 fixedMargin not support ..."))
    assert is_isolated_unsupported(BitgetAPIError("... 40731 This product does not support copy trading"))
    assert is_isolated_unsupported(BitgetAPIError("... 25200 FIXEDMARGIN NOT SUPPORT ..."))
    assert not is_isolated_unsupported(BitgetAPIError("... 25238 posSide and reduceOnly ..."))


def test_wait_for_fill_polls_until_the_order_is_filled() -> None:
    class _Polling:
        def __init__(self) -> None:
            self.calls = 0

        def order_info(self, **kwargs: Any) -> dict[str, Any]:
            self.calls += 1
            if self.calls < 3:
                return {"orderStatus": "live", "cumExecQty": "0"}
            return {"orderStatus": "filled", "cumExecQty": "2", "avgPrice": "5", "feeDetail": []}

    client = _Polling()
    waited: list[float] = []
    payload = wait_for_fill(
        client,  # type: ignore[arg-type]
        order_id="1",
        timeout_seconds=10.0,
        poll_interval_seconds=1.0,
        sleep=waited.append,
        clock=lambda: float(len(waited)),
    )

    assert payload["orderStatus"] == "filled"
    assert waited == [1.0, 1.0]


def test_report_message_shows_real_positions_and_the_cross_warning() -> None:
    report = ExecutionReport(
        signal_date="2026-10-08",
        equity_before=100.0,
        equity_after=99.91,
        available_after=25.4,
        positions_after=[
            {
                "asset": "near",
                "symbol": "NEARUSDT",
                "posSide": "long",
                "marginMode": "crossed",
                "total": "14",
                "avgPrice": "5.3239",
                "markPrice": "5.3241",
                "unrealisedPnl": "0.01",
            }
        ],
        margin_mode="crossed",
    )

    message = format_execution_report(
        report,
        signal_date="2026-10-08",
        spec="PR2026-10-D-L125-V2",
        targets={"near": 0.7768},
        lot_notional={"near": 5.32},
        prev_equity=99.80,
        prev_day_pnl=0.42,
    )

    assert "总权益 99.91 USDT" in message
    assert "仓位价值 74.54 USDT" in message
    assert "今日盈亏 +0.11 USDT（+0.11%）" in message
    assert "昨日盈亏 +0.42 USDT" in message
    assert "NEAR 多 14 枚 · 74.54 USDT" in message
    assert "NEAR 目标 77.61 / 实际 74.54" in message
    # concise: no margin-mode lecture, no filler
    assert "规格要求逐仓" not in message
    assert "保证金" not in message
    assert len(message.splitlines()) <= 14


def test_report_does_not_flag_intentional_drift_without_a_new_event() -> None:
    report = ExecutionReport(
        signal_date="2026-11-13",
        equity_before=500.0,
        equity_after=500.0,
        positions_after=[
            {
                "asset": "near",
                "symbol": "NEARUSDT",
                "posSide": "short",
                "total": "9",
                "avgPrice": "3.2",
                "markPrice": "4.0",
            }
        ],
        margin_mode="isolated",
    )

    message = format_execution_report(
        report,
        signal_date="2026-11-13",
        spec="SPEC",
        targets={"near": -0.0625},
        lot_notional={"near": 3.1},
        target_rebalance_enabled=False,
    )

    assert "NEAR 目标" not in message
    assert "维持现有仓位" in message
    assert "不做权重再平衡" not in message


def test_report_labels_event_quantity_completion_without_weight_drift() -> None:
    from atlas20.derivatives.live_executor import format_execution_report

    message = format_execution_report(
        ExecutionReport(
            signal_date="2026-11-13",
            equity_before=500.0,
            equity_after=500.0,
            positions_after=[
                {
                    "asset": "near",
                    "symbol": "NEARUSDT",
                    "posSide": "short",
                    "total": "9",
                    "avgPrice": "3.2",
                    "markPrice": "3.1",
                }
            ],
        ),
        signal_date="2026-11-13",
        spec="LS45-G125",
        targets={"near": -0.0625},
        target_rebalance_enabled=False,
        target_status_note="按冻结事件数量补齐未完成仓位，不按今日权益重算",
    )

    assert "按冻结数量补齐仓位" in message
    assert "今日无新目标事件" not in message


def test_report_marks_the_first_day_and_empty_book() -> None:
    report = ExecutionReport(signal_date="2026-10-08", equity_before=100.0, equity_after=100.0)

    message = format_execution_report(report, signal_date="2026-10-08", spec="SPEC")

    assert "总权益 100.00 USDT" in message
    assert "仓位价值 0.00 USDT" in message
    assert "今日盈亏 —（首个记录日）" in message
    assert "昨日盈亏 —" in message
    assert "空仓" in message


def test_report_shows_the_attached_short_stop_price() -> None:
    report = ExecutionReport(
        signal_date="2026-11-13",
        equity_before=100.0,
        equity_after=100.0,
        fills=[
            OrderFill(
                asset="near",
                symbol="NEARUSDT",
                action="OPEN",
                side="sell",
                stop_loss=6.0,
                requested_size=10.0,
                filled_size=10.0,
                avg_price=5.0,
                notional=50.0,
                fee=0.03,
                fee_coin="USDT",
                order_id="1",
                status="filled",
            )
        ],
    )

    message = format_execution_report(report, signal_date="2026-11-13", spec="SPEC")

    assert "止损 6" in message


def test_report_shows_the_normalized_short_stop_instead_of_the_order_echo() -> None:
    report = ExecutionReport(
        signal_date="2026-11-13",
        fills=[
            OrderFill(
                asset="near",
                symbol="NEARUSDT",
                action="OPEN",
                side="sell",
                stop_loss=6.0,
                normalized_stop_loss=6.6,
                requested_size=10.0,
                filled_size=10.0,
                avg_price=5.5,
                notional=55.0,
                fee=0.03,
                fee_coin="USDT",
                order_id="1",
                status="filled",
            )
        ],
    )

    message = format_execution_report(report, signal_date="2026-11-13", spec="SPEC")

    assert "止损 6.6" in message
    assert "止损 6 " not in message


def test_report_matches_a_signed_short_target_and_marks_short_pnl() -> None:
    report = ExecutionReport(
        signal_date="2026-11-13",
        equity_before=250.0,
        equity_after=250.0,
        positions_after=[
            {
                "asset": "near",
                "symbol": "NEARUSDT",
                "total": "20",
                "posSide": "short",
                "avgPrice": "5",
                "markPrice": "5.5",
            }
        ],
    )

    message = format_execution_report(
        report,
        signal_date="2026-11-13",
        spec="SPEC",
        targets={"near": -0.4},
    )

    assert "目标 -100.00 / 实际 -110.00" in message
    assert "NEAR 空" in message
    assert "盈亏 -10.00" in message


def test_execution_report_serializes_actual_gross_position_value() -> None:
    report = ExecutionReport(
        signal_date="2026-11-13",
        equity_before=100.0,
        equity_after=100.0,
        positions_after=[
            {
                "symbol": "NEARUSDT",
                "total": "20",
                "posSide": "short",
                "markPrice": "5",
                "avgPrice": "5",
            }
        ],
    )

    assert report.as_dict()["position_value"] == pytest.approx(100.0)


def test_report_does_not_replace_zero_equity_with_the_before_value() -> None:
    report = ExecutionReport(
        signal_date="2026-11-13",
        equity_before=100.0,
        equity_after=0.0,
    )

    message = format_execution_report(report, signal_date="2026-11-13", spec="SPEC")

    assert "总权益 0.00 USDT" in message
    assert "总权益 100.00 USDT" not in message


def test_report_shows_margin_and_capability_notes() -> None:
    report = ExecutionReport(
        signal_date="2026-11-13",
        equity_before=499.64,
        equity_after=499.64,
        margin_notes=[
            "the API key belongs to a copy-trading/elite trader; "
            "risk-reducing close remains allowed"
        ],
    )

    message = format_execution_report(report, signal_date="2026-11-13", spec="SPEC")

    assert "提示：" in message
    assert "当前 API Key 不支持逐仓，本轮仅允许减仓" in message
    assert "copy-trading/elite trader" not in message


def test_report_flags_an_orphan_position() -> None:
    report = ExecutionReport(
        signal_date="2026-10-08",
        equity_before=100.0,
        equity_after=100.0,
        positions_after=[
            {"asset": "zcash", "symbol": "ZECUSDT", "total": "1", "markPrice": "100"}
        ],
    )

    message = format_execution_report(
        report, signal_date="2026-10-08", spec="SPEC", targets={"near": 0.5}
    )

    assert "计划外持仓: ZEC" in message


def test_report_matches_aliased_contract_by_stamped_asset() -> None:
    report = ExecutionReport(
        signal_date="2026-10-25",
        equity_before=100.0,
        equity_after=100.0,
        positions_after=[
            {
                "asset": "tron",
                "symbol": "TRXUSDT",
                "total": "0.25",
                "avgPrice": "100",
                "markPrice": "100",
                "unrealisedPnl": "0",
            }
        ],
    )

    message = format_execution_report(
        report,
        signal_date="2026-10-25",
        spec="SPEC",
        targets={"tron": 0.25},
    )

    assert "TRON 目标 25.00 / 实际 25.00" in message
    assert "计划外持仓" not in message


def test_report_flags_a_residual_position_when_the_target_is_cash() -> None:
    report = ExecutionReport(
        signal_date="2026-10-30",
        equity_before=100.0,
        equity_after=100.0,
        positions_after=[
            {
                "asset": "tron",
                "symbol": "TRXUSDT",
                "total": "10",
                "avgPrice": "1",
                "markPrice": "1",
            }
        ],
    )

    message = format_execution_report(
        report,
        signal_date="2026-10-30",
        spec="SPEC",
        targets={},
    )

    assert "计划外持仓: TRX" in message


def test_report_excludes_external_deposit_from_daily_pnl() -> None:
    report = ExecutionReport(
        signal_date="2026-11-03",
        equity_before=501.0,
        equity_after=501.0,
        balance_after=501.0,
    )

    message = format_execution_report(
        report,
        signal_date="2026-11-03",
        spec="SPEC",
        prev_equity=100.0,
        capital_flow=400.0,
    )

    assert "今日盈亏 +1.00 USDT（+0.20%）" in message


def test_signal_line_says_how_old_the_last_change_is() -> None:
    report = ExecutionReport(
        signal_date="2026-10-08",
        equity_before=100.0,
        equity_after=100.0,
        positions_after=[
            {"asset": "near", "symbol": "NEARUSDT", "total": "14", "markPrice": "5.0"}
        ],
    )

    message = format_execution_report(
        report,
        signal_date="2026-10-08",
        spec="SPEC",
        targets={"near": 0.75},
        event_age_days=3,
    )

    assert "信号：2026-10-08（3 天前）" in message

    today = format_execution_report(
        report,
        signal_date="2026-10-08",
        spec="SPEC",
        targets={"near": 0.75},
        event_age_days=0,
    )
    assert "（今天）" in today


def test_report_message_drops_internal_repetition_and_uses_tickers() -> None:
    report = ExecutionReport(
        signal_date="2026-11-20",
        equity_before=512.0,
        equity_after=521.05,
        positions_after=[
            {
                "asset": "zcash",
                "symbol": "ZECUSDT",
                "posSide": "short",
                "total": "0.081",
                "avgPrice": "901.8",
                "markPrice": "730.0",
                "unrealisedPnl": "13.88",
            }
        ],
    )

    message = format_execution_report(
        report,
        signal_date="2026-11-20",
        spec="SPEC",
        targets={"zcash": -0.12},
        warnings=[
            "no new target event: same-side position drift is preserved; "
            "only risk-reducing closes and account maintenance are enabled",
            "今日没有新的目标事件：保留当前同向持仓漂移，不按旧事件权重日常再平衡；"
            "只执行风险降低、止损和逐仓保证金维护",
        ],
        target_rebalance_enabled=False,
        target_status_note="今日无新目标，维持现有仓位",
        event_age_days=5,
        run_at=datetime(2026, 11, 25, 1, 5, tzinfo=timezone.utc),
    )

    assert "成交：无" in message
    assert "ZEC 空 0.081 枚" in message
    assert "信号：2026-11-20（5 天前） · 今日无新目标，维持现有仓位" in message
    assert "no new target event" not in message
    assert "同向持仓漂移" not in message
    assert "提示:" not in message
    assert len(message.splitlines()) <= 14


def _short_position(size: float = 20.0) -> PositionState:
    return PositionState(
        asset="near",
        symbol="NEARUSDT",
        side="short",
        size=size,
        entry_price=5.0,
        mark_price=5.0,
        margin=size * 5.0 * 0.515,
    )


def _signed_plan(
    *,
    target_weight: float,
    position: PositionState | None = None,
    short_stop_loss_pct: float | None = None,
):
    account = AccountState(
        equity=100.0,
        available_margin=100.0,
        positions={} if position is None else {position.asset: position},
    )
    return build_execution_plan(
        account,
        {"near": target_weight},
        {"near": _spec()},
        {"near": 5.0},
        short_stop_loss_pct=short_stop_loss_pct,
    )


def test_hedge_mode_short_open_uses_sell_and_short_position_side() -> None:
    client = _FakeLiveClient(reject_isolated_orders=False)

    report = _run(client, _signed_plan(target_weight=-0.4))

    assert len(report.fills) == 1
    order = client.placed[0]
    assert order["side"] == "sell"
    assert order["pos_side"] == "short"
    assert order["reduce_only"] is False


def test_hedge_mode_short_open_attaches_a_mark_price_stop() -> None:
    client = _FakeLiveClient(reject_isolated_orders=False)

    report = _run(
        client,
        _signed_plan(target_weight=-0.4, short_stop_loss_pct=0.20),
    )

    order = client.placed[0]
    assert order["stop_loss"] == pytest.approx(6.0)
    assert order["sl_trigger_by"] == "mark"
    assert order["sl_order_type"] == "market"
    assert report.fills[0].stop_loss == pytest.approx(6.0)


def test_short_stop_is_recomputed_from_the_actual_weighted_entry() -> None:
    class _SlippedShortFill(_FakeLiveClient):
        def place_order(self, **kwargs: Any) -> dict[str, Any]:
            result = super().place_order(**kwargs)
            if kwargs.get("side") == "sell":
                qty = float(kwargs["qty"])
                self.positions = [
                    {
                        "symbol": kwargs["symbol"],
                        "total": str(qty),
                        "posSide": "short",
                        "marginMode": "isolated",
                        "avgPrice": "5.5",
                        "markPrice": "5.5",
                    }
                ]
                self.strategy_orders = [
                    {
                        "orderId": "stop-1",
                        "symbol": kwargs["symbol"],
                        "posSide": "short",
                        "orderStatus": "live",
                        "side": "buy",
                        "qty": str(qty),
                        "stopLoss": "6.0",
                        "slTriggerBy": "mark",
                        "slOrderType": "market",
                    }
                ]
                self.order_infos[result["orderId"]]["avgPrice"] = "5.5"
            return result

    client = _SlippedShortFill(reject_isolated_orders=False)

    report = _run(
        client,
        _signed_plan(target_weight=-0.4, short_stop_loss_pct=0.20),
        short_stop_loss_pct=0.20,
        contract_specs_by_symbol={"NEARUSDT": _spec()},
    )

    assert not report.failures
    assert float(client.strategy_orders[0]["stopLoss"]) == pytest.approx(6.6)
    assert report.fills[0].normalized_stop_loss == pytest.approx(6.6)


def test_new_short_requires_a_live_venue_strategy_order_not_only_order_echo() -> None:
    class _ShortPositionAfterFill(_FakeLiveClient):
        def place_order(self, **kwargs: Any) -> dict[str, Any]:
            result = super().place_order(**kwargs)
            if kwargs.get("side") == "sell":
                self.positions = [
                    {
                        "symbol": kwargs["symbol"],
                        "total": str(kwargs["qty"]),
                        "posSide": "short",
                        "marginMode": "isolated",
                        "avgPrice": "5",
                        "markPrice": "5",
                    }
                ]
            elif kwargs.get("side") == "buy":
                self.positions = []
            return result

    client = _ShortPositionAfterFill(
        reject_isolated_orders=False,
        strategy_orders=[],
    )

    report = _run(
        client,
        _signed_plan(target_weight=-0.4, short_stop_loss_pct=0.20),
    )

    assert [fill.action for fill in report.fills] == ["OPEN", "EMERGENCY_CLOSE"]
    assert any("no live venue stop" in item["error"] for item in report.failures)


def test_one_way_short_open_keeps_the_stop_while_omitting_position_side() -> None:
    client = _FakeLiveClient(hold_mode="one_way_mode", reject_isolated_orders=False)

    _run(client, _signed_plan(target_weight=-0.4, short_stop_loss_pct=0.20))

    order = client.placed[0]
    assert order["pos_side"] is None
    assert order["stop_loss"] == pytest.approx(6.0)


def test_require_isolated_skips_orders_when_leverage_setup_is_rejected() -> None:
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        reject_isolated_leverage=True,
    )

    report = _run(
        client,
        _signed_plan(target_weight=0.4),
        require_isolated=True,
    )

    assert client.placed == []
    assert report.traded is False
    assert any("isolated" in item["error"] for item in report.failures)


def test_require_isolated_does_not_let_a_later_symbol_fall_back_to_crossed() -> None:
    plan = build_execution_plan(
        AccountState(equity=100.0, available_margin=100.0),
        {"near": 0.2, "sol": 0.2},
        {"near": _spec(), "sol": _spec("SOLUSDT")},
        {"near": 5.0, "sol": 5.0},
    )
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        reject_isolated_leverage=True,
    )

    report = _run(client, plan, require_isolated=True)

    assert client.placed == []
    assert len(report.failures) == 2
    isolated_attempts = [
        call for call in client.leverage_calls if call.get("margin_mode") == "isolated"
    ]
    assert {call["symbol"] for call in isolated_attempts} == {"NEARUSDT", "SOLUSDT"}


def test_require_isolated_never_retries_the_order_as_crossed() -> None:
    client = _FakeLiveClient(reject_isolated_orders=True)

    report = _run(
        client,
        _signed_plan(target_weight=0.4),
        require_isolated=True,
    )

    assert client.placed == []
    assert report.traded is False
    assert any("isolated" in item["error"] for item in report.failures)


def test_require_isolated_rejects_a_crossed_position_readback() -> None:
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        positions=[
            {
                "symbol": "NEARUSDT",
                "total": "4",
                "posSide": "long",
                "marginMode": "crossed",
                "markPrice": "5",
                "avgPrice": "5",
            }
        ],
    )

    report = _run(
        client,
        _signed_plan(target_weight=0.0),
        require_isolated=True,
    )

    assert any("venue reports crossed" in item["error"] for item in report.failures)


def test_require_isolated_rejects_mixed_position_margin_modes() -> None:
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        positions=[
            {
                "symbol": "NEARUSDT",
                "total": "4",
                "posSide": "long",
                "marginMode": "isolated",
                "markPrice": "5",
                "avgPrice": "5",
            },
            {
                "symbol": "SOLUSDT",
                "total": "4",
                "posSide": "long",
                "marginMode": "crossed",
                "markPrice": "5",
                "avgPrice": "5",
            },
        ],
    )

    report = _run(
        client,
        _signed_plan(target_weight=0.0),
        require_isolated=True,
    )

    assert any("isolated" in item["error"] for item in report.failures)


def test_require_isolated_blocks_an_increase_on_a_crossed_position() -> None:
    position = PositionState(
        asset="near",
        symbol="NEARUSDT",
        side="long",
        size=20.0,
        entry_price=5.0,
        mark_price=5.0,
        margin=51.5,
    )
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        positions=[
            {
                "symbol": "NEARUSDT",
                "total": "20",
                "posSide": "long",
                "marginMode": "crossed",
                "markPrice": "5",
                "avgPrice": "5",
            }
        ],
    )

    report = _run(
        client,
        _signed_plan(target_weight=1.2, position=position),
        require_isolated=True,
    )

    assert client.placed == []
    assert any("crossed" in item["error"] for item in report.failures)
    assert any("blocked" in item["error"] for item in report.failures)


def test_require_isolated_still_allows_a_risk_reducing_close() -> None:
    position = PositionState(
        asset="near",
        symbol="NEARUSDT",
        side="long",
        size=20.0,
        entry_price=5.0,
        mark_price=5.0,
        margin=51.5,
    )
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        positions=[
            {
                "symbol": "NEARUSDT",
                "total": "20",
                "posSide": "long",
                "marginMode": "crossed",
                "markPrice": "5",
                "avgPrice": "5",
            }
        ],
    )

    report = _run(
        client,
        _signed_plan(target_weight=0.0, position=position),
        require_isolated=True,
    )

    assert len(client.placed) == 1
    assert client.placed[0]["side"] == "sell"
    assert report.fills[0].action == "CLOSE"


def test_require_isolated_never_needs_a_crossed_leverage_setup() -> None:
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        crossed_leverage_error="crossed setup unavailable",
    )

    report = _run(
        client,
        _signed_plan(target_weight=0.4),
        require_isolated=True,
    )

    assert len(client.placed) == 1
    assert not report.failures
    assert all(call.get("margin_mode") != "crossed" for call in client.leverage_calls)


def test_margin_adjustments_are_skipped_after_an_order_failure() -> None:
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        place_error="venue rejected open",
    )

    report = _run(
        client,
        _signed_plan(target_weight=-0.4, short_stop_loss_pct=0.20),
    )

    assert report.failures
    assert client.margin_calls == []


def test_existing_short_without_a_recorded_stop_is_emergency_closed() -> None:
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        positions=[
            {
                "symbol": "NEARUSDT",
                "total": "20",
                "posSide": "short",
                "marginMode": "isolated",
                "markPrice": "5",
                "avgPrice": "5",
            }
        ],
    )

    report = _run(
        client,
        _signed_plan(target_weight=0.0),
        known_protected_short_symbols=set(),
    )

    assert client.placed[0]["side"] == "buy"
    assert report.fills[-1].action == "EMERGENCY_CLOSE"
    assert any("no live venue stop" in item["error"] for item in report.failures)


def test_emergency_close_with_a_non_positive_average_price_reports_failure() -> None:
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        positions=[
            {
                "symbol": "NEARUSDT",
                "total": "20",
                "posSide": "short",
                "marginMode": "isolated",
                "markPrice": "5",
                "avgPrice": "5",
            }
        ],
        order_infos={
            "1001": {
                "orderStatus": "filled",
                "cumExecQty": "20",
                "avgPrice": "0",
                "cumExecValue": "100",
                "feeDetail": [],
            }
        },
    )

    report = _run(
        client,
        _signed_plan(target_weight=0.0),
        known_protected_short_symbols=set(),
    )

    assert report.fills[-1].action == "EMERGENCY_CLOSE"
    assert any("avgPrice" in item["error"] for item in report.failures)


def test_executor_rejects_an_unknown_position_side() -> None:
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        positions=[
            {
                "symbol": "NEARUSDT",
                "total": "20",
                "posSide": "side_typo",
                "marginMode": "isolated",
                "markPrice": "5",
                "avgPrice": "5",
            }
        ],
    )

    with pytest.raises(ValueError, match="posSide"):
        _run(client, _plan())


def test_short_order_reports_an_unconfirmed_stop_as_a_failure() -> None:
    client = _ShortBook(
        echo_stop_loss=False,
    )

    report = _run(
        client,
        _signed_plan(target_weight=-0.4, short_stop_loss_pct=0.20),
    )

    assert report.fills[0].stop_loss is None
    assert any("stop loss was not confirmed" in item["error"] for item in report.failures)
    emergency = client.placed[1]
    assert emergency["side"] == "buy"
    assert emergency["pos_side"] == "short"
    assert report.fills[-1].action == "EMERGENCY_CLOSE"


def test_short_order_with_the_wrong_stop_trigger_is_emergency_closed() -> None:
    client = _ShortBook(
        stop_trigger_by_override="last_price",
    )

    report = _run(
        client,
        _signed_plan(target_weight=-0.4, short_stop_loss_pct=0.20),
    )

    assert report.fills[0].short_stop_confirmed is False
    assert any("stop loss was not confirmed" in item["error"] for item in report.failures)
    assert client.placed[-1]["side"] == "buy"
    assert report.fills[-1].action == "EMERGENCY_CLOSE"


def test_short_order_with_the_wrong_stop_price_is_emergency_closed() -> None:
    client = _ShortBook(
        stop_loss_override=6.5,
    )

    report = _run(
        client,
        _signed_plan(target_weight=-0.4, short_stop_loss_pct=0.20),
    )

    assert report.fills[0].short_stop_confirmed is False
    assert any("stop loss was not confirmed" in item["error"] for item in report.failures)
    assert report.fills[-1].action == "EMERGENCY_CLOSE"


def test_emergency_close_cancels_an_unconfirmed_short_stop_order() -> None:
    class _InvalidStopClient(_ShortBook):
        def place_order(self, **kwargs: Any) -> dict[str, Any]:
            result = super().place_order(**kwargs)
            if kwargs.get("side") == "sell" and kwargs.get("pos_side") == "short":
                self.strategy_orders.append(
                    {
                        "orderId": "invalid-stop",
                        "symbol": kwargs["symbol"],
                        "posSide": "short",
                        "orderStatus": "live",
                        "side": "buy",
                        "qty": str(kwargs["qty"]),
                        "stopLoss": "999",
                        "slTriggerBy": "mark",
                        "slOrderType": "market",
                    }
                )
            return result

    client = _InvalidStopClient(echo_stop_loss=False)

    report = _run(
        client,
        _signed_plan(target_weight=-0.4, short_stop_loss_pct=0.20),
    )

    assert report.fills[-1].action == "EMERGENCY_CLOSE"
    assert client.strategy_orders == []


def test_unconfirmed_stop_on_a_short_increase_closes_the_whole_short_leg() -> None:
    client = _ShortBook(
        echo_stop_loss=False,
        qty=20,
    )

    report = _run(
        client,
        _signed_plan(
            target_weight=-1.2,
            position=_short_position(),
            short_stop_loss_pct=0.20,
        ),
    )

    assert report.fills[0].action == "INCREASE"
    emergency = client.placed[-1]
    assert emergency["side"] == "buy"
    assert emergency["qty"] == pytest.approx(24.0)
    assert report.fills[-1].action == "EMERGENCY_CLOSE"


def test_long_to_short_flip_configures_the_new_short_side() -> None:
    long_position = PositionState(
        asset="near",
        symbol="NEARUSDT",
        side="long",
        size=20.0,
        entry_price=5.0,
        mark_price=5.0,
        margin=51.5,
    )
    plan = _signed_plan(target_weight=-0.4, position=long_position)
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        positions=[
            {
                "symbol": "NEARUSDT",
                "total": "20",
                "posSide": "long",
                "marginMode": "isolated",
                "markPrice": "5",
                "avgPrice": "5",
            }
        ],
    )

    _run(client, plan)

    isolated_sides = {
        call["pos_side"]
        for call in client.leverage_calls
        if call.get("margin_mode") == "isolated"
    }
    assert isolated_sides == {"short"}


def test_close_does_not_get_blocked_by_a_leverage_setup_failure() -> None:
    class _ShortClosesOnFill(_FakeLiveClient):
        def place_order(self, **kwargs: Any) -> dict[str, Any]:
            result = super().place_order(**kwargs)
            if kwargs.get("side") == "buy":
                self.positions = []
            return result

    client = _ShortClosesOnFill(
        reject_isolated_orders=False,
        crossed_leverage_error="leverage unavailable",
        positions=[
            {
                "symbol": "NEARUSDT",
                "total": "20",
                "posSide": "short",
                "marginMode": "isolated",
                "markPrice": "5",
                "avgPrice": "5",
                "positionBalance": "51.5",
            }
        ],
    )
    plan = _signed_plan(target_weight=0.0, position=_short_position())

    report = _run(client, plan)

    assert len(client.placed) == 1
    assert client.placed[0]["side"] == "buy"
    assert report.fills[0].action == "CLOSE"


def test_failed_close_blocks_the_opposite_side_open() -> None:
    class _FailShortClose(_FakeLiveClient):
        def place_order(self, **kwargs: Any) -> dict[str, Any]:
            if kwargs.get("pos_side") == "short" and kwargs.get("side") == "buy":
                raise BitgetAPIError("close rejected")
            return super().place_order(**kwargs)

    client = _FailShortClose(
        reject_isolated_orders=False,
        positions=[
            {
                "symbol": "NEARUSDT",
                "total": "20",
                "posSide": "short",
                "marginMode": "isolated",
                "markPrice": "5",
                "avgPrice": "5",
                "positionBalance": "51.5",
            }
        ],
    )
    plan = _signed_plan(target_weight=0.4, position=_short_position())

    report = _run(client, plan)

    assert client.placed == []
    assert any("opposite-side open was blocked" in item["error"] for item in report.failures)


def test_failed_close_blocks_all_following_opens_in_a_rotation() -> None:
    class _FailShortClose(_FakeLiveClient):
        def place_order(self, **kwargs: Any) -> dict[str, Any]:
            if kwargs.get("symbol") == "NEARUSDT" and kwargs.get("side") == "buy":
                raise BitgetAPIError("close rejected")
            return super().place_order(**kwargs)

    near = PositionState(
        asset="near",
        symbol="NEARUSDT",
        side="short",
        size=20.0,
        entry_price=5.0,
        mark_price=5.0,
        margin=51.5,
    )
    account = AccountState(
        equity=100.0,
        available_margin=100.0,
        positions={"near": near},
    )
    plan = build_execution_plan(
        account,
        {"bch": -0.4},
        {"near": _spec(), "bch": _spec("BCHUSDT")},
        {"near": 5.0, "bch": 10.0},
    )
    client = _FailShortClose(
        reject_isolated_orders=False,
        positions=[
            {
                "symbol": "NEARUSDT",
                "total": "20",
                "posSide": "short",
                "marginMode": "isolated",
                "markPrice": "5",
                "avgPrice": "5",
                "positionBalance": "51.5",
            }
        ],
    )

    report = _run(client, plan)

    assert all(order.get("symbol") != "BCHUSDT" for order in client.placed)
    assert any("open blocked" in item["error"].lower() for item in report.failures)


def test_hedge_mode_short_close_uses_buy_and_short_position_side() -> None:
    class _ShortClosesOnFill(_FakeLiveClient):
        def place_order(self, **kwargs: Any) -> dict[str, Any]:
            result = super().place_order(**kwargs)
            if kwargs.get("side") == "buy":
                self.positions = []
            return result

    client = _ShortClosesOnFill(
        reject_isolated_orders=False,
        positions=[
            {
                "symbol": "NEARUSDT",
                "total": "20",
                "posSide": "short",
                "marginMode": "isolated",
                "markPrice": "5",
                "avgPrice": "5",
                "positionBalance": "51.5",
            }
        ],
    )
    plan = _signed_plan(target_weight=0.0, position=_short_position())

    report = _run(client, plan)

    assert len(report.fills) == 1
    order = client.placed[0]
    assert order["side"] == "buy"
    assert order["pos_side"] == "short"
    assert order["reduce_only"] is False


def test_one_way_short_close_uses_reduce_only_without_position_side() -> None:
    client = _FakeLiveClient(
        hold_mode="one_way_mode",
        reject_isolated_orders=False,
        positions=[
            {
                "symbol": "NEARUSDT",
                "total": "20",
                "marginMode": "isolated",
                "markPrice": "5",
                "avgPrice": "5",
                "positionBalance": "51.5",
            }
        ],
    )
    plan = _signed_plan(target_weight=0.0, position=_short_position())

    _run(client, plan)

    order = client.placed[0]
    assert order["side"] == "buy"
    assert order["pos_side"] is None
    assert order["reduce_only"] is True


def test_plan_execution_never_turns_zero_equity_into_another_field() -> None:
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        assets={
            "usdtEquity": 0,
            "accountEquity": 100,
            "assets": [{"coin": "USDT", "available": "0", "balance": "0"}],
        },
    )

    report = _run(client, _plan())

    assert client.placed == []
    assert report.equity_before == 0.0
    assert any("non-positive" in item["error"] for item in report.failures)


def test_final_account_snapshot_rejects_a_missing_balance() -> None:
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        assets={
            "usdtEquity": "100",
            "assets": [{"coin": "USDT", "available": "10"}],
        },
    )

    with pytest.raises(ValueError, match="balance"):
        _run(client, _plan())


def test_a_manual_unfilled_order_on_a_planned_symbol_blocks_new_orders() -> None:
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        unfilled=[
            {
                "orderId": "9001",
                "clientOid": "manual-risk-order",
                "symbol": "NEARUSDT",
                "orderStatus": "live",
            }
        ],
    )

    report = _run(client, _plan(), client_oid_prefix="a20current")

    assert client.placed == []
    assert any("unfilled" in item["error"].lower() for item in report.failures)


def test_a_stale_zero_fill_run_order_is_cancelled_before_retrying() -> None:
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        unfilled=[
            {
                "orderId": "9002",
                "clientOid": "a20current00",
                "symbol": "NEARUSDT",
                "orderStatus": "live",
                "cumExecQty": "0",
            }
        ],
    )

    report = _run(client, _plan(), client_oid_prefix="a20current")

    assert [row["order_id"] for row in client.cancelled] == ["9002"]
    assert len(client.placed) == 1
    assert report.fills[0].status == "filled"


def test_a_live_order_that_times_out_is_cancelled_and_reported() -> None:
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        order_infos={"1001": {"orderStatus": "live", "cumExecQty": "0"}},
    )

    report = _run(client, _plan(), fill_timeout_seconds=0)

    assert [row["order_id"] for row in client.cancelled] == ["1001"]
    assert report.fills[0].status == "cancelled"
    assert len(report.failures) == 1


def test_regular_order_cannot_lose_a_partial_fill_on_cancel() -> None:
    class _RegressingClient(_FakeLiveClient):
        def cancel_order(self, **kwargs: Any) -> dict[str, Any]:
            response = super().cancel_order(**kwargs)
            self.order_infos[kwargs["order_id"]].update(cumExecQty="0", feeDetail=[])
            return response

    client = _RegressingClient(
        reject_isolated_orders=False,
        order_infos={"1001": {"orderStatus": "partially_filled", "cumExecQty": "4"}},
    )
    report = _run(client, _plan(), fill_timeout_seconds=0)
    assert len(client.cancelled) == 1
    assert report.fills == []
    assert any("cumExecQty decreased" in failure["error"] for failure in report.failures)


def test_a_filled_order_without_a_fill_quantity_is_not_treated_as_zero() -> None:
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        order_infos={
            "1001": {
                "orderStatus": "filled",
                "avgPrice": "5",
                "cumExecValue": "60",
                "feeDetail": [],
            }
        },
    )

    report = _run(client, _plan())

    assert report.fills == []
    assert any("cumExecQty" in item["error"] for item in report.failures)


def test_a_filled_order_with_a_non_positive_average_price_halts_safely() -> None:
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        order_infos={
            "1001": {
                "orderStatus": "filled",
                "cumExecQty": "12",
                "avgPrice": "0",
                "cumExecValue": "60",
                "feeDetail": [],
            }
        },
    )

    report = _run(client, _plan())

    assert report.fills == []
    assert any("avgPrice" in item["error"] for item in report.failures)


def test_a_filled_order_with_a_non_positive_execution_value_halts_safely() -> None:
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        order_infos={
            "1001": {
                "orderStatus": "filled",
                "cumExecQty": "12",
                "avgPrice": "5",
                "cumExecValue": "0",
                "feeDetail": [],
            }
        },
    )

    report = _run(client, _plan())

    assert report.fills == []
    assert any("cumExecValue" in item["error"] for item in report.failures)


def test_missing_margin_mode_is_treated_as_non_isolated_and_blocks_new_risk() -> None:
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        positions=[
            {
                "symbol": "NEARUSDT",
                "posSide": "long",
                "total": "2",
                "avgPrice": "5",
                "markPrice": "5",
                "positionBalance": "5",
            }
        ],
    )

    report = _run(client, _plan(), require_isolated=True, margin_mode="isolated")

    assert client.placed == []
    assert any("preflight venue reports" in item["error"] for item in report.failures)


def test_invalid_position_quantity_blocks_execution_instead_of_becoming_flat() -> None:
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        positions=[
            {
                "symbol": "NEARUSDT",
                "posSide": "long",
                "total": "not-a-number",
                "avgPrice": "5",
                "markPrice": "5",
                "positionBalance": "5",
            }
        ],
    )

    with pytest.raises(ValueError, match="position total"):
        _run(client, _plan())

    assert client.placed == []


def test_preflight_unfilled_order_with_invalid_fill_quantity_blocks_the_plan() -> None:
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        unfilled=[
            {
                "orderId": "9003",
                "clientOid": "a20current00",
                "symbol": "NEARUSDT",
                "orderStatus": "live",
                "cumExecQty": "not-a-number",
            }
        ],
    )

    report = _run(client, _plan(), client_oid_prefix="a20current")

    assert client.placed == []
    assert any("could not be proven flat" in item["error"] for item in report.failures)


def test_stale_prior_day_order_outside_todays_plan_is_still_reconciled() -> None:
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        unfilled=[
            {
                "orderId": "9004",
                "clientOid": "a20oldhash00",
                "symbol": "SOLUSDT",
                "orderStatus": "live",
                "cumExecQty": "0",
            }
        ],
    )

    report = _run(client, _plan(), client_oid_prefix="a20current")

    assert [row["order_id"] for row in client.cancelled] == ["9004"]
    assert len(client.placed) == 1
    assert report.fills[0].status == "filled"


def test_manual_unfilled_order_on_any_symbol_blocks_the_whole_plan() -> None:
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        unfilled=[
            {
                "orderId": "9005",
                "clientOid": "manual-risk-order",
                "symbol": "SOLUSDT",
                "orderStatus": "live",
            }
        ],
    )

    report = _run(client, _plan(), client_oid_prefix="a20current")

    assert client.placed == []
    assert any("unrelated unfilled order" in item["error"] for item in report.failures)


def test_recovered_fill_uses_the_canonical_asset_mapping() -> None:
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        order_history_rows=[
            {
                "orderId": "recovered-trx",
                "clientOid": "a20dailyrecoveredtrx",
                "symbol": "TRXUSDT",
                "side": "buy",
                "posSide": "long",
                "orderStatus": "filled",
                "cumExecQty": "10",
                "avgPrice": "1",
                "cumExecValue": "10",
                "feeDetail": [{"fee": "0.01", "feeCoin": "USDT"}],
            }
        ],
    )
    empty_plan = ExecutionPlan(
        equity=100.0,
        leverage=2.0,
        target_margin_ratio=0.5,
        orders=[],
        margin_intents=[],
        warnings=[],
        target_notional={"tron": 10.0},
        expected_gross_notional=10.0,
        expected_margin=5.0,
    )

    report = _run(
        client,
        empty_plan,
        client_oid_prefix="a20daily",
        symbol_assets={"TRXUSDT": "tron"},
    )

    assert report.fills[0].asset == "tron"


def test_executor_recovers_a_fill_that_landed_before_the_journal_write() -> None:
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        positions=[
            {
                "symbol": "NEARUSDT",
                "total": "10",
                "posSide": "long",
                "marginMode": "isolated",
                "avgPrice": "5",
                "markPrice": "5",
            }
        ],
        order_history_rows=[
            {
                "orderId": "recovered-1",
                "clientOid": "a20dailyorecovered",
                "symbol": "NEARUSDT",
                "side": "buy",
                "posSide": "long",
                "orderStatus": "filled",
                "cumExecQty": "10",
                "avgPrice": "5",
                "cumExecValue": "50",
                "feeDetail": [{"fee": "0.03", "feeCoin": "USDT"}],
            }
        ],
    )
    empty_plan = ExecutionPlan(
        equity=100.0,
        leverage=2.0,
        target_margin_ratio=0.5,
        orders=[],
        margin_intents=[],
        warnings=[],
        target_notional={"near": 50.0},
        expected_gross_notional=50.0,
        expected_margin=25.0,
    )

    report = _run(client, empty_plan, client_oid_prefix="a20daily")

    assert len(report.fills) == 1
    assert report.fills[0].order_id == "recovered-1"
    assert report.fills[0].action == "OPEN"
    assert report.fills[0].filled_size == pytest.approx(10.0)


def test_retry_does_not_reuse_a_filled_orders_client_oid_for_another_symbol() -> None:
    class _FailSolOnce(_FakeLiveClient):
        failed = False

        def place_order(self, **kwargs: Any) -> dict[str, Any]:
            if kwargs.get("symbol") == "SOLUSDT" and not self.failed:
                self.failed = True
                raise BitgetAPIError("temporary SOL rejection")
            return super().place_order(**kwargs)

    def order(symbol: str, side: str, pos_side: str) -> OrderIntent:
        return OrderIntent(
            asset=symbol.removesuffix("USDT").lower(),
            symbol=symbol,
            action="OPEN",
            side=side,
            size=10.0,
            price=5.0,
            notional=50.0,
            reduce_only=False,
            reason="test",
            pos_side=pos_side,
        )

    def plan(orders: list[OrderIntent]) -> ExecutionPlan:
        return ExecutionPlan(
            equity=100.0,
            leverage=2.0,
            target_margin_ratio=0.5,
            orders=orders,
            margin_intents=[],
            warnings=[],
            target_notional={"near": 50.0, "sol": 50.0},
            expected_gross_notional=100.0,
            expected_margin=50.0,
        )

    near = order("NEARUSDT", "buy", "long")
    sol = order("SOLUSDT", "buy", "long")
    client = _FailSolOnce(reject_isolated_orders=False)

    _run(client, plan([near, sol]), client_oid_prefix="a20daily")
    near_oid = str(client.placed[0]["client_oid"])
    _run(client, plan([sol]), client_oid_prefix="a20daily")
    sol_oid = str(client.placed[-1]["client_oid"])

    assert sol_oid != near_oid


def test_isolated_leverage_readback_mismatch_blocks_the_order() -> None:
    class _WrongLeverageReadback(_FakeLiveClient):
        def set_leverage(self, symbol: str, leverage: float, **kwargs: Any) -> Any:
            result = super().set_leverage(symbol, leverage, **kwargs)
            if kwargs.get("margin_mode") == "isolated":
                self.symbol_configs[(symbol, "isolated")]["leverage"] = "5"
                self.symbol_configs[(symbol, "isolated")]["longLeverage"] = "5"
                self.symbol_configs[(symbol, "isolated")]["shortLeverage"] = "5"
            return result

    client = _WrongLeverageReadback(reject_isolated_orders=False)

    report = _run(client, _plan(), require_isolated=True, margin_mode="isolated")

    assert client.placed == []
    assert any("leverage readback" in item["error"] for item in report.failures)


def test_journal_protection_without_a_live_venue_stop_is_emergency_closed() -> None:
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        positions=[
            {
                "symbol": "NEARUSDT",
                "total": "20",
                "posSide": "short",
                "marginMode": "isolated",
                "markPrice": "5",
                "avgPrice": "5",
            }
        ],
        strategy_orders=[],
    )

    report = _run(
        client,
        _signed_plan(target_weight=-1.0, position=_short_position()),
        known_protected_short_symbols={"NEARUSDT"},
    )

    assert any(fill.action == "EMERGENCY_CLOSE" for fill in report.fills)
    assert any("no live venue stop" in item["error"] for item in report.failures)


def test_a_live_mark_market_strategy_stop_preserves_an_existing_short() -> None:
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        positions=[
            {
                "symbol": "NEARUSDT",
                "total": "20",
                "posSide": "short",
                "marginMode": "isolated",
                "markPrice": "5",
                "avgPrice": "5",
            }
        ],
        strategy_orders=[
            {
                "orderId": "stop-20",
                "symbol": "NEARUSDT",
                "posSide": "short",
                "orderStatus": "live",
                "side": "buy",
                "qty": "20",
                "stopLoss": "6",
                "slTriggerBy": "mark",
                "slOrderType": "market",
            }
        ],
    )

    report = _run(
        client,
        _signed_plan(target_weight=-1.0, position=_short_position()),
        known_protected_short_symbols={"NEARUSDT"},
    )

    assert not any(fill.action == "EMERGENCY_CLOSE" for fill in report.fills)
    assert not report.failures


def test_a_stop_after_the_liquidation_price_is_not_treated_as_protection() -> None:
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        positions=[
            {
                "symbol": "NEARUSDT",
                "total": "20",
                "posSide": "short",
                "marginMode": "isolated",
                "markPrice": "5",
                "avgPrice": "5",
                "liquidationPrice": "5.5",
            }
        ],
        strategy_orders=[
            {
                "orderId": "stop-after-liquidation",
                "symbol": "NEARUSDT",
                "posSide": "short",
                "orderStatus": "live",
                "side": "buy",
                "qty": "20",
                "stopLoss": "6",
                "slTriggerBy": "mark",
                "slOrderType": "market",
            }
        ],
    )

    report = _run(
        client,
        _signed_plan(target_weight=-1.0, position=_short_position()),
        known_protected_short_stops={"NEARUSDT": 6.0},
    )

    assert any(fill.action == "EMERGENCY_CLOSE" for fill in report.fills)
    assert any("liquidation" in item["error"] for item in report.failures)


def test_a_modified_live_stop_is_restored_and_duplicates_are_removed() -> None:
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        positions=[
            {
                "symbol": "NEARUSDT",
                "total": "20",
                "posSide": "short",
                "marginMode": "isolated",
                "markPrice": "5",
                "avgPrice": "5",
            }
        ],
        strategy_orders=[
            {
                "orderId": "stop-correct",
                "symbol": "NEARUSDT",
                "posSide": "short",
                "orderStatus": "live",
                "side": "buy",
                "qty": "10",
                "stopLoss": "6",
                "slTriggerBy": "mark",
                "slOrderType": "market",
            },
            {
                "orderId": "stop-wrong",
                "symbol": "NEARUSDT",
                "posSide": "short",
                "orderStatus": "live",
                "side": "buy",
                "qty": "10",
                "stopLoss": "5.5",
                "slTriggerBy": "mark",
                "slOrderType": "market",
            }
        ],
    )

    report = _run(
        client,
        _signed_plan(target_weight=-1.0, position=_short_position()),
        known_protected_short_stops={"NEARUSDT": 6.0},
    )

    assert not any(fill.action == "EMERGENCY_CLOSE" for fill in report.fills)
    assert not report.failures
    assert len(client.strategy_orders) == 1
    assert client.strategy_orders[0]["qty"] == "20"
    assert client.strategy_orders[0]["stopLoss"] == "6"


def test_one_way_net_strategy_stop_preserves_an_existing_short() -> None:
    client = _FakeLiveClient(
        hold_mode="one_way_mode",
        reject_isolated_orders=False,
        positions=[
            {
                "symbol": "NEARUSDT",
                "total": "-20",
                "posSide": "net",
                "marginMode": "isolated",
                "markPrice": "5",
                "avgPrice": "5",
            }
        ],
        strategy_orders=[
            {
                "orderId": "stop-net",
                "symbol": "NEARUSDT",
                "posSide": "net",
                "orderStatus": "live",
                "side": "buy",
                "qty": "20",
                "stopLoss": "6",
                "slTriggerBy": "mark",
                "slOrderType": "market",
            }
        ],
    )

    report = _run(
        client,
        _signed_plan(target_weight=-1.0, position=_short_position()),
        known_protected_short_stops={"NEARUSDT": 6.0},
    )

    assert not any(fill.action == "EMERGENCY_CLOSE" for fill in report.fills)
    assert not report.failures
    assert len(client.strategy_orders) == 1
    assert client.strategy_orders[0]["qty"] == "20"
    assert client.strategy_orders[0]["stopLoss"] == "6"


def test_multiple_stop_orders_can_cover_an_increased_short() -> None:
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        positions=[
            {
                "symbol": "NEARUSDT",
                "total": "4",
                "posSide": "short",
                "marginMode": "isolated",
                "markPrice": "5",
                "avgPrice": "5",
            }
        ],
        strategy_orders=[
            {
                "orderId": "stop-old",
                "symbol": "NEARUSDT",
                "posSide": "short",
                "orderStatus": "live",
                "side": "buy",
                "qty": "2",
                "stopLoss": "6",
                "slTriggerBy": "mark",
                "slOrderType": "market",
            },
            {
                "orderId": "stop-new",
                "symbol": "NEARUSDT",
                "posSide": "short",
                "orderStatus": "live",
                "side": "buy",
                "qty": "2",
                "stopLoss": "6.0004",
                "slTriggerBy": "mark",
                "slOrderType": "market",
            },
        ],
    )

    report = _run(
        client,
        _signed_plan(target_weight=-0.2, position=_short_position(size=4.0)),
        known_protected_short_stops={"NEARUSDT": 6.0004},
    )

    assert not any(fill.action == "EMERGENCY_CLOSE" for fill in report.fills)
    assert not report.failures
    assert len(client.strategy_orders) == 1
    assert client.strategy_orders[0]["qty"] == "4"
    assert client.strategy_orders[0]["stopLoss"] == "6.0004"


def test_a_single_partial_stop_does_not_cover_an_increased_short() -> None:
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        positions=[
            {
                "symbol": "NEARUSDT",
                "total": "4",
                "posSide": "short",
                "marginMode": "isolated",
                "markPrice": "5",
                "avgPrice": "5",
            }
        ],
        strategy_orders=[
            {
                "orderId": "stop-partial",
                "symbol": "NEARUSDT",
                "posSide": "short",
                "orderStatus": "live",
                "side": "buy",
                "qty": "2",
                "stopLoss": "6",
                "slTriggerBy": "mark",
                "slOrderType": "market",
            }
        ],
    )

    report = _run(
        client,
        _signed_plan(target_weight=-0.2, position=_short_position(size=4.0)),
        known_protected_short_stops={"NEARUSDT": 6.0},
    )

    assert not any(fill.action == "EMERGENCY_CLOSE" for fill in report.fills)
    assert not report.failures
    assert len(client.strategy_orders) == 1
    assert client.strategy_orders[0]["qty"] == "4"
    assert client.strategy_orders[0]["stopLoss"] == "6"


def test_an_unrelated_strategy_order_blocks_normalization_and_closes_the_short() -> None:
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        positions=[
            {
                "symbol": "NEARUSDT",
                "total": "4",
                "posSide": "short",
                "marginMode": "isolated",
                "markPrice": "5",
                "avgPrice": "5",
            }
        ],
        strategy_orders=[
            {
                "orderId": "stop-good",
                "symbol": "NEARUSDT",
                "posSide": "short",
                "orderStatus": "live",
                "side": "buy",
                "qty": "4",
                "stopLoss": "6",
                "slTriggerBy": "mark",
                "slOrderType": "market",
            },
            {
                "orderId": "strategy-extra",
                "symbol": "NEARUSDT",
                "posSide": "short",
                "orderStatus": "live",
                "side": "buy",
                "qty": "4",
                "takeProfit": "4",
                "tpTriggerBy": "mark",
                "tpOrderType": "market",
            },
        ],
    )

    report = _run(
        client,
        _signed_plan(target_weight=-0.2, position=_short_position(size=4.0)),
        known_protected_short_stops={"NEARUSDT": 6.0},
    )

    assert any(fill.action == "EMERGENCY_CLOSE" for fill in report.fills)
    assert any("unexpected strategy order" in item["error"] for item in report.failures)


def test_orphan_strategy_order_blocks_a_new_open_before_money_moves() -> None:
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        strategy_orders=[
            {
                "orderId": "orphan-tp",
                "symbol": "NEARUSDT",
                "posSide": "long",
                "status": "pending",
                "side": "sell",
                "qty": "4",
                "takeProfit": "6",
                "tpTriggerBy": "mark",
                "tpOrderType": "market",
            }
        ],
    )

    report = _run(client, _plan())

    assert client.placed == []
    assert any(
        "strategy order" in item["error"] and "no open" in item["error"]
        for item in report.failures
    )


def test_strategy_order_query_failure_still_allows_a_risk_reducing_close() -> None:
    class _StrategyQueryFails(_FakeLiveClient):
        def unfilled_strategy_orders(self, **kwargs: Any) -> list[dict[str, Any]]:
            raise BitgetAPIError("strategy endpoint unavailable")

    position = PositionState(
        asset="near",
        symbol="NEARUSDT",
        side="long",
        size=20.0,
        entry_price=5.0,
        mark_price=5.0,
        margin=51.5,
    )
    client = _StrategyQueryFails(
        reject_isolated_orders=False,
        positions=[
            {
                "symbol": "NEARUSDT",
                "total": "20",
                "posSide": "long",
                "marginMode": "isolated",
                "markPrice": "5",
                "avgPrice": "5",
                "positionBalance": "51.5",
            }
        ],
    )

    report = _run(client, _plan(weight=0.0, position=position))

    assert [row["side"] for row in client.placed] == ["sell"]
    assert report.failures == []
    assert any("strategy" in note for note in report.margin_notes)


def test_successful_strategy_stop_is_matched_to_its_executed_order() -> None:
    strategy_rows = [
        {
            "orderId": "strategy-stop-1",
            "symbol": "NEARUSDT",
            "posSide": "short",
            "side": "buy",
            "type": "tpsl",
            "status": "success",
            "qty": "10",
            "stopLoss": "6",
            "slTriggerBy": "mark",
            "slOrderType": "market",
            "updatedTime": "2000",
        }
    ]
    order_rows = [
        {
            "orderId": "executed-stop-1",
            "symbol": "NEARUSDT",
            "posSide": "short",
            "side": "buy",
            "orderStatus": "filled",
            "qty": "10",
            "cumExecQty": "10",
            "avgPrice": "6.1",
            "cumExecValue": "61",
            "feeDetail": [{"fee": "0.0366", "feeCoin": "USDT"}],
            "createdTime": "2005",
            "updatedTime": "2006",
            "clientOid": "generated-close",
        }
    ]

    fills, errors = match_venue_stop_fills(
        strategy_rows,
        order_rows,
        known_order_ids=set(),
        symbol_assets={"NEARUSDT": "near"},
    )

    assert errors == []
    assert len(fills) == 1
    fill = fills[0]
    assert fill.action == "CLOSE"
    assert fill.reason == "venue_strategy_stop"
    assert fill.strategy_order_id == "strategy-stop-1"
    assert fill.order_id == "executed-stop-1"
    assert fill.filled_size == pytest.approx(10.0)
    assert fill.avg_price == pytest.approx(6.1)
    assert fill.fee == pytest.approx(0.0366)
    assert fill.position_side == "short"


def test_already_journaled_strategy_stop_is_not_imported_twice() -> None:
    strategy_rows = [
        {
            "orderId": "strategy-stop-1",
            "symbol": "NEARUSDT",
            "posSide": "short",
            "side": "buy",
            "status": "success",
            "qty": "10",
            "stopLoss": "6",
            "slTriggerBy": "mark",
            "slOrderType": "market",
            "updatedTime": "2000",
        }
    ]
    order_rows = [
        {
            "orderId": "executed-stop-1",
            "symbol": "NEARUSDT",
            "posSide": "short",
            "side": "buy",
            "orderStatus": "filled",
            "qty": "10",
            "cumExecQty": "10",
            "avgPrice": "6.1",
            "cumExecValue": "61",
            "createdTime": "2005",
        }
    ]

    fills, errors = match_venue_stop_fills(
        strategy_rows,
        order_rows,
        known_order_ids={"executed-stop-1"},
        symbol_assets={"NEARUSDT": "near"},
    )

    assert fills == []
    assert errors == []


def test_partial_strategy_stop_is_recorded_and_flagged() -> None:
    strategy_rows = [
        {
            "orderId": "strategy-stop-1",
            "symbol": "NEARUSDT",
            "posSide": "short",
            "side": "buy",
            "status": "success",
            "qty": "10",
            "stopLoss": "6",
            "slTriggerBy": "mark",
            "slOrderType": "market",
            "updatedTime": "2000",
        }
    ]
    order_rows = [
        {
            "orderId": "executed-stop-1",
            "symbol": "NEARUSDT",
            "posSide": "short",
            "side": "buy",
            "orderStatus": "filled",
            "qty": "10",
            "cumExecQty": "4",
            "avgPrice": "6.1",
            "cumExecValue": "24.4",
                "feeDetail": [{"fee": "0.01464", "feeCoin": "USDT"}],
            "createdTime": "2005",
        }
    ]

    fills, errors = match_venue_stop_fills(
        strategy_rows,
        order_rows,
        known_order_ids=set(),
        symbol_assets={"NEARUSDT": "near"},
    )

    assert len(fills) == 1
    assert fills[0].filled_size == pytest.approx(4.0)
    assert len(errors) == 1
    assert "quantity differs" in errors[0]["error"]


def test_unrelated_successful_long_strategy_order_is_ignored() -> None:
    fills, errors = match_venue_stop_fills(
        [
            {
                "orderId": "long-tp",
                "symbol": "NEARUSDT",
                "posSide": "long",
                "side": "sell",
                "status": "success",
                "qty": "10",
                "updatedTime": "2000",
            }
        ],
        [],
        known_order_ids=set(),
        symbol_assets={"NEARUSDT": "near"},
    )

    assert fills == []
    assert errors == []


def test_one_way_successful_buy_stop_is_matched_without_pos_side() -> None:
    strategy_rows = [
        {
            "orderId": "strategy-stop-1",
            "symbol": "NEARUSDT",
            "posSide": "net",
            "side": "buy",
            "type": "tpsl",
            "status": "success",
            "qty": "10",
            "stopLoss": "6",
            "slTriggerBy": "mark",
            "slOrderType": "market",
            "updatedTime": "2000",
        }
    ]
    order_rows = [
        {
            "orderId": "executed-stop-1",
            "symbol": "NEARUSDT",
            "posSide": "net",
            "side": "buy",
            "orderStatus": "filled",
            "qty": "10",
            "cumExecQty": "10",
            "avgPrice": "6.1",
            "cumExecValue": "61",
                "feeDetail": [{"fee": "0.0366", "feeCoin": "USDT"}],
            "createdTime": "2005",
        }
    ]

    fills, errors = match_venue_stop_fills(
        strategy_rows,
        order_rows,
        known_order_ids=set(),
        symbol_assets={"NEARUSDT": "near"},
    )

    assert errors == []
    assert len(fills) == 1
    assert fills[0].position_side == "short"


def test_existing_position_leverage_is_normalized_without_an_order() -> None:
    position = PositionState(
        asset="near",
        symbol="NEARUSDT",
        side="long",
        size=12.0,
        entry_price=5.0,
        mark_price=5.0,
        margin=30.9,
    )
    plan = build_execution_plan(
        AccountState(equity=100.0, available_margin=100.0, positions={"near": position}),
        {"near": 0.6},
        {"near": _spec()},
        {"near": 5.0},
        leverage=4.0,
    )
    assert plan.orders == []
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        positions=[
            {
                "symbol": "NEARUSDT",
                "total": "12",
                "posSide": "long",
                "marginMode": "isolated",
                "leverage": "2",
                "avgPrice": "5",
                "markPrice": "5",
                "positionBalance": "30.9",
            }
        ],
    )

    report = _run(
        client,
        plan,
        leverage=4.0,
        require_isolated=True,
        margin_mode="isolated",
    )

    assert report.failures == []
    assert [
        (call["symbol"], call["leverage"], call["margin_mode"])
        for call in client.leverage_calls
    ] == [("NEARUSDT", 4.0, "isolated")]


def test_leverage_change_reconciles_margin_from_the_actual_position() -> None:
    class _LeverageDropsMargin(_FakeLiveClient):
        def set_leverage(self, symbol: str, leverage: float, **kwargs: Any) -> Any:
            result = super().set_leverage(symbol, leverage, **kwargs)
            if kwargs.get("margin_mode") == "isolated":
                for row in self.positions:
                    if str(row.get("symbol") or "").upper() == symbol.upper():
                        notional = abs(float(row["total"])) * float(row["markPrice"])
                        row["positionBalance"] = str(notional / float(leverage))
                        row["leverage"] = str(leverage)
            return result

        def set_margin(self, symbol: str, amount: float, **kwargs: Any) -> Any:
            return super().set_margin(symbol, amount, **kwargs)

    position = PositionState(
        asset="near",
        symbol="NEARUSDT",
        side="long",
        size=12.0,
        entry_price=5.0,
        mark_price=5.0,
        margin=30.9,
    )
    plan = build_execution_plan(
        AccountState(equity=100.0, available_margin=100.0, positions={"near": position}),
        {"near": 0.6},
        {"near": _spec()},
        {"near": 5.0},
        leverage=4.0,
    )
    client = _LeverageDropsMargin(
        reject_isolated_orders=False,
        positions=[
            {
                "symbol": "NEARUSDT",
                "total": "12",
                "posSide": "long",
                "marginMode": "isolated",
                "leverage": "2",
                "avgPrice": "5",
                "markPrice": "5",
                "positionBalance": "30.9",
            }
        ],
    )

    report = _run(
        client,
        plan,
        leverage=4.0,
        require_isolated=True,
        margin_mode="isolated",
    )

    assert report.failures == []
    add_calls = [call for call in client.margin_calls if call.get("operation") == "add"]
    assert len(add_calls) == 1
    assert add_calls[0]["symbol"] == "NEARUSDT"
    assert add_calls[0]["amount"] == pytest.approx(15.9)
    assert float(client.positions[0]["positionBalance"]) == pytest.approx(60.0 * 0.515)


def test_partial_order_failure_still_protects_a_filled_leg_margin() -> None:
    class _FirstFillThenReject(_FakeLiveClient):
        def place_order(self, **kwargs: Any) -> dict[str, Any]:
            symbol = str(kwargs["symbol"]).upper()
            if symbol == "SOLUSDT":
                raise BitgetAPIError("venue rejected open")
            placed = super().place_order(**kwargs)
            qty = float(kwargs["qty"])
            self.positions.append(
                {
                    "symbol": symbol,
                    "total": str(qty),
                    "posSide": str(kwargs.get("pos_side") or "long"),
                    "marginMode": "isolated",
                    "leverage": "4",
                    "avgPrice": "5",
                    "markPrice": "5",
                    "positionBalance": str(qty * 5.0 / 4.0),
                }
            )
            return placed

        def set_margin(self, symbol: str, amount: float, **kwargs: Any) -> Any:
            return super().set_margin(symbol, amount, **kwargs)

    plan = build_execution_plan(
        AccountState(equity=100.0, available_margin=100.0),
        {"near": 0.2, "sol": 0.2},
        {"near": _spec(), "sol": _spec("SOLUSDT")},
        {"near": 5.0, "sol": 5.0},
        leverage=4.0,
    )
    client = _FirstFillThenReject(reject_isolated_orders=False)

    report = _run(
        client,
        plan,
        leverage=4.0,
        require_isolated=True,
        margin_mode="isolated",
    )

    assert report.failures
    assert [call["symbol"] for call in client.margin_calls] == ["NEARUSDT"]
    assert client.margin_calls[0]["operation"] == "add"
    assert float(client.positions[0]["positionBalance"]) == pytest.approx(20.0 * 0.515)


def test_execute_plan_rejects_nonpositive_venue_leverage() -> None:
    client = _FakeLiveClient(reject_isolated_orders=False)

    with pytest.raises(ValueError, match="leverage"):
        _run(client, _plan(), leverage=0.0)

    assert client.placed == []


def test_zero_fill_short_increase_keeps_the_existing_stop_and_book() -> None:
    """An unconfirmed stop on a zero-fill order must not cancel a valid old stop."""

    class _ZeroFillIncreaseClient(_FakeLiveClient):
        def place_order(self, **kwargs: Any) -> dict[str, Any]:
            if kwargs.get("side") == "sell" and kwargs.get("pos_side") == "short":
                self._next_id += 1
                order_id = str(self._next_id)
                self.placed.append({**kwargs, "orderId": order_id})
                self.order_infos[order_id] = {
                    "orderId": order_id,
                    "symbol": kwargs["symbol"],
                    "side": "sell",
                    "posSide": "short",
                    "orderStatus": "cancelled",
                    "cumExecQty": "0",
                    "avgPrice": "0",
                    "cumExecValue": "0",
                    "feeDetail": [],
                    "stopLoss": "",
                    "slTriggerBy": "",
                    "slOrderType": "",
                }
                return {"orderId": order_id}
            return super().place_order(**kwargs)

    client = _ZeroFillIncreaseClient(
        reject_isolated_orders=False,
        echo_stop_loss=False,
        positions=[
            {
                "symbol": "NEARUSDT",
                "total": "20",
                "posSide": "short",
                "marginMode": "isolated",
                "markPrice": "5",
                "avgPrice": "5",
                "positionBalance": "51.5",
            }
        ],
        strategy_orders=[
            {
                "orderId": "old-stop",
                "symbol": "NEARUSDT",
                "posSide": "short",
                "orderStatus": "live",
                "side": "buy",
                "qty": "20",
                "stopLoss": "6.0",
                "slTriggerBy": "mark",
                "slOrderType": "market",
            }
        ],
    )

    report = _run(
        client,
        _signed_plan(
            target_weight=-1.2,
            position=_short_position(),
            short_stop_loss_pct=0.20,
        ),
        known_protected_short_symbols={"NEARUSDT"},
    )

    assert any("order cancelled" in item["error"] for item in report.failures)
    assert not any(fill.action == "EMERGENCY_CLOSE" for fill in report.fills)
    assert [row["orderId"] for row in client.strategy_orders] == ["old-stop"]


def test_hedge_mode_reduce_carries_the_live_position_margin_mode() -> None:
    """A close must state the venue leg's margin mode, not rely on a default."""

    client = _FakeLiveClient(
        reject_isolated_orders=False,
        positions=[
            {
                "symbol": "NEARUSDT",
                "total": "20",
                "posSide": "short",
                "marginMode": "isolated",
                "avgPrice": "5",
                "markPrice": "5",
                "positionBalance": "51.5",
            }
        ],
    )

    _run(client, _signed_plan(target_weight=0.0, position=_short_position()))

    assert client.placed[0]["margin_mode"] == "isolated"


def test_stop_gap_emergency_close_carries_the_live_margin_mode() -> None:
    """The no-stop fallback must use the same exact venue leg mode as a close."""

    client = _FakeLiveClient(
        reject_isolated_orders=False,
        positions=[
            {
                "symbol": "NEARUSDT",
                "total": "20",
                "posSide": "short",
                "marginMode": "isolated",
                "markPrice": "5",
                "avgPrice": "5",
                "positionBalance": "51.5",
            }
        ],
        strategy_orders=[],
    )

    report = _run(
        client,
        _signed_plan(target_weight=-1.0, position=_short_position()),
        known_protected_short_symbols={"NEARUSDT"},
    )

    emergency = [order for order in client.placed if order["side"] == "buy"]
    assert emergency
    assert all(order["margin_mode"] == "isolated" for order in emergency)
    assert any(fill.action == "EMERGENCY_CLOSE" for fill in report.fills)


def test_close_refuses_to_guess_when_the_live_leg_mode_is_unproven() -> None:
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        positions=[
            {
                "symbol": "NEARUSDT",
                "total": "20",
                "posSide": "short",
                "markPrice": "5",
                "avgPrice": "5",
                "positionBalance": "51.5",
            }
        ],
    )

    report = _run(client, _signed_plan(target_weight=0.0, position=_short_position()))

    assert client.placed == []
    assert any("cannot prove" in item["error"] for item in report.failures)


def test_stop_normalization_tolerates_market_order_slippage() -> None:
    """A stop attached at the planned price must survive normal slippage.

    The entry order carries a stop computed from the planned price, while
    post-fill normalization recomputes the expected stop from the venue's
    weighted entry price.  A market order legitimately fills a little away from
    the plan, so those two numbers differ by the slippage.  The 0.05% tolerance
    rejected a 0.106% difference on 2026-12-06 and emergency-closed a
    correctly protected BTC short.

    The tolerance must cover the observed entry slippage, not just rounding.
    """
    from types import SimpleNamespace

    from atlas20.derivatives.live_executor import _reconcile_short_stop_orders

    position = {
        "symbol": "BTCUSDT",
        "posSide": "short",
        "total": "-0.0015",
        "avgPrice": "44173.1",
    }
    strategy_orders = [
        {
            "symbol": "BTCUSDT",
            "orderId": "1",
            "side": "buy",
            "posSide": "short",
            "qty": "0.0015",
            "stopLoss": "53064",
            "slTriggerBy": "mark",
            "slOrderType": "market",
        }
    ]

    modified: list[dict[str, Any]] = []

    class _Client:
        def unfilled_strategy_orders(self, **kwargs):
            return strategy_orders

        def modify_strategy_order(self, **kwargs):
            modified.append(kwargs)
            strategy_orders[0]["stopLoss"] = str(kwargs["stop_loss"])
            return {"orderId": kwargs["order_id"]}

        def cancel_strategy_order(self, **kwargs):
            raise AssertionError("must not cancel")

    report = SimpleNamespace(failures=[], margin_notes=[])

    # 44173.1 * 1.2 = 53007.72, rounded up to the 0.1 grid -> always modified!
    orders, error, mutated = _reconcile_short_stop_orders(
        _Client(),
        report,
        [position],
        expected_stops={"BTCUSDT": 53007.8},
    )

    assert error is None
    assert mutated is True
    assert len(modified) == 1
    assert modified[0]["stop_loss"] == pytest.approx(53007.8)
    assert report.failures == []


def test_verify_tolerates_market_order_slippage() -> None:
    """The post-run *verify* gate must accept entry slippage too.

    ``_reconcile_short_stop_orders`` and ``short_stop_symbol_issue`` compare the
    same two numbers: the stop attached at the *planned* price and the stop
    implied by the venue's *filled* weighted entry.  Only the reconciler was
    widened to 0.5%, so the verifier still rejected the 2026-12-06 BTC leg
    (0.106% gap) and emergency-closed a correctly protected short.
    """
    from atlas20.derivatives.live_executor import short_stop_symbol_issue

    position = {
        "symbol": "BTCUSDT",
        "posSide": "short",
        "total": "-0.0015",
        "avgPrice": "44173.1",
        "liquidationPrice": "60000",
    }
    orders = [
        {
            "symbol": "BTCUSDT",
            "orderId": "1",
            "side": "buy",
            "posSide": "short",
            "qty": "0.0015",
            "stopLoss": "53064",
            "slTriggerBy": "mark",
            "slOrderType": "market",
        }
    ]

    assert short_stop_symbol_issue(position, orders, expected_stop=53007.8) is None


def test_verify_still_rejects_a_genuinely_wrong_stop() -> None:
    """Widening the tolerance must not accept a stop that does not protect.

    A 20% stop is the requirement.  A stop only 5% above entry is far inside
    the 20% band and must still be rejected, so the widened tolerance cannot be
    an escape hatch for a misconfigured stop.
    """
    from atlas20.derivatives.live_executor import short_stop_symbol_issue

    position = {
        "symbol": "BTCUSDT",
        "posSide": "short",
        "total": "-0.0015",
        "avgPrice": "44173.1",
        "liquidationPrice": "60000",
    }
    orders = [
        {
            "symbol": "BTCUSDT",
            "orderId": "1",
            "side": "buy",
            "posSide": "short",
            "qty": "0.0015",
            "stopLoss": "46381.7",  # +5%, nowhere near the required +20%
            "slTriggerBy": "mark",
            "slOrderType": "market",
        }
    ]

    issue = short_stop_symbol_issue(position, orders, expected_stop=53007.8)

    assert issue is not None
    assert "differs from expected" in issue


def test_margin_is_not_added_to_a_symbol_that_was_emergency_closed() -> None:
    """Margin must never be added to a leg that no longer exists.

    On 2026-12-06 the BTC short filled, failed stop verification, and was
    emergency-closed to flat inside the same run.  The margin guard still saw
    BTCUSDT in ``filled_open_symbols`` -- it only checked that an OPEN/INCREASE
    fill happened, not that the leg survived -- so it sent set-margin against a
    flat symbol and Bitget answered ``40725 service return an error``.
    """
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        positions=[
            {
                "symbol": "NEARUSDT",
                "total": "-20",
                "posSide": "short",
                "marginMode": "isolated",
                "markPrice": "5",
                "avgPrice": "5",
            }
        ],
        # No venue stop order exists, so post-run verification must
        # emergency-close this leg to flat.
        strategy_orders=[],
    )

    plan = _signed_plan(target_weight=-1.0, position=_short_position())
    plan = replace(plan, margin_intents=[
        MarginIntent(
            symbol="NEARUSDT",
            asset="near",
            pos_side="short",
            operation="add",
            amount=17.577,
            reason="isolated margin to 51.5%",
        )
    ])

    report = _run(client, plan, known_protected_short_symbols={"NEARUSDT"})

    assert any(fill.action == "EMERGENCY_CLOSE" for fill in report.fills), (
        "the scenario needs a real emergency close to reproduce the bug"
    )
    assert not any(
        call["symbol"] == "NEARUSDT" for call in client.margin_calls
    ), f"margin was sent to a flat symbol: {client.margin_calls}"


def test_margin_removals_run_before_margin_top_ups() -> None:
    """Excess margin must be freed before topping up under-margined legs."""
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        positions=[
            {
                "symbol": "NEARUSDT",
                "posSide": "long",
                "total": "10",
                "marginMode": "isolated",
                "leverage": "4",
                "positionBalance": "20",
                "markPrice": "5",
                "avgPrice": "5",
            },
            {
                "symbol": "SOLUSDT",
                "posSide": "long",
                "total": "10",
                "marginMode": "isolated",
                "leverage": "4",
                "positionBalance": "40",
                "markPrice": "5",
                "avgPrice": "5",
            },
        ]
    )
    plan = ExecutionPlan(
        equity=200.0,
        leverage=4.0,
        target_margin_ratio=0.515,
        orders=[],
        margin_intents=[
            MarginIntent(
                symbol="NEARUSDT",
                asset="near",
                pos_side="long",
                operation="add",
                amount=5.75,
                reason="isolated margin to 51.5%",
            ),
            MarginIntent(
                symbol="SOLUSDT",
                asset="sol",
                pos_side="long",
                operation="remove",
                amount=14.25,
                reason="isolated margin to 51.5%",
            ),
        ],
        warnings=[],
        target_notional={"near": 50.0, "sol": 50.0},
        expected_gross_notional=100.0,
        expected_margin=51.5,
        signed_target_notional={"near": 50.0, "sol": 50.0},
    )

    report = _run(
        client,
        plan,
        symbol_assets={"NEARUSDT": "near", "SOLUSDT": "sol"},
    )

    assert report.failures == []
    assert [
        (call["symbol"], call["operation"]) for call in client.margin_calls[:2]
    ] == [("SOLUSDT", "remove"), ("NEARUSDT", "add")]


def _near_leg(*, qty: int = 20, margin: float = 51.5) -> dict[str, Any]:
    return {
        "symbol": "NEARUSDT", "total": str(qty), "posSide": "long",
        "marginMode": "isolated", "avgPrice": "5", "markPrice": "5",
        "positionBalance": str(margin), "leverage": "4",
    }


@pytest.mark.parametrize("mode", ["hedge_mode", "one_way_mode"])
@pytest.mark.parametrize("fake_reduction", [False, True])
def test_pure_long_rejects_short_entry_even_if_mislabeled_as_reduce_only(
    mode: str, fake_reduction: bool,
) -> None:
    client = _FakeLiveClient(hold_mode=mode, reject_isolated_orders=False)
    plan = _signed_plan(target_weight=-0.4)
    if fake_reduction:
        plan = replace(plan, orders=[replace(plan.orders[0], reduce_only=True, action="REDUCE")])
    report = _run(client, plan, long_only=True)
    assert report.failures and not client.placed
    assert not client.leverage_calls


def test_pure_long_never_submits_an_unexpected_attached_stop() -> None:
    client = _FakeLiveClient(reject_isolated_orders=False)
    plan = _plan()
    order = replace(plan.orders[0], stop_loss=4.5)
    report = _run(client, replace(plan, orders=[order]), long_only=True)
    assert report.failures and not client.placed and not client.leverage_calls


@pytest.mark.parametrize("from_history, delta", [(False, -1), (True, 1)])
def test_large_long_receipt_cannot_lose_or_gain_one_lot(from_history: bool, delta: int) -> None:
    plan = _plan(price=0.00000030)
    qty = int(plan.orders[0].size)
    assert qty == 200_000_000
    row = {
        "orderId": "1001", "orderStatus": "filled", "qty": str(qty), "cumExecQty": str(qty + delta),
        "avgPrice": "0.00000030", "cumExecValue": str((qty + delta) * 0.0000003),
        "symbol": "NEARUSDT", "side": "buy", "posSide": "long", "fee": "0.03", "feeCoin": "USDT",
    }
    if from_history:
        client = _FakeLiveClient(order_history_rows=[dict(row, clientOid="a20daily1")])
        plan = replace(plan, orders=[], margin_intents=[])
    else:
        client = _FakeLiveClient(reject_isolated_orders=False, order_infos={"1001": row})
    report = _run(client, plan, long_only=True, client_oid_prefix="a20daily")
    assert any("quantity" in failure["error"] for failure in report.failures)


@pytest.mark.parametrize("reported", [None, True, "nan", "0"])
def test_missing_long_history_size_is_not_inferred_from_the_fill(reported: object) -> None:
    row = {
        "orderId": "1001", "clientOid": "a20daily1", "orderStatus": "filled", "qty": reported,
        "cumExecQty": "12", "avgPrice": "5", "cumExecValue": "60", "symbol": "NEARUSDT",
        "side": "buy", "posSide": "long", "fee": "0.03", "feeCoin": "USDT",
    }
    client = _FakeLiveClient(order_history_rows=[row])
    plan = replace(_plan(), orders=[], margin_intents=[])
    report = _run(client, plan, long_only=True, client_oid_prefix="a20daily")
    assert any("quantity" in failure["error"] for failure in report.failures)
    assert not report.fills


def test_executor_rejects_unrecognized_hold_mode_before_leverage_setup() -> None:
    client = _FakeLiveClient(hold_mode="unknown", reject_isolated_orders=False)
    with pytest.raises(ValueError, match="hold.mode"):
        _run(client, _plan())
    assert not client.placed and not client.leverage_calls


@pytest.mark.parametrize("invalid_after", [
    {"orderStatus": "cancelled"},
    {"orderStatus": "cancelled", "cumExecQty": "-1"},
    {"orderStatus": "filled", "cumExecQty": "0"},
    {"orderStatus": "cancelled", "cumExecQty": "0", "orderId": "different"},
])
def test_zero_fill_preflight_needs_an_explicit_matching_terminal_cancel(
    invalid_after: dict[str, str],
) -> None:
    class _StaleCancelClient(_FakeLiveClient):
        def order_info(self, **kwargs: Any) -> dict[str, Any]:
            if kwargs.get("order_id") == "stale":
                return invalid_after
            return super().order_info(**kwargs)

    client = _StaleCancelClient(
        reject_isolated_orders=False,
        unfilled=[{"orderId": "stale", "clientOid": "a20older", "symbol": "SOLUSDT",
                   "orderStatus": "live", "cumExecQty": "0"}],
    )
    report = _run(client, _plan(), require_isolated=True)
    assert report.failures and not client.placed
    assert not client.leverage_calls


def test_ambiguous_partial_order_cannot_be_cleared_by_a_stale_zero_readback() -> None:
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        unfilled=[{"orderId": "stale", "clientOid": "a20older", "symbol": "SOLUSDT",
                   "orderStatus": "partially_filled", "cumExecQty": "3"}],
        order_infos={"stale": {"orderStatus": "cancelled", "cumExecQty": "0"}},
    )
    report = _run(client, _plan())
    assert report.failures and not client.placed


def test_equity_floor_survives_post_fill_margin_reconciliation() -> None:
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        assets={"usdtEquity": "19", "assets": [{"coin": "USDT", "available": "10", "balance": "19"}]},
        positions=[_near_leg(qty=2, margin=2.5)],
    )
    report = _run(client, _plan(), equity_floor=20)
    assert report.failures and not client.placed and not client.margin_calls


def test_failed_preopen_margin_release_blocks_the_open_it_would_fund() -> None:
    held = PositionState("near", "NEARUSDT", "long", 10, 5, 5, 50)
    plan = build_execution_plan(
        AccountState(100, 0, {"near": held}), {"near": 0.5, "sol": 0.4},
        {"near": _spec(), "sol": _spec("SOLUSDT")}, {"near": 5, "sol": 5}, leverage=4,
    )
    assert [order.symbol for order in plan.orders] == ["SOLUSDT"]
    client = _FakeLiveClient(
        reject_isolated_orders=False, margin_error="margin rejected",
        positions=[_near_leg(qty=10, margin=50)],
    )
    report = _run(client, plan, leverage=4, require_isolated=True)
    assert report.failures and not client.placed


def test_stale_removal_intent_cannot_drain_a_newly_underwater_leg() -> None:
    held = PositionState("near", "NEARUSDT", "long", 20, 5, 5, 60)
    plan = _plan(position=held, weight=1)
    assert plan.margin_intents[0].operation == "remove"
    client = _FakeLiveClient(
        reject_isolated_orders=False,
        positions=[{**_near_leg(margin=60), "markPrice": "4"}],
    )
    report = _run(client, plan)
    assert not report.failures
    assert [call["operation"] for call in client.margin_calls] == ["add"]
    assert client.margin_calls[0]["amount"] == pytest.approx(1.2)


def test_margin_timeout_with_stale_readback_never_replays_a_nonidempotent_delta() -> None:
    client = _FakeLiveClient(
        reject_isolated_orders=False, margin_error="request timed out",
        positions=[_near_leg(margin=25)],
    )
    plan = _plan(position=PositionState("near", "NEARUSDT", "long", 20, 5, 5, 25), weight=1)
    report = _run(client, plan)
    assert any(item["action"] == "MARGIN" for item in report.failures)
    assert len(client.margin_calls) == 1


def test_margin_add_is_sized_to_partial_fill_instead_of_entire_order() -> None:
    class _Partial(_FakeLiveClient):
        def place_order(self, **kwargs: Any) -> dict[str, Any]:
            result = super().place_order(**kwargs)
            self.positions = [_near_leg(qty=4, margin=5)]
            self.order_infos[str(result["orderId"])].update(
                orderStatus="cancelled", cumExecQty="4", cumExecValue="20",
            )
            return result

    plan = build_execution_plan(
        AccountState(100, 100), {"near": 1}, {"near": _spec()}, {"near": 5}, leverage=4,
    )
    client = _Partial(reject_isolated_orders=False)
    report = _run(client, plan, leverage=4, require_isolated=True)
    assert report.failures
    assert [call["amount"] for call in client.margin_calls] == pytest.approx([5.30])
    assert float(report.positions_after[0]["positionBalance"]) == pytest.approx(10.3)


@pytest.mark.parametrize("field", ["avgPrice", "markPrice", "positionBalance", "leverage"])
def test_invalid_venue_margin_data_cannot_pass_isolated_verification(field: str) -> None:
    class _BadReadback(_FakeLiveClient):
        def current_positions(self, **kwargs: Any) -> list[dict[str, Any]]:
            return [{**row, field: "NaN"} for row in super().current_positions(**kwargs)]

    client = _BadReadback(reject_isolated_orders=False, positions=[_near_leg(margin=60)])
    plan = _plan(position=PositionState("near", "NEARUSDT", "long", 20, 5, 5, 60), weight=1)
    report = _run(client, plan, require_isolated=True, leverage=4)
    assert report.failures
    if field != "leverage":
        assert not client.margin_calls


def test_acknowledged_margin_change_without_updated_balance_is_reported() -> None:
    class _IgnoredTopUp(_FakeLiveClient):
        def set_margin(self, symbol: str, amount: float, **kwargs: Any) -> str:
            self.margin_calls.append({"symbol": symbol, "amount": amount, **kwargs})
            return "success"

    client = _IgnoredTopUp(reject_isolated_orders=False, positions=[_near_leg(margin=50)])
    plan = _plan(position=PositionState("near", "NEARUSDT", "long", 20, 5, 5, 50), weight=1)
    report = _run(client, plan, require_isolated=True, leverage=4)
    assert report.failures and len(client.margin_calls) == 1


@pytest.mark.parametrize(("mark", "floor"), [(4.0, 56.0), (5.0, 45.0), (6.0, 34.0)])
@pytest.mark.parametrize("shortfall", [0.0, 0.1])
def test_minimum_margin_verification_accounts_for_long_losses_and_mark_value(
    mark: float, floor: float, shortfall: float,
) -> None:
    row = {**_near_leg(margin=floor - shortfall), "markPrice": str(mark)}
    client = _FakeLiveClient(reject_isolated_orders=False, positions=[row])
    # An equity floor prevents a top-up during this run. The mandatory check
    # must still verify the venue's actual collateral, at the 45% threshold.
    plan = replace(_plan(), orders=[], margin_intents=[])
    report = _run(client, plan, require_isolated=True, leverage=4, equity_floor=200)
    assert not client.margin_calls
    assert any("below 45%" in f["error"] for f in report.failures) == bool(shortfall)


def test_active_kill_switch_blocks_even_venue_setup() -> None:
    client = _FakeLiveClient(reject_isolated_orders=False, positions=[_near_leg()])
    report = _run(client, _plan(), require_isolated=True, kill_switch=lambda: True)
    assert not client.placed and not client.leverage_calls and not client.margin_calls
    assert any("kill switch" in row["error"] for row in report.failures)
    assert report.positions_after == client.positions and report.margin_mode == "isolated"
    assert report.equity_before == report.equity_after == report.balance_after == 100.0
    assert report.available_after == 25.0


def test_kill_switch_between_regular_orders_preserves_the_first_fill_only() -> None:
    client = _FakeLiveClient(reject_isolated_orders=False)
    plan = _plan()
    second = replace(plan.orders[0], symbol="SOLUSDT", asset="solana")
    report = _run(client, replace(plan, orders=[*plan.orders, second]),
                  kill_switch=lambda: bool(client.placed))
    assert len(client.placed) == len(report.fills) == 1
    assert report.fills[0].symbol == "NEARUSDT" and report.fills[0].filled_size == 12
    assert any("kill switch" in row["error"] for row in report.failures)


@pytest.mark.parametrize("bad", [
    {"orderId": "other"}, {"clientOid": "unexpected"}, {"side": "sell"},
    {"cumExecQty": "-1"}, {"symbol": "UNRELATED"}, {"posSide": "short"},
])
def test_regular_order_refuses_conflicting_fill_identity_or_negative_qty(bad: dict[str, str]) -> None:
    client = _FakeLiveClient(reject_isolated_orders=False, order_infos={"1001": {
        "orderStatus": "filled", "cumExecQty": "12", "avgPrice": "5",
        "fee": "0.01", "feeCoin": "USDT", **bad,
    }})
    report = _run(client, _plan())
    assert report.failures and not report.fills


def test_acknowledged_but_unapplied_preopen_margin_release_blocks_the_open() -> None:
    class _NoRelease(_FakeLiveClient):
        def set_margin(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return {}

    plan = build_execution_plan(
        AccountState(100, 0, {"near": PositionState("near", "NEARUSDT", "long", 10, 5, 5, 50)}),
        {"near": 0.5, "sol": 0.4}, {"near": _spec(), "sol": _spec("SOLUSDT")},
        {"near": 5, "sol": 5}, leverage=4,
    )
    client = _NoRelease(reject_isolated_orders=False, positions=[_near_leg(qty=10, margin=50)])
    report = _run(client, plan, leverage=4, require_isolated=True)
    assert report.failures and not client.placed


@pytest.mark.parametrize("posted, entry_b", [(45.858, 1.537), (60, 1.40), (43, 1.537)])
def test_increase_releases_only_existing_surplus_then_funds_the_combined_leg(
    posted: float, entry_b: float,
) -> None:
    class _Venue(_FakeLiveClient):
        def place_order(self, **kwargs: Any) -> dict[str, Any]:
            assert float(self.positions[0]["positionBalance"]) == pytest.approx(32.60)
            result = super().place_order(**kwargs)
            self.positions[0].update(total="90", avgPrice=str(102 / 90), positionBalance="45.1")
            self.assets["usdtEquity"] = "99.9"
            self.order_infos[str(result["orderId"])].update(
                avgPrice="1", cumExecValue="50", feeDetail=[{"feeCoin": "USDT", "fee": "0.1"}],
            )
            return result

    locked_b = 30 * (0.515 + entry_b - 1)
    held = {
        "near": PositionState("near", "NEARUSDT", "long", 40, 1.30, 1, posted),
        "sol": PositionState("sol", "SOLUSDT", "long", 30, entry_b, 1, locked_b),
    }
    plan = build_execution_plan(
        AccountState(100, 96.55 - posted, held), {"near": 0.9, "sol": 0.3},
        {"near": _spec(), "sol": _spec("SOLUSDT")}, {"near": 1, "sol": 1},
        leverage=4, max_gross_exposure=125, max_gross_multiple=1.25,
        max_margin_utilization=0.90, taker_fee_rate=0.002, min_rebalance_usdt=5,
    )
    client = _Venue(reject_isolated_orders=False, positions=[
        {**_near_leg(qty=40, margin=posted), "markPrice": "1", "avgPrice": "1.3"},
        {**_near_leg(qty=30, margin=locked_b), "symbol": "SOLUSDT", "markPrice": "1",
         "avgPrice": str(entry_b)},
    ])
    client.assets["assets"][0]["available"] = str(96.55 - posted)
    report = _run(
        client, plan, require_isolated=True, leverage=4, long_only=True,
        planned_position_quantities={"NEARUSDT": 40, "SOLUSDT": 30},
        max_gross_multiple=1.25, max_margin_utilization=0.90,
    )
    assert not report.failures
    assert [call["qty"] for call in client.placed] == [50]
    assert [call["operation"] for call in client.margin_calls] == ["remove", "add"]
    assert float(report.positions_after[0]["positionBalance"]) == pytest.approx(58.35)
    assert sum(float(p["positionBalance"]) for p in report.positions_after) <= 89.91 + 1e-9


@pytest.mark.parametrize("fault", ["excess", "missing", "new_loss", "position_change"])
def test_unverified_preopen_release_or_lost_buffer_blocks_the_buy(fault: str) -> None:
    class _UnverifiedRelease(_FakeLiveClient):
        def set_margin(self, symbol: str, amount: float, **kwargs: Any) -> Any:
            result = super().set_margin(symbol, amount, **kwargs)
            if kwargs["operation"] == "remove":
                if fault == "excess":
                    self.positions[0]["positionBalance"] = "25.745"
                elif fault == "missing":
                    self.positions.clear()
                elif fault == "new_loss":
                    self.positions[0]["markPrice"] = "4.9"
                else:
                    self.positions[0]["total"] = "9"
            return result

    plan = build_execution_plan(
        AccountState(100, 50, {"near": PositionState("near", "NEARUSDT", "long", 10, 5, 5, 50)}),
        {"near": 0.5, "sol": 0.4}, {"near": _spec(), "sol": _spec("SOLUSDT")},
        {"near": 5, "sol": 5}, leverage=4, max_gross_multiple=1.25, max_margin_utilization=0.9,
    )
    client = _UnverifiedRelease(reject_isolated_orders=False, positions=[_near_leg(qty=10, margin=50)])
    report = _run(
        client, plan, leverage=4, require_isolated=True, long_only=True, max_gross_multiple=1.25,
        max_margin_utilization=0.9, planned_position_quantities={"NEARUSDT": 10},
    )
    assert not client.placed
    assert any(f["action"] == "MARGIN" for f in report.failures)


def test_post_fee_margin_breach_is_partial_even_with_large_unrealized_loss() -> None:
    row = {**_near_leg(margin=90), "avgPrice": "6.925", "unrealisedPnl": "-38.5"}
    client = _FakeLiveClient(reject_isolated_orders=False, positions=[row])
    client.assets["usdtEquity"] = "99.988"
    report = _run(
        client, replace(_plan(), orders=[], margin_intents=[]),
        require_isolated=True, leverage=4, max_margin_utilization=0.90,
    )
    assert any(row["action"] == "VERIFY" and "margin utilization" in row["error"]
               for row in report.failures)


def test_margin_limit_allows_exits_and_blocks_further_buys_after_a_loss() -> None:
    class _LossOnClose(_FakeLiveClient):
        def place_order(self, **kwargs: Any) -> dict[str, Any]:
            result = super().place_order(**kwargs)
            if kwargs["symbol"] == "SOLUSDT":
                self.positions = [{**_near_leg(margin=51.5), "markPrice": "3.5"}]
                self.assets["usdtEquity"] = "69.94"
            return result

    plan = build_execution_plan(
        AccountState(100, 38, {
            "near": PositionState("near", "NEARUSDT", "long", 20, 5, 5, 51.5),
            "sol": PositionState("sol", "SOLUSDT", "long", 4, 5, 5, 10.3),
        }), {"near": 1, "btc": 0.20},
        {"near": _spec(), "sol": _spec("SOLUSDT"), "btc": _spec("BTCUSDT")},
        {"near": 5, "sol": 5, "btc": 5}, leverage=4, max_margin_utilization=0.90,
    )
    client = _LossOnClose(reject_isolated_orders=False, positions=[
        _near_leg(), {**_near_leg(qty=4, margin=10.3), "symbol": "SOLUSDT"},
    ])
    report = _run(client, plan, require_isolated=True, leverage=4, max_margin_utilization=0.90)
    assert [order["symbol"] for order in client.placed] == ["SOLUSDT"]
    assert any("margin utilization" in failure["error"] for failure in report.failures)
    posted = float(report.positions_after[0]["positionBalance"])
    assert 0.45 * 20 * 3.5 + 30 <= posted <= 0.90 * 69.94 + 1e-9


def test_margin_limit_never_blocks_an_all_cash_close() -> None:
    class _Close(_FakeLiveClient):
        def place_order(self, **kwargs: Any) -> dict[str, Any]:
            result = super().place_order(**kwargs)
            self.positions.clear()
            return result

    held = PositionState("near", "NEARUSDT", "long", 20, 6.925, 5, 95)
    plan = _plan(position=held, weight=0)
    client = _Close(reject_isolated_orders=False, positions=[
        {**_near_leg(margin=95), "avgPrice": "6.925", "unrealisedPnl": "-38.5"},
    ])
    report = _run(client, plan, require_isolated=True, leverage=4, max_margin_utilization=0.90)
    assert [order["side"] for order in client.placed] == ["sell"]
    assert not report.positions_after and not report.failures


def test_missing_first_fill_in_position_readback_blocks_the_next_open() -> None:
    plan = build_execution_plan(
        AccountState(100, 100), {"near": 0.6, "sol": 0.6},
        {"near": _spec(), "sol": _spec("SOLUSDT")}, {"near": 5, "sol": 5},
        leverage=4, max_margin_utilization=0.90,
    )
    client = _FakeLiveClient(reject_isolated_orders=False)
    client.assets["assets"][0]["available"] = "100"
    report = _run(client, plan, require_isolated=True, leverage=4, max_margin_utilization=0.90)
    assert [order["symbol"] for order in client.placed] == ["NEARUSDT"]
    assert len(report.fills) == 1 and report.fills[0].filled_size == 12
    assert any("margin utilization" in row["error"] for row in report.failures)
    assert not client.margin_calls


def test_fills_recovered_from_before_the_snapshot_do_not_double_the_required_position() -> None:
    client = _FakeLiveClient(
        reject_isolated_orders=False, positions=[_near_leg(qty=10, margin=12.5)],
        order_history_rows=[{
            "orderId": "recovered-1", "clientOid": "a20daily1", "symbol": "NEARUSDT",
            "side": "buy", "posSide": "long", "orderStatus": "filled", "cumExecQty": "10",
            "avgPrice": "5", "cumExecValue": "50", "feeDetail": [{"fee": "0.03", "feeCoin": "USDT"}],
        }],
    )
    plan = _plan(position=PositionState("near", "NEARUSDT", "long", 10, 5, 5, 12.5), weight=0.5)
    report = _run(
        client, plan, require_isolated=True, leverage=4, max_margin_utilization=0.90,
        client_oid_prefix="a20daily",
    )
    assert not report.failures and not client.placed
    assert [fill.order_id for fill in report.fills] == ["recovered-1"]
    assert float(report.positions_after[0]["positionBalance"]) == pytest.approx(25.75)


def test_margin_shortfall_prioritizes_the_minimum_buffer_on_all_held_legs() -> None:
    client = _FakeLiveClient(reject_isolated_orders=False, positions=[
        _near_leg(margin=25), {**_near_leg(margin=25), "symbol": "SOLUSDT"},
    ])
    client.assets["assets"][0]["available"] = "50"
    report = _run(
        client, replace(_plan(), orders=[], margin_intents=[]),
        require_isolated=True, leverage=4, max_margin_utilization=0.90,
    )
    # 90 USDT suffices for both 45% buffers but not both 51.5% targets.
    assert [float(row["positionBalance"]) for row in report.positions_after] == [45, 45]
    assert any("margin utilization" in row["error"] for row in report.failures)
    assert all("below 45%" not in row["error"] for row in report.failures)


@pytest.mark.parametrize("available", [15.69, 0.0])
def test_unrealized_profit_does_not_fund_topups_or_create_an_extra_sale(available: float) -> None:
    held = PositionState("near", "NEARUSDT", "long", 124, 0.66, 1, 42.15)
    plan = build_execution_plan(
        AccountState(100, available, {"near": held}), {"near": 1.24}, {"near": _spec()},
        {"near": 1}, leverage=4, max_gross_exposure=125, max_gross_multiple=1.25,
        max_margin_utilization=0.90, taker_fee_rate=0.002,
    )
    assert not plan.orders
    client = _FakeLiveClient(reject_isolated_orders=False, positions=[
        {**_near_leg(qty=124, margin=42.15), "markPrice": "1", "avgPrice": "0.66"},
    ])
    client.assets["assets"][0]["available"] = str(available)
    report = _run(
        client, plan, leverage=4, require_isolated=True, long_only=True,
        max_gross_multiple=1.25, max_margin_utilization=0.90,
        planned_position_quantities={"NEARUSDT": 124},
    )
    assert not client.placed
    assert sum(call["amount"] for call in client.margin_calls) == pytest.approx(available)
    assert float(report.positions_after[0]["positionBalance"]) == pytest.approx(42.15 + available)
    assert report.failures == []
    assert any("optional" in note for note in report.margin_notes)



@pytest.mark.parametrize("maker", [False, True])
def test_available_balance_is_rechecked_before_opening_and_reserves_all_buffer_deficits(
    maker: bool,
) -> None:
    held = PositionState("near", "NEARUSDT", "long", 20, 0.8, 1, 7)
    plan = build_execution_plan(
        AccountState(100, 89, {"near": held}), {"near": 0.2, "sol": 0.40},
        {"near": _spec(), "sol": _spec("SOLUSDT")}, {"near": 1, "sol": 1},
        leverage=4, max_gross_exposure=125, max_gross_multiple=1.25,
        max_margin_utilization=0.90, taker_fee_rate=0.002,
    )
    assert [o.asset for o in plan.orders] == ["sol"]
    client = _FakeLiveClient(reject_isolated_orders=False, positions=[
        {**_near_leg(qty=20, margin=7), "markPrice": "1", "avgPrice": "0.8"},
    ])
    # Existing NEAR has enough effective margin. The new leg alone requires 20.68.
    client.assets["assets"][0]["available"] = "20.67"
    report = _run(
        client, plan, leverage=4, require_isolated=True, long_only=True,
        max_gross_multiple=1.25, max_margin_utilization=0.90,
        planned_position_quantities={"NEARUSDT": 20},
        maker_config=MakerExecutionConfig(mode="maker_first") if maker else None,
    )
    assert not client.placed
    assert any("available USDT" in row["error"] for row in report.failures)
    assert not client.margin_calls  # A blocked open leaves optional transfers suspended.


def test_external_open_is_evidence_only_and_cannot_be_submitted() -> None:
    client = _FakeLiveClient(reject_isolated_orders=False)
    plan = _plan()
    report = _run(client, replace(plan, orders=[replace(plan.orders[0], action="EXTERNAL_OPEN")]))
    assert report.failures and not client.placed


@pytest.mark.parametrize("maker", [False, True])
@pytest.mark.parametrize("planned", [0, 4])
def test_retry_cannot_buy_again_when_the_previous_fill_appears_after_planning(
    maker: bool, planned: int,
) -> None:
    held = PositionState("near", "NEARUSDT", "long", planned, 5, 5, planned * 2.575)
    plan = _plan(position=held if planned else None)
    assert plan.orders[0].size == 12 - planned
    client = _FakeLiveClient(reject_isolated_orders=False, positions=[_near_leg(qty=8, margin=20.6)])
    report = _run(
        client, plan, require_isolated=True, leverage=4, long_only=True,
        planned_position_quantities={"NEARUSDT": planned} if planned else {},
        maker_config=MakerExecutionConfig(mode="maker_first") if maker else None,
    )
    assert not client.placed
    assert any("position changed" in row["error"] for row in report.failures)


def test_position_mismatch_blocks_new_risk_but_allows_the_exit() -> None:
    class _Exit(_FakeLiveClient):
        def place_order(self, **kwargs: Any) -> dict[str, Any]:
            placed = super().place_order(**kwargs)
            self.positions = [row for row in self.positions if row["symbol"] != kwargs["symbol"]]
            return placed

    plan = build_execution_plan(
        AccountState(100, 70, {"near": PositionState("near", "NEARUSDT", "long", 10, 5, 5, 25.75)}),
        {"sol": 0.6}, {"near": _spec(), "sol": _spec("SOLUSDT")}, {"near": 5, "sol": 5}, leverage=4,
    )
    client = _Exit(reject_isolated_orders=False, positions=[
        _near_leg(qty=10, margin=25.75), {**_near_leg(qty=8, margin=20.6), "symbol": "SOLUSDT"},
    ])
    report = _run(client, plan, require_isolated=True, leverage=4, long_only=True,
                  planned_position_quantities={"NEARUSDT": 10})
    assert [(order["symbol"], order["side"]) for order in client.placed] == [("NEARUSDT", "sell")]
    assert any("position changed" in row["error"] for row in report.failures)


@pytest.mark.parametrize("maker", [False, True])
def test_confirmed_same_run_exits_and_buys_are_reflected_in_the_position_check(maker: bool) -> None:
    class _Venue(_FakeLiveClient):
        def place_order(self, **kwargs: Any) -> dict[str, Any]:
            placed = super().place_order(**kwargs)
            symbol, qty = kwargs["symbol"], kwargs["qty"]
            if kwargs["side"] == "sell":
                self.positions.clear()
            else:
                self.positions.append({**_near_leg(qty=qty, margin=qty * 1.25), "symbol": symbol})
            return placed

    plan = build_execution_plan(
        AccountState(100, 70, {"near": PositionState("near", "NEARUSDT", "long", 10, 5, 5, 25.75)}),
        {"sol": 0.6, "btc": 0.5}, {a: _spec(a.upper() + "USDT") for a in ("near", "sol", "btc")},
        {"near": 5, "sol": 5, "btc": 5}, leverage=4,
    )
    client = _Venue(reject_isolated_orders=False, positions=[_near_leg(qty=10, margin=25.75)])
    client.assets["assets"][0]["available"] = "70"
    report = _run(
        client, plan, require_isolated=True, leverage=4, long_only=True,
        planned_position_quantities={"NEARUSDT": 10}, max_gross_multiple=1.25,
        max_margin_utilization=0.90,
        maker_config=MakerExecutionConfig(mode="maker_first") if maker else None,
    )
    assert [order["symbol"] for order in client.placed] == ["NEARUSDT", "SOLUSDT", "BTCUSDT"]
    assert not report.failures


@pytest.mark.parametrize("fee_rate", [0.0, 0.002])
def test_gross_limit_reserves_the_planner_fee_but_allows_the_exact_boundary(fee_rate: float) -> None:
    class _Open(_FakeLiveClient):
        def place_order(self, **kwargs: Any) -> dict[str, Any]:
            placed = super().place_order(**kwargs)
            self.positions = [_near_leg(qty=25, margin=31.25)]
            return placed

    client = _Open(reject_isolated_orders=False)
    client.assets["assets"][0]["available"] = "100"
    plan = replace(_plan(weight=1.25), taker_fee_rate=fee_rate)
    report = _run(client, plan, require_isolated=True, leverage=4, long_only=True,
                  planned_position_quantities={}, max_gross_multiple=1.25)
    if fee_rate:
        assert not client.placed and any("gross" in row["error"] for row in report.failures)
    else:
        assert len(client.placed) == 1 and not report.failures


def test_gross_rechecked_after_adverse_fill_and_before_the_next_buy() -> None:
    class _AdverseFill(_FakeLiveClient):
        def place_order(self, **kwargs: Any) -> dict[str, Any]:
            placed = super().place_order(**kwargs)
            self.positions = [_near_leg(qty=20, margin=25)]
            self.assets["usdtEquity"] = "79.5"
            return placed

    plan = build_execution_plan(
        AccountState(100, 100), {"near": 1.0, "sol": 0.20},
        {"near": _spec(), "sol": _spec("SOLUSDT")}, {"near": 5, "sol": 5}, leverage=4,
    )
    client = _AdverseFill(reject_isolated_orders=False)
    client.assets["assets"][0]["available"] = "100"
    report = _run(client, plan, require_isolated=True, leverage=4, long_only=True,
                  planned_position_quantities={}, max_gross_multiple=1.25)
    assert [order["symbol"] for order in client.placed] == ["NEARUSDT"]
    assert any(row["action"] == "OPEN" and "gross" in row["error"] for row in report.failures)
    assert any(row["action"] == "VERIFY" and "gross" in row["error"] for row in report.failures)


def test_projected_gross_uses_latest_mark_of_other_positions() -> None:
    held = PositionState("near", "NEARUSDT", "long", 20, 5, 5, 51.5)
    plan = build_execution_plan(
        AccountState(100, 48, {"near": held}), {"near": 1, "sol": 0.20},
        {"near": _spec(), "sol": _spec("SOLUSDT")}, {"near": 5, "sol": 5}, leverage=4,
    )
    client = _FakeLiveClient(reject_isolated_orders=False, positions=[{**_near_leg(), "markPrice": "5.5"}])
    report = _run(client, plan, require_isolated=True, leverage=4, long_only=True,
                  planned_position_quantities={"NEARUSDT": 20}, max_gross_multiple=1.25)
    assert not client.placed and any("gross" in row["error"] for row in report.failures)


def test_gross_limit_includes_adverse_fill_basis_without_a_quantity_change() -> None:
    # 24 units at mark 5 fit against 100 USDT. Paying 5.2 per unit lowers
    # execution equity to 95.2, so the same 120 gross would exceed 1.25x.
    client = _FakeLiveClient(reject_isolated_orders=False)
    plan = _plan(weight=1.248, price=5.20)
    assert plan.orders[0].size == 24
    report = _run(
        client, plan, require_isolated=True, leverage=4, long_only=True,
        max_gross_multiple=1.25, planned_position_quantities={},
        quotes_by_symbol={"NEARUSDT": SimpleNamespace(mark_price=5.0, last_price=5.2)},
    )
    assert not client.placed and any("gross" in row["error"] for row in report.failures)


@pytest.mark.parametrize("partial", [0, 4])
def test_maker_reprice_reconciles_every_child_even_after_a_zero_fill(partial: int) -> None:
    class _Venue(_FakeLiveClient):
        def place_order(self, **kwargs: Any) -> dict[str, Any]:
            placed = super().place_order(**kwargs)
            self.order_infos[str(placed["orderId"])].update(
                orderStatus="cancelled", cumExecQty=str(partial), cumExecValue=str(5 * partial),
                feeDetail=[{"feeCoin": "USDT", "fee": str(partial * 0.001)}],
            )
            # Another fill came into view after the first child was posted.
            self.positions = [_near_leg(qty=partial + 1, margin=(partial + 1) * 2.575)]
            return placed

    client = _Venue(reject_isolated_orders=False)
    client.assets["assets"][0]["available"] = "100"
    quote = SimpleNamespace(bid_price=5.0, ask_price=5.01, last_price=5.0, mark_price=5.0)
    report = _run(
        client, _plan(), require_isolated=True, leverage=4, long_only=True,
        planned_position_quantities={}, max_gross_multiple=1.25, max_margin_utilization=0.90,
        quotes_by_symbol={"NEARUSDT": quote},
        contract_specs_by_symbol={"NEARUSDT": _spec(price_precision=2)},
        maker_config=MakerExecutionConfig(mode="maker_first"), quote_fetcher=lambda _: quote,
    )
    assert len(client.placed) == 1
    assert client.placed[0]["time_in_force"] == "post_only"
    assert any("position changed" in row["error"] for row in report.failures)
    assert sum(fill.filled_size for fill in report.fills) == partial
    assert report.fee_total == pytest.approx(partial * 0.001)


def test_gross_final_check_observes_mark_changes_even_when_quantity_does_not_change() -> None:
    class _ChangedMark(_FakeLiveClient):
        def place_order(self, **kwargs: Any) -> dict[str, Any]:
            placed = super().place_order(**kwargs)
            self.positions = [_near_leg(qty=24, margin=30)]
            return placed

        def account_assets(self) -> dict[str, Any]:
            if self.margin_calls:
                self.positions[0]["markPrice"] = "5.30"
            return super().account_assets()

    client = _ChangedMark(reject_isolated_orders=False)
    client.assets["assets"][0]["available"] = "100"
    report = _run(client, _plan(weight=1.2), require_isolated=True, leverage=4, long_only=True,
                  planned_position_quantities={}, max_gross_multiple=1.25)
    assert len(client.placed) == 1
    assert any(row["action"] == "VERIFY" and "gross" in row["error"] for row in report.failures)
    assert report.positions_after[0]["markPrice"] == "5.30"


def test_gross_refusal_before_maker_submission_does_not_halt_an_exit() -> None:
    class _Exit(_FakeLiveClient):
        def place_order(self, **kwargs: Any) -> dict[str, Any]:
            placed = super().place_order(**kwargs)
            self.positions.clear()
            return placed

    # Even if the caller places a reduction later, a rejected local budget
    # check has sent nothing to the venue and must not prevent the exit.
    held = PositionState("near", "NEARUSDT", "long", 20, 5, 5, 51.5)
    plan = build_execution_plan(
        AccountState(100, 48, {"near": held}), {"sol": 0.6},
        {"near": _spec(), "sol": _spec("SOLUSDT")}, {"near": 5, "sol": 5}, leverage=4,
    )
    client = _Exit(reject_isolated_orders=False, positions=[_near_leg()])
    report = _run(
        client, replace(plan, orders=list(reversed(plan.orders))), require_isolated=True,
        leverage=4, long_only=True, max_gross_multiple=1.25, planned_position_quantities={"NEARUSDT": 20},
        maker_config=MakerExecutionConfig(mode="maker_first"),
    )
    assert [order["side"] for order in client.placed] == ["sell"]
    assert not report.positions_after and any("gross" in row["error"] for row in report.failures)


def test_maker_reprice_counts_only_confirmed_child_fills_against_frozen_quantity() -> None:
    class _Partial(_FakeLiveClient):
        def place_order(self, **kwargs: Any) -> dict[str, Any]:
            result = super().place_order(**kwargs)
            if len(self.placed) == 1:
                self.order_infos[str(result["orderId"])].update(
                    orderStatus="cancelled", cumExecQty="4", cumExecValue="20",
                )
                self.positions = [_near_leg(qty=4, margin=5)]
            else:
                self.positions = [_near_leg(qty=12, margin=15)]
            return result

    quote = SimpleNamespace(bid_price=5.0, ask_price=5.01, last_price=5.0, mark_price=5.0)
    client = _Partial(reject_isolated_orders=False)
    client.assets["assets"][0]["available"] = "100"
    report = _run(
        client, _plan(), require_isolated=True, leverage=4, long_only=True,
        planned_position_quantities={}, max_gross_multiple=1.25, max_margin_utilization=0.90,
        quotes_by_symbol={"NEARUSDT": quote},
        contract_specs_by_symbol={"NEARUSDT": _spec(price_precision=2)},
        maker_config=MakerExecutionConfig(mode="maker_first"), quote_fetcher=lambda _: quote,
    )
    assert not report.failures
    assert [row["qty"] for row in client.placed] == [12, 8]
    assert len(report.fills) == 1 and report.fills[0].filled_size == 12
    assert report.fills[0].child_order_ids == ("1001", "1002")


def test_position_check_preserves_small_remainders_after_large_quantity_reductions() -> None:
    fill = OrderFill(
        asset="near", symbol="NEARUSDT", action="REDUCE", side="sell", stop_loss=None,
        requested_size=10_000_000, filled_size=10_000_000, avg_price=0.00001,
        notional=100, fee=0.02, fee_coin="USDT", order_id="1", status="filled",
    )
    planned = {"NEARUSDT": 10_000_000.01}
    _check_planned_positions(planned, [{**_near_leg(), "total": "0.01"}], [fill])
    with pytest.raises(ValueError, match="position changed"):
        _check_planned_positions(planned, [{**_near_leg(), "total": "0.02"}], [fill])


@pytest.mark.parametrize('from_history', [True, False])
def test_long_execution_never_journals_missing_fees_as_a_confirmed_zero(from_history: bool) -> None:
    row = {'orderId': '1001', 'clientOid': 'a20daily1', 'symbol': 'NEARUSDT',
           'side': 'buy', 'posSide': 'long', 'orderStatus': 'filled', 'cumExecQty': '12',
           'qty': '12', 'avgPrice': '5', 'cumExecValue': '60', 'feeDetail': []}
    if not from_history:
        del row['clientOid']
    client = _FakeLiveClient(
        reject_isolated_orders=False, order_history_rows=[row] if from_history else [],
        order_infos={} if from_history else {'1001': row},
    )
    plan = replace(_plan(), orders=[], margin_intents=[]) if from_history else _plan()
    report = _run(client, plan, client_oid_prefix='a20daily', long_only=True)
    assert any('fee' in problem['error'] for problem in report.failures)
    assert not report.fills


@pytest.mark.parametrize("gross_cap", [None, 1.25])
def test_rollback_wallet_caps_mandatory_loss_replenishment_and_rejects_shortfall(gross_cap):
    client = _FakeLiveClient(reject_isolated_orders=False, positions=[
        {**_near_leg(margin=51.5), "markPrice": "4"},
    ])
    client.assets["assets"][0]["available"] = "3.00"
    report = _run(client, replace(_plan(), orders=[], margin_intents=[]), require_isolated=True, leverage=4,
                  max_margin_utilization=0.90, max_gross_multiple=gross_cap)
    assert sum(item["amount"] for item in client.margin_calls) == pytest.approx(3.0)
    assert any(f["action"] == "VERIFY" and "available USDT" in f["error"] for f in report.failures)


class _ShortBook(_FakeLiveClient):
    """Simulate hedge-side fills, attached position stops and position propagation."""

    def __init__(self, qty=0.0, *, protected=True, lag=False, sticky=False, fail_cancel=False, **kwargs):
        super().__init__(reject_isolated_orders=False, **kwargs)
        self.qty, self.lag, self.sticky, self.fail_cancel = qty, lag, sticky, fail_cancel
        self.previous = None
        self.entry = 5.0
        if qty and protected:
            self._attach("legacy", qty, 6.0)

    def _attach(self, oid, qty, stop):
        self.strategy_orders.append(dict(symbol="NEARUSDT", orderId=oid, qty=str(qty), side="buy",
                                         posSide="short", slTriggerBy="mark", slOrderType="market",
                                         stopLoss=str(stop), orderStatus="live"))

    def current_positions(self, **kwargs):
        if self.previous is not None:
            old, self.previous = self.previous, None
            return old
        return [] if not self.qty else [dict(symbol="NEARUSDT", total=str(self.qty), posSide="short",
            marginMode="isolated", markPrice="5", avgPrice=str(self.entry), leverage="4",
            positionBalance=str(self.qty * max(5, self.entry) * 0.515))]

    def place_order(self, **kwargs):
        before = self.current_positions()
        result = super().place_order(**kwargs)
        qty = kwargs["qty"]
        if kwargs["side"] == "buy":
            assert qty <= self.qty
            self.qty -= qty
        else:
            if self.qty and self.echo_stop_loss:
                assert sum(float(row["qty"]) for row in self.strategy_orders) == self.qty
            price = 5.0 if len(self.placed) == 1 else 5.1
            self.order_infos[result["orderId"]].update(avgPrice=str(price), cumExecValue=str(qty * price))
            self.entry = (self.qty * self.entry + qty * price) / (self.qty + qty)
            self.qty += qty
            if self.echo_stop_loss:
                self._attach(result["orderId"], qty, kwargs["stop_loss"])
        if self.lag:
            self.previous = before
        return result

    def cancel_strategy_order(self, **kwargs):
        if self.fail_cancel:
            raise BitgetAPIError("cancel denied")
        return {} if self.sticky else super().cancel_strategy_order(**kwargs)


def _capped_short(client, plan, **kwargs):
    spec = _spec(max_order_qty=8, max_market_order_qty=9, price_precision=2, price_multiplier=0.01)
    return _run(client, plan, leverage=4, require_isolated=True, short_stop_loss_pct=0.2,
                contract_specs_by_symbol={"NEARUSDT": spec}, **kwargs)


@pytest.mark.parametrize("emergency", [False, True])
def test_sliced_short_exit_checks_each_remaining_leg_and_cleans_stops(emergency):
    client = _ShortBook(20, protected=not emergency, lag=True)
    plan = _signed_plan(target_weight=0, position=None if emergency else _short_position())
    report = _capped_short(client, plan, long_only=not emergency)
    assert [o["qty"] for o in client.placed] == [7, 7, 6]
    assert len({o["client_oid"] for o in client.placed}) == 3
    assert all(o["side"] == "buy" and o["pos_side"] == "short" for o in client.placed)
    assert not client.qty and not client.strategy_orders
    assert report.fills[-1].filled_size == 20
    assert report.fills[-1].action == ("EMERGENCY_CLOSE" if emergency else "CLOSE")
    assert bool(report.failures) is emergency


@pytest.mark.parametrize("initial", [0, 4])
def test_sliced_short_is_always_protected_then_normalized_at_weighted_entry(initial):
    client = _ShortBook(initial, assets={"usdtEquity": "100", "assets": [{"coin": "USDT", "available": "90", "balance": "100"}]})
    plan = _signed_plan(target_weight=-1, position=_short_position(initial) if initial else None, short_stop_loss_pct=0.2)
    report = _capped_short(client, plan, planned_position_quantities={"NEARUSDT": -initial})
    assert not report.failures
    assert len(client.placed) >= 2 and all(o["qty"] <= 8 and o["stop_loss"] == 6 for o in client.placed)
    assert len({o["client_oid"] for o in client.placed}) == len(client.placed)
    assert len(client.strategy_orders) == 1
    assert float(client.strategy_orders[0]["qty"]) == client.qty
    expected = _spec(price_precision=2, price_multiplier=0.01).round_up_price(client.entry * 1.2)
    assert float(client.strategy_orders[0]["stopLoss"]) == expected
    assert report.normalized_short_stops == {"NEARUSDT": expected}


@pytest.mark.parametrize("failure", ["sticky", "fail_cancel"])
def test_short_cleanup_failure_blocks_following_open_and_fails_verification(failure):
    client = _ShortBook(4, **{failure: True})
    plan = _signed_plan(target_weight=0.2, position=_short_position(4))
    report = _capped_short(client, plan, long_only=True)
    assert [o["pos_side"] for o in client.placed] == ["short"]
    assert any(row["action"] == "VERIFY" and "strategy" in row["error"] for row in report.failures)


def test_flat_long_only_requires_final_strategy_readback_even_without_orders():
    class LateStop(_ShortBook):
        reads = 0
        def unfilled_strategy_orders(self, **kwargs):
            self.reads += 1
            if self.reads > 1:
                raise BitgetAPIError("readback unavailable")
            return []
    report = _capped_short(LateStop(), _signed_plan(target_weight=0), long_only=True)
    assert any(f["action"] == "VERIFY" and "strategy" in f["error"] for f in report.failures)
