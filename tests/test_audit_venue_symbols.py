from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pandas as pd
import pytest

from atlas20.derivatives import live_chain
from atlas20.derivatives.execution import build_execution_plan
from atlas20.derivatives.mapping import LiveSymbolMap
from atlas20.derivatives.quotes import ExecutionQuote
from scripts import audit_venue_symbols as audit
from scripts.audit_venue_symbols import build_venue_symbol_audit


def _instrument(**overrides: Any) -> dict[str, Any]:
    row = {
        "symbol": "TRXUSDT",
        "baseCoin": "TRX",
        "quoteCoin": "USDT",
        "category": "USDT-FUTURES",
        "status": "online",
        "type": "perpetual",
        "minLeverage": "1",
        "maxLeverage": "75",
        "minOrderQty": "0.1",
        "quantityMultiplier": "0.1",
        "minOrderAmount": "5",
        "quantityPrecision": "1",
        "priceMultiplier": "0.0001",
        "pricePrecision": "4",
        "maxMarketOrderQty": "100000",
    }
    row.update(overrides)
    return row


def _quote() -> ExecutionQuote:
    observed = pd.Timestamp("2026-11-14T12:00:00Z")
    return ExecutionQuote(
        symbol="TRXUSDT",
        last_price=0.30,
        mark_price=0.30,
        bid_price=0.2999,
        ask_price=0.3001,
        bid_size=100_000,
        ask_size=100_000,
        observed_at=observed,
        received_at=observed + pd.Timedelta(milliseconds=500),
    )


def _symbol_map() -> LiveSymbolMap:
    return LiveSymbolMap({"tron": "TRXUSDT"}, {"TRXUSDT": "tron"})


def test_venue_symbol_audit_proves_long_short_and_flip_for_tron() -> None:
    report = build_venue_symbol_audit(
        long_only=False,
        required_leverage=2.0,
        symbol_map=_symbol_map(),
        instruments=[_instrument()],
        quotes={"TRXUSDT": _quote()},
        now=datetime(2026, 11, 14, 12, 0, 1, tzinfo=timezone.utc),
    )

    assert report["passed"] is True
    assert report["mapped_assets"] == 1
    assert report["unique_symbols"] == 1
    assert report["long_ok"] == 1
    assert report["short_ok"] == 1
    assert report["flip_ok"] == 1
    assert report["issues"] == []


def test_venue_symbol_audit_rejects_a_contract_base_mismatch() -> None:
    report = build_venue_symbol_audit(
        symbol_map=_symbol_map(),
        instruments=[_instrument(baseCoin="TRON")],
        quotes={"TRXUSDT": _quote()},
        now=datetime(2026, 11, 14, 12, 0, 1, tzinfo=timezone.utc),
    )

    assert report["passed"] is False
    assert any("baseCoin" in issue for issue in report["issues"])


def test_venue_symbol_audit_uses_the_profiles_required_leverage() -> None:
    report = build_venue_symbol_audit(
        symbol_map=_symbol_map(),
        instruments=[_instrument(maxLeverage="3")],
        quotes={"TRXUSDT": _quote()},
        now=datetime(2026, 11, 14, 12, 0, 1, tzinfo=timezone.utc),
        required_leverage=4.0,
    )

    assert report["passed"] is False
    assert report["required_leverage"] == 4.0
    assert report["required_leverage_supported"] == 0
    assert any("4x outside leverage range" in issue for issue in report["issues"])


def test_venue_symbol_audit_reports_data_universe_vs_executable_subset() -> None:
    report = build_venue_symbol_audit(
        symbol_map=_symbol_map(),
        instruments=[_instrument()],
        quotes={"TRXUSDT": _quote()},
        now=datetime(2026, 11, 14, 12, 0, 1, tzinfo=timezone.utc),
        panel_assets=["tron", "maker", "yearn-finance"],
    )

    assert report["passed"] is True
    assert report["panel_assets"] == 3
    assert report["panel_executable_assets"] == 1
    assert report["panel_unmapped_assets"] == ["maker", "yearn-finance"]
    assert report["panel_executable_coverage"] == 1 / 3


