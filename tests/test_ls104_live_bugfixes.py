from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
import requests

from atlas20.derivatives.account import BitgetCredentials, BitgetPrivateClient
from atlas20.derivatives.bitget import BitgetAPIError
from atlas20.derivatives.execution import (
    AccountState,
    ContractSpec,
    ExecutionPlan,
    OrderIntent,
    PositionState,
    build_execution_plan,
    isolated_target_margin,
)
from atlas20.derivatives.live_chain import (
    LS104_G175_M090_FROZEN_CONFIG,
    LS104_G175_M090_MANIFEST_TOP_LEVEL,
    LS104_G175_M090_SPEC,
    file_sha256,
)
from atlas20.derivatives.live_executor import (
    ExecutionReport,
    OrderFill,
    execute_plan,
)
from atlas20.derivatives.live_journal import (
    JournalEntry,
    load_journal,
    protected_short_preset_stops,
    protected_short_stops,
)
from atlas20.derivatives.quotes import (
    ExecutionQuote,
    QuoteError,
    _quote_from_row,
    require_fresh_quotes,
)
from scripts import (
    execute_live_plan,
    plan_live_execution,
    send_derivatives_signal,
    send_telegram_signal,
)


class _ConfigurableLiveClient:
    """Deterministic offline fake venue client for LS104 bugfix verification."""

    def __init__(
        self,
        *,
        positions: list[dict[str, Any]] | None = None,
        strategy_orders: list[dict[str, Any]] | None = None,
        symbol_configs: list[dict[str, Any]] | None = None,
        equity: float = 500.0,
        available: float = 400.0,
        balance: float = 465.0,
    ) -> None:
        self.positions = [dict(p) for p in (positions or [])]
        self.strategy_orders = [dict(s) for s in (strategy_orders or [])]
        self.symbol_configs = [dict(c) for c in (symbol_configs or [])]
        self.assets = {
            "usdtEquity": str(equity),
            "assets": [
                {
                    "coin": "USDT",
                    "available": str(available),
                    "balance": str(balance),
                }
            ],
        }
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.order_infos: dict[str, dict[str, Any]] = {}
        self.fail_strategy_query_from_call: int | None = None
        self.reject_modify_strategy: bool = False
        self._next_oid = 100

    def account_assets(self) -> dict[str, Any]:
        self.calls.append(("account_assets", {}))
        return dict(self.assets)

    def account_info(self) -> dict[str, Any]:
        self.calls.append(("account_info", {}))
        return {
            "userId": "u-ls104",
            "permissions": ["uta_trade", "uta_mgt"],
            "permType": "read_and_write",
        }

    def current_positions(self, **kwargs: Any) -> list[dict[str, Any]]:
        self.calls.append(("current_positions", dict(kwargs)))
        return [dict(p) for p in self.positions]

    def hold_mode(self) -> str:
        self.calls.append(("hold_mode", {}))
        return "hedge_mode"

    def account_settings(self) -> dict[str, Any]:
        self.calls.append(("account_settings", {}))
        return {
            "holdMode": "hedge_mode",
            "symbolConfigList": [dict(c) for c in self.symbol_configs],
        }

    def set_leverage(self, symbol: str, leverage: float, **kwargs: Any) -> Any:
        self.calls.append(
            ("set_leverage", {"symbol": symbol, "leverage": leverage, **kwargs})
        )
        mode = str(kwargs.get("margin_mode") or "isolated")
        self.symbol_configs = [
            c
            for c in self.symbol_configs
            if not (
                c.get("symbol") == symbol and c.get("marginMode") == mode
            )
        ]
        self.symbol_configs.append(
            {
                "symbol": symbol,
                "marginMode": mode,
                "leverage": str(leverage),
                "longLeverage": str(leverage),
                "shortLeverage": str(leverage),
            }
        )
        return {}

    def set_margin(self, symbol: str, amount: float, **kwargs: Any) -> Any:
        self.calls.append(
            ("set_margin", {"symbol": symbol, "amount": amount, **kwargs})
        )
        op = kwargs.get("operation", "add")
        side = str(kwargs.get("pos_side") or "").lower()
        for row in self.positions:
            if str(row.get("symbol") or "").upper() != symbol.upper():
                continue
            if side and str(row.get("posSide") or "").lower() not in {"", side}:
                continue
            cur = float(row.get("positionBalance") or 0.0)
            row["positionBalance"] = str(
                cur + amount if op == "add" else max(0.0, cur - amount)
            )
        return {}

    def place_order(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("place_order", dict(kwargs)))
        self._next_oid += 1
        oid = f"oid-{self._next_oid}"
        qty = float(kwargs["qty"])
        price = float(kwargs.get("price") or 100.0)
        stop = kwargs.get("stop_loss")
        info: dict[str, Any] = {
            "orderId": oid,
            "clientOid": kwargs.get("client_oid", ""),
            "symbol": kwargs["symbol"],
            "side": kwargs["side"],
            "posSide": kwargs.get("pos_side") or "short",
            "orderStatus": "filled",
            "cumExecQty": str(qty),
            "avgPrice": str(price),
            "cumExecValue": str(qty * price),
            "fee": str(round(qty * price * 0.0006, 8)),
            "feeCoin": "USDT",
        }
        if stop is not None:
            info["stopLoss"] = str(stop)
            info["slTriggerBy"] = str(kwargs.get("sl_trigger_by") or "mark")
            info["slOrderType"] = str(kwargs.get("sl_order_type") or "market")
        self.order_infos[oid] = info
        return {"orderId": oid, "clientOid": kwargs.get("client_oid", "")}

    def order_info(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("order_info", dict(kwargs)))
        oid = str(kwargs.get("order_id") or "")
        if oid and oid in self.order_infos:
            return dict(self.order_infos[oid])
        cid = str(kwargs.get("client_oid") or "")
        for info in self.order_infos.values():
            if info.get("clientOid") == cid:
                return dict(info)
        return {}

    def unfilled_orders(self, **kwargs: Any) -> list[dict[str, Any]]:
        self.calls.append(("unfilled_orders", dict(kwargs)))
        return []

    def cancel_order(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("cancel_order", dict(kwargs)))
        return {}

    def unfilled_strategy_orders(self, **kwargs: Any) -> list[dict[str, Any]]:
        self.calls.append(("unfilled_strategy_orders", dict(kwargs)))
        count = sum(1 for n, _ in self.calls if n == "unfilled_strategy_orders")
        if (
            self.fail_strategy_query_from_call is not None
            and count >= self.fail_strategy_query_from_call
        ):
            raise BitgetAPIError("unfilled-strategy-orders HTTP 503")
        return [dict(s) for s in self.strategy_orders]

    def modify_strategy_order(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("modify_strategy_order", dict(kwargs)))
        if self.reject_modify_strategy:
            raise BitgetAPIError("45115 tick step rejected")
        for row in self.strategy_orders:
            if str(row.get("orderId")) == str(kwargs.get("order_id")):
                if kwargs.get("qty") is not None:
                    row["qty"] = str(kwargs["qty"])
                if kwargs.get("stop_loss") is not None:
                    row["stopLoss"] = str(kwargs["stop_loss"])
        return {"orderId": kwargs.get("order_id")}

    def cancel_strategy_order(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("cancel_strategy_order", dict(kwargs)))
        self.strategy_orders = [
            s
            for s in self.strategy_orders
            if str(s.get("orderId")) != str(kwargs.get("order_id"))
        ]
        return {}

    def order_history(self, **kwargs: Any) -> list[dict[str, Any]]:
        self.calls.append(("order_history", dict(kwargs)))
        return []


