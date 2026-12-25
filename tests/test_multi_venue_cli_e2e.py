"""Offline CLI tests for venue isolation, account binding and maker execution."""

from __future__ import annotations

import csv
import hashlib
import json
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pandas as pd
import pytest
import requests

from atlas20.derivatives import (
    SUPPORTED_VENUES,
    DryRunVenueTradingClient,
    VenueContractMeta,
    VenuePublicClient,
    create_live_trading_client,
    venue_account_fingerprint,
)
from atlas20.derivatives import live_executor as executor
from atlas20.derivatives.account import BitgetCredentials, account_fingerprint
from atlas20.derivatives.live_chain import LIVE_TRACK_PROFILES, configured_live_profile
from atlas20.derivatives.orderbook import OrderBookLevel, OrderBookSnapshot
from atlas20.derivatives.quotes import ExecutionQuote
from scripts import execute_live_plan as execute
from atlas20.derivatives.venues_private import wire_client_oid
from scripts import live_execution_preparation as prep
from scripts import plan_live_execution as plan
from scripts.live_execution_preparation import build_capital_handoff_payload
from tests.handoff_inputs import commit_execution, prepare

VENUES = ("binance", "gate", "bybit", "okx")
BITGET_STATE = Path("data/l106_g125_execution_state.json")
BITGET_REPORTS = Path("reports/l106_live_g125_live")


def _unexpected(*args: Any, **kwargs: Any) -> None:
    pytest.fail("unexpected network request, Bitget access or production publication")


@pytest.fixture(autouse=True)
def offline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ATLAS20_TRACK_PROFILE", "l106-purelong-g125-m090")
    monkeypatch.setattr(requests.Session, "request", _unexpected)
    monkeypatch.setattr(execute, "publish_capital_handoff", _unexpected)
    monkeypatch.setattr(BitgetCredentials, "from_env", _unexpected)
    profile = configured_live_profile()
    profile.signal_dir.mkdir(parents=True)
    targets = profile.signal_dir / "oos_targets.csv"
    targets.write_text(
        "signal_date,execution_hint,asset,side,target_weight,action,change_weight\n"
        "2026-10-07,2026-10-08 01:05:00+00:00,bitcoin,long,0.4,OPEN,0.4\n"
        "2026-10-07,2026-10-08 01:05:00+00:00,near,long,0.1,OPEN,0.1\n"
    )
    manifest = {
        "tracked_spec": profile.spec,
        "frozen_config": profile.frozen_config,
        **profile.manifest_top_level,
        "targets_sha256": hashlib.sha256(targets.read_bytes()).hexdigest(),
        "signal_end_date": "2026-10-07",
        "index_end_date": "2026-10-07",
        "last_mark": "2026-10-07T23:00:00+00:00",
    }
    (profile.signal_dir / "manifest.json").write_text(json.dumps(manifest))
    plan.DEFAULT_SYMBOL_MAP.parent.mkdir(parents=True)
    plan.DEFAULT_SYMBOL_MAP.write_text(
        "coin_id,panel_symbol,bitget_symbol\nbitcoin,BTC,BTCUSDT\nnear,NEAR,NEARUSDT\n"
    )


def _read(path: Path) -> dict[str, Any]:
    obj = json.loads(path.read_text())
    assert isinstance(obj, dict)
    return obj


def _handoff_regression_fixture(
    tmp_path: Path, *, pure_long: bool,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    profile = LIVE_TRACK_PROFILES["l106-purelong-g125-m090"]
    targets = tmp_path / profile.signal_dir / "oos_targets.csv"
    if pure_long:
        targets.write_text(
            "signal_date,execution_hint,asset,side,target_weight,change_weight,action\n"
            "2026-12-25,2026-12-26T01:05:00Z,bitcoin,long,0.4,0.4,OPEN\n"
            "2026-12-25,2026-12-26T01:05:00Z,ethereum,long,0.3,0.3,OPEN\n"
        )
        weights = {"bitcoin": 0.4, "ethereum": 0.3}
        quantities = {"BTCUSDT": 0.004, "ETHUSDT": 0.052}
    else:
        targets.write_text(
            "signal_date,execution_hint,asset,side,target_weight,change_weight,action\n"
            "2026-12-25,2026-12-26T01:05:00Z,bitcoin,flat,0,0,HOLD\n"
        )
        weights = {}
        quantities = {}
    args = prepare(tmp_path, day="2026-12-25")
    state_path = commit_execution(
        tmp_path, event="2026-12-25", ran_at="2026-12-26T01:05:10Z",
        weights=weights, quantities=quantities,
    )
    panel = tmp_path / "data/processed/panel_daily.csv"
    panel.parent.mkdir(parents=True, exist_ok=True)
    rows = ["date,coin_id,symbol,name,price,volume_usd,market_cap"]
    for offset in range(124, -1, -1):
        day = date(2026, 12, 25) - timedelta(days=offset)
        rows.append(f"{day},bitcoin,BTC,Bitcoin,{800 + offset * 3},1000000000,800000000000")
    panel.write_text("\n".join(rows) + "\n")
    args["as_of_utc"] = "2026-12-26T01:06:10Z"
    report: dict[str, Any] = {
        "signal_date": "2026-12-25", "failures": [],
        "equity_after": 522.34436122, "balance_after": 522.34436122,
        "available_after": 522.34436122, "positions_after": [],
    }
    if pure_long:
        report.update(
            equity_after=522.2742113, balance_after=522.2738113,
            available_after=340.6079613, position_value=352.75,
            positions_after=[
                {"asset": "bitcoin", "symbol": "BTCUSDT", "total": "0.004",
                 "avgPrice": "49187.4", "markPrice": "49187.5",
                 "positionBalance": "101.32585", "marginMode": "isolated", "posSide": "long"},
                {"asset": "ethereum", "symbol": "ETHUSDT", "total": "0.052",
                 "avgPrice": "3000.0", "markPrice": "3000.0",
                 "positionBalance": "80.34", "marginMode": "isolated", "posSide": "long"},
            ],
        )
    latest = {
        "spec": profile.spec, "status": "ok", "mode": "execution",
        "signal_date": "2026-12-25", "run_at_utc": "2026-12-26T01:05:01Z",
        "report": report,
    }
    args["state_file"] = state_path
    return args, latest, _read(state_path)


@pytest.mark.parametrize(
    ("pure_long", "btc_move", "expected_state", "expected_idle"),
    [
        (False, 0, "IDLE_CASH_READY", 522.3444),
        (True, 0, "ACTIVE_TREND", 281.7669),
        (True, 50, "ACTIVE_TREND", 281.7669),
    ],
)
def test_clean_same_day_repeat_preserves_execution_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pure_long: bool, btc_move: float,
    expected_state: str, expected_idle: float,
) -> None:
    args, latest, state = _handoff_regression_fixture(tmp_path, pure_long=pure_long)
    repeat_at = datetime(2026, 12, 26, 1, 6, 10, tzinfo=timezone.utc)
    preserve = execute._same_day_execution_is_confirmed(state, state["last_key"], repeat_at)
    assert preserve
    latest_path = args["live_dir"] / "latest.json"
    latest_path.write_text(json.dumps(latest))
    state["account_fingerprint"] = "offline"
    args["state_file"].write_text(json.dumps(state))
    before_latest = latest_path.read_bytes()
    before_state = args["state_file"].read_bytes()
    handoff_path = args["live_dir"] / "capital_handoff.json"
    before_handoff = handoff_path.read_bytes()
    report = _read(latest_path)["report"]
    if btc_move:
        btc = report["positions_after"][0]
        assert btc["symbol"] == "BTCUSDT"
        btc["markPrice"] = str(float(btc["markPrice"]) + btc_move)
        pnl_change = float(btc["total"]) * btc_move
        report["equity_after"] += pnl_change
        report["available_after"] += pnl_change
    client = Mock(spec=["order_history", "current_positions", "account_assets", "venue"])
    client.venue = "bitget"
    client.order_history.return_value = []
    client.current_positions.return_value = report["positions_after"]
    client.account_assets.return_value = {
        "usdtEquity": str(report["equity_after"]),
        "assets": [{"coin": "USDT", "available": str(report["available_after"]), "balance": str(report["balance_after"])}],
    }
    # A duplicate execution republishes the handoff, unlike standalone --reconcile-only.
    monkeypatch.setattr(execute, "publish_capital_handoff", prep.publish_capital_handoff)
    repeat_args = execute.parse_args(["--live", "--output-dir", str(args["live_dir"])])
    assert repeat_args.json_out == latest_path
    assert execute._reconcile_live_stops_from_context(
        repeat_args, client=client, state=state,
        symbol_assets={"BTCUSDT": "bitcoin", "ETHUSDT": "ethereum"},
        account_fp="offline", run_at=repeat_at,
        preserve_execution_evidence=preserve,
    ) == 0
    assert _read(latest_path)["mode"] == "execution"
    assert latest_path.read_bytes() == before_latest
    assert args["state_file"].read_bytes() == before_state
    assert handoff_path.read_bytes() != before_handoff
    handoff = _read(handoff_path)
    assert pd.Timestamp(handoff["as_of_utc"]) == pd.Timestamp(latest["run_at_utc"])
    assert handoff["prepared_manifest_ok"]
    assert handoff["regime_state"] == expected_state
    assert handoff["idle_allocatable_usdt"] == pytest.approx(expected_idle, abs=1e-4)


@pytest.mark.parametrize(
    ("pure_long", "field", "value"),
    [
        (True, "total", "0.003"),
        (True, "balance_after", 522.2638113),
        (True, "equity_after", 0.0),
        (True, "available_after", -0.01),
        (False, "equity_after", 522.34436112),
        (False, "available_after", 522.34436112),
    ],
)
def test_same_day_snapshot_rejects_unexpected_changes(
    tmp_path: Path, pure_long: bool, field: str, value: float | str,
) -> None:
    args, latest, _ = _handoff_regression_fixture(tmp_path, pure_long=pure_long)
    repeat_args = execute.parse_args(["--live", "--output-dir", str(args["live_dir"])])
    repeat_args.json_out.write_text(json.dumps(latest))
    report = latest["report"]
    report.pop("position_value", None)
    if field == "total":
        report["positions_after"][0][field] = value
    else:
        report[field] = value
    assert not execute._same_day_execution_snapshot_matches(repeat_args, executor.ExecutionReport(**report))


def test_reconcile_failure_and_standalone_maintenance_fail_closed(tmp_path: Path) -> None:
    args, latest, state = _handoff_regression_fixture(tmp_path, pure_long=False)
    failed = json.loads(json.dumps(latest))
    failed["report"]["failures"] = [{"action": "VERIFY", "error": "mismatch"}]
    assert build_capital_handoff_payload(**args, active_latest_doc=failed)["regime_state"] == "WARMUP_DRAIN"
    state["last_run_mode"] = "reconcile_only"
    state["runs"][-1]["mode"] = "reconcile_only"
    args["state_file"].write_text(json.dumps(state))
    standalone = {**latest, "mode": "reconcile_only"}
    handoff = build_capital_handoff_payload(**args, active_latest_doc=standalone)
    assert handoff["regime_state"] == "WARMUP_DRAIN"
    assert handoff["idle_allocatable_usdt"] == 0