def _long_audit(**kwargs: Any) -> dict[str, Any]:
    inputs: dict[str, Any] = {
        "now": datetime(2026, 11, 14, 12, 0, 1, tzinfo=timezone.utc),
        "symbol_map": _symbol_map(),
        "instruments": [_instrument()],
        "quotes": {"TRXUSDT": _quote()},
        "required_leverage": 4.0,
        "long_only": True,
    }
    return build_venue_symbol_audit(**{**inputs, **kwargs})


def test_symbol_audit_library_uses_the_active_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATLAS20_TRACK_PROFILE", "l106-purelong-g125-m090")
    report = build_venue_symbol_audit(
        symbol_map=_symbol_map(), instruments=[_instrument()], quotes={"TRXUSDT": _quote()},
        now=datetime(2026, 11, 14, 12, 0, 1, tzinfo=timezone.utc),
    )
    assert report["long_only"] and report["required_leverage"] == 4.0
    assert report["passed"] and report["reduce_ok"] == report["close_ok"] == 1
    assert all(term not in json.dumps(report) for term in ("short", "flip"))


@pytest.mark.parametrize("offset", [-180, 180])
def test_symbol_audit_rejects_shifted_server_snapshot(offset: int) -> None:
    quote = _quote()
    delay = pd.Timedelta(seconds=offset)
    shifted = replace(quote, observed_at=quote.observed_at + delay, received_at=quote.received_at + delay)
    report = _long_audit(quotes={"TRXUSDT": shifted})
    assert not report["passed"] and not report["all_quotes_fresh"]
    assert any("TRXUSDT" in issue and "stale" in issue for issue in report["issues"])
    assert report["max_observed_quote_age_seconds"] > 120


def test_pure_long_audit_plans_only_long_open_reduction_and_cash(monkeypatch: pytest.MonkeyPatch) -> None:
    planner = Mock(wraps=build_execution_plan)
    monkeypatch.setattr(audit, "build_execution_plan", planner)
    report = _long_audit()
    assert report["passed"] is True
    assert report["long_ok"] == report["reduce_ok"] == report["close_ok"] == 1
    assert all(term not in json.dumps(report) for term in ("short", "flip"))
    assert planner.call_count == 3
    for call in planner.call_args_list:
        assert all(w >= 0 for w in call.args[1].values())
        assert call.kwargs["short_stop_loss_pct"] is None
        assert call.kwargs["leverage"] == 4.0
        assert call.kwargs["max_margin_utilization"] == 0.90
        assert call.kwargs["max_gross_exposure"] == 625.0
    assert planner.call_args_list[-1].args[1] == {}
    row = report["assets"][0]
    opened, reduced, closed = (row[name + "_orders"][0] for name in ("long", "reduce", "close"))
    assert [o["action"] for o in (opened, reduced, closed)] == ["OPEN", "REDUCE", "CLOSE"]
    assert opened["side"] == "buy" and not opened["reduce_only"]
    assert 0 < reduced["size"] < opened["size"]
    for order, call in zip((reduced, closed), planner.call_args_list[1:], strict=True):
        assert order["reduce_only"] and order["side"] == "sell" and order["pos_side"] == "long"
        assert order["size"] <= call.args[0].positions["tron"].size
    assert all(o["stop_loss"] is None for o in (opened, reduced, closed))
    assert closed["size"] == planner.call_args_list[-1].args[0].positions["tron"].size


def test_one_lot_still_proves_the_cash_exit_without_faking_a_reduction() -> None:
    report = _long_audit(instruments=[_instrument(minOrderQty=1000, quantityMultiplier=1000)])
    assert report["passed"] is True
    row = report["assets"][0]
    assert row["reduce_feasible"] is False and row["reduce_ok"] is None
    assert row["reduce_orders"] == []
    assert row["close_ok"] and row["close_orders"][0]["size"] == 1000


