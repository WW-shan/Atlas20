from __future__ import annotations

import argparse
import json
import sys

import pandas as pd
import pytest

from scripts import plan_live_execution
from atlas20.derivatives.execution import (
    AccountState,
    ContractSpec,
    build_execution_plan,
)
from scripts import execute_live_plan
from scripts.plan_live_execution import (
    format_execution_plan,
    load_symbol_map,
    missing_asset_mappings,
    symbol_to_asset_index,
    target_weights_from_book,
)


def test_dry_run_plan_displays_the_short_stop() -> None:
    plan = build_execution_plan(
        AccountState(equity=100.0, available_margin=100.0),
        {"near": -0.4},
        {"near": ContractSpec("NEARUSDT", min_order_qty=1.0, quantity_multiplier=1.0)},
        {"near": 5.0},
        short_stop_loss_pct=0.20,
    )

    message = format_execution_plan(
        plan,
        signal_date=pd.Timestamp("2026-11-13", tz="UTC"),
        execution_hint=pd.Timestamp("2026-11-14 03:00", tz="UTC"),
    )

    assert "止损 6" in message


def test_plan_message_distinguishes_event_date_from_data_evaluation_date() -> None:
    plan = build_execution_plan(
        AccountState(equity=100.0, available_margin=100.0),
        {},
        {},
        {},
    )

    message = format_execution_plan(
        plan,
        signal_date=pd.Timestamp("2026-11-06", tz="UTC"),
        signal_end_date=pd.Timestamp("2026-11-12", tz="UTC"),
        execution_hint=pd.Timestamp("2026-11-13 01:05", tz="UTC"),
        research_execution_hint=pd.Timestamp("2026-11-07 03:00", tz="UTC"),
    )

    assert "最新事件 2026-11-06" in message
    assert "数据评估日 2026-11-12" in message
    assert "建议执行 2026-11-13 01:05" in message
    assert "研究回测成交口径" not in message


def test_manifest_signal_end_date_uses_daily_execution_clock(tmp_path) -> None:
    from scripts.plan_live_execution import manifest_signal_end_date

    path = tmp_path / "manifest.json"
    path.write_text('{"signal_end_date": "2026-11-12"}', encoding="utf-8")

    assert manifest_signal_end_date(path) == pd.Timestamp("2026-11-12", tz="UTC")


def test_manifest_signal_end_date_can_use_the_already_validated_payload(
    tmp_path,
) -> None:
    from scripts.plan_live_execution import manifest_signal_end_date

    path = tmp_path / "manifest.json"
    path.write_text(
        json.dumps({"signal_end_date": "2026-11-20"}),
        encoding="utf-8",
    )

    result = manifest_signal_end_date(
        path,
        payload={"signal_end_date": "2026-11-12"},
    )

    assert result == pd.Timestamp("2026-11-12", tz="UTC")


def test_active_event_plan_quantities_use_the_frozen_event_sizes(tmp_path) -> None:
    from scripts.plan_live_execution import _active_event_plan_quantities

    target_identity = "target-hash"
    key = f"SPEC|2026-11-13|{target_identity}|2026-11-15"
    state = {
        "last_key": key,
        "last_status": "ok",
        "runs": [{"key": key, "status": "ok"}],
        "active_event": {
            "track_spec": "SPEC",
            "signal_date": "2026-11-13",
            "targets_sha256": target_identity,
            "target_weights": {"near": -0.125, "zcash": 0.125},
            "target_quantities": {"NEARUSDT": 10.0, "ZECUSDT": 2.0},
            "position_status": "ok",
        },
    }
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps(state), encoding="utf-8")

    quantities, partial = _active_event_plan_quantities(
        state_path,
        spec="SPEC",
        signal_date=pd.Timestamp("2026-11-13", tz="UTC"),
        target_identity=target_identity,
        targets={"near": -0.125, "zcash": 0.125},
        symbols_by_asset={"near": "NEARUSDT", "zcash": "ZECUSDT"},
    )

    assert quantities == {"near": -10.0, "zcash": 2.0}
    assert partial is False