def test_c1_short_stop_normalization_modifies_small_drift_and_stamps_venue_readback() -> None:
    zec_spec = ContractSpec(
        symbol="ZECUSDT",
        quantity_multiplier=0.001,
        min_order_qty=0.001,
        min_order_usdt=5.0,
        price_multiplier=0.01,
        price_precision=2,
    )
    empty_plan = ExecutionPlan(
        equity=500.0,
        leverage=4.0,
        target_margin_ratio=0.515,
        orders=[],
        margin_intents=[],
        warnings=[],
        target_notional={},
        expected_gross_notional=0.0,
        expected_margin=0.0,
    )
    # 1. Normal path: 821.75 vs expected 820.96 (0.096% < 0.5%) MUST call modify_strategy_order!
    client = _ConfigurableLiveClient(
        positions=[
            {
                "symbol": "ZECUSDT",
                "posSide": "short",
                "total": "0.092",
                "avgPrice": "684.13",
                "markPrice": "684.13",
                "positionBalance": "33.0",
                "marginMode": "isolated",
                "leverage": "4",
                "liquidationPrice": "1000.0",
            }
        ],
        strategy_orders=[
            {
                "orderId": "s-zec",
                "symbol": "ZECUSDT",
                "posSide": "short",
                "side": "buy",
                "qty": "0.092",
                "stopLoss": "821.75",
                "slTriggerBy": "mark",
                "slOrderType": "market",
                "status": "normal",
            }
        ],
        symbol_configs=[
            {
                "symbol": "ZECUSDT",
                "marginMode": "isolated",
                "shortLeverage": "4",
                "longLeverage": "4",
            }
        ],
    )
    report = execute_plan(
        client,
        empty_plan,
        signal_date="2026-12-21",
        leverage=4.0,
        margin_mode="isolated",
        require_isolated=True,
        known_protected_short_stops={"ZECUSDT": 820.96},
        short_stop_loss_pct=0.20,
        contract_specs_by_symbol={"ZECUSDT": zec_spec},
        hold_mode="hedge_mode",
        sleep=lambda _: None,
    )
    assert report.failures == []
    assert any(n == "modify_strategy_order" for n, _ in client.calls)
    assert report.normalized_short_stops["ZECUSDT"] == 820.96
    assert repr(report.normalized_short_stops["ZECUSDT"]) == "820.96"

    # 2. Tick-rejection fallback: modify_strategy_order rejected, 821.75 within 0.5% kept,
    # and normalized_short_stops MUST record actual venue 821.75 (not unapplied 820.96)!
    client_reject = _ConfigurableLiveClient(
        positions=[
            {
                "symbol": "ZECUSDT",
                "posSide": "short",
                "total": "0.092",
                "avgPrice": "684.13",
                "markPrice": "684.13",
                "positionBalance": "33.0",
                "marginMode": "isolated",
                "leverage": "4",
                "liquidationPrice": "1000.0",
            }
        ],
        strategy_orders=[
            {
                "orderId": "s-zec",
                "symbol": "ZECUSDT",
                "posSide": "short",
                "side": "buy",
                "qty": "0.092",
                "stopLoss": "821.75",
                "slTriggerBy": "mark",
                "slOrderType": "market",
                "status": "normal",
            }
        ],
        symbol_configs=[
            {
                "symbol": "ZECUSDT",
                "marginMode": "isolated",
                "shortLeverage": "4",
                "longLeverage": "4",
            }
        ],
    )
    client_reject.reject_modify_strategy = True
    report_reject = execute_plan(
        client_reject,
        empty_plan,
        signal_date="2026-12-21",
        leverage=4.0,
        margin_mode="isolated",
        require_isolated=True,
        known_protected_short_stops={"ZECUSDT": 820.96},
        short_stop_loss_pct=0.20,
        contract_specs_by_symbol={"ZECUSDT": zec_spec},
        hold_mode="hedge_mode",
        sleep=lambda _: None,
    )
    assert report_reject.failures == []
    assert not any(f.action == "EMERGENCY_CLOSE" for f in report_reject.fills)
    assert report_reject.normalized_short_stops["ZECUSDT"] == pytest.approx(821.75)


def test_c1_legacy_preset_stops_prevent_false_lockout_and_retire_after_normalization() -> None:
    journal = pd.DataFrame(
        [
            JournalEntry(
                date="2026-12-19",
                run_at_utc="2026-12-19T01:05:08+00:00",
                signal_date="2026-12-18",
                equity=500.0,
                position_value=62.9,
                cash=467.0,
                day_pnl=0.0,
                day_return=0.0,
                fees_today=0.04,
                funding_total=0.0,
                unrealised_pnl=0.0,
                positions=[
                    {
                        "symbol": "ZECUSDT",
                        "side": "short",
                        "qty": 0.092,
                        "normalized_stop_loss": 820.96,
                    }
                ],
                trades=[
                    {
                        "order_id": "open-zec",
                        "symbol": "ZECUSDT",
                        "side": "sell",
                        "action": "OPEN",
                        "position_side": "short",
                        "qty": 0.092,
                        "status": "filled",
                        "stop_loss": 821.75,
                        "requested_stop_loss": 821.75,
                        "normalized_stop_loss": 820.96,
                        "stop_trigger_by": "mark",
                        "stop_order_type": "market",
                    }
                ],
            ).as_row()
        ]
    )
    stops = protected_short_stops(journal)
    presets = protected_short_preset_stops(journal)
    assert stops == {"ZECUSDT": pytest.approx(820.96)}
    assert presets == {"ZECUSDT": pytest.approx(821.75)}

    stop_fill = OrderFill(
        asset="zcash",
        symbol="ZECUSDT",
        action="CLOSE",
        side="buy",
        stop_loss=821.75,
        requested_size=0.092,
        filled_size=0.092,
        avg_price=821.75,
        notional=0.092 * 821.75,
        fee=0.04,
        fee_coin="USDT",
        order_id="stop-exec-1",
        status="filled",
        position_side="short",
        requested_stop_loss=821.75,
        stop_trigger_by="mark",
        stop_order_type="market",
        reason="venue_strategy_stop",
        strategy_order_id="strat-1",
        triggered_at="2026-12-22T00:30:00+00:00",
    )
    assert (
        execute_live_plan._venue_stop_reconciliation_errors(
            [stop_fill],
            expected_stops=stops,
            expected_short_qty={"ZECUSDT": 0.092},
            legacy_preset_stops=presets,
        )
        == []
    )

    # Counterfeit stop price still fails closed!
    forged_fill = replace(stop_fill, stop_loss=815.0, requested_stop_loss=815.0)
    assert execute_live_plan._venue_stop_reconciliation_errors(
        [forged_fill],
        expected_stops=stops,
        expected_short_qty={"ZECUSDT": 0.092},
        legacy_preset_stops=presets,
    )

    # Post-fix row (> 2026-12-21) retires legacy preset automatically:
    post_fix_row = JournalEntry(
        date="2026-12-22",
        run_at_utc="2026-12-22T01:05:08+00:00",
        signal_date="2026-12-18",
        equity=500.0,
        position_value=62.9,
        cash=467.0,
        day_pnl=0.0,
        day_return=0.0,
        fees_today=0.0,
        funding_total=0.0,
        unrealised_pnl=0.0,
        positions=[
            {
                "symbol": "ZECUSDT",
                "side": "short",
                "qty": 0.092,
                "normalized_stop_loss": 820.96,
            }
        ],
    ).as_row()
    journal_after = pd.concat([journal, pd.DataFrame([post_fix_row])], ignore_index=True)
    assert protected_short_preset_stops(journal_after) == {}


