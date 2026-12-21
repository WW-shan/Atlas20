"""Unit tests for Smart Maker-First execution, UTA v3 bug fixes, and Schema 1.0 handoff."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from atlas20.derivatives.account import parse_uta_order_fee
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
    now = pd.Timestamp("2026-12-22T01:05:00Z")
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
        return self.now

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
    sig_dir = tmp_path / "l106_live_g125"
    live_dir = tmp_path / "l106_live_g125_live"
    sig_dir.mkdir()
    live_dir.mkdir()

    # 1) 100% cash target book -> 08:18 publish_preparation emits IDLE_CASH_READY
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
    assert h1["regime_state"] == "IDLE_CASH_READY"
    assert h1["target_gross_exposure"] == pytest.approx(0.0)
    assert h1["required_margin_fraction"] == pytest.approx(0.0)
    assert h1["safety_reserve_fraction"] == pytest.approx(0.0)
    assert h1["idle_allocatable_fraction"] == pytest.approx(1.0)
    assert h1["prepared_manifest_ok"] is True
    assert h1["next_prepare_utc"] == "00:18:00Z"
    assert h1["next_execute_utc"] == "01:05:00Z"
    assert h1["btc_distance_to_wakeup_pct"] is not None
    assert h1["btc_distance_to_wakeup_pct"] < -4.0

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
    assert h2["idle_allocatable_fraction"] == pytest.approx(0.385)
    assert h2["incremental_reclaim_fraction"] == pytest.approx(0.515)

    # 3) At 09:05 after latest.json records execution -> transitions to ACTIVE_TREND!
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
            "execution_hint": "2026-12-22 01:05:00+00:00",
            "report": {
                "equity_after": 520.0,
                "available_after": 252.2,
                "positions_after": [
                    {
                        "symbol": "BTCUSDT",
                        "posSide": "long",
                        "total": "0.01",
                        "markPrice": "52000.0",
                        "positionBalance": "267.8",
                    }
                ],
            },
        },
    )
    assert h3["regime_state"] == "ACTIVE_TREND"
    assert h3["account_equity_usdt"] == pytest.approx(520.0)
    assert h3["idle_allocatable_usdt"] == pytest.approx(520.0 * 0.385)