def test_active_event_plan_quantities_reject_a_stale_target_book(tmp_path) -> None:
    from scripts.plan_live_execution import _active_event_plan_quantities

    key = "SPEC|2026-11-13|old-hash|2026-11-15"
    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps(
            {
                "last_key": key,
                "last_status": "ok",
                "runs": [{"key": key}],
                "active_event": {
                    "track_spec": "SPEC",
                    "signal_date": "2026-11-13",
                    "targets_sha256": "old-hash",
                    "target_weights": {"near": -0.125},
                    "target_quantities": {"NEARUSDT": 10.0},
                    "position_status": "ok",
                },
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(SystemExit, match="targets_sha256"):
        _active_event_plan_quantities(
            state_path,
            spec="SPEC",
            signal_date=pd.Timestamp("2026-11-13", tz="UTC"),
            target_identity="new-hash",
            targets={"near": -0.125},
            symbols_by_asset={"near": "NEARUSDT"},
        )


def test_active_event_plan_quantities_reject_an_old_event_on_a_new_target(
    tmp_path,
) -> None:
    from scripts.plan_live_execution import _active_event_plan_quantities

    key = "SPEC|2026-11-13|old-hash|2026-11-15"
    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps(
            {
                "last_key": key,
                "last_status": "ok",
                "runs": [{"key": key}],
                "active_event": {
                    "track_spec": "SPEC",
                    "signal_date": "2026-11-13",
                    "targets_sha256": "old-hash",
                    "target_weights": {"near": -0.125},
                    "target_quantities": {"NEARUSDT": 10.0},
                    "position_status": "ok",
                },
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(SystemExit, match="signal_date"):
        _active_event_plan_quantities(
            state_path,
            spec="SPEC",
            signal_date=pd.Timestamp("2026-11-20", tz="UTC"),
            target_identity="new-hash",
            targets={"near": -0.125},
            symbols_by_asset={"near": "NEARUSDT"},
        )


def test_active_event_plan_quantities_supports_a_cash_event(tmp_path) -> None:
    from scripts.plan_live_execution import _active_event_plan_quantities

    target_identity = "cash-target-hash"
    key = f"SPEC|2026-11-13|{target_identity}|2026-11-15"
    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps(
            {
                "last_key": key,
                "last_status": "ok",
                "runs": [{"key": key}],
                "active_event": {
                    "track_spec": "SPEC",
                    "signal_date": "2026-11-13",
                    "targets_sha256": target_identity,
                    "target_weights": {},
                    "target_quantities": {},
                    "position_status": "partial",
                },
            }
        ),
        encoding="utf-8",
    )

    quantities, partial = _active_event_plan_quantities(
        state_path,
        spec="SPEC",
        signal_date=pd.Timestamp("2026-11-13", tz="UTC"),
        target_identity=target_identity,
        targets={},
        symbols_by_asset={"near": "NEARUSDT"},
    )

    assert quantities == {}
    assert partial is True


def test_live_plan_requires_a_frozen_manifest_before_reading_market_files(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "plan_live_execution.py",
            "--live",
            "--manifest-file",
            str(tmp_path / "missing.json"),
        ],
    )
    monkeypatch.setattr(
        plan_live_execution,
        "load_symbol_map",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("market-file loading must not start without a live manifest")
        ),
    )

    with pytest.raises(SystemExit, match="manifest"):
        plan_live_execution.main()


@pytest.mark.parametrize("override", ["prices-file", "instruments-file"])
def test_live_plan_rejects_offline_market_overrides_before_loading_market_files(
    tmp_path, monkeypatch, override: str
) -> None:
    manifest = tmp_path / "manifest.json"
    manifest.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "plan_live_execution.py",
            "--live",
            "--manifest-file",
            str(manifest),
            f"--{override}",
            str(tmp_path / f"{override}.json"),
        ],
    )
    monkeypatch.setattr(
        plan_live_execution,
        "load_symbol_map",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("offline market overrides must be rejected first")
        ),
    )

    with pytest.raises(SystemExit, match=override):
        plan_live_execution.main()


def test_live_plan_parses_targets_from_the_manifest_bound_snapshot(
    tmp_path, monkeypatch
) -> None:
    from atlas20.derivatives.live_chain import file_sha256

    targets = tmp_path / "oos_targets.csv"
    targets.write_text(
        "signal_date,execution_hint,asset,target_weight,change_weight,action\n"
        "2026-11-13T00:00:00Z,2026-11-14T01:05:00Z,near,-0.125,-0.125,OPEN\n",
        encoding="utf-8",
    )
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "tracked_spec": "PR2026-11-LS45-H5-LS23-PROFITLOCK-STRONGER21",
                "frozen_config": {
                    **plan_live_execution.live_track_profile("ls45-g125").frozen_config
                },
                **plan_live_execution.live_track_profile(
                    "ls45-g125"
                ).manifest_top_level,
                "targets_file": targets.name,
                "targets_sha256": file_sha256(targets),
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        plan_live_execution,
        "load_symbol_map",
        lambda _path: {"near": "NEARUSDT"},
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "plan_live_execution.py",
            "--live",
            "--targets-file",
            str(targets),
            "--manifest-file",
            str(manifest),
        ],
    )

    def capture_snapshot(path, *, content=None):
        assert path == targets
        assert content == targets.read_bytes()
        raise SystemExit("target snapshot captured")

    monkeypatch.setattr(plan_live_execution, "load_latest_targets", capture_snapshot)

    with pytest.raises(SystemExit, match="target snapshot captured"):
        plan_live_execution.main()