def test_c2_transient_strategy_query_error_spares_untouched_journal_shorts_but_closes_new_shorts() -> None:
    btc_spec = ContractSpec(
        symbol="BTCUSDT",
        quantity_multiplier=0.0001,
        min_order_qty=0.0001,
        min_order_usdt=5.0,
        price_multiplier=0.1,
        price_precision=1,
    )
    sol_spec = ContractSpec(
        symbol="SOLUSDT",
        quantity_multiplier=0.1,
        min_order_qty=0.1,
        min_order_usdt=5.0,
        price_multiplier=0.01,
        price_precision=2,
    )
    # 1. Maintenance run: BTCUSDT untouched journal-protected short is NOT market-liquidated!
    maint_client = _ConfigurableLiveClient(
        positions=[
            {
                "symbol": "BTCUSDT",
                "posSide": "short",
                "total": "0.0015",
                "avgPrice": "44367.9",
                "markPrice": "45000.0",
                "positionBalance": "36.0",
                "marginMode": "isolated",
                "leverage": "4",
                "liquidationPrice": "65000.0",
            }
        ],
        strategy_orders=[
            {
                "orderId": "s-btc",
                "symbol": "BTCUSDT",
                "posSide": "short",
                "side": "buy",
                "qty": "0.0015",
                "stopLoss": "53241.5",
                "slTriggerBy": "mark",
                "slOrderType": "market",
                "status": "normal",
            }
        ],
        symbol_configs=[
            {
                "symbol": "BTCUSDT",
                "marginMode": "isolated",
                "shortLeverage": "4",
                "longLeverage": "4",
            }
        ],
    )
    maint_client.fail_strategy_query_from_call = 2
    empty_plan = ExecutionPlan(
        equity=500.0,
        leverage=4.0,
        target_margin_ratio=0.515,
        orders=[],
        margin_intents=[],
        warnings=[],
        target_notional={},
        expected_gross_notional=0.0,
        expected_margin=0.0,
    )
    maint_report = execute_plan(
        maint_client,
        empty_plan,
        signal_date="2026-12-18",
        leverage=4.0,
        margin_mode="isolated",
        require_isolated=True,
        known_protected_short_stops={"BTCUSDT": 53241.5},
        short_stop_loss_pct=0.20,
        contract_specs_by_symbol={"BTCUSDT": btc_spec},
        hold_mode="hedge_mode",
        sleep=lambda _: None,
    )
    assert [f for f in maint_report.fills if f.action == "EMERGENCY_CLOSE"] == []
    assert any("could not verify live short stop orders" in f["error"] for f in maint_report.failures)
    assert maint_report.normalized_short_stops == {"BTCUSDT": pytest.approx(53241.5)}

    # 2. Newly opened SOLUSDT short while BTCUSDT is untouched + post-loop strategy query fails:
    # SOLUSDT MUST emergency-close while BTCUSDT stays untouched!
    class _OpenSolClient(_ConfigurableLiveClient):
        def place_order(self, **kwargs: Any) -> dict[str, Any]:
            res = super().place_order(**kwargs)
            if kwargs["symbol"] == "SOLUSDT" and kwargs["side"] == "sell":
                self.positions.append(
                    {
                        "symbol": "SOLUSDT",
                        "posSide": "short",
                        "total": str(kwargs["qty"]),
                        "avgPrice": "70.0",
                        "markPrice": "70.0",
                        "positionBalance": "17.5",
                        "marginMode": "isolated",
                        "leverage": "4",
                    }
                )
            elif kwargs["symbol"] == "SOLUSDT" and kwargs["side"] == "buy":
                self.positions = [p for p in self.positions if p["symbol"] != "SOLUSDT"]
            return res

    open_client = _OpenSolClient(
        positions=[
            {
                "symbol": "BTCUSDT",
                "posSide": "short",
                "total": "0.0015",
                "avgPrice": "44367.9",
                "markPrice": "45000.0",
                "positionBalance": "36.0",
                "marginMode": "isolated",
                "leverage": "4",
            }
        ],
        strategy_orders=[
            {
                "orderId": "s-btc",
                "symbol": "BTCUSDT",
                "posSide": "short",
                "side": "buy",
                "qty": "0.0015",
                "stopLoss": "53241.5",
                "slTriggerBy": "mark",
                "slOrderType": "market",
                "status": "normal",
            }
        ],
        symbol_configs=[
            {"symbol": "BTCUSDT", "marginMode": "isolated", "shortLeverage": "4", "longLeverage": "4"},
            {"symbol": "SOLUSDT", "marginMode": "isolated", "shortLeverage": "4", "longLeverage": "4"},
        ],
    )
    open_client.fail_strategy_query_from_call = 2
    open_plan = ExecutionPlan(
        equity=500.0,
        leverage=4.0,
        target_margin_ratio=0.515,
        orders=[
            OrderIntent(
                asset="solana",
                symbol="SOLUSDT",
                action="OPEN",
                side="sell",
                size=1.0,
                price=70.0,
                notional=70.0,
                reduce_only=False,
                reason="rebalance",
                pos_side="short",
                stop_loss=84.0,
            )
        ],
        margin_intents=[],
        warnings=[],
        target_notional={},
        expected_gross_notional=0.0,
        expected_margin=0.0,
    )
    open_report = execute_plan(
        open_client,
        open_plan,
        signal_date="2026-12-20",
        leverage=4.0,
        margin_mode="isolated",
        require_isolated=True,
        known_protected_short_stops={"BTCUSDT": 53241.5},
        short_stop_loss_pct=0.20,
        contract_specs_by_symbol={"BTCUSDT": btc_spec, "SOLUSDT": sol_spec},
        hold_mode="hedge_mode",
        sleep=lambda _: None,
    )
    emg_symbols = [f.symbol for f in open_report.fills if f.action == "EMERGENCY_CLOSE"]
    assert emg_symbols == ["SOLUSDT"]


def test_c3_and_9f_client_idempotency_request_exception_wrapping_and_strategy_chunking() -> None:
    class _TimeoutSession:
        def __init__(self) -> None:
            self.headers: dict[str, str] = {}
            self.calls: list[tuple[str, str]] = []

        def request(self, method: str, url: str, **kwargs: Any) -> Any:
            self.calls.append((method, url))
            raise requests.ReadTimeout("socket timeout")

    sess = _TimeoutSession()
    client = BitgetPrivateClient(
        BitgetCredentials("k", "s", "p"),
        max_retries=3,
        retry_backoff_seconds=0.0,
        session=sess,  # type: ignore[arg-type]
        now_seconds=1_700_000_000.0,
    )
    # Non-idempotent set-margin MUST NOT auto-retry and MUST wrap into BitgetAPIError:
    with pytest.raises(BitgetAPIError) as exc_info:
        client.set_margin("BTCUSDT", 10.0, pos_side="short", operation="add")
    assert isinstance(exc_info.value.__cause__, requests.ReadTimeout)
    assert len(sess.calls) == 1

    # Idempotent place-order WITH clientOid retries 3x:
    sess.calls.clear()
    with pytest.raises(BitgetAPIError):
        client.place_order(symbol="BTCUSDT", qty=0.01, side="buy", client_oid="a20-test-1")
    assert len(sess.calls) == 3

    # 9f: strategy_order_history chunks >30d windows and deduplicates by orderId:
    class _HistoryResp:
        ok = True
        status_code = 200
        text = ""

        def __init__(self, oid: str) -> None:
            self.oid = oid

        def json(self) -> dict[str, Any]:
            return {
                "code": "00000",
                "data": {"list": [{"orderId": self.oid}, {"orderId": "dup"}], "cursor": None},
            }

    class _ChunkSession:
        def __init__(self) -> None:
            self.headers: dict[str, str] = {}
            self.urls: list[str] = []

        def request(self, method: str, url: str, **kwargs: Any) -> Any:
            self.urls.append(url)
            return _HistoryResp(f"s-{len(self.urls)}")

    chunk_sess = _ChunkSession()
    chunk_client = BitgetPrivateClient(
        BitgetCredentials("k", "s", "p"),
        session=chunk_sess,  # type: ignore[arg-type]
        now_seconds=1_700_000_000.0,
    )
    end_ms = 1_800_000_000_000
    start_ms = end_ms - 65 * 86_400_000
    rows = chunk_client.strategy_order_history(start_time_ms=start_ms, end_time_ms=end_ms)
    assert len(chunk_sess.urls) == 3
    assert [r["orderId"] for r in rows] == ["s-1", "dup", "s-2", "s-3"]


def test_c3_executor_margin_readback_handles_uncertain_set_margin_without_double_adding() -> None:
    # Case A: set_margin applied on venue before ReadTimeout -> readback confirms, 1 call, 0 failures!
    class _AppliedThenTimeoutClient(_ConfigurableLiveClient):
        def set_margin(self, symbol: str, amount: float, **kwargs: Any) -> Any:
            super().set_margin(symbol, amount, **kwargs)
            raise requests.ReadTimeout("timeout after venue commit")

    client_a = _AppliedThenTimeoutClient(
        positions=[
            {
                "symbol": "NEARUSDT",
                "posSide": "long",
                "total": "20",
                "avgPrice": "5.0",
                "markPrice": "5.0",
                "positionBalance": "25.0",
                "marginMode": "isolated",
                "leverage": "4",
            }
        ],
        symbol_configs=[
            {"symbol": "NEARUSDT", "marginMode": "isolated", "longLeverage": "4", "shortLeverage": "4"}
        ],
    )
    plan = ExecutionPlan(
        equity=200.0,
        leverage=4.0,
        target_margin_ratio=0.515,
        orders=[],
        margin_intents=[],
        warnings=[],
        target_notional={"near": 100.0},
        expected_gross_notional=100.0,
        expected_margin=51.5,
        signed_target_notional={"near": 100.0},
    )
    rep_a = execute_plan(
        client_a,
        plan,
        signal_date="2026-12-20",
        leverage=4.0,
        margin_mode="isolated",
        require_isolated=True,
        symbol_assets={"NEARUSDT": "near"},
        hold_mode="hedge_mode",
        sleep=lambda _: None,
    )
    assert rep_a.failures == []
    assert sum(1 for n, _ in client_a.calls if n == "set_margin") == 1
    assert float(client_a.positions[0]["positionBalance"]) == pytest.approx(51.5)