def test_venue_cap_is_per_child_and_the_full_long_can_be_liquidated() -> None:
    quote = replace(_quote(), last_price=0.02394, mark_price=0.02394,
                    bid_price=0.02393, ask_price=0.02395)
    report = _long_audit(
        instruments=[_instrument(minOrderQty=1, quantityMultiplier=1, quantityPrecision=0,
                                 maxMarketOrderQty=5200, maxOrderQty=30000)],
        quotes={"TRXUSDT": quote},
    )
    assert report["passed"], report["issues"]
    row = report["assets"][0]
    assert row["long_under_market_qty_cap"] is False
    assert row["long_child_quantities"] == row["close_child_quantities"] == [4177] * 5
    for phase in ("long", "reduce", "close"):
        sizes = row[f"{phase}_child_quantities"]
        assert all(5 / quote.last_price <= x <= 5200 and x == int(x) for x in sizes)
        assert sum(sizes) == row[f"{phase}_orders"][0]["size"]


@pytest.mark.parametrize("bad", [
    {"maxMarketOrderQty": True}, {"maxOrderQty": "nan"}, {"maxLimitOrderQty": 0},
    {"maxMarketOrderQty": ""}, {"maxOrderQty": "0.09"}, {"maxMarketOrderQty": "inf"},
])
def test_invalid_advertised_caps_are_rejected_by_live_planning_and_audit(bad: dict[str, Any]) -> None:
    instruments = [_instrument(**bad)]
    assert not audit.specs_from_instruments(instruments, {"tron": "TRXUSDT"})
    assert not _long_audit(instruments=instruments)["passed"]


def test_large_quantity_reduction_stays_within_the_opened_long() -> None:
    quote = replace(_quote(), last_price=0.00000032, mark_price=0.00000033,
                    bid_price=0.000000319, ask_price=0.000000321)
    report = _long_audit(
        instruments=[
            _instrument(
                minOrderQty=1000,
                quantityMultiplier=1000,
                quantityPrecision=0,
                priceMultiplier="0.000000001",
                pricePrecision=9,
                maxMarketOrderQty=2_000_000_000,
            )
        ],
        quotes={"TRXUSDT": quote},
    )
    assert report["passed"] is True
    row = report["assets"][0]
    assert row["long_orders"][0]["size"] == 1_562_500_000
    assert row["reduce_orders"][0]["size"] == 781_250_000
    assert row["close_orders"][0]["size"] == 1_562_500_000
    assert all(row[field][0]["reduce_only"] for field in ("reduce_orders", "close_orders"))


@pytest.mark.parametrize(
    "action, changes",
    [
        ("OPEN", {"reduce_only": True}),
        ("OPEN", {"stop_loss": 1}),
        ("REDUCE", {"side": "buy"}),
        ("REDUCE", {"pos_side": "short"}),
        ("REDUCE", {"reduce_only": False}),
        ("REDUCE", {"size": 2000}),
        ("CLOSE", {"reduce_only": False}),
        ("CLOSE", {"size": 0.1}),
        ("CLOSE", {"stop_loss": 1}),
    ],
)
def test_unexpected_pure_long_orders_fail_the_audit(
    monkeypatch: pytest.MonkeyPatch, action: str, changes: dict[str, Any]
) -> None:
    def tamper(*args: Any, **kwargs: Any) -> Any:
        plan = build_execution_plan(*args, **kwargs)
        if plan.orders and plan.orders[0].action == action:
            plan.orders[0] = replace(plan.orders[0], **changes)
        return plan

    monkeypatch.setattr(audit, "build_execution_plan", tamper)
    report = _long_audit()
    assert report["passed"] is False and report["issues"]


