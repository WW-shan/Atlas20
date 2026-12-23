"""Unit tests for Smart Maker-First execution, UTA v3 bug fixes, and Schema 1.0 handoff."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from atlas20.derivatives.account import parse_uta_order_fee
from atlas20.derivatives.bitget import BitgetAPIError
from atlas20.derivatives.execution import ContractSpec, ExecutionPlan, OrderIntent
from atlas20.derivatives.live_executor import (
    MARGIN_MODE_ISOLATED,
    MakerExecutionConfig,
    _fee_from_detail,
    _recover_fills_from_order_history,
    compute_passive_maker_price,
    execute_plan,
    execute_smart_maker_or_ioc,
    known_order_identities,
)
from atlas20.derivatives.quotes import ExecutionQuote
from scripts import audit_live_track, execute_live_plan
from scripts.live_execution_preparation import (
    build_capital_handoff_payload,
    publish_preparation,
)


def _xrp_spec() -> ContractSpec:
    return ContractSpec(
        symbol="XRPUSDT",
        min_order_qty=1.0,
        quantity_multiplier=1.0,
        min_order_usdt=5.0,
        quantity_precision=0,
        price_multiplier=0.0001,
        price_precision=4,
    )


def _quote(bid: float, ask: float, symbol: str = "XRPUSDT") -> ExecutionQuote:
    now = pd.Timestamp("2025-04-13T00:00:00Z")
    mid = 0.5 * (bid + ask)
    return ExecutionQuote(
        symbol=symbol,
        last_price=mid,
        mark_price=mid,
        bid_price=bid,
        ask_price=ask,
        bid_size=50_000.0,
        ask_size=50_000.0,
        observed_at=now,
        received_at=now,
    )


class _ScriptedMakerVenue:
    """Deterministic UTA v3 mock supporting post_only, cancel, IOC, and market."""

    def __init__(self) -> None:
        self.now = 100.0
        self.orders: dict[str, dict[str, Any]] = {}
        self.placed_bodies: list[dict[str, Any]] = []
        self.cancelled_ids: list[str] = []
        self._seq = 1521000000000000000
        self.on_place: Any = None
        self.on_poll: Any = None

    def clock(self) -> float:
        return datetime(2025, 4, 13, tzinfo=timezone.utc).timestamp() + self.now - 100.0

    def sleep(self, dt: float) -> None:
        self.now += max(0.0, float(dt))

    def account_assets(self) -> dict[str, Any]:
        return {
            "usdtEquity": "500.0",
            "usdtUnrealisedPnl": "0",
            "positionValue": "0",
            "assets": [{"coin": "USDT", "equity": "500.0", "balance": "500.0", "available": "500.0"}],
        }

    def account_info(self) -> dict[str, Any]:
        return {"userId": "u1", "permissions": ["uta_trade", "uta_mgt"], "permType": "read_and_write"}

    def current_positions(self) -> list[dict[str, Any]]:
        return []

    def hold_mode(self) -> str:
        return "hedge_mode"

    def account_settings(self) -> dict[str, Any]:
        return {
            "holdMode": "hedge_mode",
            "symbolConfigList": [
                {
                    "symbol": "XRPUSDT",
                    "marginMode": "isolated",
                    "leverage": "4",
                    "longLeverage": "4",
                    "shortLeverage": "4",
                }
            ],
        }

    def set_leverage(self, *_a: Any, **_k: Any) -> dict[str, Any]:
        return {}

    def set_margin(self, *_a: Any, **_k: Any) -> dict[str, Any]:
        return {}

    def unfilled_orders(self, **_k: Any) -> list[dict[str, Any]]:
        return []

    def unfilled_strategy_orders(self, **_k: Any) -> list[dict[str, Any]]:
        return []

    def modify_strategy_order(self, **_k: Any) -> dict[str, Any]:
        return {}

    def cancel_strategy_order(self, **_k: Any) -> dict[str, Any]:
        return {}

    def place_order(self, **kwargs: Any) -> dict[str, Any]:
        self._seq += 1
        oid = str(self._seq)
        coid = str(kwargs.get("client_oid") or "")
        record = self.on_place(oid, kwargs, len(self.placed_bodies))
        record.setdefault("orderId", oid)
        record.setdefault("clientOid", coid)
        record.setdefault("symbol", str(kwargs["symbol"]).upper())
        record.setdefault("side", str(kwargs["side"]).lower())
        record.setdefault("posSide", str(kwargs.get("pos_side") or "long").lower())
        self.orders[oid] = record
        self.placed_bodies.append(dict(kwargs))
        return {"orderId": oid, "clientOid": coid}

    def order_info(self, *, order_id: str | None = None, client_oid: str | None = None) -> dict[str, Any]:
        if order_id and order_id in self.orders:
            rec = self.orders[order_id]
            if self.on_poll is not None:
                self.on_poll(rec, self.now)
            return dict(rec)
        if client_oid:
            for rec in self.orders.values():
                if rec.get("clientOid") == client_oid:
                    return dict(rec)
        return {}

    def cancel_order(self, *, order_id: str | None = None, **_k: Any) -> dict[str, Any]:
        assert order_id is not None
        self.cancelled_ids.append(order_id)
        rec = self.orders[order_id]
        if rec.get("orderStatus") not in {"filled", "cancelled"}:
            rec["orderStatus"] = "cancelled"
        return {"orderId": order_id}

    def order_history(self, **_k: Any) -> list[dict[str, Any]]:
        return [dict(v) for v in self.orders.values()]


# ---------------------------------------------------------------------------
# 1. Bug (a): UTA v3 Empty-String feeDetail on Zero-Fill Cancelled Limit Orders
# ---------------------------------------------------------------------------


def test_bug_a_zero_fill_empty_string_fee_detail_parses_cleanly_everywhere() -> None:
    uta_cancelled = {
        "orderId": "1520001",
        "orderStatus": "cancelled",
        "cumExecQty": "0",
        "avgPrice": "0",
        "cumExecValue": "0",
        "feeDetail": [{"fee": "", "feeCoin": ""}],
    }
    assert parse_uta_order_fee(uta_cancelled) == (0.0, "")
    assert _fee_from_detail(uta_cancelled) == (0.0, "")
    assert audit_live_track._fees(uta_cancelled) == 0.0

    # Also handle null fee / USDT coin on 0-fill cancelled order
    uta_null = {
        "cumExecQty": "0",
        "feeDetail": [{"fee": None, "feeCoin": "USDT"}],
    }
    assert parse_uta_order_fee(uta_null) == (0.0, "")

    # Filled order with empty-string feeDetail MUST still raise ValueError!
    uta_filled_missing_fee = {
        "cumExecQty": "7",
        "avgPrice": "0.75",
        "feeDetail": [{"fee": "", "feeCoin": ""}],
    }
    with pytest.raises(ValueError, match="feeDetail row 0 fee is missing|no fee evidence"):
        parse_uta_order_fee(uta_filled_missing_fee)
    with pytest.raises(ValueError, match="feeDetail row 0 fee is missing|no fee evidence"):
        audit_live_track._fees(uta_filled_missing_fee)


# ---------------------------------------------------------------------------
# 2. Passive BBO Pricing, FIFO Queue Preservation, & Immediate 2.0 bps Maker Fill
# ---------------------------------------------------------------------------


def test_passive_maker_pricing_and_fifo_queue_preservation() -> None:
    spec = _xrp_spec()
    # 1-tick spread (0.7499 / 0.7500): joins BBO without crossing
    assert compute_passive_maker_price("buy", 0.7499, 0.7500, spec) == pytest.approx(0.7499)
    assert compute_passive_maker_price("sell", 0.7499, 0.7500, spec) == pytest.approx(0.7500)

    # 3-tick spread (0.7497 / 0.7500): steps 1 tick inside spread for #1 FIFO priority
    assert compute_passive_maker_price("buy", 0.7497, 0.7500, spec) == pytest.approx(0.7498)
    assert compute_passive_maker_price("sell", 0.7497, 0.7500, spec) == pytest.approx(0.7499)

    # Resting order stays uncancelled across 6s slice when BBO is unchanged, then fills at t=109s (9s in)
    venue = _ScriptedMakerVenue()

    def _on_place(oid: str, body: dict[str, Any], _idx: int) -> dict[str, Any]:
        assert body["order_type"] == "limit"
        assert body["time_in_force"] == "post_only"
        assert body["price"] == pytest.approx(0.7499)
        return {
            "orderId": oid,
            "orderStatus": "live",
            "qty": "10",
            "cumExecQty": "0",
            "avgPrice": "0",
            "cumExecValue": "0",
            "feeDetail": [{"fee": "", "feeCoin": ""}],
        }

    def _on_poll(rec: dict[str, Any], now: float) -> None:
        if now >= 109.0:
            rec.update(
                {
                    "orderStatus": "filled",
                    "cumExecQty": "10",
                    "avgPrice": "0.7499",
                    "cumExecValue": "7.499",
                    "feeDetail": [{"fee": "0.0014998", "feeCoin": "USDT"}],
                }
            )

    venue.on_place = _on_place
    venue.on_poll = _on_poll

    intent = OrderIntent(
        asset="ripple",
        symbol="XRPUSDT",
        action="OPEN",
        side="buy",
        size=10.0,
        price=0.7500,
        notional=7.50,
        reduce_only=False,
        reason="rebalance",
        pos_side="long",
    )
    outcome = execute_smart_maker_or_ioc(
        venue,
        intent,
        pos_side="long",
        hedging=True,
        margin_mode=MARGIN_MODE_ISOLATED,
        require_isolated=True,
        isolated_ok=True,
        spec=spec,
        initial_quote=_quote(0.7499, 0.7500),
        quote_fetcher=lambda _sym: _quote(0.7499, 0.7500),
        maker_config=MakerExecutionConfig(
            mode="maker_first",
            chase_seconds=30.0,
            poll_seconds=6.0,
            max_reprices=4,
        ),
        ioc_collar_bps=15.0,
        sleep=venue.sleep,
        clock=venue.clock,
        prefix="a20testfifo",
    )
    assert not outcome.failures
    assert len(venue.placed_bodies) == 1
    assert venue.cancelled_ids == []  # FIFO queue preserved across 6s boundary!
    assert outcome.fill is not None
    assert outcome.fill.status == "filled"
    assert outcome.fill.filled_size == pytest.approx(10.0)
    assert outcome.fill.maker_filled_qty == pytest.approx(10.0)
    assert outcome.fill.taker_filled_qty == pytest.approx(0.0)
    assert outcome.fill.fee == pytest.approx(0.0014998)  # 2.0 bps Maker fee!


# ---------------------------------------------------------------------------
# 3. Multi-Reprice Partial Maker Fill + IOC Collar Sweep + Conservation Audit
# ---------------------------------------------------------------------------


def test_multi_reprice_partial_maker_plus_ioc_sweep_and_audit_reconciliation() -> None:
    spec = _xrp_spec()
    venue = _ScriptedMakerVenue()
    quotes_seq = [
        _quote(0.7501, 0.7502),  # slice 1 check -> BBO moved up +2.7 bps (<25 bps) -> reprice!
        _quote(0.7525, 0.7526),  # slice 2 check -> adverse move +34.7 bps (>=25 bps) -> abort to IOC!
        _quote(0.7525, 0.7526),  # IOC collar quote refresh
    ]

    def _next_quote(_sym: str) -> ExecutionQuote:
        return quotes_seq.pop(0) if quotes_seq else _quote(0.7525, 0.7526)

    def _on_place(oid: str, body: dict[str, Any], idx: int) -> dict[str, Any]:
        if idx == 0:
            # 1st post_only (20 XRP @ 0.7499): partially fills 8 XRP before cancel
            assert body["time_in_force"] == "post_only"
            assert body["qty"] == pytest.approx(20.0)
            assert body["price"] == pytest.approx(0.7499)
            return {
                "orderId": oid,
                "orderStatus": "partially_filled",
                "qty": "20",
                "cumExecQty": "8",
                "avgPrice": "0.7499",
                "cumExecValue": "5.9992",
                "feeDetail": [{"fee": "0.00119984", "feeCoin": "USDT"}],
            }
        if idx == 1:
            # 2nd post_only after reprice (12 XRP @ 0.7501): 0 fill before adverse-drift cancel
            assert body["time_in_force"] == "post_only"
            assert body["qty"] == pytest.approx(12.0)
            assert body["price"] == pytest.approx(0.7501)
            return {
                "orderId": oid,
                "orderStatus": "live",
                "qty": "12",
                "cumExecQty": "0",
                "avgPrice": "0",
                "cumExecValue": "0",
                "feeDetail": [{"fee": "", "feeCoin": ""}],
            }
        # 3rd leg: ±15 bps IOC collar sweeps remaining 12 XRP @ 0.7526
        assert body["time_in_force"] == "ioc"
        assert body["qty"] == pytest.approx(12.0)
        assert body["price"] == pytest.approx(spec.round_up_price(0.7526 * 1.0015))
        return {
            "orderId": oid,
            "orderStatus": "filled",
            "qty": "12",
            "cumExecQty": "12",
            "avgPrice": "0.7526",
            "cumExecValue": "9.0312",
            "feeDetail": [{"fee": "0.00541872", "feeCoin": "USDT"}],
        }

    venue.on_place = _on_place
    plan = ExecutionPlan(
        equity=500.0,
        leverage=4.0,
        target_margin_ratio=0.515,
        orders=[
            OrderIntent(
                asset="ripple",
                symbol="XRPUSDT",
                action="OPEN",
                side="buy",
                size=20.0,
                price=0.7500,
                notional=15.0,
                reduce_only=False,
                reason="rebalance",
                pos_side="long",
            )
        ],
        margin_intents=[],
        warnings=[],
        target_notional={"ripple": 15.0},
        expected_gross_notional=15.0,
        expected_margin=7.725,
        signed_target_notional={"ripple": 15.0},
    )

    report = execute_plan(
        venue,
        plan,
        signal_date="2026-12-22",
        leverage=4.0,
        margin_mode="isolated",
        require_isolated=True,
        symbol_assets={"XRPUSDT": "ripple"},
        contract_specs_by_symbol={"XRPUSDT": spec},
        quotes_by_symbol={"XRPUSDT": _quote(0.7499, 0.7500)},
        marketable_limit_collar_bps=15.0,
        maker_config=MakerExecutionConfig(
            mode="maker_first",
            chase_seconds=30.0,
            poll_seconds=6.0,
            max_reprices=4,
            adverse_drift_bps=25.0,
        ),
        quote_fetcher=_next_quote,
        hold_mode="hedge_mode",
        sleep=venue.sleep,
        clock=venue.clock,
        client_oid_prefix="a20multitest0000000000",
    )

    assert not report.failures
    # Bug (c) proof: _recover_fills_from_order_history ran inside execute_plan and did NOT double-count!
    assert len(report.fills) == 1
    fill = report.fills[0]
    assert fill.filled_size == pytest.approx(20.0)
    assert fill.maker_filled_qty == pytest.approx(8.0)
    assert fill.taker_filled_qty == pytest.approx(12.0)
    expected_avg = (8.0 * 0.7499 + 12.0 * 0.7526) / 20.0
    expected_fee = 0.00119984 + 0.00541872
    assert fill.avg_price == pytest.approx(expected_avg)
    assert fill.fee == pytest.approx(expected_fee)
    assert len(fill.child_order_ids) == 2
    assert len(fill.child_fills) == 2

    # Build journal DataFrame and verify audit_live_track reconciliation + unjournaled check!
    entry = execute_live_plan._journal_entry(
        report,
        signal_date="2026-12-22",
        run_at=datetime(2026, 12, 22, 1, 5, 10, tzinfo=timezone.utc),
        prev_equity=500.0,
        capital_flow=0.0,
        warnings=[],
    )
    journal_df = pd.DataFrame([entry.as_row()])

    oids, coids = known_order_identities(journal_df)
    assert set(fill.child_order_ids).issubset(oids)
    assert set(fill.child_client_oids).issubset(coids)

    history = venue.order_history()
    assert (
        audit_live_track._unjournaled_order_ids(
            history, journal_df, tracked_symbols={"XRPUSDT"}
        )
        == []
    )

    by_id = {str(r["orderId"]): r for r in history}
    trade_row = json.loads(journal_df.iloc[0]["trades"])[0]
    missing, mismatches, conservation = audit_live_track._venue_order_reconciliation(
        trade_row,
        by_id,
        specs_by_symbol={"XRPUSDT": spec},
        flag_missing_recent=True,
    )
    assert missing == []
    assert mismatches == []
    assert conservation == []

    # Corrupting parent qty breaks conservation check deterministically
    tampered = {**trade_row, "qty": 21.0}
    _, _, bad_cons = audit_live_track._venue_order_reconciliation(
        tampered,
        by_id,
        specs_by_symbol={"XRPUSDT": spec},
        flag_missing_recent=True,
    )
    assert len(bad_cons) == 1
    assert "子单数量和" in bad_cons[0]


# ---------------------------------------------------------------------------
# 4. Bug (b): Sub-$5 Partial Maker Remainder Handling (>0.5*min_qty vs <=0.5*min_qty)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("maker_filled", "expected_final", "expect_ioc_leg", "expected_reason"),
    [
        # min_qty = 7 XRP (~$5.25). Order = 20 XRP.
        # Case A: Maker fills 15 XRP -> rem = 5 XRP (> 3.5 XRP): min_qty=7 improves gap (|22-20|=2 < 5)!
        (15.0, 22.0, True, "maker_sub_min_min_lot_swept"),
        # Case B: Maker fills 18 XRP -> rem = 2 XRP (<= 3.5 XRP): min_qty=7 worsens gap (|25-20|=5 > 2)!
        (18.0, 18.0, False, "maker_sub_min_dust_skipped"),
    ],
)
def test_bug_b_sub_5usd_partial_maker_remainder_matches_audit_tolerance(
    maker_filled: float,
    expected_final: float,
    expect_ioc_leg: bool,
    expected_reason: str,
) -> None:
    spec = _xrp_spec()
    venue = _ScriptedMakerVenue()

    def _on_place(oid: str, body: dict[str, Any], idx: int) -> dict[str, Any]:
        if idx == 0:
            return {
                "orderId": oid,
                "orderStatus": "partially_filled",
                "qty": "20",
                "cumExecQty": f"{maker_filled:g}",
                "avgPrice": "0.7500",
                "cumExecValue": f"{maker_filled * 0.75:.6f}",
                "feeDetail": [{"fee": f"{maker_filled * 0.75 * 0.0002:.8f}", "feeCoin": "USDT"}],
            }
        # IOC min-lot sweep (7 XRP)
        assert body["qty"] == pytest.approx(7.0)
        return {
            "orderId": oid,
            "orderStatus": "filled",
            "qty": "7",
            "cumExecQty": "7",
            "avgPrice": "0.7501",
            "cumExecValue": "5.2507",
            "feeDetail": [{"fee": "0.00315042", "feeCoin": "USDT"}],
        }

    venue.on_place = _on_place
    outcome = execute_smart_maker_or_ioc(
        venue,
        OrderIntent(
            asset="ripple",
            symbol="XRPUSDT",
            action="OPEN",
            side="buy",
            size=20.0,
            price=0.7500,
            notional=15.0,
            reduce_only=False,
            reason="rebalance",
            pos_side="long",
        ),
        pos_side="long",
        hedging=True,
        margin_mode=MARGIN_MODE_ISOLATED,
        require_isolated=True,
        isolated_ok=True,
        spec=spec,
        initial_quote=_quote(0.7500, 0.7501),
        quote_fetcher=lambda _sym: _quote(0.7525, 0.7526),  # triggers immediate exit after slice 1
        maker_config=MakerExecutionConfig(
            mode="maker_first",
            chase_seconds=6.0,
            poll_seconds=6.0,
            max_reprices=0,
        ),
        ioc_collar_bps=15.0,
        sleep=venue.sleep,
        clock=venue.clock,
        prefix="a20submin",
    )

    assert not outcome.failures
    assert outcome.fill is not None
    assert outcome.fill.status == "filled"
    assert outcome.fill.filled_size == pytest.approx(expected_final)
    assert outcome.fill.reason == expected_reason
    assert len(venue.placed_bodies) == (2 if expect_ioc_leg else 1)

    # Prove audit_live_track._event_quantity_issues reports ZERO drift for the resulting position!
    audit_issues = audit_live_track._event_quantity_issues(
        target_quantities={"XRPUSDT": 20.0},
        target_weights={"ripple": 0.03},
        symbol_assets={"XRPUSDT": "ripple"},
        positions=[{"symbol": "XRPUSDT", "posSide": "long", "total": f"{expected_final:g}"}],
        specs_by_symbol={"XRPUSDT": spec},
        event_prices={"ripple": 0.7500},
        stopped_symbols={},
    )
    assert audit_issues == []


# ---------------------------------------------------------------------------
# 5. Bug (c) Crash Recovery & IOC -> Market Final Fallback
# ---------------------------------------------------------------------------


def test_ioc_cancelled_falls_back_to_market_and_crash_recovery_skips_children() -> None:
    spec = _xrp_spec()
    venue = _ScriptedMakerVenue()

    def _on_place(oid: str, body: dict[str, Any], idx: int) -> dict[str, Any]:
        if idx == 0:
            assert body["time_in_force"] == "post_only"
            return {
                "orderId": oid,
                "orderStatus": "cancelled",
                "qty": "10",
                "cumExecQty": "0",
                "avgPrice": "0",
                "cumExecValue": "0",
                "feeDetail": [{"fee": "", "feeCoin": ""}],
            }
        if idx == 1:
            assert body["time_in_force"] == "ioc"
            return {
                "orderId": oid,
                "orderStatus": "cancelled",
                "qty": "10",
                "cumExecQty": "4",
                "avgPrice": "0.7505",
                "cumExecValue": "3.002",
                "feeDetail": [{"fee": "0.0018012", "feeCoin": "USDT"}],
            }
        # Market fallback sweeps min_qty=7 (since rem=6 > 3.5 improves gap: |11-10|=1 < |4-10|=6)!
        assert body["order_type"] == "market"
        assert body["qty"] == pytest.approx(7.0)
        return {
            "orderId": oid,
            "orderStatus": "filled",
            "qty": "7",
            "cumExecQty": "7",
            "avgPrice": "0.7510",
            "cumExecValue": "5.257",
            "feeDetail": [{"fee": "0.0031542", "feeCoin": "USDT"}],
        }

    venue.on_place = _on_place
    outcome = execute_smart_maker_or_ioc(
        venue,
        OrderIntent(
            asset="ripple",
            symbol="XRPUSDT",
            action="OPEN",
            side="buy",
            size=10.0,
            price=0.7500,
            notional=7.5,
            reduce_only=False,
            reason="rebalance",
            pos_side="long",
        ),
        pos_side="long",
        hedging=True,
        margin_mode=MARGIN_MODE_ISOLATED,
        require_isolated=True,
        isolated_ok=True,
        spec=spec,
        initial_quote=_quote(0.7499, 0.7500),
        quote_fetcher=lambda _sym: _quote(0.7500, 0.7501),
        maker_config=MakerExecutionConfig(
            mode="maker_first",
            chase_seconds=6.0,
            poll_seconds=6.0,
            max_reprices=0,
        ),
        ioc_collar_bps=15.0,
        sleep=venue.sleep,
        clock=venue.clock,
        prefix="a20mktfb",
    )
    assert not outcome.failures
    assert outcome.fill is not None
    assert outcome.fill.filled_size == pytest.approx(11.0)
    assert len(outcome.fill.child_order_ids) == 2

    from atlas20.derivatives.live_executor import ExecutionReport

    rep = ExecutionReport(signal_date="2026-12-22", fills=[outcome.fill])
    _recover_fills_from_order_history(
        venue,
        client_oid_prefix="a20mktfb",
        report=rep,
        positions=[],
        symbol_assets={"XRPUSDT": "ripple"},
    )
    assert len(rep.fills) == 1


# ---------------------------------------------------------------------------
# 6. Schema 1.0 capital_handoff.json Publication at 08:18 & 09:05
# ---------------------------------------------------------------------------


def test_capital_handoff_schema_1_0_published_at_0818_and_0905(tmp_path: Path) -> None:
    from tests.handoff_inputs import commit_execution
    from tests.live_receipt_inputs import candle_commitments

    sig_dir = tmp_path / "reports" / "l106_live_g125"
    live_dir = tmp_path / "reports" / "l106_live_g125_live"
    sig_dir.mkdir(parents=True)
    live_dir.mkdir()

    # 1) A cash target alone must not release funds before an account check.
    targets_csv = sig_dir / "oos_targets.csv"
    targets_csv.write_text(
        "signal_date,execution_hint,asset,side,target_weight,target_notional_per_1k,change_weight,change_notional_per_1k,action\n"
        "2026-11-10 00:00:00+00:00,2026-11-11 01:05:00+00:00,monero,flat,0.0,0.0,-0.013,-13.0,CLOSE\n",
        encoding="utf-8",
    )
    t_sha = hashlib.sha256(targets_csv.read_bytes()).hexdigest()
    manifest_json = sig_dir / "manifest.json"
    manifest_json.write_text(
        json.dumps(
            {
                "tracked_spec": "PR2026-12-L106-PURELONG-SMOOTH-G125-M090",
                "signal_end_date": "2026-12-21",
                **candle_commitments(tmp_path),
                "index_end_date": "2026-12-21",
                "data_audit_passed": True,
                "targets_sha256": t_sha,
                "data_fingerprint": "sha256:" + "a" * 64,
            }
        ),
        encoding="utf-8",
    )
    prepared_path = live_dir / "prepared.json"
    publish_preparation(
        receipt_path=prepared_path,
        targets_file=targets_csv,
        manifest_file=manifest_json,
        track="l106-purelong-g125-m090",
        spec="PR2026-12-L106-PURELONG-SMOOTH-G125-M090",
        prepared_at="2026-12-22T00:18:05+00:00",
    )
    handoff_path = live_dir / "capital_handoff.json"
    assert handoff_path.is_file()
    h1 = json.loads(handoff_path.read_text(encoding="utf-8"))
    assert h1["schema_version"] == "1.0"
    assert h1["active_track"] == "l106-purelong-g125-m090"
    assert h1["venue"] == "bitget_uta_v3"
    assert h1["regime_state"] == "WARMUP_DRAIN"
    assert h1["target_gross_exposure"] == pytest.approx(0.0)
    assert h1["required_margin_fraction"] == pytest.approx(0.0)
    assert h1["safety_reserve_fraction"] == pytest.approx(0.0)
    assert h1["idle_allocatable_fraction"] == h1["idle_allocatable_usdt"] == 0
    assert h1["prepared_manifest_ok"] is True
    assert h1["next_prepare_utc"] == "00:18:00Z"
    assert h1["next_execute_utc"] == "01:05:00Z"
    assert h1["btc_distance_to_wakeup_pct"] is None

    # 2) Positive trend target at 08:18 before 09:05 execution -> PRE_OPEN_RECLAIM_WARNING!
    targets_csv.write_text(
        "signal_date,execution_hint,asset,side,target_weight,target_notional_per_1k,change_weight,change_notional_per_1k,action\n"
        "2026-12-21 00:00:00+00:00,2026-12-22 01:05:00+00:00,bitcoin,long,1.0,1000.0,1.0,1000.0,OPEN\n",
        encoding="utf-8",
    )
    t_sha2 = hashlib.sha256(targets_csv.read_bytes()).hexdigest()
    manifest_json.write_text(
        json.dumps(
            {
                "tracked_spec": "PR2026-12-L106-PURELONG-SMOOTH-G125-M090",
                "signal_end_date": "2026-12-21",
                **candle_commitments(tmp_path),
                "index_end_date": "2026-12-21",
                "data_audit_passed": True,
                "targets_sha256": t_sha2,
                "data_fingerprint": "sha256:" + "a" * 64,
            }
        ),
        encoding="utf-8",
    )
    publish_preparation(
        receipt_path=prepared_path,
        targets_file=targets_csv,
        manifest_file=manifest_json,
        track="l106-purelong-g125-m090",
        spec="PR2026-12-L106-PURELONG-SMOOTH-G125-M090",
        prepared_at="2026-12-22T00:18:10+00:00",
    )
    h2 = json.loads(handoff_path.read_text(encoding="utf-8"))
    assert h2["regime_state"] == "PRE_OPEN_RECLAIM_WARNING"
    assert h2["target_gross_exposure"] == pytest.approx(1.0)
    assert h2["required_margin_fraction"] == pytest.approx(0.515)
    assert h2["safety_reserve_fraction"] == pytest.approx(0.10)
    assert h2["idle_allocatable_fraction"] == h2["idle_allocatable_usdt"] == 0
    assert h2["incremental_reclaim_fraction"] == pytest.approx(0.515)

    # 3) After the executor commits the new run, the active budget is available.
    commit_execution(tmp_path, event="2026-12-21", ran_at="2026-12-22T01:05:10Z", quantities={"BTCUSDT": .01})
    h3 = build_capital_handoff_payload(
        live_dir=live_dir,
        track="l106-purelong-g125-m090",
        spec="PR2026-12-L106-PURELONG-SMOOTH-G125-M090",
        as_of_utc="2026-12-22T01:05:12+00:00",
        targets_file=targets_csv,
        manifest_file=manifest_json,
        prepared_receipt_path=prepared_path,
        active_latest_doc={
            "spec": "PR2026-12-L106-PURELONG-SMOOTH-G125-M090",
            "status": "ok",
            "mode": "execution",
            "signal_date": "2026-12-21",
            "execution_hint": "2026-12-22 01:05:00+00:00",
            "run_at_utc": "2026-12-22 01:05:01+00:00",
            "report": {
                "signal_date": "2026-12-21",
                "failures": [],
                "equity_after": 520.0,
                "available_after": 252.2,
                "positions_after": [
                    {
                        "symbol": "BTCUSDT",
                        "asset": "bitcoin",
                        "posSide": "long",
                        "total": "0.01",
                        "markPrice": "52000.0",
                        "avgPrice": "52000.0",
                        "marginMode": "isolated",
                        "positionBalance": "267.8",
                    }
                ],
            },
        },
    )
    assert h3["regime_state"] == "ACTIVE_TREND"
    assert h3["account_equity_usdt"] == pytest.approx(520.0)
    assert h3["idle_allocatable_usdt"] == pytest.approx(520.0 * 0.385)


def _maker_run(
    venue: _ScriptedMakerVenue,
    *,
    quote_fetcher: Any = lambda _sym: _quote(0.7501, 0.7502),
    intent: OrderIntent | None = None,
    mode: str = "maker_first",
) -> Any:
    return execute_smart_maker_or_ioc(
        venue,
        intent or OrderIntent("ripple", "XRPUSDT", "OPEN", "buy", 20, 0.75, 15, False, "rebalance"),
        pos_side="long",
        hedging=True,
        margin_mode=MARGIN_MODE_ISOLATED,
        require_isolated=True,
        isolated_ok=True,
        spec=_xrp_spec(),
        initial_quote=_quote(0.7499, 0.7500),
        quote_fetcher=quote_fetcher,
        maker_config=MakerExecutionConfig(mode=mode, poll_seconds=1),
        ioc_collar_bps=15.0,
        sleep=venue.sleep,
        clock=venue.clock,
    )


def _partial_xrp() -> dict[str, Any]:
    return {
        "orderStatus": "partially_filled", "qty": "20", "cumExecQty": "8",
        "avgPrice": "0.7499", "cumExecValue": "5.9992",
        "feeDetail": [{"fee": "0.00119984", "feeCoin": "USDT"}],
    }


def _capped_xrp(**overrides: Any) -> ContractSpec:
    return ContractSpec.from_bitget_instrument({
        "symbol": "XRPUSDT", "minOrderQty": "1", "quantityMultiplier": "1",
        "minOrderAmount": "5", "quantityPrecision": "0", "priceMultiplier": "0.0001",
        "pricePrecision": "4", "maxMarketOrderQty": 12, "maxOrderQty": 10,
        **overrides,
    })


def _xrp_fill(body: dict[str, Any], filled: float | None = None) -> dict[str, Any]:
    qty = body["qty"] if filled is None else filled
    return {
        "orderStatus": "filled" if qty == body["qty"] else "cancelled",
        "qty": str(body["qty"]), "cumExecQty": str(qty), "avgPrice": "0.75",
        "cumExecValue": str(0.75 * qty), "feeDetail": [{"fee": str(-0.0003 * qty), "feeCoin": "USDT"}],
    }


@pytest.mark.parametrize("amount", [11, 22])
def test_passive_child_below_minimum_uses_eligible_ioc_instead(amount: int) -> None:
    # 11 * mid = 5.00005 but 11 * bid = 4.9995. The lower price fails
    # both for an ordinary parent and for children of an otherwise valid split.
    venue = _ScriptedMakerVenue()
    venue.on_place = lambda oid, body, index: _xrp_fill(body)
    quote = _quote(0.4545, 0.4546)
    outcome = execute_smart_maker_or_ioc(
        venue, OrderIntent("ripple", "XRPUSDT", "OPEN", "buy", amount, quote.mid_price,
                           amount * quote.mid_price, False, "rebalance"),
        pos_side="long", hedging=True, margin_mode=MARGIN_MODE_ISOLATED,
        require_isolated=True, isolated_ok=True, spec=_capped_xrp(maxOrderQty=11),
        initial_quote=quote, quote_fetcher=lambda _: quote,
        maker_config=MakerExecutionConfig(mode="maker_first"), ioc_collar_bps=15,
        sleep=venue.sleep, clock=venue.clock,
    )
    assert not outcome.failures, outcome.failures
    assert outcome.fill and outcome.fill.filled_size == amount
    assert all(b["time_in_force"] == "ioc" and b["price"] * b["qty"] >= 5
               for b in venue.placed_bodies)


def test_reduce_collar_near_minimum_stays_marketable_without_invalid_limit() -> None:
    venue = _ScriptedMakerVenue()
    venue.on_place = lambda oid, body, index: _xrp_fill(body)
    quote = _quote(0.5, 0.5001)
    outcome = execute_smart_maker_or_ioc(
        venue, OrderIntent("ripple", "XRPUSDT", "REDUCE", "sell", 10, 0.5, 5, True, "rebalance"),
        pos_side="long", hedging=True, margin_mode=MARGIN_MODE_ISOLATED,
        require_isolated=True, isolated_ok=True, spec=_xrp_spec(), initial_leg_qty=20,
        initial_quote=quote, quote_fetcher=lambda _: quote,
        maker_config=MakerExecutionConfig(mode="ioc_collar"), ioc_collar_bps=15,
        sleep=venue.sleep, clock=venue.clock,
    )
    assert not outcome.failures
    assert len(venue.placed_bodies) == 1
    assert venue.placed_bodies[0]["price"] == 0.5


@pytest.mark.parametrize("mode", ["maker_first", "ioc_collar", "market"])
@pytest.mark.parametrize("failure", ["minimum", "timeout", "no_id", "other_id", "wrong_ack"])
def test_another_cash_exit_requires_a_resolved_first_order(mode: str, failure: str) -> None:
    class _TwoLongs(_ScriptedMakerVenue):
        def place_order(self, **kwargs: Any) -> dict[str, Any]:
            if kwargs["symbol"] == "XRPUSDT":
                self.placed_bodies.append(kwargs)
                if failure == "timeout":
                    raise BitgetAPIError("request timed out after submission")
                if failure == "wrong_ack":
                    return {"orderId": "unrelated", "clientOid": "another-oid"}
                return {}
            return super().place_order(**kwargs)

        def order_info(self, *, order_id: str | None = None, client_oid: str | None = None) -> dict[str, Any]:
            if client_oid and failure == "other_id":
                return {"orderId": "unrelated", "clientOid": "another-oid"}
            return super().order_info(order_id=order_id, client_oid=client_oid)

        def cancel_order(self, *, order_id: str | None = None, **kwargs: Any) -> dict[str, Any]:
            if order_id == "unrelated":
                self.cancelled_ids.append(order_id)
                return {}
            return super().cancel_order(order_id=order_id, **kwargs)

        def current_positions(self) -> list[dict[str, Any]]:
            return [
                {"symbol": s, "total": "20", "posSide": "long", "marginMode": "isolated",
                 "leverage": "4", "markPrice": "0.5", "avgPrice": "0.5", "positionBalance": "5.15"}
                for s in ("XRPUSDT", "TRXUSDT") if not any(b["symbol"] == s for b in self.placed_bodies)
            ]

    venue = _TwoLongs()
    venue.on_place = lambda oid, body, index: _xrp_fill(body)
    orders = [
        OrderIntent("ripple", "XRPUSDT", "REDUCE", "sell", 10, 0.5, 5, True, "rebalance"),
        OrderIntent("tron", "TRXUSDT", "CLOSE", "sell", 20, 0.5, 10, True, "rebalance"),
    ]
    plan = ExecutionPlan(
        equity=500, leverage=4, target_margin_ratio=0.515, orders=orders,
        margin_intents=[], warnings=[], target_notional={"ripple": 5},
        signed_target_notional={"ripple": 5}, expected_gross_notional=5, expected_margin=2.575,
    )
    bid = 0.49 if failure == "minimum" else 0.5
    quotes = {o.symbol: _quote(bid, bid + 0.0001, o.symbol) for o in orders}
    report = execute_plan(
        venue, plan, signal_date="2026-12-22", require_isolated=True, leverage=4, long_only=True,
        contract_specs_by_symbol={s: replace(_xrp_spec(), symbol=s) for s in quotes},
        quotes_by_symbol=quotes, quote_fetcher=quotes.get,
        marketable_limit_collar_bps=None if mode == "market" else 15,
        maker_config=MakerExecutionConfig(mode=mode), sleep=venue.sleep, clock=venue.clock,
    )
    assert not venue.cancelled_ids
    if failure == "minimum":
        assert [b["symbol"] for b in venue.placed_bodies] == ["TRXUSDT"]
        assert any(row["symbol"] == "XRPUSDT" and "minimum" in row["error"] for row in report.failures)
    else:
        assert [b["symbol"] for b in venue.placed_bodies] == ["XRPUSDT"]
        assert report.failures and not report.fills


@pytest.mark.parametrize("error, rejected", [
    ("request timed out placing post_only order", False),
    ("duplicate clientOid for post-only order", False),
    ("post_only order would match immediately", True),
])
def test_only_explicit_maker_rejection_permits_a_new_client_oid(error: str, rejected: bool) -> None:
    attempts = []

    def on_place(_oid: str, body: dict[str, Any], _index: int) -> dict[str, Any]:
        attempts.append(body["client_oid"])
        if len(attempts) == 1:
            raise BitgetAPIError(error)
        return _xrp_fill(body)

    venue = _ScriptedMakerVenue()
    venue.on_place = on_place
    outcome = _maker_run(venue)
    if rejected:
        assert len(set(attempts)) == 2 and not outcome.failures
        assert outcome.fill and outcome.fill.filled_size == 20
    else:
        assert len(attempts) == 1
        assert outcome.halt_all_orders and outcome.failures and not outcome.fill


@pytest.mark.parametrize("mode", ["maker_first", "ioc_collar", "market"])
def test_long_entry_rechecks_actual_book_when_last_trade_lags(mode: str) -> None:
    venue = _ScriptedMakerVenue()
    venue.on_place = lambda oid, body, index: _xrp_fill(body)
    # 620 marked USDT fits 1.25x of 500 with a small fee. Buying at today's
    # book instead of the last print immediately loses at least 12.33 USDT.
    quote = replace(_quote(1.0199, 1.02), last_price=1.0, mark_price=1.0)
    order = OrderIntent("ripple", "XRPUSDT", "OPEN", "buy", 620, 1, 620, False, "rebalance")
    plan = ExecutionPlan(
        equity=500, leverage=4, target_margin_ratio=0.515, orders=[order],
        margin_intents=[], warnings=[], target_notional={"ripple": 620},
        signed_target_notional={"ripple": 620}, expected_gross_notional=620,
        expected_margin=319.3, taker_fee_rate=0.002,
    )
    report = execute_plan(
        venue, plan, signal_date="2026-12-22", require_isolated=True, leverage=4, long_only=True,
        planned_position_quantities={}, max_gross_multiple=1.25, max_margin_utilization=0.90,
        contract_specs_by_symbol={"XRPUSDT": _xrp_spec()}, quotes_by_symbol={"XRPUSDT": quote},
        quote_fetcher=lambda _sym: quote, marketable_limit_collar_bps=None if mode == "market" else 15,
        maker_config=MakerExecutionConfig(mode=mode), sleep=venue.sleep, clock=venue.clock,
    )
    assert not venue.placed_bodies
    assert any("projected gross" in row["error"] for row in report.failures)


@pytest.mark.parametrize("action", ["OPEN", "INCREASE", "REDUCE", "CLOSE"])
@pytest.mark.parametrize("mode", ["maker_first", "ioc_collar", "market"])
def test_capped_l106_order_conserves_one_parent_across_all_routes(action: str, mode: str) -> None:
    reducing = action in {"REDUCE", "CLOSE"}
    amount = 41
    initial = {"OPEN": 0, "INCREASE": 8, "REDUCE": 50, "CLOSE": amount}[action]
    target = initial + (-amount if reducing else amount)

    class _Book(_ScriptedMakerVenue):
        def current_positions(self) -> list[dict[str, Any]]:
            done = sum(float(rec["cumExecQty"]) for rec in self.orders.values())
            qty = initial + (-done if reducing else done)
            return [{
                "symbol": "XRPUSDT", "posSide": "long", "total": str(qty), "leverage": "4",
                "marginMode": "isolated", "markPrice": "0.75", "avgPrice": "0.75",
                "positionBalance": str(qty * 0.75 * 0.515),
            }] if qty else []

    venue = _Book()
    venue.on_place = lambda oid, body, index: _xrp_fill(body)
    order = OrderIntent("ripple", "XRPUSDT", action, "sell" if reducing else "buy",
                        amount, 0.75, 0.75 * amount, reducing, "rebalance")
    weights = {"ripple": target * 0.75} if target else {}
    plan = ExecutionPlan(
        equity=500.0, leverage=4.0, target_margin_ratio=0.515, orders=[order],
        margin_intents=[], warnings=[], target_notional=weights, signed_target_notional=weights,
        expected_gross_notional=target * 0.75, expected_margin=target * 0.75 * 0.515,
    )
    report = execute_plan(
        venue, plan, signal_date="2026-12-22", require_isolated=True, leverage=4, long_only=True,
        planned_position_quantities={"XRPUSDT": initial} if initial else {},
        max_gross_multiple=1.25, max_margin_utilization=0.90,
        contract_specs_by_symbol={"XRPUSDT": _capped_xrp()},
        quotes_by_symbol={"XRPUSDT": _quote(0.7499, 0.7500)},
        quote_fetcher=lambda _sym: _quote(0.7499, 0.7500),
        marketable_limit_collar_bps=None if mode == "market" else 15,
        maker_config=MakerExecutionConfig(mode=mode) if mode != "market" else None,
        sleep=venue.sleep, clock=venue.clock,
    )
    assert not report.failures, report.failures
    assert sorted(b["qty"] for b in venue.placed_bodies) == [8, 8, 8, 8, 9]
    assert all(b["pos_side"] == "long" and b["side"] == order.side for b in venue.placed_bodies)
    assert len({b["client_oid"] for b in venue.placed_bodies}) == 5
    assert (venue.placed_bodies[0].get("time_in_force") or "market") == {
        "maker_first": "post_only", "ioc_collar": "ioc", "market": "market",
    }[mode]
    assert len(report.fills) == 1
    fill = report.fills[0]
    assert fill.execution_mode == mode
    assert fill.requested_size == fill.filled_size == amount
    assert fill.child_order_ids == tuple(venue.orders)
    assert fill.fee == pytest.approx(-0.0003 * amount)
    assert fill.notional == pytest.approx(0.75 * amount)


@pytest.mark.parametrize("amount", [11, 41])
def test_impossible_split_or_partial_market_stops_without_another_child(amount: int) -> None:
    venue = _ScriptedMakerVenue()
    venue.on_place = lambda oid, body, index: _xrp_fill(body, 3 if index >= 1 else None)
    outcome = execute_smart_maker_or_ioc(
        venue, OrderIntent("ripple", "XRPUSDT", "OPEN", "buy", amount, 0.75,
                           0.75 * amount, False, "rebalance"),
        pos_side="long", hedging=True, margin_mode=MARGIN_MODE_ISOLATED,
        require_isolated=True, isolated_ok=True, spec=_capped_xrp(),
        initial_quote=_quote(0.7499, 0.7500), quote_fetcher=lambda _: _quote(0.7499, 0.7500),
        maker_config=MakerExecutionConfig(mode="ioc_collar"), ioc_collar_bps=15,
        sleep=venue.sleep, clock=venue.clock,
    )
    assert outcome.failures
    if amount == 11:  # Two 5-USDT minimum orders require at least 14 XRP.
        assert not venue.placed_bodies and outcome.fill is None
    else:
        assert len(venue.placed_bodies) == 3 and venue.placed_bodies[-1]["order_type"] == "market"
        assert outcome.fill and outcome.fill.status == "partially_filled"
        assert outcome.fill.filled_size == 15
        assert outcome.fill.child_order_ids == tuple(venue.orders)


@pytest.mark.parametrize("repeat_id", [False, True])
def test_large_fractional_slices_preserve_every_lot_and_require_distinct_ids(repeat_id: bool) -> None:
    from atlas20.derivatives.live_journal import _trades

    class _Venue(_ScriptedMakerVenue):
        def place_order(self, **kwargs: Any) -> dict[str, Any]:
            if repeat_id and len(self.orders) == 1:
                self._seq -= 1  # Same venue ID, even though the new client ID is echoed correctly.
            return super().place_order(**kwargs)

    venue = _Venue()
    venue.on_place = lambda oid, body, index: _xrp_fill(body)
    qty = 30_768_673.0
    spec = _capped_xrp(quantityMultiplier="0.1", quantityPrecision=1,
                       maxOrderQty="1000000.09", maxMarketOrderQty="1000000.0")
    outcome = execute_smart_maker_or_ioc(
        venue, OrderIntent("ripple", "XRPUSDT", "OPEN", "buy", qty, 0.75,
                           0.75 * qty, False, "rebalance"),
        pos_side="long", hedging=True, margin_mode=MARGIN_MODE_ISOLATED,
        require_isolated=True, isolated_ok=True, spec=spec,
        initial_quote=_quote(0.7499, 0.7500), quote_fetcher=lambda _: _quote(0.7499, 0.7500),
        maker_config=MakerExecutionConfig(mode="maker_first"), ioc_collar_bps=15,
        sleep=venue.sleep, clock=venue.clock,
    )
    fill = outcome.fill
    assert fill is not None
    if repeat_id:
        assert outcome.halt_all_orders and "orderId" in outcome.failures[0]["error"]
        assert len(venue.placed_bodies) == 2 and len(fill.child_fills) == 1
    else:
        assert not outcome.failures and fill.filled_size == qty
        assert len(venue.placed_bodies) == 31
        assert [b["qty"] for b in venue.placed_bodies] == list(spec.order_slices(qty, 0.75))
        journal_trade = dict(fill.as_dict(), qty=qty)
        assert audit_live_track._venue_order_reconciliation(
            journal_trade, venue.orders, specs_by_symbol={spec.symbol: spec}, flag_missing_recent=True,
        ) == ([], [], [])
    # The receipt uses filled_size, while the daily journal uses qty.
    assert _trades({"trades": json.dumps([fill.as_dict()])}) == [fill.as_dict()]


def test_live_receipt_child_sums_accept_filled_size_and_reject_mismatches() -> None:
    from atlas20.derivatives.live_journal import _trades

    venue = _ScriptedMakerVenue()
    venue.on_place = lambda oid, body, index: _xrp_fill(body)
    receipt = _maker_run(venue).fill.as_dict()
    assert _trades({"trades": json.dumps([receipt])}) == [receipt]
    with pytest.raises(ValueError, match="child qty"):
        _trades({"trades": json.dumps([dict(receipt, filled_size=21)])})


def test_close_may_use_the_minimum_exception_only_for_the_final_residual() -> None:
    spec = _capped_xrp(maxOrderQty=10.9)
    assert spec.order_slices(11, 0.75, closing=True) == (10, 1)
    assert spec.order_slices(6, 0.75, closing=True) == (6,)
    with pytest.raises(ValueError, match="minimum"):
        spec.order_slices(11, 0.75)
    with pytest.raises(ValueError, match="minimum"):
        spec.order_slices(11, 0.1, closing=True)
    with pytest.raises(ValueError, match="too many"):
        spec.order_slices(10**14, 0.75)


def test_split_close_never_submits_another_sell_after_the_long_disappears() -> None:
    class _ClosedElsewhere(_ScriptedMakerVenue):
        def current_positions(self) -> list[dict[str, Any]]:
            if self.orders:
                return []
            return [{
                "symbol": "XRPUSDT", "posSide": "long", "total": "41", "leverage": "4",
                "marginMode": "isolated", "markPrice": "0.75", "avgPrice": "0.75",
                "positionBalance": str(41 * 0.75 * 0.515),
            }]

    venue = _ClosedElsewhere()
    venue.on_place = lambda oid, body, index: _xrp_fill(body)
    plan = ExecutionPlan(
        equity=500.0, leverage=4.0, target_margin_ratio=0.515,
        orders=[OrderIntent("ripple", "XRPUSDT", "CLOSE", "sell", 41, 0.75, 30.75, True, "cash")],
        margin_intents=[], warnings=[], target_notional={}, signed_target_notional={},
        expected_gross_notional=0, expected_margin=0,
    )
    report = execute_plan(
        venue, plan, signal_date="2026-12-22", require_isolated=True, leverage=4, long_only=True,
        planned_position_quantities={"XRPUSDT": 41},
        contract_specs_by_symbol={"XRPUSDT": _capped_xrp()},
        quotes_by_symbol={"XRPUSDT": _quote(0.7499, 0.7500)},
        marketable_limit_collar_bps=15, maker_config=MakerExecutionConfig(mode="maker_first"),
        sleep=venue.sleep, clock=venue.clock,
    )
    assert len(venue.placed_bodies) == 1
    assert report.failures and "position" in report.failures[0]["error"]
    assert len(report.fills) == 1 and report.fills[0].filled_size == 9


def test_reprice_failure_preserves_earlier_partial_maker_fill() -> None:
    venue = _ScriptedMakerVenue()

    def on_place(_oid: str, _body: dict[str, Any], index: int) -> dict[str, Any]:
        if index:
            raise BitgetAPIError("venue unavailable during reprice")
        return _partial_xrp()

    venue.on_place = on_place
    outcome = _maker_run(venue)
    assert outcome.failures and "unavailable" in outcome.failures[0]["error"]
    assert outcome.fill is not None
    assert outcome.fill.status == "partially_filled"
    assert outcome.fill.filled_size == 8
    assert outcome.fill.fee == pytest.approx(0.00119984)
    assert outcome.fill.child_order_ids == tuple(venue.cancelled_ids)


@pytest.mark.parametrize("bad_detail", [
    {"orderStatus": "filled"},
    {"orderStatus": "cancelled", "qty": "19"},
    {"orderStatus": "cancelled", "clientOid": "different-client-order"},
    {"orderStatus": "cancelled", "side": "sell"},
    {"orderStatus": "cancelled", "symbol": "SOLUSDT"},
    {"orderStatus": "cancelled", "cumExecQty": "21"},
    {"orderStatus": "cancelled", "orderId": "different-venue-order"},
])
def test_conflicting_order_detail_never_authorizes_a_second_child(bad_detail: dict[str, str]) -> None:
    venue = _ScriptedMakerVenue()
    venue.on_place = lambda *args: {**_partial_xrp(), **bad_detail}
    outcome = _maker_run(venue)
    assert outcome.failures and outcome.halt_all_orders
    assert len(venue.placed_bodies) == 1


@pytest.mark.parametrize("mode", ["maker_first", "ioc_collar"])
def test_cancel_readback_cannot_erase_an_observed_partial_fill(mode: str) -> None:
    class _RegressingVenue(_ScriptedMakerVenue):
        def cancel_order(self, *, order_id: str | None = None, **kwargs: Any) -> dict[str, Any]:
            response = super().cancel_order(order_id=order_id, **kwargs)
            assert order_id
            self.orders[order_id].update(cumExecQty="0", feeDetail=[])
            return response

    venue = _RegressingVenue()
    venue.on_place = lambda *args: _partial_xrp()
    outcome = _maker_run(venue, mode=mode)
    assert outcome.failures and outcome.halt_all_orders
    assert "cumExecQty decreased" in outcome.failures[0]["error"]
    assert len(venue.placed_bodies) == 1


def test_ioc_cannot_lose_partial_fill_between_polls_before_the_market_sweep() -> None:
    venue = _ScriptedMakerVenue()
    venue.on_place = lambda *args: _partial_xrp()

    def forget_fill(rec: dict[str, Any], now: float) -> None:
        if now > 100.0:
            rec.update(orderStatus="cancelled", cumExecQty="0", feeDetail=[])

    venue.on_poll = forget_fill
    outcome = _maker_run(venue, mode="ioc_collar")
    assert outcome.failures and outcome.halt_all_orders
    assert "cumExecQty decreased" in outcome.failures[0]["error"]
    assert len(venue.placed_bodies) == 1


def test_lost_quote_during_chase_cancels_the_resting_order_before_stopping() -> None:
    from atlas20.derivatives.quotes import QuoteError

    venue = _ScriptedMakerVenue()
    venue.on_place = lambda *args: _partial_xrp()

    def missing_quote(_symbol: str) -> None:
        raise QuoteError("ticker unavailable")

    outcome = _maker_run(venue, quote_fetcher=missing_quote)
    assert len(venue.placed_bodies) == len(venue.cancelled_ids) == 1
    assert outcome.failures
    assert outcome.fill is not None and outcome.fill.filled_size == 8


def test_order_info_us_spelling_canceled_is_terminal_without_waiting() -> None:
    venue = _ScriptedMakerVenue()
    venue.on_place = lambda *args: {"orderStatus": "canceled", "cumExecQty": "0"}
    outcome = _maker_run(venue)
    assert outcome.failures
    assert venue.now < 102.0


def test_stale_maker_snapshot_requires_a_refresh_before_opening() -> None:
    from dataclasses import replace

    venue = _ScriptedMakerVenue()
    venue.on_place = lambda *args: {"orderStatus": "cancelled", "cumExecQty": "0"}
    old = pd.Timestamp("2021-01-01T00:00:00Z")
    stale = replace(_quote(0.75, 0.7501), received_at=old, observed_at=old)
    outcome = execute_smart_maker_or_ioc(
        venue, OrderIntent("ripple", "XRPUSDT", "OPEN", "buy", 20, 0.75, 15, False, "rebalance"),
        pos_side="long", hedging=True, margin_mode=MARGIN_MODE_ISOLATED, require_isolated=True,
        isolated_ok=True, spec=_xrp_spec(), initial_quote=stale, quote_fetcher=lambda _sym: None,
        maker_config=MakerExecutionConfig(mode="maker_first"), ioc_collar_bps=15,
        sleep=venue.sleep, clock=venue.clock,
    )
    assert outcome.failures and not venue.placed_bodies


@pytest.mark.parametrize("stop_after", [1, 2])
def test_kill_switch_stops_active_maker_or_ioc_and_keeps_all_filled_children(stop_after: int) -> None:
    venue = _ScriptedMakerVenue()

    def on_place(_oid: str, body: dict[str, Any], index: int) -> dict[str, Any]:
        if not index:
            return _partial_xrp()
        assert body["time_in_force"] == "ioc" and index == 1
        return {**_partial_xrp(), "qty": "12", "orderStatus": "cancelled"}

    venue.on_place = on_place
    order = OrderIntent("ripple", "XRPUSDT", "OPEN", "buy", 20, 0.75, 15, False, "rebalance")
    plan = ExecutionPlan(
        equity=500.0, leverage=4.0, target_margin_ratio=0.515, orders=[order],
        margin_intents=[], warnings=[], target_notional={"ripple": 15.0},
        expected_gross_notional=15.0, expected_margin=7.725,
        signed_target_notional={"ripple": 15.0},
    )
    report = execute_plan(
        venue, plan, signal_date="2026-12-22", require_isolated=True, leverage=4,
        contract_specs_by_symbol={"XRPUSDT": _xrp_spec()},
        quotes_by_symbol={"XRPUSDT": _quote(0.7499, 0.7500)},
        quote_fetcher=lambda _sym: _quote(0.7525, 0.7526), marketable_limit_collar_bps=15,
        maker_config=MakerExecutionConfig(mode="maker_first"),
        kill_switch=lambda: len(venue.placed_bodies) >= stop_after,
        sleep=venue.sleep, clock=venue.clock,
    )
    assert any("kill switch" in failure["error"] for failure in report.failures)
    assert len(venue.placed_bodies) == stop_after and len(venue.cancelled_ids) == 1
    if stop_after == 1:
        assert venue.now < 101  # Cancel promptly, without waiting out the full chase.
    assert len(report.fills) == 1
    fill = report.fills[0]
    assert fill.status == "partially_filled" and fill.filled_size == 8 * stop_after
    assert fill.child_order_ids == tuple(venue.orders)
    assert fill.maker_filled_qty == 8 and fill.taker_filled_qty == 8 * (stop_after - 1)
    assert report.fee_total == pytest.approx(0.00119984 * stop_after)
    assert report.bought_notional == pytest.approx(5.9992 * stop_after)


def test_partial_fill_does_not_round_above_the_planned_portfolio_cap() -> None:
    from atlas20.derivatives.execution import AccountState, build_execution_plan

    plan = build_execution_plan(
        AccountState(12, 12), {"ripple": 1.25}, {"ripple": _xrp_spec()}, {"ripple": 0.75},
        leverage=4, max_gross_exposure=15, max_margin_utilization=0.90,
    )
    venue = _ScriptedMakerVenue()
    venue.on_place = lambda *args: {
        **_partial_xrp(), "cumExecQty": "15", "avgPrice": "0.75", "cumExecValue": "11.25",
    }
    outcome = _maker_run(venue, intent=plan.orders[0], quote_fetcher=lambda _: _quote(0.7525, 0.7526))
    assert len(venue.placed_bodies) == 1
    assert outcome.fill and outcome.fill.filled_size == 15
    assert outcome.fill.reason == "maker_sub_min_risk_cap"


@pytest.mark.parametrize("snapshot", ["stale", "equity_loss", "safe"])
def test_partial_maker_rechecks_the_live_margin_budget_before_the_next_child(snapshot: str) -> None:
    from atlas20.derivatives.execution import AccountState, build_execution_plan

    class _PartialBook(_ScriptedMakerVenue):
        def account_assets(self) -> dict[str, Any]:
            equity = 7 if self.orders and snapshot == "equity_loss" else 12
            return {**super().account_assets(), "usdtEquity": str(equity)}

        def current_positions(self) -> list[dict[str, Any]]:
            if not self.orders or snapshot == "stale":
                return []
            qty = sum(float(rec["cumExecQty"]) for rec in self.orders.values())
            return [{
                "symbol": "XRPUSDT", "posSide": "long", "total": str(qty), "leverage": "4",
                "marginMode": "isolated", "markPrice": "0.75", "avgPrice": "0.75",
                "positionBalance": str(qty * 0.75 * 0.515),
            }]

    venue = _PartialBook()
    plan = build_execution_plan(
        AccountState(12, 12), {"ripple": 1.25}, {"ripple": _xrp_spec()}, {"ripple": 0.75},
        leverage=4, max_gross_exposure=15, max_margin_utilization=0.90,
    )
    venue.on_place = lambda oid, body, index: (
        _partial_xrp() if not index else {
            **_partial_xrp(), "orderStatus": "filled", "qty": "12", "cumExecQty": "12",
            "avgPrice": "0.75", "cumExecValue": "9",
        }
    )
    report = execute_plan(
        venue, plan, signal_date="2026-12-22", require_isolated=True, leverage=4,
        contract_specs_by_symbol={"XRPUSDT": _xrp_spec()}, max_margin_utilization=0.90,
        quotes_by_symbol={"XRPUSDT": _quote(0.7499, 0.7500)},
        quote_fetcher=lambda _sym: _quote(0.7525, 0.7526), marketable_limit_collar_bps=15,
        maker_config=MakerExecutionConfig(mode="maker_first"), sleep=venue.sleep, clock=venue.clock,
    )
    assert len(report.fills) == 1
    assert report.fills[0].child_order_ids == tuple(venue.orders)
    if snapshot == "safe":
        assert not report.failures
        assert report.fills[0].filled_size == 20 and len(venue.orders) == 2
    else:
        assert any("margin utilization" in failure["error"] for failure in report.failures)
        assert report.fills[0].filled_size == 8 and len(venue.orders) == 1
        assert report.fee_total == pytest.approx(0.00119984)


def test_uta_readback_is_bounded_with_a_frozen_clock_and_does_not_resubmit() -> None:
    from atlas20.derivatives.live_executor import _read_consistent_positions

    venue = _ScriptedMakerVenue()
    delays = []
    def stale(rows):
        raise ValueError("lagging position")
    with pytest.raises(ValueError, match="lagging position"):
        _read_consistent_positions(venue, stale, sleep=delays.append, clock=lambda: 0)
    assert delays == [0.25] * 8
    assert not venue.orders


def test_readback_retries_one_lagging_uta_snapshot_with_full_live_guards() -> None:
    from atlas20.derivatives.execution import AccountState, build_execution_plan

    class Lagging(_ScriptedMakerVenue):
        lagged = False
        def current_positions(self):
            if not self.orders:
                return []
            if not self.lagged:
                self.lagged = True
                return []
            qty = sum(float(rec["cumExecQty"]) for rec in self.orders.values())
            return [{"symbol": "XRPUSDT", "posSide": "long", "total": str(qty), "leverage": "4",
                     "marginMode": "isolated", "markPrice": "0.75", "avgPrice": "0.75",
                     "positionBalance": str(qty * 0.75 * 0.515)}]

    venue = Lagging()
    venue.on_place = lambda oid, body, index: _xrp_fill(body)
    spec = _capped_xrp(maxMktSz="10", maxMarketOrderQty="10", maxOrderQty="10")
    plan = build_execution_plan(AccountState(100, 100), {"ripple": 0.15}, {"ripple": spec}, {"ripple": 0.75}, leverage=4)
    report = execute_plan(venue, plan, signal_date="2026-12-22", require_isolated=True, leverage=4,
                          planned_position_quantities={}, max_gross_multiple=1.25, max_margin_utilization=0.90,
                          contract_specs_by_symbol={"XRPUSDT": spec}, quotes_by_symbol={"XRPUSDT": _quote(0.7499, 0.75)},
                          maker_config=MakerExecutionConfig(mode="maker_first"), marketable_limit_collar_bps=15,
                          sleep=venue.sleep, clock=venue.clock)
    assert venue.lagged and not report.failures
    assert [body["qty"] for body in venue.placed_bodies] == [10, 10]
    assert report.fills[0].filled_size == 20


@pytest.mark.parametrize("side", ["long", "short"])
def test_collar_and_taker_fee_bound_the_risk_of_a_sweep(side: str) -> None:
    venue = _ScriptedMakerVenue()
    venue.on_place = lambda oid, body, index: _xrp_fill(body)
    qty = 6.2344
    quote = _quote(100.0, 100.0)
    spec = replace(_xrp_spec(), quantity_multiplier=0.0001, quantity_precision=4)
    order = OrderIntent("ripple", "XRPUSDT", "OPEN", "buy" if side == "long" else "sell",
                        qty, 100, 100 * qty, False, "rebalance", pos_side=side,
                        stop_loss=120 if side == "short" else None)
    plan = ExecutionPlan(equity=500, leverage=4, target_margin_ratio=0.515, orders=[order],
                         margin_intents=[], warnings=[], target_notional={"ripple": 623.44},
                         signed_target_notional={"ripple": 623.44 if side == "long" else -623.44},
                         expected_gross_notional=623.44, expected_margin=321, taker_fee_rate=0.002)
    report = execute_plan(venue, plan, signal_date="2025-04-13", require_isolated=True, leverage=4,
                          max_gross_multiple=1.25, max_margin_utilization=0.90, planned_position_quantities={},
                          contract_specs_by_symbol={"XRPUSDT": spec}, quotes_by_symbol={"XRPUSDT": quote},
                          maker_config=MakerExecutionConfig(mode="maker_first"), marketable_limit_collar_bps=15,
                          short_stop_loss_pct=0.2 if side == "short" else None, sleep=venue.sleep, clock=venue.clock)
    assert not venue.orders
    assert any("projected gross" in failure["error"] for failure in report.failures)


@pytest.mark.parametrize("route", ["maker_first", "market", "recovery"])
def test_non_usdt_fee_preserves_the_execution_and_blocks_accounting(route):
    from atlas20.derivatives.live_executor import ExecutionReport
    from atlas20.derivatives.live_journal import _trades

    venue = _ScriptedMakerVenue()
    venue.on_place = lambda oid, body, index: {**_xrp_fill(body), "feeDetail": [{"feeCoin": "BGB", "fee": "-0.03"}]}
    if route == "recovery":
        venue.place_order(symbol="XRPUSDT", side="buy", qty=20, client_oid="atlas20child")
        report = ExecutionReport(signal_date="2025-04-13", equity_before=100)
        _recover_fills_from_order_history(venue, client_oid_prefix="atlas20", report=report,
                                          positions=[], symbol_assets={}, long_only=True)
    else:
        plan = ExecutionPlan(500, 4, 0.515, [OrderIntent("ripple", "XRPUSDT", "OPEN", "buy", 20, 0.75, 15, False, "entry")],
                             [], [], {"ripple": 15}, 15, 7.725, {"ripple": 15})
        report = execute_plan(venue, plan, signal_date="2025-04-13", require_isolated=True, leverage=4, long_only=True,
                              contract_specs_by_symbol={"XRPUSDT": _xrp_spec()}, quotes_by_symbol={"XRPUSDT": _quote(0.7499, 0.75)},
                              maker_config=MakerExecutionConfig(mode=route), sleep=venue.sleep, clock=venue.clock)
    assert len(report.fills) == 1 and len(venue.orders) == 1
    assert any(f["action"] == "VERIFY" and "BGB" in f["error"] for f in report.failures)
    fill = report.fills[0]
    assert (fill.filled_size, fill.avg_price, fill.notional) == (20, 0.75, 15)
    assert fill.order_id in venue.orders and report.fee_total == 0
    entry = execute_live_plan._journal_entry(report, signal_date=report.signal_date, run_at=datetime(2025,4,14,tzinfo=timezone.utc),
                                             prev_equity=None, capital_flow=0, warnings=[])
    trade, = _trades({"trades": json.dumps(entry.trades)})
    assert trade["unvalued_fees"] == {"BGB": -0.03}
    if route == "maker_first":
        assert trade["child_fills"][0]["unvalued_fees"] == {"BGB": -0.03}


def test_child_notional_must_match_the_trade_and_the_venue_independently():
    from atlas20.derivatives.live_journal import _trades

    venue = _ScriptedMakerVenue()
    venue.on_place = lambda oid, body, index: _xrp_fill(body)
    receipt = _maker_run(venue).fill.as_dict()
    receipt["qty"] = receipt["filled_size"]
    child = receipt["child_fills"][0]
    venue.orders[child["order_id"]]["cumExecValue"] = "14"
    _, mismatches, _ = audit_live_track._venue_order_reconciliation(receipt, venue.orders, specs_by_symbol={}, flag_missing_recent=True)
    assert any("notional" in error for error in mismatches)
    child["notional"] = receipt["notional"] = 14
    with pytest.raises(ValueError, match="child notional"):
        _trades({"trades": json.dumps([receipt])})
    _, _, issues = audit_live_track._venue_order_reconciliation(receipt, venue.orders, specs_by_symbol={}, flag_missing_recent=True)
    assert any("notional" in error for error in issues)


@pytest.mark.parametrize("action,partial,cap,expected", [("OPEN", 15, 20, 15), ("OPEN", 15, 23, 22),
    ("OPEN", 18, 23, 18), ("REDUCE", 15, None, 8), ("REDUCE", 18, None, 12)])
def test_dust_receipt_drives_retry_completion_audit_and_handoff(action, partial, cap, expected):
    from atlas20.derivatives.execution import AccountState, PositionState, build_execution_plan
    from atlas20.derivatives.capital_handoff import _target_matches, _positions
    from atlas20.derivatives.live_journal import effective_event_target_quantities
    from scripts.plan_live_execution import _signed_event_target_quantities

    venue = _ScriptedMakerVenue()
    venue.on_place = lambda oid, body, index: _xrp_fill(body, partial if index == 0 else None)
    reducing = action == "REDUCE"
    initial = 30 if reducing else 0
    intent = OrderIntent("ripple", "XRPUSDT", action, "sell" if reducing else "buy", 20, 0.75, 15,
                         reducing, "rebalance", max_size=cap)
    result = execute_smart_maker_or_ioc(venue, intent, pos_side="long", hedging=True, margin_mode="isolated",
        require_isolated=True, isolated_ok=True, spec=_xrp_spec(), initial_quote=_quote(0.7499, 0.75),
        quote_fetcher=lambda _: _quote(0.7499, 0.75), maker_config=MakerExecutionConfig(mode="maker_first", max_reprices=0),
        ioc_collar_bps=15, initial_leg_qty=initial, sleep=venue.sleep, clock=venue.clock)
    assert not result.failures and result.fill
    event = dict(target_weights={"ripple": 0.15}, target_quantities={"XRPUSDT": 10 if reducing else 20}, prices={"ripple": 0.75})
    execute_live_plan._record_dust_adjustments(event, [result.fill])
    adjustment = event["dust_adjustments"]["XRPUSDT"]
    assert adjustment["settled_size"] == expected and adjustment["frozen_size"] == event["target_quantities"]["XRPUSDT"]
    assert adjustment["dust_reason"] and adjustment["child_fills"]
    quantities = _signed_event_target_quantities(event, {"ripple": "XRPUSDT"}, {})
    assert quantities == {"ripple": expected}
    position = PositionState("ripple", "XRPUSDT", "long", expected, 0.75, 0.75, expected * 0.75 * 0.515)
    plan = build_execution_plan(AccountState(100, 80, {"ripple": position}), {"ripple": 0.15}, {"ripple": _xrp_spec()},
                                {"ripple": 0.75}, target_quantities=quantities, leverage=4)
    assert not plan.orders
    rows = [dict(symbol="XRPUSDT", total=expected, posSide="long", asset="ripple", marginMode="isolated",
                 markPrice=0.75, avgPrice=0.75, positionBalance=position.margin, leverage=4)]
    assert not execute_live_plan._event_completion_issues(event, positions=rows, symbol_assets={"XRPUSDT": "ripple"},
                                                        specs_by_symbol={"XRPUSDT": _xrp_spec()})
    book = _positions({"positions_after": rows, "position_value": expected * 0.75}, pure_long=True)
    assert _target_matches(book, {"ripple": 0.15}, False, event, datetime(2025,4,13,tzinfo=timezone.utc))
    adjustment["settled_size"] += 1
    with pytest.raises(ValueError, match="dust"):
        effective_event_target_quantities(event)


@pytest.mark.parametrize("residual", [4, 12])
def test_hedge_close_uses_market_for_subminimum_or_explicit_ioc_rejection(residual):
    venue = _ScriptedMakerVenue()
    attempts = []
    def place(oid, body, index):
        attempts.append(body["order_type"])
        if index == 0:
            return _xrp_fill(body, 20 - residual)
        if body["order_type"] == "limit":
            raise BitgetAPIError("45110: IOC quantity rejected")
        return _xrp_fill(body)
    venue.on_place = place
    outcome = _maker_run(venue, intent=OrderIntent("ripple", "XRPUSDT", "CLOSE", "sell", 20, 0.75, 15, True, "cash"),
                         quote_fetcher=lambda _: _quote(0.744, 0.7441))
    assert not outcome.failures and outcome.fill and outcome.fill.filled_size == 20
    assert attempts == (["limit", "market"] if residual == 4 else ["limit", "limit", "market"])


@pytest.mark.parametrize('message', [
    'Bitget /api/v3/trade/place-order HTTP 503: retry later',
    'Bitget /api/v3/trade/place-order returned non-JSON payload',
    'Bitget /api/v3/trade/place-order returned an unexpected payload',
    'Bitget /api/v3/trade/place-order error 40010: server error',
    'unknown submission',
    'conflicting lookup',
])
def test_hedge_close_never_replaces_an_unconfirmed_ioc(message: str) -> None:
    venue = _ScriptedMakerVenue()
    attempts = []

    def place(oid, body, index):
        attempts.append(body['order_type'])
        if body['order_type'] == 'limit':
            if message == 'conflicting lookup':
                venue.orders[oid] = {'clientOid': body['client_oid'], 'symbol': 'OTHER', 'cumExecQty': '1'}
                raise BitgetAPIError('45110: IOC quantity rejected')
            raise BitgetAPIError(message)
        return _xrp_fill(body)

    venue.on_place = place
    result = _maker_run(venue, mode='ioc_collar',
                        intent=OrderIntent('ripple', 'XRPUSDT', 'CLOSE', 'sell', 20, 0.75, 15, True, 'cash'))
    assert attempts == ['limit'] and result.halt_all_orders and result.failures


def test_unvalued_partial_maker_fee_preserves_evidence_and_blocks_further_opens() -> None:
    venue = _ScriptedMakerVenue()
    venue.on_place = lambda oid, body, index: {
        **_xrp_fill(body, 8 if not index else None), 'feeDetail': [{'feeCoin': 'BGB', 'fee': '-0.001'}],
    }
    result = _maker_run(venue)
    assert result.fill and result.fill.filled_size == 8
    assert len(venue.placed_bodies) == 1 and len(result.fill.child_fills) == 1
    assert result.fill.unvalued_fees == {'BGB': -0.001}
    assert any(f['action'] == 'VERIFY' for f in result.failures)