def test_c4_three_term_upnl_isolated_margin_formula_protects_underwater_and_profitable_shorts() -> None:
    # Underwater short: entry=100, mark=115 (+15% adverse move, before +20% stop at 120):
    # uPnL = -1 * 1 * (115 - 100) = -15.0; r * notional = 59.225; r * notional - uPnL = 74.225!
    underwater_short = isolated_target_margin(
        qty=1.0,
        mark_price=115.0,
        entry_price=100.0,
        margin_ratio=0.515,
        side="short",
    )
    assert underwater_short == pytest.approx(0.515 * 115.0 + 15.0)

    # Profitable short: entry=100, mark=60 -> 3rd term floor keeps r * qty * entry = 51.5!
    profitable_short = isolated_target_margin(
        qty=1.0,
        mark_price=60.0,
        entry_price=100.0,
        margin_ratio=0.515,
        side="short",
    )
    assert profitable_short == pytest.approx(51.5)

    # Profitable long: entry=100, mark=140 -> r * notional = 72.1 (no entry floor needed on long):
    profitable_long = isolated_target_margin(
        qty=1.0,
        mark_price=140.0,
        entry_price=100.0,
        margin_ratio=0.515,
        side="long",
    )
    assert profitable_long == pytest.approx(0.515 * 140.0)


def test_h4_and_l5_partial_short_fill_path_b_order_and_defensive_close_cancel() -> None:
    btc_spec = ContractSpec(
        symbol="BTCUSDT",
        quantity_multiplier=0.0001,
        min_order_qty=0.0001,
        min_order_usdt=5.0,
        price_multiplier=0.1,
        price_precision=1,
    )

    class _PartialShortClient(_ConfigurableLiveClient):
        def place_order(self, **kwargs: Any) -> dict[str, Any]:
            self.calls.append(("place_order", dict(kwargs)))
            self.positions = [
                {
                    "symbol": "BTCUSDT",
                    "posSide": "short",
                    "total": "0.001",
                    "avgPrice": "44000.0",
                    "markPrice": "44000.0",
                    "positionBalance": "11.0",
                    "marginMode": "isolated",
                    "leverage": "4",
                    "liquidationPrice": "64000.0",
                }
            ]
            self.strategy_orders = [
                {
                    "orderId": "strat-partial",
                    "symbol": "BTCUSDT",
                    "posSide": "short",
                    "side": "buy",
                    "qty": "0.0015",
                    "stopLoss": "52800.0",
                    "slTriggerBy": "mark",
                    "slOrderType": "market",
                    "status": "normal",
                }
            ]
            self.order_infos["ord-part"] = {
                "orderId": "ord-part",
                "symbol": "BTCUSDT",
                "side": "sell",
                "posSide": "short",
                "orderStatus": "cancelled",
                "cumExecQty": "0.001",
                "avgPrice": "44000.0",
                "cumExecValue": "44.0",
                "fee": "0.0264",
                "feeCoin": "USDT",
                "stopLoss": "52800.0",
                "slTriggerBy": "mark",
                "slOrderType": "market",
            }
            return {"orderId": "ord-part"}

    pclient = _PartialShortClient(
        symbol_configs=[
            {"symbol": "BTCUSDT", "marginMode": "isolated", "shortLeverage": "4", "longLeverage": "4"}
        ]
    )
    open_plan = ExecutionPlan(
        equity=500.0,
        leverage=4.0,
        target_margin_ratio=0.515,
        orders=[
            OrderIntent(
                asset="bitcoin",
                symbol="BTCUSDT",
                action="OPEN",
                side="sell",
                size=0.0015,
                price=44000.0,
                notional=66.0,
                reduce_only=False,
                reason="rebalance",
                pos_side="short",
                stop_loss=52800.0,
            )
        ],
        margin_intents=[],
        warnings=[],
        target_notional={},
        expected_gross_notional=0.0,
        expected_margin=0.0,
    )
    preport = execute_plan(
        pclient,
        open_plan,
        signal_date="2026-12-20",
        leverage=4.0,
        margin_mode="isolated",
        require_isolated=True,
        short_stop_loss_pct=0.20,
        contract_specs_by_symbol={"BTCUSDT": btc_spec},
        hold_mode="hedge_mode",
        sleep=lambda _: None,
    )
    assert [f for f in preport.fills if f.action == "EMERGENCY_CLOSE"] == []
    assert pclient.strategy_orders[0]["qty"] == "0.001"
    assert float(pclient.positions[0]["positionBalance"]) == pytest.approx(44.0 * 0.515)

    # live_journal tracks partial-fill short cycle and ignores 0-fill cancelled trade:
    j_frame = pd.DataFrame(
        [
            JournalEntry(
                date="2026-12-20",
                run_at_utc="2026-12-20T01:05:08+00:00",
                signal_date="2026-12-19",
                equity=500.0,
                position_value=44.0,
                cash=477.34,
                day_pnl=0.0,
                day_return=0.0,
                fees_today=0.0264,
                funding_total=0.0,
                unrealised_pnl=0.0,
                positions=[{"symbol": "BTCUSDT", "side": "short", "qty": 0.001, "normalized_stop_loss": 52800.0}],
                trades=[
                    {
                        "order_id": "ord-part",
                        "symbol": "BTCUSDT",
                        "side": "sell",
                        "action": "OPEN",
                        "position_side": "short",
                        "qty": 0.001,
                        "requested_size": 0.0015,
                        "status": "cancelled",
                        "stop_loss": 52800.0,
                        "requested_stop_loss": 52800.0,
                        "normalized_stop_loss": 52800.0,
                        "stop_trigger_by": "mark",
                        "stop_order_type": "market",
                    },
                    {
                        "order_id": "ord-zero",
                        "symbol": "ETHUSDT",
                        "side": "sell",
                        "action": "OPEN",
                        "position_side": "short",
                        "qty": 0.0,
                        "requested_size": 1.0,
                        "status": "cancelled",
                        "stop_loss": 3000.0,
                        "requested_stop_loss": 3000.0,
                        "stop_trigger_by": "mark",
                        "stop_order_type": "market",
                    },
                ],
            ).as_row()
        ]
    )
    assert protected_short_stops(j_frame) == {"BTCUSDT": pytest.approx(52800.0)}

    # Path B ordering: cancel_strategy_order happens AFTER emergency close place_order:
    class _FilledEmergencyClient(_ConfigurableLiveClient):
        def place_order(self, **kwargs: Any) -> dict[str, Any]:
            assert kwargs["side"] == "buy" and float(kwargs["qty"]) == pytest.approx(0.0015)
            response = super().place_order(**kwargs)
            self.positions.clear()
            return response

    pathb_client = _FilledEmergencyClient(
        positions=[
            {
                "symbol": "BTCUSDT",
                "posSide": "short",
                "total": "0.0015",
                "avgPrice": "44000.0",
                "markPrice": "44000.0",
                "positionBalance": "34.0",
                "marginMode": "isolated",
                "leverage": "4",
            }
        ],
        strategy_orders=[
            {
                "orderId": "bad-stop",
                "symbol": "BTCUSDT",
                "posSide": "short",
                "side": "buy",
                "qty": "0.0005",  # insufficient qty -> Path B emergency close!
                "stopLoss": "52800.0",
                "slTriggerBy": "mark",
                "slOrderType": "market",
                "status": "normal",
            }
        ],
        symbol_configs=[
            {"symbol": "BTCUSDT", "marginMode": "isolated", "shortLeverage": "4", "longLeverage": "4"}
        ],
    )
    pathb_client.reject_modify_strategy = True
    execute_plan(
        pathb_client,
        ExecutionPlan(500.0, 4.0, 0.515, [], [], [], {}, 0.0, 0.0),
        signal_date="2026-12-20",
        leverage=4.0,
        margin_mode="isolated",
        require_isolated=True,
        known_protected_short_stops={"BTCUSDT": 52800.0},
        short_stop_loss_pct=0.20,
        contract_specs_by_symbol={"BTCUSDT": btc_spec},
        hold_mode="hedge_mode",
        sleep=lambda _: None,
    )
    names = [n for n, _ in pathb_client.calls]
    placed = names.index("place_order")
    cancelled = names.index("cancel_strategy_order")
    assert "current_positions" in names[placed + 1 : cancelled]
    assert "unfilled_strategy_orders" in names[cancelled + 1 :]
    assert not pathb_client.positions and not pathb_client.strategy_orders