def test_live_plan_requires_execution_state_when_latest_event_is_not_fresh(
    tmp_path, monkeypatch
) -> None:
    from atlas20.derivatives.live_chain import file_sha256

    targets = tmp_path / "oos_targets.csv"
    targets.write_text(
        "signal_date,execution_hint,asset,target_weight,change_weight,action\n"
        "2026-11-13T00:00:00Z,2026-11-14T01:05:00Z,near,-0.125,-0.125,OPEN\n",
        encoding="utf-8",
    )
    profile = plan_live_execution.live_track_profile("ls45-g125")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "tracked_spec": profile.spec,
                "frozen_config": profile.frozen_config,
                **profile.manifest_top_level,
                "signal_end_date": "2026-11-14",
                "index_end_date": "2026-11-14",
                "targets_file": targets.name,
                "targets_sha256": file_sha256(targets),
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        plan_live_execution,
        "load_symbol_map",
        lambda _path: {"near": "NEARUSDT"},
    )
    monkeypatch.setattr(
        plan_live_execution.requests,
        "Session",
        lambda: (_ for _ in ()).throw(
            AssertionError("network access must not start without the frozen event quantities")
        ),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "plan_live_execution.py",
            "--live",
            "--targets-file",
            str(targets),
            "--manifest-file",
            str(manifest),
        ],
    )

    with pytest.raises(SystemExit, match="execution-state-file"):
        plan_live_execution.main()