def test_bitget_legacy_paths_account_and_preview(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert SUPPORTED_VENUES == ("bitget", *VENUES)
    args = execute.parse_args([])
    assert vars(args) == vars(execute.parse_args(["--venue", "bitget"]))
    assert args.state_file == BITGET_STATE
    assert args.journal_file == BITGET_REPORTS / "journal.csv"
    assert args.json_out == BITGET_REPORTS / "latest.json"
    assert args.prepared_receipt == BITGET_REPORTS / "prepared.json"
    assert args.kill_switch == Path("data/l106_g125_execution.KILL")
    assert args.lock_file == Path("data/derivatives_execution.lock")
    assert execute.parse_args(["--live"]).require_prepared
    bitget = DryRunVenueTradingClient("bitget")
    monkeypatch.setattr(BitgetCredentials, "from_env", lambda: None)
    monkeypatch.setattr(execute, "BitgetPrivateClient", lambda _: bitget)
    monkeypatch.setattr(execute, "create_live_trading_client", _unexpected)
    monkeypatch.setattr(execute, "create_venue_public_client", _unexpected)
    monkeypatch.setattr(plan, "create_venue_public_client", _unexpected)
    original = Mock(wraps=account_fingerprint)
    monkeypatch.setattr(execute, "account_fingerprint", original)
    monkeypatch.setattr(execute, "venue_account_fingerprint", _unexpected)
    instruments = [
        {
            "symbol": symbol,
            "status": "online",
            "type": "perpetual",
            "quantityMultiplier": "0.01",
            "minOrderQty": "0.01",
            "quantityPrecision": "2",
            "pricePlace": "2",
            "priceEndStep": "1",
            "minOrderAmount": "5",
        }
        for symbol in ("BTCUSDT", "NEARUSDT")
    ]
    Path("instruments.json").write_text(json.dumps(instruments))
    Path("prices.json").write_text(json.dumps({"BTCUSDT": 100, "NEARUSDT": 10}))
    market = ["--instruments-file", "instruments.json", "--prices-file", "prices.json"]
    for name, flags in (("default", []), ("explicit", ["--venue", "bitget"])):
        plan.main([*flags, *market, "--equity", "1000", "--json-out", name])
        assert execute.main([*flags, *market, "--allow-stale-signal"]) == 0
    assert Path("default").read_bytes() == Path("explicit").read_bytes()
    assert "venue" not in _read(Path("default"))
    assert original.call_count == 2
    original.assert_called_with(bitget.account_info())
    assert execute._trading_account(args, None)[1] == account_fingerprint(
        bitget.account_info()
    )
    assert not BITGET_STATE.exists() and not args.journal_file.exists()


@pytest.mark.parametrize("venue", VENUES)
def test_paper_execution_and_repeat(
    venue: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    factory = Mock(wraps=create_live_trading_client)
    monkeypatch.setattr(execute, "create_live_trading_client", factory)
    monkeypatch.setattr(execute, "create_venue_public_client", _unexpected)
    monkeypatch.setattr(plan, "create_venue_public_client", _unexpected)
    flags = ["--venue", venue, "--paper-sim"]
    args = execute.parse_args(flags)
    report_dir = Path(f"reports/l106_live_g125_{venue}_paper")
    assert args.state_file == Path(f"data/l106_g125_{venue}_paper_execution_state.json")
    assert args.json_out == report_dir / "latest.json"
    assert args.journal_file == report_dir / "journal.csv"
    assert not args.live and args.require_isolated
    plan.main(flags)
    preview = _read(report_dir / "plan.json")
    assert preview["venue"] == venue and preview["paper_sim"]
    assert len(preview["plan"]["orders"]) == 2
    assert execute.main(flags) == 0
    result = _read(args.json_out)
    state = _read(args.state_file)
    assert result["venue"] == venue and result["mode"] == "paper_sim"
    assert result["execution_mode"] == preview["execution_mode"] == "maker_first"
    assert result["plan"]["orders"] == preview["plan"]["orders"]
    assert state["account_fingerprint"] == venue_account_fingerprint(
        venue, {"userId": f"paper-{venue}"}
    )
    assert state["last_status"] == result["status"] == "ok"
    assert state["active_event"]["position_status"] == "ok"
    report = result["report"]
    assert report["failures"] == [] and report["traded"]
    assert len(report["positions_after"]) == 2
    assert all(
        p["marginMode"] == "isolated" and float(p["leverage"]) == 4
        for p in report["positions_after"]
    )
    assert {fill["symbol"] for fill in report["fills"]} == {"BTCUSDT", "NEARUSDT"}
    for fill in report["fills"]:
        assert fill["maker_filled_qty"] == fill["filled_size"] > 0
        assert fill["taker_filled_qty"] == 0
        maker_rate = float(DryRunVenueTradingClient(venue).fee_rate()["makerFeeRate"])
        assert fill["fee"] == pytest.approx(fill["notional"] * maker_rate)
        assert [child["leg_type"] for child in fill["child_fills"]] == ["post_only"]
    with args.journal_file.open(newline="") as handle:
        (row,) = csv.DictReader(handle)
    trades = json.loads(row["trades"])
    assert len(trades) == 2
    assert {t["order_id"] for t in trades} == {f["order_id"] for f in report["fills"]}
    assert float(row["fees_today"]) == pytest.approx(
        sum(f["fee"] for f in report["fills"])
    )
    before = {
        p: p.read_bytes() for p in (args.state_file, args.journal_file, args.json_out)
    }
    monkeypatch.setattr(execute, "execute_plan", _unexpected)
    assert execute.main(flags) == 0
    assert before == {p: p.read_bytes() for p in before}
    assert factory.called
    for call in factory.call_args_list:
        assert call.args == (venue,)
        assert (
            call.kwargs["dry_run"] is True and call.kwargs["allow_live_orders"] is False
        )


@pytest.mark.parametrize("venue", VENUES)
def test_public_market_and_read_only_preview(
    venue: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    suffix = {"gate": "_USDT", "okx": "-USDT-SWAP"}.get(venue, "USDT")
    whole = venue in {"gate", "okx"}
    rows = [
        VenueContractMeta(
            venue=venue,
            symbol=base + suffix,
            base_asset=base,
            quote_asset="USDT",
            price_divisor=1,
            contract_multiplier=0.01 if whole else 1,
            qty_step=1 if whole else 0.01,
            min_qty=1 if whole else 0.01,
            tick_size=0.01,
            min_notional=1,
            funding_interval_hours=8,
            is_active=True,
            raw={"instCategory": "1"} if venue == "okx" else {},
        )
        for base in ("BTC", "NEAR")
    ]
    native = {row.symbol for row in rows}
    public = Mock(spec=VenuePublicClient)
    public.fetch_contracts.return_value = rows
    now = pd.Timestamp.now(tz="UTC")
    public.fetch_execution_quotes.return_value = {
        key: ExecutionQuote(key, 100, 100, 99, 101, 10, 10, now, now) for key in native
    }
    public.fetch_order_books.return_value = {
        key: OrderBookSnapshot(
            key, (OrderBookLevel(99.99, 250),), (OrderBookLevel(100.01, 200),), now, now
        )
        for key in native
    }
    public.fetch_current_funding.return_value = {"funding_rate": 0.0001}
    market_factory = Mock(return_value=public)
    monkeypatch.setattr(plan, "create_venue_public_client", market_factory)
    monkeypatch.setattr(execute, "create_venue_public_client", market_factory)
    private = Mock(return_value=DryRunVenueTradingClient(venue, contracts=rows))
    monkeypatch.setattr(execute, "create_live_trading_client", private)
    monkeypatch.setattr(plan, "create_live_trading_client", private)
    monkeypatch.setattr(execute, "execute_plan", _unexpected)
    flags = ["--venue", venue, "--output-dir", "custom"]
    plan.main([*flags, "--live", "--funding"])
    custom = Path("custom") / f"l106_live_g125_{venue}_live"
    preview = _read(custom / "plan.json")
    assert preview["venue"] == venue and not preview["paper_sim"]
    assert preview["quotes"]["bitcoin"]["bid_price"] == 99.99
    assert preview["quotes"]["near"]["ask_size"] == 200
    assert {
        call.args[0] for call in public.fetch_current_funding.call_args_list
    } == native
    assert preview["funding"]["bitcoin"] == {"funding_rate": 0.0001}
    args = execute.parse_args(flags)
    assert args.state_file == Path(f"data/l106_g125_{venue}_execution_state.json")
    assert args.journal_file == custom / "journal.csv"
    for mode in ([], ["--dry-run"]):
        assert execute.main([*flags, "--allow-stale-signal", *mode]) == 0
        result = _read(custom / "preview.json")
        assert result["venue"] == venue and result["mode"] == "dry_run"
        assert result["plan"]["orders"] == preview["plan"]["orders"]
        assert not args.state_file.exists() and not args.journal_file.exists()
    assert market_factory.call_count == public.fetch_contracts.call_count == 3
    assert all(call.args == (venue,) for call in market_factory.call_args_list)
    for fetch in (public.fetch_execution_quotes, public.fetch_order_books):
        assert fetch.call_count == 3
        assert all(set(call.args[0]) == native for call in fetch.call_args_list)
    assert private.call_count == 3
    for call in private.call_args_list:
        assert call.args == (venue,)
        assert (
            call.kwargs["allow_live_orders"] is False
            and call.kwargs["dry_run"] is False
        )
        assert set(call.kwargs["contracts"]) == {"BTCUSDT", "NEARUSDT"}
    # Fresh tickers cannot make a stale maker book safe.
    old = now - pd.Timedelta(hours=1)
    public.fetch_order_books.return_value["BTC" + suffix] = OrderBookSnapshot(
        "BTC" + suffix,
        (OrderBookLevel(99, 10),),
        (OrderBookLevel(101, 10),),
        old,
        now,
    )
    with pytest.raises(SystemExit, match="stale live order books"):
        plan.main([*flags, "--equity", "1000"])
    assert execute.main([*flags, "--allow-stale-signal"]) == 1


def test_binance_cannot_overwrite_bitget_files(monkeypatch: pytest.MonkeyPatch) -> None:
    BITGET_REPORTS.mkdir(parents=True)
    files = [
        BITGET_STATE,
        BITGET_REPORTS / "latest.json",
        BITGET_REPORTS / "journal.csv",
    ]
    for path in files:
        path.write_bytes(b"bitget sentinel")
    link = Path("linked")
    link.symlink_to(BITGET_REPORTS, target_is_directory=True)
    flags = ["--venue", "binance", "--paper-sim"]
    plan.main(flags)
    assert execute.main(flags) == 0
    for option, dest in (
        ("--state-file", BITGET_STATE),
        ("--output-dir", BITGET_REPORTS),
        ("--output-dir", link),
        ("--json-out", BITGET_STATE),
        ("--output-dir", Path("reports/l106_live_g125_okx_paper")),
        ("--output-dir", Path("reports/l106_live_g125_binance_live")),
        ("--state-file", Path("data/l106_g125_binance_execution_state.json")),
    ):
        for cli in (plan.main, execute.main):
            with pytest.raises(SystemExit, match="2"):
                cli([*flags, option, str(dest)])
    assert all(path.read_bytes() == b"bitget sentinel" for path in files)
    assert set(BITGET_REPORTS.iterdir()) == set(files[1:])
    args = execute.parse_args(flags)
    state = _read(args.state_file)
    state["account_fingerprint"] = venue_account_fingerprint("okx", {"userId": "other"})
    args.state_file.write_text(json.dumps(state))
    before = {
        p: p.read_bytes() for p in (args.state_file, args.journal_file, args.json_out)
    }
    monkeypatch.setattr(execute, "execute_plan", _unexpected)
    assert execute.main(flags) == 1
    assert before == {p: p.read_bytes() for p in before}


@pytest.mark.parametrize(
    "flags",
    [
        ["--execute"],
        ["--confirm-live"],
        ["--live"],
        ["--execute", "--confirm"],
        ["--execute", "--confirm-live", "--dry-run"],
        ["--execute", "--confirm-live", "--paper-sim"],
        ["--paper-sim", "--notify"],
        ["--paper-sim", "--protect-only"],
        ["--paper-sim", "--reconcile-only"],
        ["--margin-mode", "crossed"],
    ],
)
def test_reject_unsafe_flags(flags: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(execute, "create_live_trading_client", _unexpected)
    monkeypatch.setattr(execute, "create_venue_public_client", _unexpected)
    with pytest.raises(SystemExit, match="2"):
        execute.main(["--venue", "binance", *flags])


def test_only_explicit_execution_enables_orders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = DryRunVenueTradingClient("binance")
    factory = Mock(return_value=client)
    monkeypatch.setattr(execute, "create_live_trading_client", factory)
    market = Mock(spec=plan.VenueMarket, contracts={}, paper_books={})
    flags = ["--venue", "binance", "--execute", "--confirm-live"]
    args = execute.parse_args(flags)
    assert args.live and args.require_prepared and args.require_isolated
    assert args.json_out == Path("reports/l106_live_g125_binance_live/latest.json")
    assert args.state_file == Path("data/l106_g125_binance_execution_state.json")
    _, fingerprint = execute._trading_account(args, market)
    assert fingerprint == venue_account_fingerprint("binance", client.account_info())
    assert factory.call_args.kwargs["allow_live_orders"] is True
    assert factory.call_args.kwargs["dry_run"] is False
    execute._trading_account(execute.parse_args([*flags, "--reconcile-only"]), market)
    assert factory.call_args.kwargs["allow_live_orders"] is False


@pytest.mark.parametrize("mode", [["--paper-sim"], ["--execute", "--confirm-live"]])
def test_venue_kill_switch_precedes_any_client(
    mode: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    flags = ["--venue", "binance", *mode]
    args = execute.parse_args(flags)
    assert args.kill_switch != execute.parse_args([]).kill_switch
    args.kill_switch.touch()
    monkeypatch.setattr(execute, "create_live_trading_client", _unexpected)
    monkeypatch.setattr(execute, "create_venue_public_client", _unexpected)
    assert execute.main(flags) == 1
    assert not args.state_file.exists() and not args.journal_file.exists()
    if args.live:
        assert _read(args.json_out)["venue"] == "binance"


def test_paper_cash_target() -> None:
    flags = ["--venue", "gate", "--paper-sim"]
    args = execute.parse_args(flags)
    args.targets_file.write_bytes(
        args.targets_file.read_bytes().splitlines()[0] + b"\n"
    )
    manifest = _read(args.manifest_file)
    manifest["targets_sha256"] = hashlib.sha256(
        args.targets_file.read_bytes()
    ).hexdigest()
    args.manifest_file.write_text(json.dumps(manifest))
    plan.main(flags)
    assert _read(args.json_out.with_name("plan.json"))["plan"]["orders"] == []
    assert execute.main(flags) == 0
    assert _read(args.json_out)["report"]["fills"] == []
    assert _read(args.state_file)["last_status"] == "ok"


SYMBOL = "BTCUSDT"


def _contract(venue: str = "binance", **changes: Any) -> VenueContractMeta:
    asset = changes.pop("base_asset", "BTC")
    native = asset + {"gate": "_USDT", "okx": "-USDT-SWAP"}.get(venue, "USDT")
    whole = venue in {"gate", "okx"}
    step = 1 if whole else 0.001
    base = VenueContractMeta(
        venue,
        native,
        asset,
        "USDT",
        1,
        0.001 if whole else 1,
        step,
        0.1,
        step,
        5,
        8,
        True,
        {},
    )
    return replace(base, **changes)


def _quote(age: int = 0) -> ExecutionQuote:
    now = pd.Timestamp.now(tz="UTC")
    return ExecutionQuote(
        SYMBOL, 50000, 50000, 50000, 50000.1, 1, 1, now - pd.Timedelta(seconds=age), now
    )


def _opening_plan() -> Any:
    return plan.build_execution_plan(
        plan.AccountState(1000, 1000, {}),
        {"bitcoin": 0.6},
        {"bitcoin": plan._venue_spec(_contract())},
        {"bitcoin": 50000},
        leverage=4,
    )


def _smart(client: Any, **kwargs: Any) -> executor.SmartOrderOutcome:
    options = dict(
        pos_side="long",
        hedging=False,
        margin_mode="isolated",
        require_isolated=True,
        isolated_ok=True,
        spec=plan._venue_spec(_contract()),
        initial_quote=_quote(),
        maker_config=executor.MakerExecutionConfig(mode="maker_first"),
        quote_fetcher=None,
        ioc_collar_bps=15,
        fill_timeout_seconds=0,
    )
    options.update(kwargs)
    return executor.execute_smart_maker_or_ioc(
        client, _opening_plan().orders[0], **options
    )


@pytest.mark.parametrize("venue", VENUES)
def test_missing_ticker_never_uses_an_unrelated_coin_id(venue: str) -> None:
    args = execute.parse_args(["--venue", venue])
    public = Mock(spec=VenuePublicClient)
    public.fetch_contracts.return_value = [_contract(venue, base_asset="BITCOIN")]
    market = plan.VenueMarket.load(args, public)
    assert "bitcoin" not in market.symbols
    assert plan.missing_asset_mappings(market.symbols, {"bitcoin": 0.4})


@pytest.mark.parametrize("failure", ["poll", "fee", "confirmation", "unproven"])
def test_maker_exception_cancels_and_verifies_before_return(failure: str) -> None:
    client = Mock(venue="binance")
    client.place_order.return_value = (
        {} if failure == "confirmation" else {"orderId": "7"}
    )
    final = {
        "orderId": "7",
        "orderStatus": "cancelled",
        "cumExecQty": "0.004",
        "avgPrice": "50000",
        "feeDetail": [{"feeCoin": "USDT", "fee": "0.04"}],
    }
    error = (
        RuntimeError("poll failed")
        if failure == "poll"
        else ValueError("incomplete execution fees")
    )
    reads: list[Any] = [error]
    if failure == "confirmation":
        reads.append({"orderId": "7"})
    reads.append(error if failure == "unproven" else final)
    client.order_info.side_effect = reads
    outcome = _smart(client)
    assert outcome.failures and outcome.halt_all_orders
    client.place_order.assert_called_once()
    assert client.place_order.call_args.kwargs["time_in_force"] == "post_only"
    client.cancel_order.assert_called_once()
    cancel = client.cancel_order.call_args.kwargs
    if failure == "confirmation":
        assert cancel["client_oid"] == client.place_order.call_args.kwargs["client_oid"]
    else:
        assert cancel["order_id"] == "7"
    assert [call[0] for call in client.method_calls][:4] == [
        "place_order",
        "order_info",
        "cancel_order",
        "order_info",
    ]
    if failure == "unproven":
        assert outcome.fill is None
        assert any("proven terminal" in row["error"] for row in outcome.failures)
    else:
        assert outcome.fill and outcome.fill.filled_size == pytest.approx(0.004)
        assert outcome.fill.fee == pytest.approx(0.04)


@pytest.mark.parametrize("mode", ["ioc_collar", "maker_first"])
@pytest.mark.parametrize("refresh", ["absent", "stale", "error", "fresh"])
def test_opening_collars_require_a_fresh_quote(mode: str, refresh: str) -> None:
    client = DryRunVenueTradingClient(
        "binance", contracts=[_contract()], orderbook={SYMBOL: (50000, 50000.1)}
    )
    place = Mock(wraps=client.place_order)
    fetch = Mock(return_value=_quote(121 if refresh == "stale" else 0))
    if refresh == "error":
        fetch.side_effect = requests.Timeout("book unavailable")
    with patch.object(client, "place_order", place):
        report = executor.execute_plan(
            client,
            _opening_plan(),
            signal_date="2026-12-24",
            leverage=4,
            require_isolated=True,
            long_only=True,
            contract_specs_by_symbol={SYMBOL: plan._venue_spec(_contract())},
            quotes_by_symbol=execute._fresh_collar_quotes(
                {SYMBOL: _quote(121)}, max_age_seconds=120
            ),
            marketable_limit_collar_bps=15,
            maker_config=executor.MakerExecutionConfig(mode=mode, chase_seconds=0),
            quote_fetcher=None if refresh == "absent" else fetch,
            fill_timeout_seconds=0,
        )
    if refresh != "absent":
        fetch.assert_called_with(SYMBOL)
    if refresh == "fresh":
        place.assert_called_once()
        assert place.call_args.kwargs["time_in_force"] == "ioc"
        assert place.call_args.kwargs["order_type"] == "limit"
        assert report.fills and not report.failures
    else:
        place.assert_not_called()
        assert any("fresh quote" in row["error"] for row in report.failures)


@pytest.mark.parametrize("fee_arrives", [False, True])
def test_pending_adapter_fee_cancels_before_another_poll(fee_arrives: bool) -> None:
    client = Mock(venue="bybit")
    client.place_order.return_value = {"orderId": "7"}
    partial = {
        "orderId": "7",
        "orderStatus": "partially_filled",
        "cumExecQty": "0.004",
        "avgPrice": "50000",
        "fee_pending": True,
        "feeDetail": [],
    }
    terminal = dict(partial, orderStatus="cancelled")
    if fee_arrives:
        terminal.update(
            fee_pending=False, feeDetail=[{"feeCoin": "USDT", "fee": "0.04"}]
        )
    client.order_info.side_effect = [partial, terminal]
    outcome = _smart(client, sleep=_unexpected)
    assert [call[0] for call in client.method_calls] == [
        "place_order",
        "order_info",
        "cancel_order",
        "order_info",
    ]
    assert outcome.halt_all_orders and "0.004" in outcome.failures[0]["error"]
    assert outcome.submitted_client_oids == [
        client.place_order.call_args.kwargs["client_oid"]
    ]
    if fee_arrives:
        assert (
            outcome.fill
            and outcome.fill.filled_size == 0.004
            and outcome.fill.fee == 0.04
        )
    else:
        assert outcome.fill is None
        assert any(
            "terminal fill could not be reconciled" in row["error"]
            for row in outcome.failures
        )


def test_expired_quote_between_children_stops_the_sweep() -> None:
    client = Mock(venue="okx")
    client.place_order.return_value = {"orderId": "7"}
    client.order_info.return_value = {
        "orderId": "7",
        "orderStatus": "filled",
        "cumExecQty": ".006",
        "avgPrice": "50000",
        "feeDetail": [{"feeCoin": "USDT", "fee": "0.06"}],
    }
    result = _smart(
        client,
        maker_config=executor.MakerExecutionConfig(mode="ioc_collar"),
        spec=replace(plan._venue_spec(_contract()), max_order_qty=0.006),
        quote_fetcher=lambda _: _quote(121),
    )
    assert result.failures and result.fill and result.fill.filled_size == 0.006
    client.place_order.assert_called_once()
    assert client.place_order.call_args.kwargs["time_in_force"] == "ioc"


def test_emergency_exit_keeps_market_fallback_when_quote_refresh_fails() -> None:
    client = Mock(venue="okx")
    client.place_order.return_value = {"orderId": "8"}
    client.order_info.return_value = {
        "orderStatus": "filled",
        "cumExecQty": ".012",
        "avgPrice": "50000",
    }
    close = replace(
        _opening_plan().orders[0],
        action="EMERGENCY_CLOSE",
        side="sell",
        reduce_only=True,
    )
    mode = executor._live_position_margin_mode(
        [
            {
                "symbol": SYMBOL,
                "posSide": "long",
                "total": ".012",
                "marginMode": "crossed",
            }
        ],
        symbol=SYMBOL,
        pos_side="long",
    )
    assert mode == "crossed"
    result = executor.execute_smart_maker_or_ioc(
        client,
        close,
        pos_side="long",
        hedging=False,
        margin_mode=mode,
        require_isolated=True,
        isolated_ok=True,
        spec=plan._venue_spec(_contract()),
        initial_quote=None,
        quote_fetcher=Mock(side_effect=requests.Timeout()),
        initial_leg_qty=0.012,
        maker_config=executor.MakerExecutionConfig(mode="maker_first"),
        ioc_collar_bps=15,
        fill_timeout_seconds=0,
    )
    assert result.fill
    assert client.place_order.call_args.kwargs["order_type"] == "market"
    assert client.place_order.call_args.kwargs["reduce_only"]
    assert client.place_order.call_args.kwargs["margin_mode"] == "crossed"


@pytest.mark.parametrize("venue", SUPPORTED_VENUES)
def test_kill_override_can_only_add_a_stop(
    venue: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    flags = ["--venue", venue]
    canonical = execute.parse_args(flags).kill_switch
    custom = Path("extra.KILL")
    args = execute.parse_args([*flags, "--kill-switch", str(custom)])
    monkeypatch.setattr(execute, "_trading_account", _unexpected)
    monkeypatch.setattr(execute, "_protect_only_main", _unexpected)
    assert execute._active_kill_switch(args) is None
    for switch in (canonical, custom):
        switch.touch()
        assert execute._active_kill_switch(args) == switch
        for protect in (False, True):
            args.protect_only = protect
            with pytest.raises(SystemExit, match="kill switch present"):
                execute._main(args)
        switch.unlink()


def test_pending_foreign_trigger_blocks_open_and_is_never_canceled() -> None:
    client = Mock(venue="okx")
    client.unfilled_strategy_orders.return_value = [
        {
            "symbol": SYMBOL,
            "orderId": "77",
            "clientOid": "manual",
            "side": "buy",
            "qty": "2",
            "strategyType": "trigger",
            "reduceOnly": False,
        }
    ]
    report = executor.ExecutionReport("2026-12-24")
    ok, _ = executor._preflight_strategy_orders(
        client,
        positions=[],
        report=report,
        required_for_opens=True,
        ownership=executor._StrategyOwnership(),
    )
    assert not ok and any("blocked" in row["error"] for row in report.failures)
    assert not executor._cancel_symbol_strategy_orders(client, report, symbol=SYMBOL)
    client.cancel_strategy_order.assert_not_called()
    client.modify_strategy_order.assert_not_called()


def test_cleanup_requires_symbol_bound_or_persisted_strategy_identity() -> None:
    client = Mock(venue="okx")
    rows = [
        {
            "symbol": SYMBOL,
            "orderId": oid,
            "clientOid": oid,
            "atlas20_owned": oid == "foreign",
        }
        for oid in ("recorded", "foreign", "verified")
    ]
    client.unfilled_strategy_orders.side_effect = [rows, [rows[1]]]
    report = executor.ExecutionReport("2026-12-24")
    ownership = executor._StrategyOwnership(
        {(SYMBOL, "recorded"), ("NEARUSDT", "foreign")}, {(SYMBOL, "verified")}
    )
    assert executor._cancel_symbol_strategy_orders(
        client, report, symbol=SYMBOL, ownership=ownership
    )
    assert [
        call.kwargs["order_id"] for call in client.cancel_strategy_order.call_args_list
    ] == ["recorded", "verified"]
    assert any("foreign" in row["error"] for row in report.failures)


def test_shared_output_root_is_scoped_by_track_venue_and_mode() -> None:
    paths = set()
    for profile in plan.LIVE_TRACK_PROFILES.values():
        for venue in SUPPORTED_VENUES:
            for mode in [[], ["--paper-sim"]] if venue != "bitget" else [[]]:
                args = execute.parse_args(
                    [
                        "--spec",
                        profile.spec,
                        "--venue",
                        venue,
                        "--output-dir",
                        "shared",
                        *mode,
                    ]
                )
                assert args.journal_file.parent.parent == Path("shared")
                assert args.journal_file not in paths
                paths.add(args.journal_file)


@pytest.mark.parametrize(
    "extra",
    [
        ["--json-out", "data/l106_g125_gate_execution_state.json"],
        ["--json-out", "state", "--state-file", "./state"],
        ["--journal-file", "x", "--json-out", "x"],
        ["--lock-file", "reports/derivatives_track_live/capital_flows.csv"],
        ["--json-out", "reports/l106_live_g125_okx_live/journal.csv"],
        ["--journal-file", "reports/ls45_live_g175_gate_live/journal.csv"],
        ["--output-dir", "reports/l106_live_g125_gate_paper"],
        ["--prices-file", str(BITGET_STATE)],
        ["--manifest-file", "reports/l106_live_g125_live/capital_handoff.json"],
        ["--targets-file", "reports/l106_live_g125_gate_live/journal.csv"],
    ],
)
def test_reject_artifact_collisions_before_error_publication(extra: list[str]) -> None:
    with pytest.raises(SystemExit, match="2"):
        execute.main(["--venue", "gate", *extra])
    assert not Path("state").exists() and not Path("x").exists()


def test_path_guard_applies_in_both_directions_and_allows_frozen_inputs() -> None:
    for cli in (execute.parse_args, plan.main):
        with pytest.raises(SystemExit, match="2"):
            cli(["--output-dir", "reports/l106_live_g125_gate_live"])
        with pytest.raises(SystemExit, match="2"):
            cli(["--venue", "gate", "--prices-file", str(BITGET_STATE)])
    signal = configured_live_profile().signal_dir
    args = execute.parse_args(
        [
            "--venue",
            "gate",
            "--targets-file",
            str(signal / "oos_targets.csv"),
            "--manifest-file",
            str(signal / "manifest.json"),
            "--prices-file",
            str(signal / "prices.json"),
        ]
    )
    assert args.prices_file == signal / "prices.json"


@pytest.mark.parametrize(
    "venue, destination",
    [
        ("binance", BITGET_REPORTS / "prepared.json"),
        ("gate", Path("reports/derivatives_track_live/capital_flows.csv")),
        ("bitget", Path("reports/l106_live_g125_gate_live/prepared.json")),
        ("okx", Path("reports/l106_live_g125_okx_live/journal.csv")),
        ("bybit", Path("targets.csv")),
    ],
)
def test_preparation_cannot_overwrite_other_artifacts(
    venue: str, destination: Path
) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(b"sentinel")
    with pytest.raises(ValueError, match="reserved|overlapping"):
        prep.publish_preparation(
            receipt_path=destination,
            targets_file=Path("targets.csv"),
            manifest_file=Path("manifest.json"),
            spec=configured_live_profile().spec,
            track="track",
            venue=venue,
            prepared_at="2026-10-08T00:18:00Z",
        )
    assert destination.read_bytes() == b"sentinel"


def test_hardlinked_or_symlinked_lock_cannot_truncate_a_checkpoint() -> None:
    BITGET_STATE.write_bytes(b"sentinel")
    alias = Path("alias")
    alias.hardlink_to(BITGET_STATE)
    with pytest.raises(SystemExit, match="2"):
        execute.parse_args(["--venue", "okx", "--paper-sim", "--lock-file", str(alias)])
    with pytest.raises(ValueError, match="unsafe execution lock"):
        execute._acquire_execution_lock(alias)
    alias.unlink()
    alias.symlink_to(BITGET_STATE)
    with pytest.raises(SystemExit, match="2"):
        execute.parse_args(["--venue", "okx", "--paper-sim", "--lock-file", str(alias)])
    with pytest.raises(OSError):
        execute._acquire_execution_lock(alias)
    assert BITGET_STATE.read_bytes() == b"sentinel"


@pytest.mark.parametrize("venue", VENUES)
def test_restart_registers_state_and_journal_ids_before_private_reads(
    venue: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    args = execute.parse_args(["--venue", venue])
    ids = ["a20" + c * 37 for c in "abcdefg"]
    state = {
        "runs": [{"fills": [{"client_oid": ids[0], "child_client_oids": [ids[1]]}]}]
    }
    args.state_file.write_text(json.dumps(state))
    journal = pd.DataFrame(
        {
            "trades": [
                json.dumps(
                    [
                        {
                            "client_oid": ids[2],
                            "child_client_oids": [ids[3]],
                            "child_fills": [{"client_oid": ids[4]}],
                        }
                    ]
                )
            ]
        }
    )
    journal["client_oid"] = [ids[5]]
    journal["child_client_oids"] = [json.dumps([ids[6]])]
    monkeypatch.setattr(execute, "load_journal", lambda _: journal)
    client = DryRunVenueTradingClient(venue)

    def first_read() -> dict[str, Any]:
        for logical in ids:
            wire = wire_client_oid(venue, logical)
            assert wire != logical and client._client_id(wire) == logical
        return {"userId": "test"}

    monkeypatch.setattr(client, "account_info", first_read)
    monkeypatch.setattr(execute, "create_live_trading_client", lambda *a, **k: client)
    assert (
        execute._trading_account(args, Mock(contracts={}, paper_books={}))[0] is client
    )


def test_timeout_without_fill_restores_child_id_on_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    args = execute.parse_args(["--venue", "binance"])
    client = DryRunVenueTradingClient(
        "binance", contracts=[_contract()], orderbook={SYMBOL: (50000, 50000.1)}
    )
    place = Mock(side_effect=requests.Timeout("placement timed out"))
    cancel = Mock()
    monkeypatch.setattr(client, "place_order", place)
    monkeypatch.setattr(
        client, "order_info", Mock(side_effect=requests.Timeout("lookup timed out"))
    )
    monkeypatch.setattr(client, "cancel_order", cancel)
    report = executor.execute_plan(
        client,
        _opening_plan(),
        client_oid_prefix=execute._attempt_client_oid_prefix(
            f"{args.spec}|2026-12-24|test", {}
        ),
        signal_date="2026-12-24",
        leverage=4,
        require_isolated=True,
        long_only=True,
        contract_specs_by_symbol={SYMBOL: plan._venue_spec(_contract())},
        quotes_by_symbol={SYMBOL: _quote()},
        marketable_limit_collar_bps=15,
        maker_config=executor.MakerExecutionConfig(mode="maker_first"),
        fill_timeout_seconds=0,
    )
    place.assert_called_once()
    logical = place.call_args.kwargs["client_oid"]
    assert cancel.call_args.kwargs["client_oid"] == logical
    assert (
        report.failures
        and not report.fills
        and report.submitted_client_oids == [logical]
    )
    execute._write_state(
        args.state_file, f"{args.spec}|2026-12-24|test", "failed", report
    )
    assert _read(args.state_file)["runs"][-1]["submitted_client_oids"] == [logical]
    restarted = DryRunVenueTradingClient("binance", contracts=[_contract()])
    monkeypatch.setattr(
        execute, "create_live_trading_client", lambda *a, **k: restarted
    )
    wire = wire_client_oid("binance", logical)
    assert wire != logical

    def first_read() -> dict[str, str]:
        assert restarted._client_id(wire) == logical
        return {"userId": "test"}

    monkeypatch.setattr(restarted, "account_info", first_read)
    execute._trading_account(args, Mock(contracts={}, paper_books={}))


def test_missed_collared_entry_does_not_sweep_to_market() -> None:
    client = Mock(venue="gate")
    client.place_order.return_value = {"orderId": "7"}
    client.order_info.return_value = {
        "orderId": "7",
        "orderStatus": "cancelled",
        "cumExecQty": "0",
    }
    result = _smart(
        client, maker_config=executor.MakerExecutionConfig(mode="ioc_collar")
    )
    assert result.failures and result.fill and result.fill.filled_size == 0
    client.place_order.assert_called_once()
    assert client.place_order.call_args.kwargs["time_in_force"] == "ioc"


@pytest.mark.parametrize(
    "profile", [p for p in plan.LIVE_TRACK_PROFILES.values() if not p.long_only]
)
@pytest.mark.parametrize("reason", ["absent", "stub", "clipped"])
def test_rollback_bootstrap_proves_history_before_mutation(
    profile: Any, reason: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    args = execute.parse_args(
        [
            "--venue",
            "bybit",
            "--spec",
            profile.spec,
            "--bootstrap-track",
            "--execute",
            "--confirm-live",
        ]
    )
    client = Mock(
        spec=["strategy_order_history", "set_leverage", "place_order", "account_info"]
    )
    if reason == "absent":
        del client.strategy_order_history
    elif reason == "stub":
        client.strategy_order_history.side_effect = NotImplementedError()
    else:
        client.strategy_order_history.return_value = [{}] * 100
    monkeypatch.setattr(execute, "create_live_trading_client", lambda *a, **k: client)
    with pytest.raises(ValueError, match="historical protective stops"):
        execute._trading_account(args, Mock(contracts={}, paper_books={}), state={})
    client.account_info.assert_not_called()
    client.set_leverage.assert_not_called()
    client.place_order.assert_not_called()


def test_market_grid_cannot_shrink_an_already_submitted_limit_size() -> None:
    spec = plan._venue_spec(
        _contract(
            raw={
                "filters": [
                    {"filterType": "MARKET_LOT_SIZE", "stepSize": ".1", "maxQty": "10"},
                ]
            }
        )
    )
    assert spec.round_down_qty(0.19) == 0.1
    assert spec.order_slices(20, 100) == (10, 10)


def test_inactive_held_contract_is_close_only() -> None:
    public = Mock(spec=VenuePublicClient)
    public.fetch_contracts.return_value = [_contract(is_active=False)]
    market = plan.VenueMarket.load(execute.parse_args(["--venue", "binance"]), public)
    assert market.specs()["bitcoin"].close_only
    market.require_active_targets({})
    with pytest.raises(SystemExit, match="close-only"):
        market.require_active_targets({"bitcoin": 0.1})


@pytest.mark.parametrize("venue", VENUES)
def test_receipt_binds_venue_and_legacy_bitget_digest(
    venue: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        prep, "_commitments", lambda *a, **kw: {"execution_day": "2026-10-08"}
    )
    publish = Mock()
    monkeypatch.setattr(prep, "publish_capital_handoff", publish)
    path = Path("prepared.json")
    common = dict(
        receipt_path=path,
        targets_file=Path("targets"),
        manifest_file=Path("manifest"),
        track="track",
        spec="spec",
    )
    prepared_at = "2026-10-08T00:18:00+00:00"
    day = "2026-10-08"
    legacy = prep.publish_preparation(**common, prepared_at=prepared_at)
    assert prep.require_preparation(**common, execution_day=day) == legacy
    assert "venue" not in legacy
    unsigned = {
        "version": prep.VERSION,
        "status": "prepared",
        "track": "track",
        "spec": "spec",
        "prepared_at": prepared_at,
        "execution_day": day,
    }
    assert (
        legacy["receipt_sha256"]
        == hashlib.sha256(
            json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
    )
    with pytest.raises(ValueError, match="venue"):
        prep.require_preparation(**common, execution_day=day, venue=venue)
    receipt = prep.publish_preparation(**common, prepared_at=prepared_at, venue=venue)
    assert (
        receipt["venue"] == venue
        and receipt["receipt_sha256"] != legacy["receipt_sha256"]
    )
    assert prep.require_preparation(**common, execution_day=day, venue=venue) == receipt
    publish.assert_called_once()
    with pytest.raises(ValueError, match="venue"):
        prep.require_preparation(**common, execution_day=day)
    path.write_text(json.dumps(dict(legacy, venue=venue)))
    with pytest.raises(ValueError, match="receipt_sha256"):
        prep.require_preparation(**common, execution_day=day, venue=venue)


@pytest.mark.parametrize("strategy", [False, True])
def test_clipped_order_history_blocks_reconciliation(strategy: bool) -> None:
    client = Mock(
        spec=["venue", "order_history", "strategy_order_history"], venue="gate"
    )
    client.order_history.return_value = [] if strategy else [{}] * 100
    client.strategy_order_history.return_value = [{}] * 100
    with pytest.raises(ValueError, match="truncated"):
        execute._recover_venue_stop_fills(
            client,
            journal=pd.DataFrame(),
            state={},
            symbol_assets={},
            run_at=pd.Timestamp.now(tz="UTC"),
        )


def test_hedge_leverage_cannot_be_proved_by_opposite_leg_or_conflicting_rows() -> None:
    rows = [
        dict(symbol=SYMBOL, marginMode="isolated", posSide=side, leverage=lev)
        for side, lev in [("long", 2), ("short", 4)]
    ]

    def verify(side: str) -> str | None:
        return executor._leverage_error_from_settings(
            {"symbolConfigList": rows}, symbol=SYMBOL, pos_side=side, leverage=4
        )

    assert verify("long") and not verify("short")
    rows.append(dict(rows[0], leverage=4))
    assert verify("long")
    rows.pop(0)
    assert not verify("long")


@pytest.mark.parametrize("older", ["book", "ticker"])
@pytest.mark.parametrize("optional", ["missing", "stale", "timeout"])
def test_oldest_snapshot_controls_expiry_and_optional_depth_is_independent(
    older: str, optional: str
) -> None:
    public = Mock(spec=VenuePublicClient)
    public.fetch_contracts.return_value = [
        _contract(),
        _contract(symbol="NEARUSDT", base_asset="NEAR"),
    ]
    market = plan.VenueMarket.load(execute.parse_args(["--venue", "binance"]), public)
    now = pd.Timestamp.now(tz="UTC")
    old = now - pd.Timedelta(seconds=110)
    ticker_at, book_at = (now, old) if older == "book" else (old, now)
    public.fetch_execution_quotes.return_value = {
        SYMBOL: replace(_quote(), observed_at=ticker_at, received_at=ticker_at),
        "NEARUSDT": replace(_quote(), symbol="NEARUSDT"),
    }

    def books(symbols: Any) -> dict[str, OrderBookSnapshot]:
        if "NEARUSDT" in symbols:
            if optional == "timeout":
                raise requests.Timeout()
            if optional == "missing":
                return {}
            key, stamp = "NEARUSDT", now - pd.Timedelta(seconds=140)
        else:
            key, stamp = SYMBOL, book_at
        return {
            key: OrderBookSnapshot(
                key,
                (OrderBookLevel(50000, 1),),
                (OrderBookLevel(50000.1, 1),),
                stamp,
                stamp,
            )
        }

    public.fetch_order_books.side_effect = books
    merged = market.fetch_quotes({SYMBOL, "NEARUSDT"}, required_symbols={SYMBOL})
    assert set(merged) == {SYMBOL}
    assert merged[SYMBOL].observed_at == merged[SYMBOL].received_at == old
    assert not execute._fresh_collar_quotes(
        merged, max_age_seconds=120, now=now + pd.Timedelta(seconds=11)
    )
    with pytest.raises(plan.QuoteError):
        market.fetch_quotes({"NEARUSDT"})


@pytest.mark.parametrize(
    ("venue", "raw", "cap"),
    [
        (
            "binance",
            {
                "filters": [
                    {"filterType": "LOT_SIZE", "maxQty": ".004"},
                    {
                        "filterType": "MARKET_LOT_SIZE",
                        "stepSize": ".002",
                        "minQty": ".002",
                        "maxQty": ".002",
                    },
                ]
            },
            0.002,
        ),
        ("gate", {"order_size_max": "4"}, 0.004),
        (
            "bybit",
            {"lotSizeFilter": {"maxOrderQty": ".004", "maxMktOrderQty": ".002"}},
            0.002,
        ),
        ("okx", {"maxLmtSz": "4", "maxMktSz": "2"}, 0.002),
    ],
)
def test_native_maxima_are_converted_before_slicing(
    venue: str, raw: dict[str, Any], cap: float
) -> None:
    meta = _contract(venue, raw=raw)
    spec = plan._venue_spec(meta)
    assert spec.max_order_qty == 0.004 and spec.max_market_order_qty == cap
    assert spec.order_slices(0.012, 50000) == (cap,) * round(0.012 / cap)
    if venue == "binance":
        assert spec.quantity_multiplier == spec.min_order_qty == 0.002


@pytest.mark.parametrize("venue", VENUES)
def test_paper_restart_restores_positions_and_closes_on_cash_target(venue: str) -> None:
    flags = ["--venue", venue, "--paper-sim"]
    args = execute.parse_args(flags)
    assert execute.main(flags) == 0
    before = _read(args.state_file)["paper_account"]
    assert len(before["legs"]) == len(before["orders"]) == 2
    assert execute.main([*flags, "--force"]) == 0
    after = _read(args.state_file)["paper_account"]
    assert after["legs"] == before["legs"] and after["balance"] == before["balance"]
    args.targets_file.write_bytes(
        args.targets_file.read_bytes().splitlines()[0] + b"\n"
    )
    manifest = _read(args.manifest_file)
    manifest.update(
        signal_end_date="2026-10-08",
        index_end_date="2026-10-08",
        last_mark="2026-10-08T23:00:00+00:00",
    )
    manifest["targets_sha256"] = hashlib.sha256(
        args.targets_file.read_bytes()
    ).hexdigest()
    args.manifest_file.write_text(json.dumps(manifest))
    plan.main(flags)
    orders = _read(args.json_out.with_name("plan.json"))["plan"]["orders"]
    assert len(orders) == 2 and all(order["action"] == "CLOSE" for order in orders)
    assert execute.main([*flags, "--force"]) == 0
    closed = _read(args.state_file)["paper_account"]
    assert not closed["legs"] and closed["serial"] > before["serial"]
    assert len({row["orderId"] for row in closed["orders"]}) == 4
    assert not _read(args.json_out)["report"]["positions_after"]


def _stop(oid: str, qty: float, trigger: float = 105) -> dict[str, Any]:
    return dict(symbol=SYMBOL, orderId=oid, qty=qty, stopLoss=trigger,
                side="buy", posSide="short", reduceOnly=True, slTriggerBy="mark",
                slOrderType="market", status="live")


def _short(qty: float = 2) -> dict[str, Any]:
    return dict(symbol=SYMBOL, total=qty, avgPrice=100, posSide="short",
                marginMode="isolated", liquidationPrice=108)


def test_stop_safety_is_per_remaining_lot_and_per_trigger() -> None:
    check = executor.short_stop_symbol_issue
    split = [_stop("A", 1, 101), _stop("B", 1, 109)]
    assert check(_short(), split, expected_stop=105)
    assert not executor._venue_readback_short_stops(split, [_short()])
    assert check(_short(1_000_000), [_stop("A", 999_999.999)], expected_stop=105)
    assert check(_short(), [dict(_stop("A", 2), cumExecQty=0.001)], expected_stop=105)
    assert check(_short(), [_stop("A", 1), _stop("A", 1)], expected_stop=105)


@pytest.mark.parametrize("rejected", [True, False])
def test_amend_must_be_observed_before_cancel(rejected: bool) -> None:
    client = Mock(venue="bybit")
    rows = [_stop("A", 1), _stop("B", 1)]
    client.unfilled_strategy_orders.return_value = rows
    if rejected:
        client.modify_strategy_order.side_effect = ValueError("order pending")
    report = executor.ExecutionReport("2026-12-24")
    ownership = executor._StrategyOwnership({(SYMBOL, "A"), (SYMBOL, "B")})
    live, _, mutated = executor._reconcile_short_stop_orders(
        client, report, [_short()], expected_stops={SYMBOL: 105}, ownership=ownership
    )
    assert mutated and live == rows and client.unfilled_strategy_orders.call_count >= 2
    client.cancel_strategy_order.assert_not_called()
    assert report.failures


def test_emergency_read_retries_transient_get() -> None:
    client = Mock(venue="binance")
    client.current_positions.side_effect = [requests.Timeout(), [_short()]]
    assert executor._read_consistent_positions(
        client, lambda rows: None, sleep=lambda _: None, clock=lambda: 0
    ) == [_short()]


def test_prefix_alone_never_authorizes_cancellation() -> None:
    client = Mock(venue="bybit")
    client.unfilled_orders.return_value = [dict(symbol=SYMBOL, orderId="123",
        clientOid="a20" + "a" * 20 + "o" + "b" * 16, cumExecQty=0)]
    report = executor.ExecutionReport("2026-12-24")
    assert executor._preflight_unfilled_orders(client, report=report) == (False, False)
    client.cancel_order.assert_not_called()


def _triggered() -> tuple[dict[str, Any], dict[str, Any]]:
    stop = dict(_stop("S", 2), status="success", updatedTime=10000, executeOrderId="42")
    order = dict(symbol=SYMBOL, orderId="42", side="buy", posSide="short", reduceOnly=True,
                 qty=2, cumExecQty=2, avgPrice=105, createdTime=10001, orderStatus="filled",
                 feeDetail=[dict(feeCoin="USDT", fee=0.1)])
    return stop, order


def test_stop_requires_exact_child_and_consumes_once() -> None:
    strategy, child = _triggered()
    match = executor.match_venue_stop_fills
    unrelated = dict(child, orderId="41")
    fills, errors = match([strategy], [unrelated], known_order_ids=set())
    assert not fills and errors
    fills, errors = match([strategy, dict(strategy, orderId="S2")], [child, unrelated],
                          known_order_ids=set())
    assert [fill.order_id for fill in fills] == ["42"] and errors


def test_partial_stop_records_real_fee_and_residual() -> None:
    strategy, child = _triggered()
    child.update(orderStatus="cancelled", cumExecQty=1)
    child["feeDetail"].append(dict(feeCoin="BNB", fee=0.002))
    fills, errors = executor.match_venue_stop_fills([strategy], [child], known_order_ids=set())
    assert errors and len(fills) == 1
    assert fills[0].filled_size == 1 and fills[0].action == "REDUCE" and fills[0].is_partial
    assert fills[0].fee == 0.1 and fills[0].unvalued_fees == {"BNB": 0.002}


def test_scoped_merges_and_flat_recovered_exit() -> None:
    row = dict(venue="binance", symbol=SYMBOL, order_id="42", qty=1)
    rows = [row, dict(row, symbol="NEARUSDT"), dict(row, venue="okx"),
            dict(row, order_kind="strategy")]
    assert execute._merge_trade_rows(rows) == rows
    _, child = _triggered()
    assert executor._history_fill_action(child, []) == "CLOSE"
    assert executor._history_fill_action(child, [_short()]) == "REDUCE"


@pytest.mark.parametrize("side", [None, "", "net"])
def test_net_leverage_is_not_the_direction_of_a_flat_leg(side: str | None) -> None:
    row = dict(symbol=SYMBOL, posSide="long", configSide=side, marginMode="isolated", leverage=4)
    assert executor._leverage_error_from_settings(
        {"symbolConfigList": [row]}, symbol=SYMBOL, pos_side="short", leverage=4
    ) is None


def test_paper_equity_and_manifestless_replan() -> None:
    flags = ["--venue", "gate", "--paper-sim"]
    args = execute.parse_args(flags)
    args.manifest_file.unlink()
    plan.main([*flags, "--equity", "2500"])
    assert execute.main(flags) == 0
    assert _read(args.json_out)["report"]["equity_before"] == 2500
    plan.main(flags)
    with pytest.raises((ValueError, SystemExit), match="equity"):
        plan.main([*flags, "--equity", "2100"])


@pytest.mark.parametrize("venue", ["bitget", *VENUES])
def test_pending_child_survives_crash_and_utc_rollover(venue: str) -> None:
    path = Path("pending.json")
    key = execute._execution_key(configured_live_profile().spec, "2026-12-23", "2026-12-24", "digest")
    prefix = execute._attempt_client_oid_prefix(key, {}, account_fp="test-account")
    logical = executor._child_client_oid(prefix, tag_char="m", attempt=0, symbol=SYMBOL,
                                         side="buy", action="OPEN", pos_side="long", reduce_only=False)
    wire = logical if venue == "bitget" else wire_client_oid(venue, logical)
    client = Mock(venue=venue, spec=["venue", "wire_client_oid", "place_order", "order_history_all",
                                    "order_info", "current_positions"])
    client.wire_client_oid.return_value = wire
    record = execute._submission_recorder(path, key=key, account_fp="test-account", venue=venue,
                                          run_at=pd.Timestamp("2026-12-24T23:59:50Z"))

    def crash(**body: Any) -> None:
        pending = _read(path)["pending_submissions"][0]
        assert pending["symbol"] == SYMBOL and pending["logical_oid"] == logical == body["client_oid"]
        assert pending["wire_oid"] == wire and pending["execution_day"] == "2026-12-24"
        assert pending["attempt_key"] == key and pending["position_side"] == "long"
        raise SystemExit("injected exit after fill")

    client.place_order.side_effect = crash
    with pytest.raises(SystemExit, match="injected"):
        _smart(client, prefix=prefix, before_submit=record)
    state = _read(path)
    assert execute._attempt_client_oid_prefix(key, state, account_fp="test-account") != prefix
    assert logical in execute._known_logical_oids(state, pd.DataFrame())
    # The first restart cannot read any history. The following commit must
    # keep both the original scan boundary and the pending execution identity.
    failed = executor.ExecutionReport("2026-12-25")
    failed.failures.extend(execute._unresolved_submission_errors(state))
    execute._write_state(path, key, "failed", failed, account_fp="test-account",
                         run_at_utc="2026-12-25T00:00:15Z")
    assert _read(path)["pending_submissions"] == state["pending_submissions"]
    state = _read(path)
    row = dict(symbol=SYMBOL, orderId="123", clientOid=wire, orderStatus="filled", side="buy",
               posSide="net", qty="0.012", cumExecQty="0.012", avgPrice="50000", fee_pending=True)
    client.order_history_all.return_value = [row]
    client.order_info.return_value = dict(row, fee_pending=False, feeDetail=[dict(feeCoin="USDT", fee="0.19")])
    fills, errors = execute._recover_venue_stop_fills(
        client, journal=pd.DataFrame(), state=state, symbol_assets={SYMBOL: "bitcoin"},
        run_at=pd.Timestamp("2026-12-25T00:01Z"), long_only=True,
    )
    assert not errors and len(fills) == 1
    assert fills[0].client_oid == logical and fills[0].action == "OPEN" and fills[0].fee == 0.19
    assert client.order_info.call_args.kwargs["symbol"] == SYMBOL
    reconciled = executor.ExecutionReport("2026-12-25", fills=fills)
    execute._write_state(path, key, "ok", reconciled, account_fp="test-account")
    assert not _read(path).get("pending_submissions")


def test_cross_margin_has_no_isolated_balance_but_can_exit() -> None:
    client = Mock(venue="bybit")
    client.account_assets.return_value = dict(usdtEquity=1000, assets=[dict(coin="USDT", available=200)])
    client.current_positions.return_value = [dict(symbol=SYMBOL, posSide="long", total="0.01",
        avgPrice=49000, markPrice=50000, marginMode="cross", positionBalance=None)]
    account = plan.account_state_from_bitget(client, {"bitcoin": SYMBOL})
    close = plan.build_execution_plan(account, {}, {"bitcoin": plan._venue_spec(_contract())},
                                      {"bitcoin": 50000}, leverage=4)
    assert len(close.orders) == 1 and close.orders[0].reduce_only
    assert executor._live_position_margin_mode(client.current_positions(), symbol=SYMBOL, pos_side="long") == "cross"


def test_aggregated_history_and_same_id_different_symbols() -> None:
    client = Mock(venue="binance", spec=["venue", "order_history_all", "strategy_order_history"])
    _, order = _triggered()
    order.update(side="sell", posSide="long")
    client.order_history_all.return_value = [order, dict(order, symbol="NEARUSDT")]
    client.strategy_order_history.return_value = [dict(status="cancelled", orderId=i) for i in range(150)]
    fills, errors = execute._recover_venue_stop_fills(
        client, journal=pd.DataFrame(), state={}, symbol_assets={SYMBOL: "bitcoin", "NEARUSDT": "near"},
        run_at=pd.Timestamp("2026-12-25T00:01Z"),
    )
    assert not errors and {f.symbol for f in fills} == {SYMBOL, "NEARUSDT"}


def test_unknown_funding_csv_is_nullable() -> None:
    report = executor.ExecutionReport("2026-12-24", equity_before=1000, equity_after=1000)
    report.positions_after = [dict(_short(), markPrice=100, positionBalance=100)]
    entry = execute._journal_entry(report, signal_date="2026-12-24", run_at=pd.Timestamp("2026-12-25T01:00Z"),
                                   prev_equity=None, capital_flow=0, warnings=[])
    execute.upsert_entry(Path("journal.csv"), entry)
    with Path("journal.csv").open() as handle:
        row = next(csv.DictReader(handle))
    assert row["funding_observed"].lower() == "false" and row["funding_total"] == ""


@pytest.mark.parametrize("pending", [True, False])
def test_stop_history_delayed_fee_hydration_is_symbol_bound(pending: bool) -> None:
    stop, child = _triggered()
    client = Mock(venue="bybit", spec=["venue", "order_info", "order_history_all", "strategy_order_history"])
    client.order_history_all.return_value = [dict(
        child, fee_pending=pending, feeDetail=[] if pending else [dict(feeCoin="USDT", fee="0")],
    )]
    client.strategy_order_history.return_value = [stop]
    client.order_info.return_value = child
    fills, _ = execute._recover_venue_stop_fills(
        client, journal=pd.DataFrame(), state={}, symbol_assets={SYMBOL: "bitcoin"},
        run_at=pd.Timestamp("2026-12-25T00:01Z"),
    )
    assert len(fills) == 1 and fills[0].fee == 0.1
    client.order_info.assert_called_with(symbol=SYMBOL, order_id="42")


def test_pending_short_restarts_without_stop_and_closes_after_transient_read() -> None:
    client = Mock(venue="bybit", spec=["venue", "current_positions", "account_assets", "unfilled_orders",
        "unfilled_strategy_orders", "order_history", "place_order", "order_info", "account_settings",
        "set_leverage", "account_info", "hold_mode", "cancel_order", "set_margin"])
    client.account_assets.return_value = dict(usdtEquity="1000", assets=[dict(coin="USDT", balance="1000", available="800")])
    live = dict(_short(), markPrice="100", positionBalance=103, leverage=4)
    client.current_positions.side_effect = [[live], requests.Timeout(), [live], [live], [], [], [], [], []]
    client.unfilled_orders.return_value = []
    client.unfilled_strategy_orders.return_value = []
    client.order_history.return_value = []
    client.place_order.return_value = {"orderId": "42"}
    client.order_info.return_value = _triggered()[1]
    report = executor.execute_plan(
        client, replace(_opening_plan(), orders=[], margin_intents=[]),
        signal_date="2026-12-24", hold_mode="one_way_mode", leverage=4,
        pending_short_stops={SYMBOL: 105}, symbol_assets={SYMBOL: "bitcoin"},
        sleep=lambda _: None, clock=lambda: 0.0, fill_timeout_seconds=0,
    )
    assert [fill.action for fill in report.fills] == ["EMERGENCY_CLOSE"]
    assert not report.positions_after and not report.normalized_short_stops
    assert client.place_order.call_count == 1
    assert client.place_order.call_args.kwargs["reduce_only"]


def test_canceled_bybit_maker_id_cannot_be_replayed() -> None:
    client = Mock(venue="bybit")
    prefix = "a20" + "b" * 20
    first = executor._child_client_oid(prefix, tag_char="m", attempt=0, symbol=SYMBOL,
                  action="OPEN", side="buy", pos_side="long", reduce_only=False)
    client.place_order.side_effect = SystemExit("record first attempted child")
    with pytest.raises(SystemExit):
        _smart(client, prefix=prefix, used_client_ids={(SYMBOL, first)})
    assert client.place_order.call_args.kwargs["client_oid"] != first
    assert client.place_order.call_args.kwargs["time_in_force"] == "post_only"


def test_history_windows_and_explicit_incomplete_marker() -> None:
    class Page(list):
        complete = True

    client = Mock(spec=["order_history"], order_history=Mock(return_value=Page([{}] * 100)))
    rows = execute._history_range(client, 0, 8 * 86400_000)
    assert len(rows) == 200
    first, second = client.order_history.call_args_list
    assert first.kwargs["end_time_ms"] + 1 == second.kwargs["start_time_ms"] == 7 * 86400_000
    Page.complete = False
    client.order_history.return_value = Page()
    with pytest.raises(ValueError, match="truncated"):
        execute._history_range(client, 0, 100)


def test_late_zero_fee_repaired_on_original_day_without_second_fill() -> None:
    stop, child = _triggered()
    rows, errors = executor.match_venue_stop_fills([stop], [child], known_order_ids=set())
    assert not errors
    report = executor.ExecutionReport("2026-12-23", equity_before=1000, equity_after=1000,
                                      fills=[replace(rows[0], fee=0.0)])
    entry = execute._journal_entry(report, signal_date="2026-12-23", run_at=pd.Timestamp("2026-12-24T01:00Z"),
                                   prev_equity=None, capital_flow=0, warnings=[])
    path = Path("journal.csv")
    journal = execute.upsert_entry(path, entry)
    client = Mock(venue="okx", spec=["venue", "order_history_all", "strategy_order_history"])
    client.order_history_all.return_value = [child]
    client.strategy_order_history.return_value = [stop]
    for _ in range(2):
        assert execute._recover_venue_stop_fills(
            client, journal=journal, state={}, symbol_assets={SYMBOL: "bitcoin"},
            run_at=pd.Timestamp("2026-12-25T00:01Z"), journal_path=path,
        ) == ([], [])
    stored = execute.load_journal(path).iloc[0]
    assert stored["date"] == "2026-12-24" and stored["fees_today"] == 0.1
    assert [trade["fee"] for trade in json.loads(stored["trades"])] == [0.1]


def test_margin_release_rounds_toward_retaining_the_buffer() -> None:
    assert executor._margin_release_amount(Mock(venue="bybit"), 2.3456789) == 2.3456
    assert executor._margin_release_amount(Mock(venue="okx", margin_release_step="0.05"), 2.349) == 2.30


def test_paper_checkpoint_applies_new_mark_to_restored_short_once() -> None:
    contract = _contract("bybit")
    kwargs = dict(contracts=[contract], initial_equity=2000)
    original = DryRunVenueTradingClient("bybit", orderbook={SYMBOL: (99.9, 100.1)}, **kwargs)
    original.set_leverage(SYMBOL, 4, margin_mode="isolated")
    original.place_order(symbol=SYMBOL, side="sell", qty=1, margin_mode="isolated", order_type="market",
                         client_oid="a20" + "b" * 20 + "o" + "a" * 16, stop_loss=120,
                         sl_trigger_by="mark", sl_order_type="market")
    checkpoint = execute._paper_checkpoint(original, Mock(symbols={"bitcoin": SYMBOL}), initial_equity=2000)
    assert checkpoint["stops"]
    restored = DryRunVenueTradingClient("bybit", **kwargs)
    plan.restore_paper_account(restored, {"paper_account": checkpoint}, {SYMBOL: (124, 125)})
    assert not restored.current_positions() and not restored.unfilled_strategy_orders()
    assert len(restored._stop_history) == 1


@pytest.mark.parametrize("venue", VENUES)
def test_owned_short_paper_stop_survives_reconciliation(venue: str) -> None:
    meta = _contract(venue, raw={"instCategory": "1"} if venue == "okx" else {})
    client = DryRunVenueTradingClient(venue, contracts=[meta], orderbook={SYMBOL: (99.9, 100.1)})
    spec = plan._venue_spec(meta)
    opening = plan.build_execution_plan(plan.AccountState(1000, 1000, {}), {"bitcoin": -0.1},
                                        {"bitcoin": spec}, {"bitcoin": 100}, leverage=4,
                                        short_stop_loss_pct=0.2)
    report = executor.execute_plan(client, opening, signal_date="2026-12-24", leverage=4,
                   hold_mode=client.hold_mode(), require_isolated=True, symbol_assets={SYMBOL: "bitcoin"},
                   short_stop_loss_pct=0.2, contract_specs_by_symbol={SYMBOL: spec},
                   client_oid_prefix="a20" + "b" * 20, sleep=lambda _: None, clock=lambda: 0.0, fill_timeout_seconds=0)
    assert not report.failures, [f["error"] for f in report.failures]
    assert SYMBOL in report.normalized_short_stops and len(client.unfilled_strategy_orders()) == 1


def test_external_fill_does_not_delegate_order_cancellation() -> None:
    foreign = dict(symbol=SYMBOL, action="EXTERNAL_CLOSE", venue="binance",
                   order_id="89", client_oid="a20" + "c" * 20 + "o" + "a" * 16)
    journal = pd.DataFrame([{"trades": json.dumps([foreign])}])
    receipts = execute._strategy_identities(journal, venue="binance")
    assert not receipts["known_order_ids"] and not receipts["known_order_client_ids"]
    client = Mock(venue="binance")
    client.unfilled_orders.return_value = [dict(symbol=SYMBOL, orderId="90",
        clientOid=foreign["client_oid"], cumExecQty="0", orderStatus="live")]
    ok, mutated = executor._preflight_unfilled_orders(
        client, report=executor.ExecutionReport("2026-12-25"),
        order_ids=receipts["known_order_ids"], client_ids=receipts["known_order_client_ids"],
    )
    assert not ok and not mutated
    client.cancel_order.assert_not_called()


def test_bitget_preset_tolerance_is_limited_by_known_tick() -> None:
    spec = plan._venue_spec(_contract())
    stop = _stop("A", 2, 105 + spec.price_multiplier)
    del stop["reduceOnly"]
    assert executor.short_stop_symbol_issue(_short(), [stop], expected_stop=105, spec=spec)
    assert executor.short_stop_symbol_issue(_short(), [dict(stop, stopLoss=105)],
                                            expected_stop=105, spec=spec) is None


@pytest.mark.parametrize("liquidation", [None, "", "105", "104.99"])
def test_live_protection_requires_a_strict_liquidation_bound(liquidation: str | None) -> None:
    position = dict(_short(), liquidationPrice=liquidation)
    ownership = executor._StrategyOwnership({(SYMBOL, "A")})
    assert executor.short_stop_symbol_issue(
        position, [_stop("A", 2)], expected_stop=105, ownership=ownership, legacy=False,
    )
    assert not executor._venue_readback_short_stops(
        [_stop("A", 2)], [position], ownership=ownership, expected_stops={SYMBOL: 105}, legacy=False,
    )


def test_confirmed_zero_fee_survives_a_later_detail_timeout() -> None:
    _, child = _triggered()
    confirmed = dict(child, feeDetail=[dict(feeCoin="USDT", fee="0")])
    client = Mock(venue="bybit")
    client.order_info.side_effect = [confirmed, requests.Timeout()]
    hydrated = executor.hydrate_execution_fee(client, dict(child, feeDetail=[]))
    assert hydrated["feeDetail"] == confirmed["feeDetail"]
    assert executor._execution_fee(hydrated)[0] == 0.0
    assert client.order_info.call_count == 2


# Sign-off regressions. Only deterministic simulated accounts and local receipts.
_DAY = pd.Timestamp("2026-12-24T23:59:50Z")
_NEXT = pd.Timestamp("2026-12-25T00:01Z")


def _audit_client(venue: str, rows: list[dict[str, Any]]) -> Mock:
    client = Mock(
        venue=venue,
        spec=[
            "venue",
            "account_assets",
            "current_positions",
            "unfilled_orders",
            "unfilled_strategy_orders",
            "order_history_all",
            "strategy_order_history",
            "account_settings",
            "account_info",
            "set_margin",
            "set_leverage",
            "cancel_order",
            "modify_strategy_order",
            "cancel_strategy_order",
            "place_order",
            "order_info",
            "wire_client_oid",
        ],
    )
    client.wire_client_oid.side_effect = lambda logical: wire_client_oid(venue, logical)
    client.account_assets.return_value = dict(
        usdtEquity=1000, assets=[dict(coin="USDT", balance=1000, available=800)]
    )
    client.current_positions.return_value = [
        dict(
            _short(),
            asset="bitcoin",
            markPrice=100,
            leverage=4,
            totalFunding=0,
            positionBalance=103,
        )
    ]
    client.unfilled_orders.return_value = []
    client.unfilled_strategy_orders.return_value = rows
    client.order_history_all.return_value = []
    client.strategy_order_history.return_value = []
    client.modify_strategy_order.side_effect = ValueError("amend rejected")

    def fill(**body: Any) -> dict[str, str]:
        symbol = body["symbol"]
        if symbol == SYMBOL:
            client.current_positions.return_value = []
            client.unfilled_strategy_orders.return_value = []
        else:
            client.current_positions.return_value.append(
                dict(
                    _short(1),
                    symbol=symbol,
                    posSide="long",
                    positionBalance=51.5,
                    markPrice=100,
                )
            )
        ack = dict(orderId="42", clientOid=body["client_oid"])
        client.order_info.return_value = {
            **_triggered()[1],
            **ack,
            "symbol": symbol,
            "qty": body["qty"],
            "avgPrice": 100,
            "cumExecQty": body["qty"],
            "side": body["side"],
            "reduceOnly": body["reduce_only"],
            "posSide": body["pos_side"] or ("short" if symbol == SYMBOL else "long"),
        }
        return ack

    client.place_order.side_effect = fill
    return client


def _audit_execute(client: Mock, orders: list[Any], **changes: Any) -> Any:
    options = dict(
        signal_date="2026-12-23",
        hold_mode="one_way_mode",
        leverage=4,
        known_protected_short_stops={SYMBOL: 105},
        short_stop_loss_pct=0.05,
        symbol_assets={SYMBOL: "bitcoin", "ETHUSDT": "ethereum"},
        sleep=lambda _: None,
        clock=lambda: 0.0,
        fill_timeout_seconds=0,
    )
    options.update(changes)
    return executor.execute_plan(
        client, replace(_opening_plan(), orders=orders, margin_intents=[]), **options
    )


@pytest.mark.parametrize(
    "stops", [[], [_stop("A", 1, 101), _stop("B", 1, 109)], [_stop("A", 1.999)]]
)
@pytest.mark.parametrize("timeout", [False, True])
def test_signoff_unsafe_btc_blocks_eth_and_cannot_fall_back_to_journal(
    stops, timeout
) -> None:
    client = _audit_client("binance", stops)
    if timeout:
        client.unfilled_strategy_orders.side_effect = [
            stops,
            requests.Timeout(),
            [],
            [],
            [],
        ]
    buy = replace(
        _opening_plan().orders[0],
        asset="ethereum",
        symbol="ETHUSDT",
        size=1,
        price=100,
        notional=100,
    )
    report = _audit_execute(
        client, [buy], known_strategy_ids={(SYMBOL, s["orderId"]) for s in stops}
    )
    assert [call.kwargs["symbol"] for call in client.place_order.call_args_list] == [
        SYMBOL
    ]
    assert [f.action for f in report.fills] == ["EMERGENCY_CLOSE"]
    assert report.failures and not report.normalized_short_stops


@pytest.mark.parametrize("stops", [[], [_stop("A", 1, 101), _stop("B", 1, 109)]])
def test_signoff_maintenance_failed_second_read_cannot_resurrect_105(stops) -> None:
    client = _audit_client("binance", stops)
    client.unfilled_strategy_orders.side_effect = [
        stops,
        requests.Timeout(),
        [],
        [],
        [],
    ]
    report = _audit_execute(
        client, [], known_strategy_ids={(SYMBOL, s["orderId"]) for s in stops}
    )
    assert not report.normalized_short_stops and [f.action for f in report.fills] == [
        "EMERGENCY_CLOSE"
    ]


def test_signoff_safe_btc_allows_eth() -> None:
    client = _audit_client("binance", [_stop("A", 2)])
    buy = replace(
        _opening_plan().orders[0],
        asset="ethereum",
        symbol="ETHUSDT",
        size=1,
        price=100,
        notional=100,
    )
    report = _audit_execute(client, [buy], known_strategy_ids={(SYMBOL, "A")})
    assert [call.kwargs["symbol"] for call in client.place_order.call_args_list] == [
        "ETHUSDT"
    ]
    assert report.normalized_short_stops == {SYMBOL: 105}


@pytest.mark.parametrize("venue", ["binance", "okx", "bybit"])
@pytest.mark.parametrize("emergency", [True, False])
def test_signoff_crossed_hedge_exits_keep_reducing_intent(venue, emergency) -> None:
    client = _audit_client(venue, [])
    leg = "short" if emergency else "long"
    client.current_positions.return_value[0].update(
        posSide=leg, marginMode="cross", positionBalance=None
    )
    close = replace(
        _opening_plan().orders[0],
        action="CLOSE",
        side="sell",
        pos_side="long",
        reduce_only=True,
        size=2,
        price=100,
        notional=200,
    )
    report = _audit_execute(
        client, [] if emergency else [close], hold_mode="hedge_mode"
    )
    (sent,) = client.place_order.call_args_list
    assert sent.kwargs["pos_side"] == leg and sent.kwargs["margin_mode"] == "cross"
    assert sent.kwargs["reduce_only"] and not report.positions_after


@pytest.mark.parametrize(
    "bad",
    [
        dict(orderStatus="inactive"),
        dict(status="Deactivated"),
        dict(status="PartiallyFilled"),
        dict(positionIdx=1),
        dict(positionIdx=0),
        dict(posSide="long"),
    ],
)
def test_signoff_only_live_short_leg_counts(bad) -> None:
    position = dict(_short(), positionIdx=2)
    assert executor.short_stop_symbol_issue(
        position, [{**_stop("A", 2), **bad}], legacy=False
    )
    assert not executor.short_stop_symbol_issue(
        position, [dict(_stop("A", 2), positionIdx=2)], legacy=False
    )


def _pending_entry(
    venue: str, *, short: bool = False
) -> tuple[Path, str, dict[str, Any]]:
    path = Path("pending.json")
    key = execute._execution_key(
        configured_live_profile().spec, "2026-12-23", "2026-12-24", "digest"
    )
    prefix = execute._attempt_client_oid_prefix(key, {}, account_fp="offline")
    leg, side = ("short", "sell") if short else ("long", "buy")
    logical = executor._client_oid(
        prefix,
        purpose="order",
        symbol=SYMBOL,
        action="OPEN",
        side=side,
        pos_side=leg,
        reduce_only=False,
    )
    record = execute._submission_recorder(
        path, key=key, account_fp="offline", venue=venue, run_at=_DAY
    )
    record(
        dict(
            symbol=SYMBOL,
            logical_oid=logical,
            wire_oid=wire_client_oid(venue, logical),
            action="OPEN",
            asset="bitcoin",
            order_kind="order",
            side=side,
            position_side=leg,
            qty=1,
            expected_stop=120 if short else None,
            reduce_only=False,
        )
    )
    return path, key, _read(path)["pending_submissions"][0]


@pytest.mark.parametrize("venue", ["bitget", *VENUES])
def test_signoff_lost_post_lookup_cancel_blocks_restart(venue) -> None:
    client = _audit_client(venue, [])
    client.current_positions.return_value = []
    for method in (client.place_order, client.order_info, client.cancel_order):
        method.side_effect = requests.Timeout("response lost")
    path = Path("pending.json")
    key = execute._execution_key(
        configured_live_profile().spec, "2026-12-23", "2026-12-24", "digest"
    )
    prefix = execute._attempt_client_oid_prefix(key, {}, account_fp="offline")
    record = execute._submission_recorder(
        path, key=key, account_fp="offline", venue=venue, run_at=_DAY
    )
    outcome = _smart(client, prefix=prefix, before_submit=record)
    logical = client.place_order.call_args.kwargs["client_oid"]
    report = executor.ExecutionReport("2026-12-23", failures=outcome.failures)
    execute._write_state(
        path, key, "partial", report, account_fp="offline", run_at_utc=_DAY.isoformat()
    )
    state = _read(path)
    assert any(f.get("pending_oid") == logical for f in report.failures)
    assert state["pending_submissions"][0]["wire_oid"] == wire_client_oid(
        venue, logical
    )
    client.order_info.reset_mock()
    fills, errors = execute._recover_venue_stop_fills(
        client,
        journal=pd.DataFrame(),
        state=state,
        symbol_assets={SYMBOL: "bitcoin"},
        run_at=_NEXT,
        long_only=True,
    )
    assert not fills and errors[0]["pending_oid"] == logical
    assert client.order_info.call_args.kwargs["client_oid"] == logical


def _audit_journal(report, when=_DAY):
    return execute._journal_entry(
        report,
        signal_date="2026-12-23",
        run_at=when,
        prev_equity=None,
        capital_flow=0,
        warnings=[],
    )


@pytest.mark.parametrize("venue", ["binance", "okx"])
def test_signoff_reconcile_pins_live_stop_then_detects_cancellation(
    venue, monkeypatch
) -> None:
    monkeypatch.setenv("ATLAS20_TRACK_PROFILE", "ls104-g175-m090")
    args = execute.parse_args(["--venue", venue])
    key = execute._execution_key(args.spec, "2026-12-23", "2026-12-24", "digest")
    stop = dict(_stop("A", 1, 120), clientOid="child")
    client = _audit_client(venue, [stop])
    client.current_positions.return_value[0].update(total=1, liquidationPrice=145)
    entry = executor.OrderFill(
        "bitcoin",
        SYMBOL,
        "OPEN",
        "sell",
        120,
        1,
        1,
        100,
        100,
        0.1,
        "USDT",
        "7",
        "filled",
        position_side="short",
        requested_stop_loss=120,
        stop_trigger_by="mark",
        stop_order_type="market",
        venue=venue,
    )
    report = executor.ExecutionReport(
        "2026-12-23",
        equity_before=1000,
        equity_after=1000,
        positions_after=client.current_positions(),
        fills=[entry],
        normalized_short_stops={SYMBOL: 120},
        strategy_receipts=[
            dict(
                venue=venue,
                order_kind="strategy",
                symbol=SYMBOL,
                order_id="A",
                client_oid="child",
            )
        ],
    )
    execute.upsert_entry(args.journal_file, _audit_journal(report))
    event = execute._updated_active_event(
        track_spec=args.spec,
        signal_date=pd.Timestamp("2026-12-23"),
        target_identity="digest",
        target_weights={"bitcoin": -0.1},
        target_quantities={"bitcoin": 1},
        prices={"bitcoin": 100},
        execution_hint=_DAY,
        applied_at=_DAY.isoformat(),
        previous=None,
        report=report,
    )
    args.state_file.parent.mkdir(exist_ok=True, parents=True)
    for i in range(41):
        execute._write_state(
            args.state_file,
            key,
            "ok",
            report,
            account_fp="offline",
            active_event=event,
            run_at_utc=_DAY.isoformat(),
            mode="reconcile_only" if i else "execution",
        )
        report.strategy_receipts = []
        report.fills = []
    state = _read(args.state_file)
    assert (SYMBOL, "A") in execute._strategy_identities(pd.DataFrame(), state, venue)[
        "known_strategy_ids"
    ]
    for cancelled in (False, True):
        if cancelled:
            client.strategy_order_history.return_value = [
                dict(stop, status="cancelled")
            ]
            client.unfilled_strategy_orders.return_value = []
        code = execute._reconcile_live_stops_from_context(
            args,
            client=client,
            state=_read(args.state_file),
            symbol_assets={SYMBOL: "bitcoin"},
            account_fp="offline",
            run_at=_NEXT + pd.Timedelta(seconds=int(cancelled)),
        )
        assert code == int(cancelled)
        assert _read(args.json_out)["report"]["normalized_short_stops"] == (
            {} if cancelled else {SYMBOL: 120}
        )
    assert client.unfilled_strategy_orders.call_count >= 2
    assert not execute.protected_short_stops(execute.load_journal(args.journal_file))
    client.place_order.assert_not_called()


@pytest.mark.parametrize("venue", VENUES)
def test_signoff_cold_restart_attached_or_standalone_stop(venue) -> None:
    from atlas20.derivatives.venues_private import _stop_client

    path, _, intent = _pending_entry(venue, short=True)
    wire = intent["wire_oid"]
    link = (
        _stop_client(venue, SYMBOL, wire)
        if venue == "okx"
        else "separate-child"
        if venue == "bybit"
        else _stop_client(venue, SYMBOL, "7", "1000" if venue == "gate" else "1")
    )
    stop = dict(_stop("A", 1, 120), clientOid=link, wireClientOid=link)
    if venue == "bybit":
        stop.update(parentOrderLinkId=wire, positionIdx=0)
    client = _audit_client(venue, [stop])
    client.current_positions.return_value[0].update(total=1, liquidationPrice=145)
    client.order_history_all.return_value = [
        dict(
            symbol=SYMBOL,
            orderId="7",
            clientOid=wire,
            side="sell",
            posSide="short",
            qty=1,
            cumExecQty=1,
            avgPrice=100,
            orderStatus="filled",
            feeDetail=[dict(feeCoin="USDT", fee=0.1)],
        )
    ]
    client._contract = DryRunVenueTradingClient(
        venue, contracts=[_contract(venue)]
    )._contract
    state = _read(path)
    fills, errors = execute._recover_venue_stop_fills(
        client,
        journal=pd.DataFrame(),
        state=state,
        symbol_assets={SYMBOL: "bitcoin"},
        run_at=_NEXT,
    )
    assert not errors and len(fills) == 1
    report = _audit_execute(
        client,
        [],
        **execute._strategy_identities(pd.DataFrame(), state, venue),
        known_protected_short_stops={},
        short_stop_loss_pct=0.2,
    )
    assert report.normalized_short_stops == {SYMBOL: 120} and not report.failures
    client.place_order.assert_not_called()
    report.fills = fills
    journal = execute.upsert_entry(Path("recovered.csv"), _audit_journal(report, _NEXT))
    assert execute.protected_short_stops(journal) == {SYMBOL: 120}
    execute._write_state(
        path,
        intent["attempt_key"],
        "ok",
        report,
        account_fp="offline",
        run_at_utc=_NEXT.isoformat(),
    )
    known = execute._strategy_identities(journal, _read(path), venue)
    assert (SYMBOL, "A") in known["known_strategy_ids"]
    assert not _read(path).get("pending_stop_submissions")


@pytest.mark.parametrize("long_only", [False, True])
def test_signoff_midnight_books_only_increment_and_replay_is_idempotent(
    long_only,
) -> None:
    path, key, intent = _pending_entry("binance")
    client = _audit_client("binance", [])
    fill = executor.OrderFill(
        "bitcoin",
        SYMBOL,
        "OPEN",
        "buy",
        None,
        1,
        0.4,
        100,
        40,
        0.04,
        "USDT",
        "101",
        "partially_filled",
        position_side="long",
        client_oid=intent["logical_oid"],
        venue="binance",
    )
    report = executor.ExecutionReport(
        "2026-12-23", equity_before=1000, equity_after=1000, fills=[fill]
    )
    book = Path("journal.csv")
    journal = execute.upsert_entry(book, _audit_journal(report))
    execute._write_state(
        path, key, "partial", report, account_fp="offline", run_at_utc=_DAY.isoformat()
    )
    client.order_history_all.return_value = [
        dict(
            symbol=SYMBOL,
            orderId="101",
            clientOid=intent["wire_oid"],
            side="buy",
            posSide="long",
            orderStatus="filled",
            qty=1,
            cumExecQty=1,
            avgPrice=106,
            cumExecValue=106,
            updatedTime=int(_NEXT.timestamp() * 1000),
            feeDetail=[dict(feeCoin="USDT", fee=0.10)],
        )
    ]
    options = dict(
        state=_read(path),
        symbol_assets={SYMBOL: "bitcoin"},
        run_at=_NEXT,
        long_only=long_only,
    )
    recovered, errors = execute._recover_venue_stop_fills(
        client, journal=journal, **options
    )
    assert not errors and len(recovered) == 1
    delta = recovered[0]
    assert (
        delta.filled_size,
        delta.fee,
        delta.notional,
        delta.avg_price,
    ) == pytest.approx((0.6, 0.06, 66, 110))
    report.fills = recovered
    execute.upsert_entry(book, _audit_journal(report, _NEXT))
    journal = execute.load_journal(book)
    assert journal["fees_today"].sum() == pytest.approx(0.10)
    assert execute._recover_venue_stop_fills(client, journal=journal, **options) == (
        [],
        [],
    )
    assert execute.long_position_shortfalls(journal, {SYMBOL: 0.9}, [])


@pytest.mark.parametrize("status", ["Cancelled", "PartiallyFilledCanceled"])
def test_signoff_partial_cancelled_stop_preserves_requested_quantity(status) -> None:
    strategy, order = _triggered()
    strategy.update(qty=0.4, status=status)
    order.update(qty=2, cumExecQty=0.4, orderStatus=status)
    (fill,), errors = executor.match_venue_stop_fills(
        [strategy], [order], known_order_ids=set()
    )
    (residual,), _ = executor.match_venue_stop_fills(
        [strategy],
        [dict(order, qty=0.4)],
        known_order_ids=set(),
        short_quantities={SYMBOL: 2},
    )
    assert residual.action == "REDUCE" and residual.requested_size == 2
    assert (
        errors
        and fill.requested_size == 2
        and fill.action == "REDUCE"
        and fill.is_partial
    )
    assert not execute._completed_close_symbol(fill)


@pytest.mark.parametrize("symbol", ["LUNA", "LUNAUSDT", "LUNA-USDT-SWAP"])
def test_signoff_stale_terra_csv_is_rejected(symbol) -> None:
    path = Path("stale.csv")
    path.write_text(
        f"coin_id,panel_symbol,bitget_symbol,contract_status\nterra-luna,LUNA,{symbol},normal\n"
    )
    with pytest.raises((ValueError, SystemExit), match="terra-luna"):
        plan.load_symbol_map(path)


def _paper_flags(
    asset: str, ticker: str, price: float, weight: float = 0.2
) -> list[str]:
    plan.DEFAULT_SYMBOL_MAP.write_text(
        f"coin_id,panel_symbol,bitget_symbol\n{asset},{ticker},{ticker}USDT\n"
    )
    Path("prices.json").write_text(json.dumps({ticker + "USDT": price}))
    side = "short" if weight < 0 else "long"
    Path("custom.csv").write_text(
        "signal_date,execution_hint,asset,side,target_weight,action,change_weight\n"
        f"2026-12-22,2026-12-23 01:05:00+00:00,{asset},{side},{weight},OPEN,{weight}\n"
    )
    return [
        "--venue",
        "binance",
        "--paper-sim",
        "--prices-file",
        "prices.json",
        "--output-dir",
        "out",
        "--targets-file",
        "custom.csv",
        "--manifest-file",
        "absent.json",
    ]


def test_signoff_custom_paper_replan_reuses_execution_checkpoint() -> None:
    flags = _paper_flags("ethereum", "ETH", 1574.75)
    args = execute.parse_args(flags)
    plan.main([*flags, "--equity", "2375"])
    assert execute.main(flags) == 0
    plan.main(flags)
    assert _read(args.json_out.with_name("plan.json"))["plan"]["orders"] == []
    with pytest.raises((ValueError, SystemExit), match="equity"):
        plan.main([*flags, "--equity", "1111"])


@pytest.mark.parametrize("venue", VENUES)
def test_signoff_paper_crash_after_journal_cannot_lose_eth(monkeypatch, venue) -> None:
    flags = _paper_flags("ethereum", "ETH", 1574.75)
    flags[1] = venue
    args = execute.parse_args(flags)
    plan.main([*flags, "--equity", "2375"])
    with monkeypatch.context() as scoped:
        scoped.setattr(
            execute, "_write_state", Mock(side_effect=SystemExit("simulated crash"))
        )
        with pytest.raises(SystemExit, match="simulated crash"):
            execute._main(args)
    assert (
        json.loads(execute.load_journal(args.journal_file).iloc[-1]["trades"])[0]["qty"]
        == 0.301
    )
    assert float(_read(args.state_file)["paper_account"]["legs"]["ETHUSDT"][0]) == 0.301
    assert execute.main(flags) == 0
    assert len(_read(args.state_file)["paper_account"]["orders"]) == 1


@pytest.mark.parametrize("venue", VENUES)
def test_signoff_paper_repeat_commits_crossed_stop_once(monkeypatch, venue) -> None:
    monkeypatch.setenv("ATLAS20_TRACK_PROFILE", "ls104-g175-m090")
    flags = _paper_flags("bitcoin", "BTC", 50000, -0.2)
    flags[1] = venue
    args = execute.parse_args(flags)
    plan.main([*flags, "--equity", "2375"])
    assert execute.main(flags) == 0
    assert (
        float(_read(args.state_file)["paper_account"]["stops"][0]["stopLoss"]) == 59994
    )
    Path("prices.json").write_text(json.dumps({SYMBOL: 63000}))
    plan.main(flags)
    assert execute.main(flags) == 0
    assert not _read(args.state_file)["paper_account"]["legs"]
    Path("prices.json").write_text(json.dumps({SYMBOL: 50000}))
    assert execute.main(flags) == 0
    trades = json.loads(execute.load_journal(args.journal_file).iloc[-1]["trades"])
    assert [t["action"] for t in trades] == ["OPEN", "CLOSE"]


@pytest.mark.parametrize("price", [0.000003915, 0.000000421])
@pytest.mark.parametrize("venue", VENUES)
def test_signoff_micro_token_paper_grid_tracks_mark(price, venue) -> None:
    flags = _paper_flags("pepe", "PEPE", price)
    flags[1] = venue
    args = execute.parse_args(flags)
    plan.main([*flags, "--equity", "2375"])
    assert execute.main(flags) == 0
    result = _read(args.json_out)["report"]
    assert float(result["positions_after"][0]["markPrice"]) == pytest.approx(
        price, rel=1e-7, abs=0
    )
    assert abs(result["equity_after"] - 2375) < 0.25


@pytest.mark.parametrize("usdt", [0, 0.2])
def test_signoff_late_native_component_is_merged_once(usdt) -> None:
    stop, order = _triggered()
    fills, _ = executor.match_venue_stop_fills([stop], [order], known_order_ids=set())
    report = executor.ExecutionReport(
        "2026-12-23",
        equity_before=1000,
        equity_after=1000,
        fills=[replace(fills[0], fee=usdt)],
    )
    path = Path("fees.csv")
    journal = execute.upsert_entry(path, _audit_journal(report))
    client = _audit_client("binance", [])
    order["feeDetail"] = [dict(feeCoin="BNB", fee=0.003)] + (
        [dict(feeCoin="USDT", fee=usdt)] if usdt else []
    )
    client.order_history_all.return_value = [order]
    for _ in range(2):
        assert execute._recover_venue_stop_fills(
            client,
            journal=journal,
            state={},
            symbol_assets={SYMBOL: "bitcoin"},
            run_at=_NEXT,
            journal_path=path,
        ) == ([], [])
    stored = execute.load_journal(path).iloc[0]
    assert json.loads(stored["trades"])[0]["unvalued_fees"] == {"BNB": 0.003}
    assert stored["fees_today"] == usdt


def test_signoff_funding_observation_survives_unknown_retry() -> None:
    report = executor.ExecutionReport(
        "2026-12-23", equity_before=1000, equity_after=1000
    )
    entry = _audit_journal(report)
    prior = replace(entry, funding_total=2.4, funding_observed=True)
    merged = execute._merge_same_day_entry(prior.as_row(), entry)
    assert merged.funding_observed and merged.as_row()["funding_total"] == 2.4


@pytest.mark.parametrize("strategy", [True, False])
def test_signoff_exact_fourteen_days_has_no_singleton_history_window(strategy) -> None:
    client = Mock(
        venue="bitget", spec=["venue", "order_history", "strategy_order_history"]
    )
    read = client.strategy_order_history if strategy else client.order_history
    read.return_value = []
    execute._history_range(client, 0, 14 * 86400_000, strategy=strategy)
    windows = [
        (c.kwargs["start_time_ms"], c.kwargs["end_time_ms"])
        for c in read.call_args_list
    ]
    assert all(start < end and end - start <= 7 * 86400_000 for start, end in windows)
    assert windows[0][0] == 0 and windows[-1][1] == 14 * 86400_000
    assert all(left[1] + 1 == right[0] for left, right in zip(windows, windows[1:]))


@pytest.mark.parametrize("venue", VENUES)
def test_signoff_stop_identity_is_durable_before_submission(venue) -> None:
    from decimal import Decimal
    from types import SimpleNamespace
    from atlas20.derivatives.venues_private import _stop_client

    path, _, parent = _pending_entry(venue, short=True)
    wire = parent["wire_oid"]
    if venue in {"binance", "gate"}:
        size = 1000 if venue == "gate" else 1
        child = _stop_client(venue, SYMBOL, "7", str(size))

        def interrupted(order):
            assert _read(path)["pending_stop_submissions"][0]["wire_stop_oid"] == child
            raise SystemExit("accepted")

        adapter = SimpleNamespace(
            venue=venue,
            _trigger=interrupted,
            _protection={
                (SYMBOL, "7"): SimpleNamespace(entry=SimpleNamespace(client=wire))
            },
        )
        execute._bind_standalone_stop_recorder(adapter, path)
        with pytest.raises(SystemExit, match="accepted"):
            adapter._trigger(
                SimpleNamespace(
                    contract=SimpleNamespace(symbol=SYMBOL),
                    client=child,
                    size=Decimal(size),
                )
            )
    else:
        child = _stop_client(venue, SYMBOL, wire) if venue == "okx" else wire
    (saved,) = _read(path)["pending_stop_submissions"]
    assert saved["parent_oid"] == parent["logical_oid"] and saved["symbol"] == SYMBOL
    assert saved["wire_stop_oid"] == child and saved["logical_stop_oid"]
    identity = execute._strategy_identities(pd.DataFrame(), _read(path), venue)
    assert (SYMBOL, child) in identity["known_strategy_client_ids"]


@pytest.mark.parametrize("venue", VENUES)
@pytest.mark.parametrize("stage", ["upsert_entry", "_write_state"])
def test_micro_stopped_short_survives_paper_crash(venue, stage, monkeypatch) -> None:
    monkeypatch.setenv("ATLAS20_TRACK_PROFILE", "ls104-g175-m090")
    flags = _paper_flags("bitcoin", "BTC", 50000, -0.2)
    flags[1] = venue
    args = execute.parse_args(flags)
    plan.main([*flags, "--equity", "2375"])
    assert execute.main(flags) == 0
    Path("prices.json").write_text(json.dumps({SYMBOL: 63000}))
    plan.main(flags)
    with patch.object(execute, stage, side_effect=SystemExit("power loss")):
        with pytest.raises(SystemExit, match="power loss"):
            execute._main(args)
    assert _read(args.state_file)["pending_paper_entry"]["trades"][-1]["reason"] == "venue_strategy_stop"
    Path("prices.json").write_text(json.dumps({SYMBOL: 50000}))
    for retry in ([], [], ["--force"]):
        assert execute.main([*flags, *retry]) == 0
        state = _read(args.state_file)
        assert not state["paper_account"]["legs"] and not state.get("pending_paper_entry")
        trades = json.loads(execute.load_journal(args.journal_file).iloc[-1]["trades"])
        assert [t["action"] for t in trades] == ["OPEN", "CLOSE"]
        marker = state["active_event"]["stopped_symbols"][SYMBOL]
        assert marker["order_id"] == trades[1]["order_id"]
        assert marker["strategy_order_id"] == trades[1]["strategy_order_id"]
        assert marker["quantity"] == trades[1]["qty"]


def test_micro_journal_stops_respect_event_venue_and_trigger_time() -> None:
    event = dict(signal_date="2026-12-23", applied_at=_DAY.isoformat(), stopped_symbols={})
    close = dict(symbol=SYMBOL, side="buy", action="CLOSE", qty=1, order_id="42",
                 reason="venue_strategy_stop", triggered_at=_NEXT.isoformat(), venue="binance")
    journal = pd.DataFrame([
        dict(signal_date="2026-12-22", trades=json.dumps([close])),
        dict(signal_date=event["signal_date"], trades=json.dumps([
            dict(close, triggered_at=(_DAY - pd.Timedelta(days=1)).isoformat()),
            dict(close, venue="okx"), dict(close, reason="manual"),
        ])),
    ])
    assert execute._restore_journal_stops(event, journal, "binance") == event
    journal.at[1, "trades"] = json.dumps([dict(close, reason="", strategy_order_id="S", stop_loss=120)])
    restored = execute._restore_journal_stops(event, journal, "binance")
    assert restored["stopped_symbols"][SYMBOL]["strategy_order_id"] == "S"


@pytest.mark.parametrize("venue", ["binance", "okx"])
def test_micro_timeout_preserves_pinned_stop_until_definitive_read(venue, monkeypatch) -> None:
    monkeypatch.setenv("ATLAS20_TRACK_PROFILE", "ls104-g175-m090")
    args = execute.parse_args(["--venue", venue])
    key = execute._execution_key(args.spec, "2026-12-23", "2026-12-24", "digest")
    client = _audit_client(venue, [dict(_stop("A", 1, 120), clientOid="child")])
    client.current_positions.return_value[0].update(total=1, liquidationPrice=145)
    entry = executor.OrderFill(
        "bitcoin", SYMBOL, "OPEN", "sell", 120, 1, 1, 100, 100, 0.1, "USDT", "7", "filled",
        position_side="short", requested_stop_loss=120, stop_trigger_by="mark",
        stop_order_type="market", venue=venue,
    )
    report = executor.ExecutionReport(
        "2026-12-23", equity_before=1000, equity_after=1000, fills=[entry],
        positions_after=client.current_positions(), normalized_short_stops={SYMBOL: 120},
        strategy_receipts=[dict(venue=venue, symbol=SYMBOL, order_kind="strategy",
                                order_id="A", client_oid="child")],
    )
    execute.upsert_entry(args.journal_file, _audit_journal(report))
    event = execute._updated_active_event(
        track_spec=args.spec, signal_date=report.signal_date, target_identity="digest",
        target_weights={"bitcoin": -0.1}, target_quantities={"bitcoin": 1},
        prices={"bitcoin": 100}, execution_hint=_DAY, applied_at=_DAY.isoformat(), report=report,
    )
    args.state_file.parent.mkdir(parents=True, exist_ok=True)
    execute._write_state(args.state_file, key, "ok", report, account_fp="offline",
                         active_event=event, run_at_utc=_DAY.isoformat())

    def reconcile(seconds):
        return execute._reconcile_live_stops_from_context(
            args, client=client, state=_read(args.state_file), symbol_assets={SYMBOL: "bitcoin"},
            account_fp="offline", run_at=_NEXT + pd.Timedelta(seconds=seconds),
        )

    assert reconcile(0) == 0
    prior = _read(args.state_file)
    assert prior["active_stop_ownership"] == report.strategy_receipts
    client.unfilled_strategy_orders.side_effect = requests.Timeout("read timeout")
    for seconds in (1, 2):
        assert reconcile(seconds) == 1
        saved = _read(args.state_file)
        assert saved["active_stop_ownership"] == prior["active_stop_ownership"]
        assert saved["stop_reconciliation_through"] == prior["stop_reconciliation_through"]
        assert _read(args.json_out)["report"]["failures"]
        journal = execute.load_journal(args.journal_file)
        assert execute.protected_short_stops(journal) == {SYMBOL: 120}
    client.unfilled_strategy_orders.side_effect = None
    checked = _audit_execute(
        client, [], short_stop_loss_pct=0.2,
        known_protected_short_stops=execute.protected_short_stops(journal),
        **execute._strategy_identities(journal, saved, venue),
    )
    assert checked.normalized_short_stops == {SYMBOL: 120}
    assert not checked.failures
    reconcile(3)
    assert _read(args.json_out)["report"]["normalized_short_stops"] == {SYMBOL: 120}
    client.unfilled_strategy_orders.return_value = []
    assert reconcile(4) == 1
    assert not execute.protected_short_stops(execute.load_journal(args.journal_file))
    client.place_order.assert_not_called()


@pytest.mark.parametrize("initial_native", [0.0, 0.001])
@pytest.mark.parametrize("long_only", [True, False])
def test_micro_delayed_native_fee_across_midnight(initial_native, long_only) -> None:
    path, key, intent = _pending_entry("binance")
    client = _audit_client("binance", [])
    first = executor.OrderFill(
        "bitcoin", SYMBOL, "OPEN", "buy", None, 1, 0.4, 100, 40, 0.04, "USDT", "101",
        "partially_filled", position_side="long", client_oid=intent["logical_oid"], venue="binance",
        unvalued_fees={"BNB": initial_native} if initial_native else {},
    )
    report = executor.ExecutionReport("2026-12-23", equity_before=1000, equity_after=1000, fills=[first])
    book = Path("journal.csv")
    execute.upsert_entry(book, _audit_journal(report))
    execute._write_state(path, key, "partial", report, account_fp="offline", run_at_utc=_DAY.isoformat())
    history = dict(symbol=SYMBOL, orderId="101", clientOid=intent["wire_oid"], side="buy",
                   posSide="long", orderStatus="filled", qty=1, cumExecQty=1, avgPrice=106,
                   cumExecValue=106, updatedTime=int(_NEXT.timestamp() * 1000),
                   feeDetail=[dict(feeCoin="USDT", fee=0.10)])
    client.order_history_all.return_value = [history]

    def recover():
        return execute._recover_venue_stop_fills(
            client, journal=execute.load_journal(book), journal_path=book, state=_read(path),
            symbol_assets={SYMBOL: "bitcoin"}, run_at=_NEXT, long_only=long_only,
        )

    report.fills, errors = recover()
    assert not errors and len(report.fills) == 1
    assert report.fills[0].filled_size == pytest.approx(0.6)
    execute.upsert_entry(book, _audit_journal(report, _NEXT))
    history["feeDetail"].append(dict(feeCoin="BNB", fee=0.003))
    assert recover() == ([], [])
    corrected = book.read_bytes()
    assert recover() == ([], []) and book.read_bytes() == corrected
    journal = execute.load_journal(book)
    a, b = [json.loads(raw)[0] for raw in journal["trades"]]
    assert (a["qty"], b["qty"], b["cumulative_qty"]) == pytest.approx((0.4, 0.6, 1))
    assert list(journal["fees_today"]) == pytest.approx([0.04, 0.06])
    assert a.get("unvalued_fees", {}).get("BNB", 0) == initial_native
    assert b["unvalued_fees"] == pytest.approx({"BNB": 0.003 - initial_native})


def test_micro_split_fill_audit_reconciles_cumulative_history() -> None:
    from scripts import audit_live_track as audit

    first = dict(symbol=SYMBOL, order_id="101", side="buy", qty=0.4, avg_price=100, fee=0.04, notional=40)
    second = dict(first, qty=0.6, cumulative_qty=1, avg_price=110, fee=0.06, notional=66)
    other = dict(first, symbol="ETHUSDT")
    rows = audit._aggregate_order_trades([(first, False), (other, False), (second, True)])
    assert len(rows) == 2
    combined, recent = next((trade, flag) for trade, flag in rows if trade["symbol"] == SYMBOL)
    assert recent and (other, False) in rows
    assert (combined["qty"], combined["avg_price"], combined["fee"], combined["notional"]) == pytest.approx(
        (1, 106, 0.10, 106)
    )
    for qty in (1, 0.9):
        history = audit._order_index([dict(symbol=SYMBOL, orderId="101", side="buy", cumExecQty=qty,
                                           avgPrice=106, feeDetail=[dict(feeCoin="USDT", fee=0.1)])])
        issues, _, _ = audit._venue_order_reconciliation(
            combined, history, specs_by_symbol={}, flag_missing_recent=recent,
        )
        assert bool(issues) == (qty != 1)
    assert first["qty"] == 0.4 and second["qty"] == 0.6


@pytest.mark.parametrize("price", [0.000003915, 0.000000421])
def test_micro_gate_static_pepe_only_charges_maker_fee(price) -> None:
    flags = _paper_flags("pepe", "PEPE", price)
    flags[1] = "gate"
    args = execute.parse_args(flags)
    plan.main([*flags, "--equity", "2375"])
    assert execute.main(flags) == 0
    report = _read(args.json_out)["report"]
    (fill,) = report["fills"]
    assert fill["maker_filled_qty"] > 0
    paper_account = _read(args.state_file)["paper_account"]
    (paper_order,) = paper_account["orders"]
    fill_price = Decimal(str(fill["avg_price"]))
    limit_price = Decimal(str(paper_order["price"]))
    assert fill_price == limit_price
    assert fill_price <= limit_price  # A paper buy cannot fill above its maker limit.

    fee = Decimal(str(fill["fee"]))
    notional = Decimal(str(fill["notional"]))
    assert abs(fee - notional * Decimal("0.00004")) <= Decimal("1e-12")
    position = report["positions_after"][0]
    unrealised_pnl = Decimal(str(position["unrealisedPnl"]))
    mark_price = Decimal(str(position["markPrice"]))
    marked_notional = Decimal(str(fill["filled_size"])) * mark_price
    expected_unrealised_pnl = Decimal(str(fill["filled_size"])) * (
        mark_price - fill_price
    )
    quote = _read(args.json_out.with_name("plan.json"))["quotes"]["pepe"]
    assert quote["spread_bps"] == pytest.approx(2.0, abs=1e-9)
    expected_mark = Decimal(str(price))
    assert abs(Decimal(str(quote["mark_price"])) - expected_mark) <= (
        expected_mark * Decimal("1e-12")
    )
    assert abs(mark_price - expected_mark) <= expected_mark * Decimal("1e-12")
    assert abs(unrealised_pnl - expected_unrealised_pnl) <= Decimal("1e-9")
    assert unrealised_pnl > 0
    assert unrealised_pnl / marked_notional <= Decimal("0.0001") + Decimal("1e-12")
    expected_equity = Decimal("2375") + unrealised_pnl - fee
    assert (
        abs(Decimal(str(report["equity_after"])) - expected_equity)
        <= Decimal("1e-9")
    )
    assert execute.main(flags) == 0
    assert len(_read(args.state_file)["paper_account"]["orders"]) == 1