def test_h5_short_stop_never_strips_new_event_or_positive_long_target() -> None:
    stop_fill = OrderFill(
        asset="solana",
        symbol="SOLUSDT",
        action="CLOSE",
        side="buy",
        stop_loss=70.814,
        requested_size=1.0,
        filled_size=1.0,
        avg_price=70.9,
        notional=70.9,
        fee=0.04,
        fee_coin="USDT",
        order_id="stop-sol-1",
        status="filled",
        position_side="short",
        requested_stop_loss=70.814,
        stop_trigger_by="mark",
        stop_order_type="market",
        reason="venue_strategy_stop",
        strategy_order_id="strat-sol",
        triggered_at="2026-12-19T00:50:00+00:00",
    )
    spec = ContractSpec(symbol="SOLUSDT", quantity_multiplier=0.1, min_order_qty=0.1, min_order_usdt=5.0)
    new_targets = {"solana": 0.25}
    plan = build_execution_plan(
        AccountState(equity=500.0, available_margin=500.0, positions={}),
        new_targets,
        {"solana": spec},
        {"solana": 71.0},
        leverage=4.0,
    )
    new_active = execute_live_plan._active_event_record(
        plan,
        new_targets,
        {"solana": spec},
        {"solana": 71.0},
        track_spec=LS104_G175_M090_SPEC,
        signal_date=pd.Timestamp("2026-12-18T00:00:00Z"),
        target_identity="newsha",
        execution_hint=pd.Timestamp("2026-12-19T01:05:00Z"),
        applied_at="2026-12-19T01:05:08+00:00",
        failures=[],
    )
    # active_event_owns_target is False for a newly applied target event:
    recorded = execute_live_plan._record_stopped_fills(
        new_active,
        [stop_fill],
        include_before_application=False,
    )
    assert recorded["stopped_symbols"] == {}

    # Even if stopped_symbols contained SOLUSDT, positive long target is NEVER excused as 0:
    contaminated = dict(new_active, stopped_symbols={"SOLUSDT": {"order_id": "stop-sol-1"}})
    issues = execute_live_plan._event_completion_issues(
        contaminated,
        positions=[],
        symbol_assets={"SOLUSDT": "solana"},
        specs_by_symbol={"SOLUSDT": spec},
    )
    assert any("SOLUSDT" in issue for issue in issues)


def test_h6_closed_funding_skew_and_same_day_retry_reset_preservation() -> None:
    run_at = datetime(2026, 12, 19, 1, 5, 6, tzinfo=timezone.utc)
    close_ms = int((run_at + timedelta(seconds=2)).timestamp() * 1000)
    prev = {
        "date": "2026-12-18",
        "run_at_utc": "2026-12-18T01:05:08+00:00",
        "positions": json.dumps(
            [{"symbol": "LINKUSDT", "side": "short", "funding_cumulative": 0.04492, "qty": 8.0}]
        ),
    }
    history = [
        {
            "positionId": "pos-1",
            "symbol": "LINKUSDT",
            "posSide": "short",
            "createdTime": str(int(datetime(2026, 12, 12, 6, 22, tzinfo=timezone.utc).timestamp() * 1000)),
            "updatedTime": str(close_ms),
            "totalFunding": "0.06100",
        }
    ]
    funding, notes = execute_live_plan._closed_funding_from_history(
        history,
        previous=prev,
        current_positions=[],
        fills=[],
        previous_run_at=prev["run_at_utc"],
        run_at=run_at,
    )
    assert notes == []
    assert funding["LINKUSDT"] == pytest.approx(0.06100 - 0.04492)

    # Same-day retry after close + reopen:
    prev_day_row = {
        "date": "2026-12-18",
        "run_at_utc": "2026-12-18T01:05:08+00:00",
        "equity": 500.0,
        "positions": json.dumps(
            [{"symbol": "LINKUSDT", "side": "short", "funding_cumulative": 0.50, "qty": 8.0}]
        ),
    }
    run1_entry_dict = {
        "date": "2026-12-19",
        "funding_total": 0.06,
        "trades": json.dumps([{"order_id": "1", "action": "CLOSE", "symbol": "LINKUSDT", "fee": 0.03}]),
        "notes": "[]",
    }
    run2_report = ExecutionReport(
        signal_date="2026-12-18",
        equity_before=500.0,
        equity_after=500.0,
        positions_after=[
            {
                "symbol": "LINKUSDT",
                "asset": "chainlink",
                "posSide": "short",
                "total": "8.0",
                "avgPrice": "7.5",
                "markPrice": "7.5",
                "totalFunding": "0.01",
                "unrealisedPnl": "0.0",
            }
        ],
    )
    # Both with prior_trades AND standalone _merge_same_day_entry must preserve +0.06!
    run2_with_prior = execute_live_plan._journal_entry(
        run2_report,
        signal_date="2026-12-18",
        run_at=datetime(2026, 12, 19, 2, 5, 0, tzinfo=timezone.utc),
        prev_equity=500.0,
        capital_flow=0.0,
        warnings=[],
        previous=prev_day_row,
        closed_position_funding={"LINKUSDT": 0.05},
        prior_trades=[{"order_id": "1", "action": "CLOSE", "symbol": "LINKUSDT", "fee": 0.03}],
    )
    assert run2_with_prior.funding_total == pytest.approx(0.06)

    run2_standalone = execute_live_plan._journal_entry(
        run2_report,
        signal_date="2026-12-18",
        run_at=datetime(2026, 12, 19, 2, 5, 0, tzinfo=timezone.utc),
        prev_equity=500.0,
        capital_flow=0.0,
        warnings=[],
        previous=prev_day_row,
    )
    merged = execute_live_plan._merge_same_day_entry(run1_entry_dict, run2_standalone)
    assert merged.funding_total == pytest.approx(0.06)


def test_h7_telegram_message_chunking_and_persist_run_result_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent_chunks: list[str] = []

    class _OkResp:
        ok = True
        status_code = 200

        def json(self) -> dict[str, Any]:
            return {"ok": True}

    def _fake_post(url: str, *, json: dict[str, Any], timeout: int) -> _OkResp:
        sent_chunks.append(json["text"])
        return _OkResp()

    monkeypatch.setattr(requests, "post", _fake_post)
    big_msg = "\n".join(f"line-{i:04d}-" + ("x" * 70) for i in range(120))
    assert len(big_msg) > 9000
    send_telegram_signal.send_telegram_message(big_msg, token="tok", chat_id="123")
    assert len(sent_chunks) == 3
    assert all(len(c) <= 4000 for c in sent_chunks)
    assert "\n".join(sent_chunks) == big_msg

    # Successful notify stamps telegram_sent_key without double-incrementing attempt_counts:
    state_file = tmp_path / "state.json"
    key = f"{LS104_G175_M090_SPEC}|2026-12-18|sha|2026-12-19"
    entry = JournalEntry(
        date="2026-12-19",
        run_at_utc="2026-12-19T01:05:08+00:00",
        signal_date="2026-12-18",
        equity=505.0,
        position_value=0.0,
        cash=505.0,
        day_pnl=None,
        day_return=None,
        fees_today=0.0,
        funding_total=0.0,
        unrealised_pnl=0.0,
    )
    execute_live_plan._persist_run_result(
        json_out=tmp_path / "latest.json",
        payload={"status": "ok"},
        journal_file=tmp_path / "journal.csv",
        entry=entry,
        state_file=state_file,
        key=key,
        status="ok",
        report=ExecutionReport(signal_date="2026-12-18"),
        active_event={"track_spec": LS104_G175_M090_SPEC, "signal_date": "2026-12-18"},
        notify=lambda: None,
    )
    persisted = execute_live_plan._read_state(state_file)
    assert persisted["telegram_sent_key"] == key
    assert persisted["attempt_counts"][key] == 1
    assert len(persisted["runs"]) == 1