def _plan_profile_args(**overrides):
    from atlas20.derivatives.live_chain import LS104_G175_M090_SPEC

    values = {
        "spec": LS104_G175_M090_SPEC,
        "leverage": 4.0,
        "long_buffer": 0.50,
        "short_buffer": 0.50,
        "short_stop_loss_pct": 0.20,
        "max_gross_multiple": 1.75,
        "max_margin_utilization": 0.90,
        "cost_bps": 20.0,
        "min_rebalance_usdt": 5.0,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


@pytest.mark.parametrize(
    ("field", "forged_value", "arg_name"),
    [
        ("max_gross_multiple", 2.50, "max_gross_multiple"),
        ("long_buffer", 0.10, "long_buffer"),
        ("short_buffer", 0.10, "short_buffer"),
        ("short_stop_loss_pct", 0.05, "short_stop_loss_pct"),
        ("cost_bps", 0.0, "cost_bps"),
    ],
)
def test_plan_manifest_cannot_override_the_pinned_ls104_profile(
    field: str, forged_value: float, arg_name: str
) -> None:
    from atlas20.derivatives.live_chain import (
        LS104_G175_M090_FROZEN_CONFIG,
        LS104_G175_M090_MANIFEST_TOP_LEVEL,
        LS104_G175_M090_SPEC,
    )

    config = dict(LS104_G175_M090_FROZEN_CONFIG)
    top_level = dict(LS104_G175_M090_MANIFEST_TOP_LEVEL)
    if field in config:
        config[field] = forged_value
    if field in top_level:
        top_level[field] = forged_value
    if field == "max_gross_multiple":
        config["max_total_gross"] = forged_value
        top_level["max_total_gross"] = forged_value
    manifest = {
        "tracked_spec": LS104_G175_M090_SPEC,
        "frozen_config": config,
        **top_level,
    }

    issues = plan_live_execution._manifest_spec_issues(
        manifest,
        _plan_profile_args(**{arg_name: forged_value}),
    )

    assert issues


def test_plan_profile_pin_rejects_a_mutable_rebalance_threshold() -> None:
    args = _plan_profile_args(min_rebalance_usdt=999.0)

    issues = plan_live_execution._profile_argument_issues(args)

    assert any("min_rebalance_usdt" in issue for issue in issues)


def test_public_prices_reject_non_positive_and_non_finite_values(monkeypatch) -> None:
    monkeypatch.setattr(
        plan_live_execution,
        "get_json_with_retries",
        lambda *_args, **_kwargs: {
            "code": "00000",
            "data": [
                {"symbol": "BTCUSDT", "lastPrice": "0"},
                {"symbol": "NEARUSDT", "lastPrice": "-1"},
                {"symbol": "SOLUSDT", "lastPrice": "not-a-price"},
                {"symbol": "TRXUSDT", "lastPrice": "0.25"},
            ],
        },
    )

    prices = plan_live_execution.fetch_public_prices(object())

    assert prices == {"TRXUSDT": pytest.approx(0.25)}


def test_dry_run_plan_uses_the_0105_fill_for_live_and_research() -> None:
    plan = build_execution_plan(
        AccountState(equity=100.0, available_margin=100.0),
        {"near": 0.4},
        {"near": ContractSpec("NEARUSDT", min_order_qty=1.0, quantity_multiplier=1.0)},
        {"near": 5.0},
    )

    message = format_execution_plan(
        plan,
        signal_date=pd.Timestamp("2026-11-13", tz="UTC"),
        execution_hint=pd.Timestamp("2026-11-14 01:05", tz="UTC"),
        research_execution_hint=pd.Timestamp("2026-11-14 01:05", tz="UTC"),
    )

    assert "建议执行 2026-11-14 01:05 UTC / 北京 2026-11-14 09:05" in message
    assert "研究回测成交口径" not in message


def test_dry_run_plan_uses_only_the_single_execution_clock() -> None:
    plan = build_execution_plan(
        AccountState(equity=100.0, available_margin=100.0),
        {},
        {},
        {},
    )

    message = format_execution_plan(
        plan,
        signal_date=pd.Timestamp("2026-11-13", tz="UTC"),
        execution_hint=pd.Timestamp("2026-11-14 01:05", tz="UTC"),
        research_execution_hint=pd.Timestamp("2026-11-14 01:05", tz="UTC"),
    )

    assert "建议执行 2026-11-14 01:05 UTC / 北京 2026-11-14 09:05" in message
    assert "研究回测成交口径" not in message


def test_execute_cli_defaults_to_the_ls45_short_stop() -> None:
    args = execute_live_plan.parse_args([])

    assert args.short_stop_loss_pct == 0.20


class _AccountClient:
    def __init__(self, assets: dict, positions: list[dict]):
        self._assets = assets
        self._positions = positions

    def account_assets(self) -> dict:
        return self._assets

    def current_positions(self, **kwargs) -> list[dict]:
        return self._positions


def test_load_symbol_map_keeps_alias_targets_but_indexes_the_direct_asset(tmp_path):
    path = tmp_path / "symbol_map.csv"
    path.write_text(
        "coin_id,bitget_symbol,contract_status,reason\n"
        "matic-network,POLUSDT,normal,alias:POL\n"
        "polygon-ecosystem-token,POLUSDT,normal,direct\n"
        "waves,,missing,no Bitget USDT-M perpetual\n"
        "near,NEARUSDT,normal,direct\n",
        encoding="utf-8",
    )

    symbol_map = load_symbol_map(path)

    assert symbol_map == {
        "matic-network": "POLUSDT",
        "polygon-ecosystem-token": "POLUSDT",
        "near": "NEARUSDT",
    }
    assert symbol_to_asset_index(symbol_map) == {
        "POLUSDT": "polygon-ecosystem-token",
        "NEARUSDT": "near",
    }


def test_load_symbol_map_never_resolves_a_non_normal_contract(tmp_path):
    path = tmp_path / "symbol_map.csv"
    path.write_text(
        "coin_id,bitget_symbol,contract_status,reason\n"
        "near,NEARUSDT,offline,direct\n"
        "tron,TRXUSDT,normal,direct\n",
        encoding="utf-8",
    )

    assert load_symbol_map(path) == {"tron": "TRXUSDT"}


def test_live_symbol_map_canonicalizes_rebrand_targets(tmp_path):
    path = tmp_path / "symbol_map.csv"
    path.write_text(
        "coin_id,bitget_symbol,contract_status,reason\n"
        "matic-network,POLUSDT,normal,alias:POL\n"
        "polygon-ecosystem-token,POLUSDT,normal,direct\n",
        encoding="utf-8",
    )
    symbol_map = load_symbol_map(path)

    assert symbol_map.canonical_asset("matic-network") == "polygon-ecosystem-token"
    assert symbol_map.canonical_asset("polygon-ecosystem-token") == "polygon-ecosystem-token"


def test_target_weights_sum_aliases_on_the_same_venue_contract(tmp_path):
    path = tmp_path / "symbol_map.csv"
    path.write_text(
        "coin_id,bitget_symbol,contract_status,reason\n"
        "matic-network,POLUSDT,normal,alias:POL\n"
        "polygon-ecosystem-token,POLUSDT,normal,direct\n",
        encoding="utf-8",
    )
    symbol_map = load_symbol_map(path)
    book = pd.DataFrame(
        [
            {"asset": "matic-network", "target_weight": 0.1},
            {"asset": "polygon-ecosystem-token", "target_weight": 0.2},
        ]
    )

    assert target_weights_from_book(book, symbol_map) == {
        "polygon-ecosystem-token": pytest.approx(0.3)
    }


def test_missing_asset_mappings_fail_closed_before_symbol_fallback():
    assert missing_asset_mappings(
        {"tron": "TRXUSDT"},
        {"tron", "unmapped-target"},
    ) == ["unmapped-target"]


def test_account_equity_zero_does_not_fall_back_to_another_field():
    from scripts.plan_live_execution import account_state_from_bitget

    client = _AccountClient(
        assets={
            "usdtEquity": 0,
            "accountEquity": 100,
            "assets": [{"coin": "USDT", "available": "0"}],
        },
        positions=[],
    )

    account = account_state_from_bitget(client, {"near": "NEARUSDT"})

    assert account.equity == 0.0


def test_account_state_rejects_an_invalid_position_mark_price():
    import pytest

    from scripts.plan_live_execution import account_state_from_bitget

    client = _AccountClient(
        assets={"usdtEquity": "100", "assets": [{"coin": "USDT", "available": "25"}]},
        positions=[
            {
                "symbol": "NEARUSDT",
                "posSide": "long",
                "total": "10",
                "avgPrice": "5",
                "markPrice": "not-a-number",
                "positionBalance": "3",
            }
        ],
    )

    with pytest.raises(ValueError, match="markPrice"):
        account_state_from_bitget(client, {"near": "NEARUSDT"})


def test_account_state_rejects_a_non_positive_position_mark_price():
    import pytest

    from scripts.plan_live_execution import account_state_from_bitget

    client = _AccountClient(
        assets={"usdtEquity": "100", "assets": [{"coin": "USDT", "available": "25"}]},
        positions=[
            {
                "symbol": "NEARUSDT",
                "posSide": "long",
                "total": "10",
                "avgPrice": "5",
                "markPrice": "0",
                "positionBalance": "3",
            }
        ],
    )

    with pytest.raises(ValueError, match="markPrice"):
        account_state_from_bitget(client, {"near": "NEARUSDT"})


def test_account_state_rejects_a_non_positive_position_entry_price():
    import pytest

    from scripts.plan_live_execution import account_state_from_bitget

    client = _AccountClient(
        assets={"usdtEquity": "100", "assets": [{"coin": "USDT", "available": "25"}]},
        positions=[
            {
                "symbol": "NEARUSDT",
                "posSide": "long",
                "total": "10",
                "avgPrice": "0",
                "markPrice": "5",
                "positionBalance": "3",
            }
        ],
    )

    with pytest.raises(ValueError, match="avgPrice"):
        account_state_from_bitget(client, {"near": "NEARUSDT"})


def test_account_state_rejects_a_non_positive_position_margin():
    import pytest

    from scripts.plan_live_execution import account_state_from_bitget

    client = _AccountClient(
        assets={"usdtEquity": "100", "assets": [{"coin": "USDT", "available": "25"}]},
        positions=[
            {
                "symbol": "NEARUSDT",
                "posSide": "long",
                "total": "10",
                "avgPrice": "5",
                "markPrice": "5",
                "positionBalance": "0",
            }
        ],
    )

    with pytest.raises(ValueError, match="positionBalance"):
        account_state_from_bitget(client, {"near": "NEARUSDT"})


def test_account_state_rejects_an_unknown_position_side():
    from scripts.plan_live_execution import account_state_from_bitget

    client = _AccountClient(
        assets={"usdtEquity": "100", "assets": [{"coin": "USDT", "available": "25"}]},
        positions=[
            {
                "symbol": "NEARUSDT",
                "posSide": "long_typo",
                "total": "10",
                "avgPrice": "5",
                "markPrice": "5",
                "positionBalance": "3",
            }
        ],
    )

    with pytest.raises(ValueError, match="posSide"):
        account_state_from_bitget(client, {"near": "NEARUSDT"})


def test_target_gross_weight_uses_absolute_long_and_short_notionals():
    from scripts.plan_live_execution import target_gross_weight

    assert target_gross_weight({"near": 0.8, "tron": -0.45}) == pytest.approx(1.25)
    assert target_gross_weight({"near": 0.8, "tron": -0.5}) > 1.25


def test_plan_event_freshness_uses_the_latest_evaluated_data_day() -> None:
    signal_date = pd.Timestamp("2026-11-13", tz="UTC")

    assert plan_live_execution._target_event_is_fresh(
        signal_date, pd.Timestamp("2026-11-13", tz="UTC")
    )
    assert not plan_live_execution._target_event_is_fresh(
        signal_date, pd.Timestamp("2026-11-14", tz="UTC")
    )


def test_zero_ninety_margin_cap_keeps_a_full_ls104_book_almost_unscaled() -> None:
    from atlas20.derivatives.execution import ContractSpec

    account = AccountState(equity=500.0, available_margin=500.0)
    targets = {"long": 1.25, "short": -0.50}
    specs = {
        "long": ContractSpec("LONGUSDT", min_order_qty=0.0, quantity_multiplier=0.0),
        "short": ContractSpec("SHORTUSDT", min_order_qty=0.0, quantity_multiplier=0.0),
    }
    prices = {"long": 1.0, "short": 1.0}

    capped = build_execution_plan(
        account,
        targets,
        specs,
        prices,
        max_gross_exposure=1.75 * account.equity,
        max_margin_utilization=0.90,
        mirror_engine=True,
    )
    legacy = build_execution_plan(
        account,
        targets,
        specs,
        prices,
        max_gross_exposure=1.75 * account.equity,
        max_margin_utilization=0.85,
        mirror_engine=True,
    )

    assert capped.expected_gross_notional == pytest.approx(873.7864, abs=1e-4)
    assert legacy.expected_gross_notional == pytest.approx(825.2427, abs=1e-4)
    assert capped.expected_gross_notional > legacy.expected_gross_notional


def test_live_plan_rejects_restated_target_before_loading_market_files(
    tmp_path, monkeypatch
) -> None:
    from atlas20.derivatives.live_chain import (
        LS104_G175_M090_FROZEN_CONFIG,
        LS104_G175_M090_MANIFEST_TOP_LEVEL,
        LS104_G175_M090_SPEC,
        file_sha256,
    )

    targets = tmp_path / "oos_targets.csv"
    targets.write_text(
        "signal_date,execution_hint,asset,target_weight,change_weight,action\n"
        "2026-11-27T00:00:00Z,2026-11-28T01:05:00Z,avalanche-2,-0.125,-0.125,OPEN\n",
        encoding="utf-8",
    )
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "tracked_spec": LS104_G175_M090_SPEC,
                "frozen_config": LS104_G175_M090_FROZEN_CONFIG,
                **LS104_G175_M090_MANIFEST_TOP_LEVEL,
                "signal_end_date": "2026-11-27",
                "index_end_date": "2026-11-27",
                "targets_file": targets.name,
                "targets_sha256": file_sha256(targets),
            }
        ),
        encoding="utf-8",
    )
    state = tmp_path / "state.json"
    state.write_text(
        json.dumps(
            {
                "last_key": f"{LS104_G175_M090_SPEC}|2026-11-27|old-hash|2026-11-28",
                "last_status": "ok",
                "runs": [
                    {
                        "key": f"{LS104_G175_M090_SPEC}|2026-11-27|old-hash|2026-11-28",
                        "status": "ok",
                    }
                ],
                "active_event": {
                    "track_spec": LS104_G175_M090_SPEC,
                    "signal_date": "2026-11-27",
                    "targets_sha256": "old-hash",
                    "position_status": "ok",
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        plan_live_execution,
        "load_symbol_map",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("market files must not load for a restated target")
        ),
    )
    monkeypatch.setattr(
        plan_live_execution.requests,
        "Session",
        lambda: (_ for _ in ()).throw(
            AssertionError("network must not start for a restated target")
        ),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "plan_live_execution.py",
            "--live",
            "--spec",
            LS104_G175_M090_SPEC,
            "--targets-file",
            str(targets),
            "--manifest-file",
            str(manifest),
            "--execution-state-file",
            str(state),
            "--leverage",
            "4.0",
            "--max-gross-multiple",
            "1.75",
            "--max-margin-utilization",
            "0.90",
        ],
    )

    with pytest.raises(SystemExit, match="stale target event"):
        plan_live_execution.main()