@pytest.mark.parametrize(
    "invalid",
    [
        {"quantityMultiplier": "NaN"},
        {"quantityPrecision": 1.5},
        {"priceMultiplier": "0"},
        {"minOrderAmount": 0},
        {"minOrderQty": 0},
        {"maxMarketOrderQty": -1},
        {"baseCoin": ""},
        {"minLeverage": 0},
        {"quantityPrecision": 0},
    ],
)
def test_invalid_v3_spec_is_not_tradeable(invalid: dict[str, Any]) -> None:
    report = _long_audit(instruments=[_instrument(**invalid)])
    assert report["passed"] is False and report["issues"]


def test_duplicate_venue_rows_are_rejected_but_asset_aliases_remain_valid() -> None:
    duplicate = _long_audit(instruments=[_instrument(status="offline"), _instrument()])
    assert duplicate["passed"] is False
    assert any("duplicate" in issue and "TRXUSDT" in issue for issue in duplicate["issues"])
    aliases = LiveSymbolMap({"trx": "TRXUSDT", "tron": "TRXUSDT"}, {"TRXUSDT": "tron"})
    report = _long_audit(symbol_map=aliases)
    assert report["passed"] is True
    assert report["mapped_assets"] == report["close_ok"] == 2
    assert report["unique_symbols"] == 1


@pytest.mark.parametrize("name", ["ls45-g125", "ls104-g175-m090", "l106-purelong-g125-m090"])
def test_symbol_audit_cli_defaults_follow_profile(name: str) -> None:
    profile = live_chain.live_track_profile(name)
    args = audit.parse_args(["--spec", profile.spec])
    assert args.long_only is profile.long_only
    assert args.required_leverage == profile.venue_leverage
    assert args.out == profile.live_dir / "venue_symbol_audit.json"


def test_explicit_rollback_spec_overrides_environment_before_fetching(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ATLAS20_TRACK_PROFILE", "l106-purelong-g125-m090")
    assert audit.parse_args([]).long_only is True
    assert audit.parse_args(["--spec", live_chain.LS45_G125_SPEC]).long_only is False
    with pytest.raises(SystemExit):
        audit.main(["--spec", "bogus"])


def test_symbol_audit_cli_defaults_to_configured_track_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    profile = live_chain.live_track_profile("l106-purelong-g125-m090")
    monkeypatch.setenv("ATLAS20_TRACK_PROFILE", "l106-purelong-g125-m090")
    monkeypatch.setattr(audit, "load_symbol_map", lambda _: _symbol_map())
    monkeypatch.setattr(audit, "latest_panel_asset_ids", lambda _: ["tron"])
    monkeypatch.setattr(audit, "fetch_public_instruments", lambda _: [_instrument()])
    stamp = pd.Timestamp.now(tz="UTC")
    quote = replace(_quote(), observed_at=stamp, received_at=stamp)
    monkeypatch.setattr(audit, "fetch_execution_quotes", lambda *_: {"TRXUSDT": quote})
    out = tmp_path / "audit.json"
    assert audit.main(["--out", str(out)]) == 0
    report = json.loads(out.read_text())
    assert report["spec"] == profile.spec and report["required_leverage"] == 4.0
    assert report["long_ok"] == report["close_ok"] == 1
    summary = capsys.readouterr().out
    assert all(term not in summary for term in ("short", "flip"))


def test_price_ratio_uses_utc_close_day_for_non_utc_input(tmp_path: Path) -> None:
    from atlas20.derivatives.mapping import check_mark_to_cmc

    panel = pd.DataFrame({"coin_id": ["bitcoin"], "date": ["2027-01-01"], "price": [100]})
    marks = tmp_path / "marks.csv"
    pd.DataFrame({"open_time": ["2027-01-01T23:00:00Z"], "close": [102]}).to_csv(marks, index=False)
    day = pd.Timestamp("2027-01-02T03:00:00+08:00")
    assert check_mark_to_cmc(panel, "bitcoin", "BTCUSDT", marks, day) == pytest.approx(1.02)