def test_h8_excess_margin_released_before_opens_and_unstarved_targets_frozen() -> None:
    spec_btc = ContractSpec(symbol="BTCUSDT", quantity_multiplier=0.001, min_order_qty=0.001, min_order_usdt=5.0)
    spec_eth = ContractSpec(symbol="ETHUSDT", quantity_multiplier=0.01, min_order_qty=0.01, min_order_usdt=5.0)

    # 1. Excess margin on held BTC short (500 vs 257.5 floor => 242.5 freed) funds full 0.25 ETH open:
    account = AccountState(
        equity=1000.0,
        available_margin=100.0,
        positions={
            "bitcoin": PositionState(
                asset="bitcoin",
                symbol="BTCUSDT",
                side="short",
                size=0.01,
                entry_price=50000.0,
                mark_price=30000.0,
                margin=500.0,
            )
        },
    )
    targets = {"bitcoin": -0.30, "ethereum": 0.50}
    prices = {"bitcoin": 30000.0, "ethereum": 2000.0}
    plan = build_execution_plan(
        account,
        targets,
        {"bitcoin": spec_btc, "ethereum": spec_eth},
        prices,
        leverage=4.0,
        long_buffer=0.50,
        short_buffer=0.50,
        max_gross_exposure=1750.0,
        max_margin_utilization=0.90,
    )
    eth_order = [o for o in plan.orders if o.asset == "ethereum"][0]
    assert eth_order.size == pytest.approx(0.25)

    # Executor runs BTCUSDT margin remove BEFORE placing ETHUSDT OPEN:
    exec_client = _ConfigurableLiveClient(
        positions=[
            {
                "symbol": "BTCUSDT",
                "posSide": "short",
                "total": "0.01",
                "avgPrice": "50000.0",
                "markPrice": "30000.0",
                "positionBalance": "500.0",
                "marginMode": "isolated",
                "leverage": "4",
                "liquidationPrice": "75000.0",
            }
        ],
        strategy_orders=[
            {
                "orderId": "s-btc",
                "symbol": "BTCUSDT",
                "posSide": "short",
                "side": "buy",
                "qty": "0.01",
                "stopLoss": "60000.0",
                "slTriggerBy": "mark",
                "slOrderType": "market",
                "status": "normal",
            }
        ],
        symbol_configs=[
            {"symbol": "BTCUSDT", "marginMode": "isolated", "shortLeverage": "4", "longLeverage": "4"},
            {"symbol": "ETHUSDT", "marginMode": "isolated", "shortLeverage": "4", "longLeverage": "4"},
        ],
        equity=1000.0,
        available=100.0,
        balance=600.0,
    )
    execute_plan(
        exec_client,
        plan,
        signal_date="2026-12-20",
        leverage=4.0,
        margin_mode="isolated",
        require_isolated=True,
        known_protected_short_stops={"BTCUSDT": 60000.0},
        symbol_assets={"BTCUSDT": "bitcoin", "ETHUSDT": "ethereum"},
        short_stop_loss_pct=0.20,
        contract_specs_by_symbol={"BTCUSDT": spec_btc, "ETHUSDT": spec_eth},
        hold_mode="hedge_mode",
        sleep=lambda _: None,
    )
    remove_idx = next(
        i
        for i, (n, kw) in enumerate(exec_client.calls)
        if n == "set_margin" and kw.get("operation") == "remove" and kw.get("symbol") == "BTCUSDT"
    )
    open_idx = next(
        i for i, (n, kw) in enumerate(exec_client.calls) if n == "place_order" and kw.get("symbol") == "ETHUSDT"
    )
    assert remove_idx < open_idx

    # 2. Genuine cash starvation: ETH open shrinks to 0.09, but _event_target_quantities freezes 0.25!
    starved_plan = build_execution_plan(
        AccountState(equity=1000.0, available_margin=50.0, positions={}),
        {"ethereum": 0.50},
        {"ethereum": spec_eth},
        {"ethereum": 2000.0},
        leverage=4.0,
        long_buffer=0.50,
        short_buffer=0.50,
        max_gross_exposure=1750.0,
        max_margin_utilization=0.90,
    )
    assert starved_plan.orders[0].size < 0.10
    frozen_q = execute_live_plan._event_target_quantities(
        starved_plan, {"ethereum": 0.50}, {"ethereum": spec_eth}, {"ethereum": 2000.0}
    )
    assert frozen_q["ETHUSDT"] == pytest.approx(0.25)


def test_h9b_cash_event_completion_detects_unclosed_orphan_positions() -> None:
    cash_event: dict[str, Any] = {
        "target_weights": {},
        "target_quantities": {},
        "prices": {},
        "stopped_symbols": {},
    }
    leftover_pos = [{"symbol": "BTCUSDT", "posSide": "short", "total": "0.0015", "markPrice": "45000.0"}]
    issues = execute_live_plan._event_completion_issues(
        cash_event,
        positions=leftover_pos,
        symbol_assets={"BTCUSDT": "bitcoin"},
        specs_by_symbol={"BTCUSDT": ContractSpec(symbol="BTCUSDT")},
    )
    assert len(issues) == 1
    assert "BTCUSDT" in issues[0]


def test_m1_and_m4_delayed_event_planner_empty_cash_targets_and_0818_signal_lag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # M1: active_event=2026-11-27 < target=2026-12-04 < signal_end_date=2026-12-05 is valid execute!
    active_event_base: dict[str, Any] = {
        "track_spec": LS104_G175_M090_SPEC,
        "signal_date": "2026-11-27",
        "targets_sha256": "oldsha",
        "position_status": "ok",
    }
    state: dict[str, Any] = {
        "last_key": f"{LS104_G175_M090_SPEC}|2026-11-27|oldsha|2026-11-28",
        "last_status": "ok",
        "runs": [{"key": f"{LS104_G175_M090_SPEC}|2026-11-27|oldsha|2026-11-28", "status": "ok"}],
        "active_event": active_event_base,
    }
    assert (
        plan_live_execution._target_event_restatement_issue(
            state,
            spec=LS104_G175_M090_SPEC,
            signal_date=pd.Timestamp("2026-12-04T00:00:00Z"),
            target_identity="newsha",
            signal_end_date=pd.Timestamp("2026-12-05T00:00:00Z"),
        )
        is None
    )

    # M4a: Header-only empty oos_targets.csv loads cleanly as 100% cash using sibling manifest:
    targets_csv = tmp_path / "oos_targets.csv"
    targets_csv.write_text(
        "signal_date,execution_hint,asset,target_weight,change_weight,action\n",
        encoding="utf-8",
    )
    manifest_json = tmp_path / "manifest.json"
    manifest_json.write_text(
        json.dumps(
            {
                "tracked_spec": LS104_G175_M090_SPEC,
                "frozen_config": LS104_G175_M090_FROZEN_CONFIG,
                **LS104_G175_M090_MANIFEST_TOP_LEVEL,
                "signal_end_date": "2026-12-20",
                "index_end_date": "2026-12-20",
                "targets_file": targets_csv.name,
                "targets_sha256": file_sha256(targets_csv),
            }
        ),
        encoding="utf-8",
    )
    sig_date, exec_hint, book = send_derivatives_signal.load_latest_targets(targets_csv)
    assert sig_date == pd.Timestamp("2026-12-20T00:00:00Z")
    assert exec_hint == pd.Timestamp("2026-12-21T01:05:00Z")
    assert book.empty

    # M4b: 08:18-09:05 pre-execution lag in _active_event_capital returns prior active equity:
    exec_state_path = tmp_path / "exec_state.json"
    exec_state_path.write_text(
        json.dumps(
            {
                **state,
                "active_event": {
                    **active_event_base,
                    "target_weights": {"bitcoin": -0.25},
                    "equity_at_execution": 512.34,
                },
            }
        ),
        encoding="utf-8",
    )
    new_book = pd.DataFrame(
        [
            {
                "signal_date": "2026-12-20T00:00:00Z",
                "execution_hint": "2026-12-21T01:05:00Z",
                "asset": "solana",
                "target_weight": 0.50,
                "change_weight": 0.50,
                "action": "OPEN",
            }
        ]
    )
    cap = send_derivatives_signal._active_event_capital(
        exec_state_path,
        spec=LS104_G175_M090_SPEC,
        signal_date=pd.Timestamp("2026-12-20T00:00:00Z"),
        book=new_book,
    )
    assert cap == pytest.approx(512.34)


def test_m5_and_p1_wall_clock_quotes_decimal_ticks_ioc_collar_and_rest_dedup() -> None:
    # M5a: 12-hour-old quote with age_seconds == 0.0 is rejected by wall-clock check:
    twelve_h_ago_ms = int((datetime.now(timezone.utc) - timedelta(hours=12)).timestamp() * 1000)
    stale_q = _quote_from_row(
        {
            "symbol": "BTCUSDT",
            "lastPrice": "45000",
            "markPrice": "45000",
            "bid1Price": "44999",
            "ask1Price": "45001",
            "bid1Size": "1",
            "ask1Size": "1",
            "ts": str(twelve_h_ago_ms),
        },
        pd.to_datetime(twelve_h_ago_ms, unit="ms", utc=True),
    )
    assert stale_q is not None and stale_q.age_seconds == 0.0
    with pytest.raises(QuoteError, match="stale live quotes.*BTCUSDT"):
        require_fresh_quotes({"BTCUSDT": stale_q}, ["BTCUSDT"], max_age_seconds=120.0)

    # M5b: Non-unit priceEndStep=2 (0.0002 grid) never double-ceils onto odd tick:
    even_spec = ContractSpec.from_bitget_instrument(
        {
            "symbol": "TESTUSDT",
            "minOrderQty": "1",
            "quantityMultiplier": "1",
            "minOrderAmount": "5",
            "pricePlace": "4",
            "priceEndStep": "2",
        }
    )
    up = even_spec.round_up_price(2000.000814)
    down = even_spec.round_down_price(2000.000994)
    assert round(up * 10000) % 2 == 0 and up == pytest.approx(2000.0010)
    assert round(down * 10000) % 2 == 0 and down == pytest.approx(2000.0008)

    # P1a: 0-mutation maintenance run reuses preflight account_assets & current_positions:
    btc_spec = ContractSpec(
        symbol="BTCUSDT",
        quantity_multiplier=0.0001,
        min_order_qty=0.0001,
        min_order_usdt=5.0,
        price_multiplier=0.1,
        price_precision=1,
    )
    zero_mut_client = _ConfigurableLiveClient(
        positions=[
            {
                "symbol": "BTCUSDT",
                "posSide": "long",
                "total": "0.002",
                "avgPrice": "50000.0",
                "markPrice": "50000.0",
                "positionBalance": "51.5",
                "marginMode": "isolated",
                "leverage": "4",
            }
        ],
        symbol_configs=[
            {"symbol": "BTCUSDT", "marginMode": "isolated", "longLeverage": "4", "shortLeverage": "4"}
        ],
    )
    execute_plan(
        zero_mut_client,
        ExecutionPlan(
            equity=500.0,
            leverage=4.0,
            target_margin_ratio=0.515,
            orders=[],
            margin_intents=[],
            warnings=[],
            target_notional={"bitcoin": 100.0},
            expected_gross_notional=100.0,
            expected_margin=51.5,
            signed_target_notional={"bitcoin": 100.0},
        ),
        signal_date="2026-12-20",
        leverage=4.0,
        margin_mode="isolated",
        require_isolated=True,
        symbol_assets={"BTCUSDT": "bitcoin"},
        hold_mode="hedge_mode",
        sleep=lambda _: None,
    )
    assert sum(1 for n, _ in zero_mut_client.calls if n == "set_leverage") == 0
    assert sum(1 for n, _ in zero_mut_client.calls if n == "account_assets") == 1
    assert sum(1 for n, _ in zero_mut_client.calls if n == "current_positions") == 1

    # P1b: IOC marketable limit collar + 1 batch readback for multiple new symbols:
    now_ts = pd.Timestamp(datetime.now(timezone.utc))
    quotes = {
        "BTCUSDT": ExecutionQuote("BTCUSDT", 50000.0, 50000.0, 49995.0, 50005.0, 1.0, 1.0, now_ts, now_ts),
        "ETHUSDT": ExecutionQuote("ETHUSDT", 2500.0, 2500.0, 2499.5, 2500.5, 5.0, 5.0, now_ts, now_ts),
    }
    eth_spec = ContractSpec(
        symbol="ETHUSDT",
        quantity_multiplier=0.01,
        min_order_qty=0.01,
        min_order_usdt=5.0,
        price_multiplier=0.01,
        price_precision=2,
    )
    ioc_client = _ConfigurableLiveClient(symbol_configs=[])
    ioc_plan = ExecutionPlan(
        equity=500.0,
        leverage=4.0,
        target_margin_ratio=0.515,
        orders=[
            OrderIntent(
                asset="bitcoin",
                symbol="BTCUSDT",
                action="OPEN",
                side="buy",
                size=0.002,
                price=50000.0,
                notional=100.0,
                reduce_only=False,
                reason="rebalance",
                pos_side="long",
            ),
            OrderIntent(
                asset="ethereum",
                symbol="ETHUSDT",
                action="OPEN",
                side="sell",
                size=0.04,
                price=2500.0,
                notional=100.0,
                reduce_only=False,
                reason="rebalance",
                pos_side="short",
                stop_loss=3000.0,
            ),
        ],
        margin_intents=[],
        warnings=[],
        target_notional={"bitcoin": 100.0, "ethereum": 100.0},
        expected_gross_notional=200.0,
        expected_margin=103.0,
        signed_target_notional={"bitcoin": 100.0, "ethereum": -100.0},
    )
    execute_plan(
        ioc_client,
        ioc_plan,
        signal_date="2026-12-20",
        leverage=4.0,
        margin_mode="isolated",
        require_isolated=True,
        symbol_assets={"BTCUSDT": "bitcoin", "ETHUSDT": "ethereum"},
        short_stop_loss_pct=0.20,
        contract_specs_by_symbol={"BTCUSDT": btc_spec, "ETHUSDT": eth_spec},
        quotes_by_symbol=quotes,
        marketable_limit_collar_bps=15.0,
        hold_mode="hedge_mode",
        sleep=lambda _: None,
    )
    placed = [kw for n, kw in ioc_client.calls if n == "place_order"]
    assert len(placed) == 2
    assert placed[0]["order_type"] == "limit" and placed[0]["time_in_force"] == "ioc"
    assert placed[0]["price"] == pytest.approx(btc_spec.round_up_price(50005.0 * 1.0015))
    assert placed[1]["order_type"] == "limit" and placed[1]["time_in_force"] == "ioc"
    assert placed[1]["price"] == pytest.approx(eth_spec.round_down_price(2499.5 * 0.9985))
    # 1 preflight account_settings + 1 batch readback account_settings = 2 total (not 1 per symbol):
    assert sum(1 for n, _ in ioc_client.calls if n == "account_settings") == 2


def test_h4_path_a_live_qty_readback_failed_close_margin_and_l5_close_cancel() -> None:
    near_spec = ContractSpec(
        symbol="NEARUSDT",
        quantity_multiplier=1.0,
        min_order_qty=1.0,
        min_order_usdt=5.0,
        price_multiplier=0.01,
        price_precision=2,
    )

    # Path A: initial short was 20, venue stopped out 20 mid-run so live short is only the new 4,
    # and if emergency close fails, the surviving 4 short leg STILL receives 51.5% margin top-up!
    class _MidRunStopOutAndFailedClose(_ConfigurableLiveClient):
        def place_order(self, **kwargs: Any) -> dict[str, Any]:
            self.calls.append(("place_order", dict(kwargs)))
            if kwargs["side"] == "sell":
                # Venue omitted stopLoss echo -> triggers Path A emergency close!
                self.positions = [
                    {
                        "symbol": "NEARUSDT",
                        "posSide": "short",
                        "total": "4",
                        "avgPrice": "5.0",
                        "markPrice": "5.0",
                        "positionBalance": "5.0",
                        "marginMode": "isolated",
                        "leverage": "4",
                    }
                ]
                self.order_infos["oid-inc"] = {
                    "orderId": "oid-inc",
                    "symbol": "NEARUSDT",
                    "side": "sell",
                    "posSide": "short",
                    "orderStatus": "filled",
                    "cumExecQty": "4",
                    "avgPrice": "5.0",
                    "cumExecValue": "20.0",
                    "fee": "0.012",
                    "feeCoin": "USDT",
                }
                return {"orderId": "oid-inc"}
            raise BitgetAPIError("transient venue error during emergency close")

    path_a_client = _MidRunStopOutAndFailedClose(
        positions=[
            {
                "symbol": "NEARUSDT",
                "posSide": "short",
                "total": "20",
                "avgPrice": "5.0",
                "markPrice": "5.0",
                "positionBalance": "51.5",
                "marginMode": "isolated",
                "leverage": "4",
            }
        ],
        symbol_configs=[
            {"symbol": "NEARUSDT", "marginMode": "isolated", "shortLeverage": "4", "longLeverage": "4"}
        ],
    )
    inc_plan = ExecutionPlan(
        equity=500.0,
        leverage=4.0,
        target_margin_ratio=0.515,
        orders=[
            OrderIntent(
                asset="near",
                symbol="NEARUSDT",
                action="INCREASE",
                side="sell",
                size=4.0,
                price=5.0,
                notional=20.0,
                reduce_only=False,
                reason="rebalance",
                pos_side="short",
                stop_loss=6.0,
            )
        ],
        margin_intents=[],
        warnings=[],
        target_notional={"near": 120.0},
        expected_gross_notional=120.0,
        expected_margin=61.8,
        signed_target_notional={"near": -120.0},
    )
    rep = execute_plan(
        path_a_client,
        inc_plan,
        signal_date="2026-12-20",
        leverage=4.0,
        margin_mode="isolated",
        require_isolated=True,
        symbol_assets={"NEARUSDT": "near"},
        short_stop_loss_pct=0.20,
        contract_specs_by_symbol={"NEARUSDT": near_spec},
        hold_mode="hedge_mode",
        sleep=lambda _: None,
    )
    emg_attempt = [kw for n, kw in path_a_client.calls if n == "place_order" and kw["side"] == "buy"]
    assert len(emg_attempt) == 1
    assert emg_attempt[0]["qty"] == pytest.approx(4.0)  # live qty 4, not stale 24!
    # Failed close leaves 4 open -> must still be topped up from 5.0 to 20 * 0.515 = 10.30!
    assert float(path_a_client.positions[0]["positionBalance"]) == pytest.approx(10.30)
    assert any(f["action"] == "EMERGENCY_CLOSE" for f in rep.failures)

    # L5: Normal CLOSE defensively cancels lingering strategy orders on that symbol:
    class _NormalCloseClient(_ConfigurableLiveClient):
        def place_order(self, **kwargs: Any) -> dict[str, Any]:
            res = super().place_order(**kwargs)
            self.positions = []
            return res

    close_client = _NormalCloseClient(
        positions=[
            {
                "symbol": "NEARUSDT",
                "posSide": "short",
                "total": "10",
                "avgPrice": "5.0",
                "markPrice": "5.0",
                "positionBalance": "25.75",
                "marginMode": "isolated",
                "leverage": "4",
            }
        ],
        strategy_orders=[
            {
                "orderId": "linger-stop-1",
                "symbol": "NEARUSDT",
                "posSide": "short",
                "side": "buy",
                "qty": "10",
                "stopLoss": "6.0",
                "slTriggerBy": "mark",
                "slOrderType": "market",
                "status": "normal",
            }
        ],
        symbol_configs=[
            {"symbol": "NEARUSDT", "marginMode": "isolated", "shortLeverage": "4", "longLeverage": "4"}
        ],
    )
    close_plan = ExecutionPlan(
        equity=500.0,
        leverage=4.0,
        target_margin_ratio=0.515,
        orders=[
            OrderIntent(
                asset="near",
                symbol="NEARUSDT",
                action="CLOSE",
                side="buy",
                size=10.0,
                price=5.0,
                notional=50.0,
                reduce_only=True,
                reason="not in target book",
                pos_side="short",
            )
        ],
        margin_intents=[],
        warnings=[],
        target_notional={},
        expected_gross_notional=0.0,
        expected_margin=0.0,
    )
    close_rep = execute_plan(
        close_client,
        close_plan,
        signal_date="2026-12-20",
        leverage=4.0,
        margin_mode="isolated",
        require_isolated=True,
        symbol_assets={"NEARUSDT": "near"},
        hold_mode="hedge_mode",
        sleep=lambda _: None,
    )
    assert close_rep.failures == []
    assert close_client.strategy_orders == []


def test_c1_live_journal_readonly_preset_reconciliation_if_present() -> None:
    live_journal_path = Path("reports/ls45_live_g175_live/journal.csv")
    if not live_journal_path.is_file():
        return
    journal = load_journal(live_journal_path)
    stops = protected_short_stops(journal)
    presets = protected_short_preset_stops(journal)
    for sym, actual_venue_stop, qty in (
        ("BTCUSDT", 53237.2, 0.0015),
        ("NEARUSDT", 2.8599, 26.0),
        ("SOLUSDT", 70.804, 1.0),
        ("ZECUSDT", 821.75, 0.092),
    ):
        if sym not in stops:
            continue
        fill = OrderFill(
            asset=sym.removesuffix("USDT").lower(),
            symbol=sym,
            action="CLOSE",
            side="buy",
            stop_loss=actual_venue_stop,
            requested_size=qty,
            filled_size=qty,
            avg_price=actual_venue_stop,
            notional=qty * actual_venue_stop,
            fee=0.04,
            fee_coin="USDT",
            order_id="sim-stop",
            status="filled",
            position_side="short",
            requested_stop_loss=actual_venue_stop,
            stop_trigger_by="mark",
            stop_order_type="market",
            reason="venue_strategy_stop",
            strategy_order_id="sim-strat",
            triggered_at="2026-12-22T00:30:00+00:00",
        )
        assert (
            execute_live_plan._venue_stop_reconciliation_errors(
                [fill],
                expected_stops=stops,
                expected_short_qty={sym: qty},
                legacy_preset_stops=presets,
            )
            == []
        )


def test_zero_order_normalization_day_exact_stop_readback_and_mark_basis_margin() -> None:
    btc_spec = ContractSpec(
        symbol="BTCUSDT",
        quantity_multiplier=0.0001,
        min_order_qty=0.0001,
        min_order_usdt=5.0,
        price_multiplier=0.1,
        price_precision=1,
    )
    zec_spec = ContractSpec(
        symbol="ZECUSDT",
        quantity_multiplier=0.001,
        min_order_qty=0.001,
        min_order_usdt=5.0,
        price_multiplier=0.01,
        price_precision=2,
    )
    account = AccountState(
        equity=515.0,
        available_margin=380.0,
        positions={
            "bitcoin": PositionState(
                asset="bitcoin",
                symbol="BTCUSDT",
                side="short",
                size=0.0015,
                entry_price=44367.9,
                mark_price=44951.7,
                margin=35.44592617,
            ),
            "zcash": PositionState(
                asset="zcash",
                symbol="ZECUSDT",
                side="short",
                size=0.092,
                entry_price=684.13,
                mark_price=649.91,
                margin=31.10806664,
            ),
        },
    )
    # Public last_price differs from venue mark_price on a 0-order maintenance day:
    plan = build_execution_plan(
        account,
        {"bitcoin": -0.125, "zcash": -0.125},
        {"bitcoin": btc_spec, "zcash": zec_spec},
        {"bitcoin": 45200.0, "zcash": 655.0},
        leverage=4.0,
        long_buffer=0.50,
        short_buffer=0.50,
        short_stop_loss_pct=0.20,
        max_gross_exposure=1.75 * 515.0,
        max_margin_utilization=0.90,
        rebalance_to_target=False,
    )
    assert plan.orders == []

    client = _ConfigurableLiveClient(
        positions=[
            {
                "symbol": "BTCUSDT",
                "posSide": "short",
                "total": "0.0015",
                "avgPrice": "44367.9",
                "markPrice": "44951.7",
                "positionBalance": "35.44592617",
                "marginMode": "isolated",
                "leverage": "4",
                "liquidationPrice": "67791.7",
            },
            {
                "symbol": "ZECUSDT",
                "posSide": "short",
                "total": "0.092",
                "avgPrice": "684.13",
                "markPrice": "649.91",
                "positionBalance": "31.10806664",
                "marginMode": "isolated",
                "leverage": "4",
                "liquidationPrice": "1015.37",
            },
        ],
        strategy_orders=[
            {
                "orderId": "s-btc",
                "symbol": "BTCUSDT",
                "posSide": "short",
                "side": "buy",
                "qty": "0.0015",
                "stopLoss": "53237.2",
                "slTriggerBy": "mark",
                "slOrderType": "market",
                "status": "pending",
            },
            {
                "orderId": "s-zec",
                "symbol": "ZECUSDT",
                "posSide": "short",
                "side": "buy",
                "qty": "0.092",
                "stopLoss": "821.75",
                "slTriggerBy": "mark",
                "slOrderType": "market",
                "status": "pending",
            },
        ],
        symbol_configs=[
            {"symbol": "BTCUSDT", "marginMode": "isolated", "shortLeverage": "4", "longLeverage": "4"},
            {"symbol": "ZECUSDT", "marginMode": "isolated", "shortLeverage": "4", "longLeverage": "4"},
        ],
        equity=515.0,
        available=380.0,
        balance=380.0,
    )
    report = execute_plan(
        client,
        plan,
        signal_date="2026-12-18",
        leverage=4.0,
        margin_mode="isolated",
        require_isolated=True,
        known_protected_short_stops={"BTCUSDT": 53241.5, "ZECUSDT": 820.96},
        symbol_assets={"BTCUSDT": "bitcoin", "ZECUSDT": "zcash"},
        short_stop_loss_pct=0.20,
        contract_specs_by_symbol={"BTCUSDT": btc_spec, "ZECUSDT": zec_spec},
        hold_mode="hedge_mode",
        sleep=lambda _: None,
    )
    assert report.failures == []
    assert report.normalized_short_stops == {"BTCUSDT": 53241.5, "ZECUSDT": 820.96}
    assert repr(report.normalized_short_stops["ZECUSDT"]) == "820.96"
    # Exactly 1 set_margin call per leg (no Pass-1/Pass-2 last_price vs mark_price churn):
    margin_calls = [kw for n, kw in client.calls if n == "set_margin"]
    assert [c["symbol"] for c in margin_calls] == ["BTCUSDT", "ZECUSDT"]
    assert float(client.positions[0]["positionBalance"]) == pytest.approx(
        isolated_target_margin(
            qty=0.0015,
            mark_price=44951.7,
            entry_price=44367.9,
            margin_ratio=0.515,
            side="short",
        )
    )
    assert float(client.positions[1]["positionBalance"]) == pytest.approx(
        isolated_target_margin(
            qty=0.092,
            mark_price=649.91,
            entry_price=684.13,
            margin_ratio=0.515,
            side="short",
        )
    )
