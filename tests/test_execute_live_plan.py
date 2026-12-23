from __future__ import annotations

import argparse
from pathlib import Path
from datetime import datetime, timezone
import json

import pytest
import pandas as pd

from atlas20.derivatives.execution import (
    AccountState,
    ExecutionPlan,
    MarginIntent,
    OrderIntent,
    PositionState,
)
from atlas20.derivatives.live_executor import ExecutionReport, OrderFill
from atlas20.derivatives.live_journal import JournalEntry
from atlas20.derivatives.quotes import ExecutionQuote, QuoteError
from scripts import execute_live_plan
from scripts.plan_live_execution import account_state_from_bitget


class _QuoteResponse:
    ok = True
    status_code = 200

    def json(self):
        return {
            "code": "00000",
            "msg": "success",
            "requestTime": 1_800_000_000_000,
            "data": [
                {
                    "symbol": "BTCUSDT",
                    "ts": "1799999999000",
                    "lastPrice": "100.0",
                    "markPrice": "100.1",
                    "bid1Price": "99.9",
                    "ask1Price": "100.2",
                    "bid1Size": "3.0",
                    "ask1Size": "2.0",
                }
            ],
        }


class _QuoteSession:
    def get(self, url, params, timeout):
        return _QuoteResponse()


class _PositionClient:
    def account_assets(self):
        return {"usdtEquity": "100", "assets": [{"coin": "USDT", "available": "100"}]}

    def current_positions(self):
        return [{"symbol": "TRXUSDT", "total": "1", "posSide": "long"}]


def test_live_quote_snapshot_returns_prices_and_execution_warnings() -> None:
    prices, quotes, warnings = execute_live_plan._live_quote_snapshot(
        _QuoteSession(),  # type: ignore[arg-type]
        {"BTCUSDT"},
        max_age_seconds=120.0,
        spread_warning_bps=20.0,
        mark_deviation_warning_bps=5.0,
        now=pd.Timestamp("2027-01-15T08:00:00Z"),
    )

    assert prices == {"BTCUSDT": pytest.approx(100.0)}
    assert quotes["BTCUSDT"].mark_price == pytest.approx(100.1)
    assert any("BTCUSDT" in warning for warning in warnings)


def test_stale_quote_for_a_held_leg_falls_back_to_the_venue_mark() -> None:
    quote = ExecutionQuote(
        symbol="NEARUSDT",
        last_price=5.0,
        mark_price=5.1,
        bid_price=4.9,
        ask_price=5.0,
        bid_size=10.0,
        ask_size=10.0,
        observed_at=pd.Timestamp("2026-01-01T00:00:00Z"),
        received_at=pd.Timestamp("2026-01-01T00:10:00Z"),
    )

    price, warning = execute_live_plan._held_position_price(
        "NEARUSDT",
        venue_mark=5.25,
        quotes={"NEARUSDT": quote},
        max_age_seconds=120.0,
    )

    assert price == pytest.approx(5.25)
    assert "stale" in warning.lower()


@pytest.mark.parametrize("quote_mode", ["stale", "ticker_error"])
def test_protect_only_uses_venue_mark_when_a_held_quote_is_unavailable(
    tmp_path: Path, monkeypatch, quote_mode: str
) -> None:
    from atlas20.derivatives.live_chain import (
        LS104_G175_M090_FROZEN_CONFIG,
        LS104_G175_M090_MANIFEST_TOP_LEVEL,
        LS104_G175_M090_SPEC,
    )

    class _StopAfterPrices(Exception):
        pass

    stale_quote = ExecutionQuote(
        symbol="NEARUSDT",
        last_price=5.0,
        mark_price=5.1,
        bid_price=4.9,
        ask_price=5.0,
        bid_size=10.0,
        ask_size=10.0,
        observed_at=pd.Timestamp("2026-01-01T00:00:00Z"),
        received_at=pd.Timestamp("2026-01-01T00:10:00Z"),
    )
    position = PositionState(
        asset="near",
        symbol="NEARUSDT",
        side="short",
        size=1.0,
        entry_price=5.0,
        mark_price=5.25,
        margin=2.0,
    )
    account = AccountState(
        equity=100.0,
        available_margin=100.0,
        positions={"near": position},
    )
    state = {
        "last_key": f"{LS104_G175_M090_SPEC}|2026-11-13|target-a|2026-11-15",
        "runs": [
            {
                "key": (
                    f"{LS104_G175_M090_SPEC}|2026-11-13|target-a|2026-11-15"
                )
            }
        ],
        "active_event": {
            "track_spec": LS104_G175_M090_SPEC,
            "signal_date": "2026-11-13",
            "targets_sha256": "target-a",
            "target_weights": {},
            "target_quantities": {},
        },
    }
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "tracked_spec": LS104_G175_M090_SPEC,
                "frozen_config": LS104_G175_M090_FROZEN_CONFIG,
                **LS104_G175_M090_MANIFEST_TOP_LEVEL,
                "targets_sha256": "target-a",
            }
        ),
        encoding="utf-8",
    )
    args = argparse.Namespace(
        live=True,
        spec=LS104_G175_M090_SPEC,
        state_file=tmp_path / "state.json",
        manifest_file=manifest,
        targets_file=tmp_path / "oos_targets.csv",
        symbol_map=tmp_path / "symbols.csv",
        journal_file=tmp_path / "journal.csv",
        max_quote_age_seconds=120.0,
        spread_warning_bps=50.0,
        mark_deviation_warning_bps=100.0,
        require_isolated=True,
        leverage=4.0,
        long_buffer=0.50,
        short_buffer=0.50,
        short_stop_loss_pct=0.20,
        max_gross_multiple=1.75,
        max_margin_utilization=0.90,
        cost_bps=20.0,
        catchup_hours=0.25,
        min_rebalance_usdt=5.0,
        equity_floor=20.0,
        max_mark_staleness_hours=30.0,
    )

    monkeypatch.setattr(execute_live_plan, "_read_state", lambda _path: state)
    monkeypatch.setattr(
        execute_live_plan,
        "load_symbol_map",
        lambda _path: {"near": "NEARUSDT"},
    )
    monkeypatch.setattr(
        execute_live_plan,
        "spec_symbol_universe",
        lambda _symbols: {"near": "NEARUSDT"},
    )
    monkeypatch.setattr(execute_live_plan.requests, "Session", lambda: object())
    monkeypatch.setattr(
        execute_live_plan,
        "fetch_public_instruments",
        lambda _session: [],
    )
    monkeypatch.setattr(
        execute_live_plan,
        "specs_from_instruments",
        lambda _rows, _symbols: {},
    )
    monkeypatch.setattr(
        execute_live_plan,
        "BitgetCredentials",
        type("_Credentials", (), {"from_env": staticmethod(lambda: object())}),
    )
    monkeypatch.setattr(
        execute_live_plan,
        "BitgetPrivateClient",
        lambda _credentials: type(
            "_Client", (), {"account_info": lambda self: {}}
        )(),
    )
    monkeypatch.setattr(
        execute_live_plan,
        "account_fingerprint",
        lambda _payload: "account-fingerprint",
    )
    monkeypatch.setattr(
        execute_live_plan,
        "account_state_binding_issue",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        execute_live_plan,
        "account_state_from_bitget",
        lambda *_args, **_kwargs: account,
    )
    monkeypatch.setattr(
        execute_live_plan,
        "missing_contract_specs",
        lambda *_args, **_kwargs: [],
    )
    monkeypatch.setattr(execute_live_plan, "load_journal", lambda _path: pd.DataFrame())
    monkeypatch.setattr(
        execute_live_plan,
        "_recover_venue_stop_fills",
        lambda *_args, **_kwargs: ([], []),
    )
    observed: dict[str, object] = {}

    def _quotes(*_args, required_symbols=None, **_kwargs):
        assert set(required_symbols or set()) == set()
        observed["required_symbols"] = set(required_symbols or set())
        if quote_mode == "ticker_error":
            raise QuoteError("ticker endpoint unavailable")
        return {}, {"NEARUSDT": stale_quote}, []

    monkeypatch.setattr(execute_live_plan, "_live_quote_snapshot", _quotes)
    monkeypatch.setattr(
        execute_live_plan,
        "_signed_event_target_quantities",
        lambda *_args, **_kwargs: {},
    )

    def _build_plan(_account, _weights, _specs, prices_by_asset, **_kwargs):
        observed["prices_by_asset"] = dict(prices_by_asset)
        raise _StopAfterPrices

    monkeypatch.setattr(execute_live_plan, "build_execution_plan", _build_plan)

    with pytest.raises(_StopAfterPrices):
        execute_live_plan._protect_only_main(args)

    assert observed["required_symbols"] == set()
    assert observed["prices_by_asset"] == {"near": pytest.approx(5.25)}


def test_protect_only_rejects_profile_parameter_drift_before_network(
    tmp_path: Path, monkeypatch
) -> None:
    from atlas20.derivatives.live_chain import LS104_G175_M090_SPEC

    args = argparse.Namespace(
        live=True,
        spec=LS104_G175_M090_SPEC,
        state_file=tmp_path / "state.json",
        symbol_map=tmp_path / "symbols.csv",
        journal_file=tmp_path / "journal.csv",
        leverage=4.0,
        max_gross_multiple=1.75,
        max_margin_utilization=0.90,
        long_buffer=0.50,
        short_buffer=0.50,
        short_stop_loss_pct=0.05,
        cost_bps=20.0,
        catchup_hours=0.25,
        max_quote_age_seconds=120.0,
        equity_floor=20.0,
        min_rebalance_usdt=5.0,
        max_mark_staleness_hours=30.0,
    )
    args.state_file.write_text(
        json.dumps(
            {
                "last_key": (
                    "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090"
                    "|2026-11-13|2026-11-15"
                ),
                "active_event": {
                    "track_spec": "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090",
                    "signal_date": "2026-11-13",
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        execute_live_plan,
        "load_symbol_map",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("network setup must not start with drifted profile parameters")
        ),
    )

    with pytest.raises(SystemExit, match="short_stop_loss_pct"):
        execute_live_plan._protect_only_main(args)


def _valid_manifest_payload(**overrides):
    from atlas20.derivatives.live_chain import (
        LS45_G125_FROZEN_CONFIG,
        LS45_G125_MANIFEST_TOP_LEVEL,
        LS45_G125_SPEC,
    )

    payload = {
        "tracked_spec": LS45_G125_SPEC,
        "frozen_config": LS45_G125_FROZEN_CONFIG,
        **LS45_G125_MANIFEST_TOP_LEVEL,
    }
    payload.update(overrides)
    return payload


def _manifest_args(**overrides):
    import argparse

    values = {
        "spec": "PR2026-11-LS45-H5-LS23-PROFITLOCK-STRONGER21",
        "max_gross_multiple": 1.25,
        "long_buffer": 0.50,
        "short_buffer": 0.50,
        "short_stop_loss_pct": 0.20,
        "cost_bps": 20.0,
        "leverage": 2.0,
        "max_margin_utilization": 0.85,
        "catchup_hours": 0.25,
        "max_quote_age_seconds": 120.0,
        "equity_floor": 20.0,
        "min_rebalance_usdt": 5.0,
        "max_mark_staleness_hours": 30.0,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def test_live_manifest_matches_the_pinned_ls45_spec() -> None:
    from atlas20.derivatives.live_chain import (
        LS45_G125_FROZEN_CONFIG,
        LS45_G125_MANIFEST_TOP_LEVEL,
        LS45_G125_SPEC,
    )

    manifest = {
        "tracked_spec": LS45_G125_SPEC,
        "frozen_config": LS45_G125_FROZEN_CONFIG,
        **LS45_G125_MANIFEST_TOP_LEVEL,
    }

    assert execute_live_plan._manifest_spec_issues(manifest, _manifest_args()) == []


def test_live_manifest_rejects_a_changed_profit_lock_horizon() -> None:
    from atlas20.derivatives.live_chain import (
        LS45_G125_FROZEN_CONFIG,
        LS45_G125_MANIFEST_TOP_LEVEL,
        LS45_G125_SPEC,
    )

    config = {
        **LS45_G125_FROZEN_CONFIG,
        "profit_lock_redistribution": {
            **LS45_G125_FROZEN_CONFIG["profit_lock_redistribution"],
            "recipient_confirmation_days": 7,
        },
    }
    manifest = {
        "tracked_spec": LS45_G125_SPEC,
        "frozen_config": config,
        **LS45_G125_MANIFEST_TOP_LEVEL,
    }

    issues = execute_live_plan._manifest_spec_issues(manifest, _manifest_args())

    assert any("profit_lock_redistribution" in issue for issue in issues)


def test_live_manifest_rejects_a_non_isolated_venue_leverage() -> None:
    from atlas20.derivatives.live_chain import (
        LS45_G125_FROZEN_CONFIG,
        LS45_G125_MANIFEST_TOP_LEVEL,
        LS45_G125_SPEC,
    )

    manifest = {
        "tracked_spec": LS45_G125_SPEC,
        "frozen_config": LS45_G125_FROZEN_CONFIG,
        **LS45_G125_MANIFEST_TOP_LEVEL,
    }

    issues = execute_live_plan._manifest_spec_issues(
        manifest, _manifest_args(leverage=3.0)
    )

    assert any("leverage=3" in issue for issue in issues)


def test_live_manifest_rejects_a_second_execution_clock() -> None:
    manifest = _valid_manifest_payload(execution_utc="03:00")

    issues = execute_live_plan._manifest_spec_issues(manifest, _manifest_args())

    assert any("execution_utc" in issue for issue in issues)


@pytest.mark.parametrize(
    ("arg_name", "value"),
    [
        ("catchup_hours", 6.0),
        ("max_quote_age_seconds", 86_400.0),
        ("equity_floor", 0.0),
        ("min_rebalance_usdt", 999.0),
        ("max_mark_staleness_hours", 999.0),
    ],
)
def test_live_profile_pin_rejects_mutable_safety_controls(
    arg_name: str, value: float
) -> None:
    cli_name = "--" + arg_name.replace("_", "-")
    args = execute_live_plan.parse_args(
        ["--live", "--require-isolated", cli_name, str(value)]
    )

    issues = execute_live_plan._profile_argument_issues(args)

    assert any(arg_name in issue for issue in issues)


def test_live_execution_rejects_a_data_fingerprint_mismatch(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("ATLAS20_TRACK_PROFILE", "ls45-g125")
    from atlas20.derivatives.data_audit import DataAuditReport
    from atlas20.derivatives.live_chain import file_sha256

    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            _valid_manifest_payload(
                signal_end_date="2026-11-13",
                index_end_date="2026-11-13",
                last_mark="2026-11-14T00:00:00+00:00",
                data_fingerprint="sha256:manifest",
                data_audit_passed=True,
                targets_file=execute_live_plan.DEFAULT_TARGETS_FILE.name,
                targets_sha256=file_sha256(execute_live_plan.DEFAULT_TARGETS_FILE),
            )
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        execute_live_plan,
        "audit_derivatives_data",
        lambda *args, **kwargs: DataAuditReport(
            passed=True,
            provenance={"fingerprint": "sha256:current"},
        ),
    )

    args = execute_live_plan.parse_args(
        ["--live", "--require-isolated", "--manifest-file", str(manifest), "--force"]
    )
    with pytest.raises(SystemExit, match="data_fingerprint"):
        execute_live_plan._main(args)


def test_live_execution_readiness_commitment_accepts_the_exact_pointer(
    tmp_path: Path,
) -> None:
    from atlas20.derivatives.live_chain import file_sha256

    ready = tmp_path / "latest_ready.json"
    payload = {
        "ready": True,
        "as_of": "2026-11-16",
        "fingerprint": "sha256:" + "a" * 64,
    }
    ready.write_text(json.dumps(payload), encoding="utf-8")
    manifest = {
        "executable_universe": {
            "source": str(ready),
            "source_sha256": "sha256:" + file_sha256(ready),
            "as_of": payload["as_of"],
            "fingerprint": payload["fingerprint"],
        }
    }

    issue = execute_live_plan._executable_universe_commitment_issue(
        manifest, current_ready_path=ready
    )

    assert issue is None


def test_live_execution_rejects_a_ready_pointer_changed_after_signal(
    tmp_path: Path,
) -> None:
    from atlas20.derivatives.live_chain import file_sha256

    ready = tmp_path / "latest_ready.json"
    ready.write_text(
        json.dumps(
            {
                "ready": True,
                "as_of": "2026-11-16",
                "fingerprint": "sha256:" + "a" * 64,
            }
        ),
        encoding="utf-8",
    )
    manifest = {
        "executable_universe": {
            "source": str(ready),
            "source_sha256": "sha256:" + file_sha256(ready),
            "as_of": "2026-11-16",
            "fingerprint": "sha256:" + "a" * 64,
        }
    }
    ready.write_text(
        json.dumps(
            {
                "ready": True,
                "as_of": "2026-11-17",
                "fingerprint": "sha256:" + "b" * 64,
            }
        ),
        encoding="utf-8",
    )

    issue = execute_live_plan._executable_universe_commitment_issue(
        manifest, current_ready_path=ready
    )

    assert issue is not None
    assert "changed after the signal" in issue


def test_live_execution_checks_ready_pointer_after_acquiring_the_lock(
    tmp_path: Path, monkeypatch
) -> None:
    ready = tmp_path / "latest_ready.json"
    ready.write_text(
        json.dumps(
            {
                "ready": True,
                "as_of": "2026-11-17",
                "fingerprint": "sha256:" + "b" * 64,
            }
        ),
        encoding="utf-8",
    )
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            _valid_manifest_payload(
                executable_universe={
                    "source": str(ready),
                    "source_sha256": "sha256:" + "a" * 64,
                    "as_of": "2026-11-16",
                    "fingerprint": "sha256:" + "a" * 64,
                }
            )
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(execute_live_plan, "DEFAULT_TOP50_READY", ready)
    monkeypatch.setattr(execute_live_plan, "_read_state", lambda _path: {})
    monkeypatch.setattr(
        execute_live_plan, "_require_existing_state_payload", lambda *_args: None
    )
    monkeypatch.setattr(
        execute_live_plan, "_require_state_track", lambda *_args: None
    )
    args = execute_live_plan.parse_args(
        ["--live", "--require-isolated", "--manifest-file", str(manifest)]
    )

    with pytest.raises(SystemExit, match="executable universe changed"):
        execute_live_plan._main(args)


def test_live_execution_parses_targets_from_the_manifest_bound_snapshot(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("ATLAS20_TRACK_PROFILE", "ls45-g125")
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
            _valid_manifest_payload(
                targets_file=targets.name,
                targets_sha256=file_sha256(targets),
            )
        ),
        encoding="utf-8",
    )
    args = execute_live_plan.parse_args(
        [
            "--live",
            "--require-isolated",
            "--targets-file",
            str(targets),
            "--manifest-file",
            str(manifest),
        ]
    )

    def capture_snapshot(path, *, content=None):
        assert path == targets
        assert content == targets.read_bytes()
        raise SystemExit("target snapshot captured")

    monkeypatch.setattr(execute_live_plan, "load_latest_targets", capture_snapshot)

    with pytest.raises(SystemExit, match="target snapshot captured"):
        execute_live_plan._main(args)


@pytest.mark.parametrize("force", [False, True])
def test_executor_refuses_restated_target_for_an_already_applied_signal_date(
    tmp_path: Path, monkeypatch, force: bool
) -> None:
    monkeypatch.setenv("ATLAS20_TRACK_PROFILE", "ls104-g175-m090")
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
            _valid_manifest_payload(
                tracked_spec=LS104_G175_M090_SPEC,
                frozen_config=LS104_G175_M090_FROZEN_CONFIG,
                **LS104_G175_M090_MANIFEST_TOP_LEVEL,
                targets_file=targets.name,
                targets_sha256=file_sha256(targets),
                data_fingerprint="sha256:test",
                data_audit_passed=True,
                last_mark="2026-11-29T00:00:00+00:00",
            )
        ),
        encoding="utf-8",
    )
    state = {
        "active_event": {
            "track_spec": LS104_G175_M090_SPEC,
            "signal_date": "2026-11-27",
            "targets_sha256": "ea13cf9259083d8e3d3fb31ea0a91dce2472b348af318f38d555d6f4447da33e",
            "position_status": "ok",
        }
    }
    monkeypatch.setattr(execute_live_plan, "_read_state", lambda _path: state)
    monkeypatch.setattr(
        execute_live_plan,
        "_require_existing_state_payload",
        lambda *_args: None,
    )
    monkeypatch.setattr(execute_live_plan, "_require_state_track", lambda *_args: None)
    monkeypatch.setattr(
        execute_live_plan,
        "fetch_public_instruments",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("network setup must not start for a restated applied event")
        ),
    )
    monkeypatch.setattr(
        execute_live_plan,
        "_executable_universe_commitment_issue",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        execute_live_plan,
        "audit_derivatives_data",
        lambda *_args, **_kwargs: type(
            "_Audit",
            (),
            {
                "passed": True,
                "hard_failures": [],
                "provenance": {"fingerprint": "sha256:test"},
            },
        )(),
    )
    monkeypatch.setattr(
        execute_live_plan,
        "build_execution_plan",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("planner must not run for a restated applied event")
        ),
    )
    monkeypatch.setattr(
        execute_live_plan,
        "execute_plan",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("executor must not run for a restated applied event")
        ),
    )
    argv = [
        "--live",
        "--require-isolated",
        "--spec",
        LS104_G175_M090_SPEC,
        "--targets-file",
        str(targets),
        "--manifest-file",
        str(manifest),
        "--state-file",
        str(tmp_path / "state.json"),
        "--leverage",
        "4.0",
        "--max-gross-multiple",
        "1.75",
        "--max-margin-utilization",
        "0.90",
        "--allow-late-execution",
        "--allow-stale-signal",
    ]
    if force:
        argv.append("--force")

    with pytest.raises(SystemExit, match="stale target event"):
        execute_live_plan._main(execute_live_plan.parse_args(argv))


def test_unmapped_live_position_fails_closed() -> None:
    with pytest.raises(RuntimeError, match="not in the frozen symbol map"):
        account_state_from_bitget(_PositionClient(), {"near": "NEARUSDT"})  # type: ignore[arg-type]


def test_state_is_not_marked_complete_when_journal_write_fails(tmp_path: Path) -> None:
    journal_path = tmp_path / "journal.csv"
    journal_path.mkdir()
    state_path = tmp_path / "state.json"
    entry = JournalEntry(
        date="2026-10-31",
        run_at_utc="2026-10-31T03:06:16+00:00",
        signal_date="2026-10-30",
        equity=100.0,
        position_value=0.0,
        cash=100.0,
        day_pnl=0.0,
        day_return=0.0,
        fees_today=0.0,
        funding_total=0.0,
        unrealised_pnl=0.0,
    )

    persist = getattr(execute_live_plan, "_persist_run_result")
    with pytest.raises(OSError):
        persist(
            json_out=tmp_path / "latest.json",
            payload={"status": "ok"},
            journal_file=journal_path,
            entry=entry,
            state_file=state_path,
            key="SPEC|2026-10-30|2026-10-31",
            status="ok",
            report=ExecutionReport(signal_date="2026-10-30"),
        )

    assert not state_path.exists()


def test_live_execution_rejects_corrupt_state_before_loading_targets(
    tmp_path: Path, monkeypatch
) -> None:
    state_path = tmp_path / "state.json"
    state_path.write_text('{"last_key":', encoding="utf-8")
    args = execute_live_plan.parse_args(
        ["--live", "--state-file", str(state_path)]
    )
    loaded_targets = False

    def fail_if_targets_are_loaded(*_args, **_kwargs):
        nonlocal loaded_targets
        loaded_targets = True
        raise AssertionError("target loading must not start with corrupt state")

    monkeypatch.setattr(execute_live_plan, "load_latest_targets", fail_if_targets_are_loaded)

    with pytest.raises(ValueError, match="execution state"):
        execute_live_plan._main(args)

    assert loaded_targets is False


def test_live_execution_rejects_state_from_a_different_track_before_loading_targets(
    tmp_path: Path, monkeypatch
) -> None:
    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps(
            {
                "last_key": (
                    "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090"
                    "|2026-11-13|target-a|2026-11-15"
                ),
                "active_event": {
                    "track_spec": "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090",
                    "signal_date": "2026-11-13",
                },
            }
        ),
        encoding="utf-8",
    )
    args = execute_live_plan.parse_args(
        ["--live", "--state-file", str(state_path)]
    )
    loaded_targets = False

    def fail_if_targets_are_loaded(*_args, **_kwargs):
        nonlocal loaded_targets
        loaded_targets = True
        raise AssertionError("target loading must not start with cross-track state")

    monkeypatch.setattr(execute_live_plan, "load_latest_targets", fail_if_targets_are_loaded)

    with pytest.raises(SystemExit, match="track"):
        execute_live_plan._main(args)

    assert loaded_targets is False


def test_live_execution_rejects_an_existing_empty_state_before_loading_targets(
    tmp_path: Path, monkeypatch
) -> None:
    state_path = tmp_path / "state.json"
    state_path.write_text("{}", encoding="utf-8")
    args = execute_live_plan.parse_args(
        ["--live", "--require-isolated", "--state-file", str(state_path)]
    )
    loaded_targets = False

    def fail_if_targets_are_loaded(*_args, **_kwargs):
        nonlocal loaded_targets
        loaded_targets = True
        raise AssertionError("target loading must not start with an empty state file")

    monkeypatch.setattr(execute_live_plan, "load_latest_targets", fail_if_targets_are_loaded)

    with pytest.raises(SystemExit, match="empty"):
        execute_live_plan._main(args)

    assert loaded_targets is False


def test_live_execution_rejects_nonempty_state_without_active_event_before_network(
    tmp_path: Path, monkeypatch
) -> None:
    """A historical state without an active event is corrupt, not a delayed event."""

    state_path = tmp_path / "state.json"
    key = (
        "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090"
        "|2026-11-13|old-target|2026-11-15"
    )
    state_path.write_text(
        json.dumps({"last_key": key, "runs": [{"key": key}], "last_status": "ok"}),
        encoding="utf-8",
    )
    args = execute_live_plan.parse_args(
        [
            "--allow-stale-signal",
            "--spec",
            "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090",
            "--manifest-file",
            str(tmp_path / "missing-manifest.json"),
            "--state-file",
            str(state_path),
        ]
    )

    monkeypatch.setattr(
        execute_live_plan,
        "load_latest_targets",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("target loading must not start without an active event")
        ),
    )

    with pytest.raises(SystemExit, match="active_event"):
        execute_live_plan._main(args)


def test_cross_track_state_is_rejected_before_persisting_any_run_artifact(
    tmp_path: Path,
) -> None:
    state_path = tmp_path / "state.json"
    original_state = {
        "last_key": "PR2026-11-LS45-H5-LS23-PROFITLOCK-STRONGER21|old",
        "last_status": "ok",
    }
    state_path.write_text(json.dumps(original_state), encoding="utf-8")
    journal_path = tmp_path / "journal.csv"
    latest_path = tmp_path / "latest.json"
    entry = JournalEntry(
        date="2026-11-15",
        run_at_utc="2026-11-15T01:06:00+00:00",
        signal_date="2026-11-13",
        equity=500.0,
        position_value=0.0,
        cash=500.0,
        day_pnl=0.0,
        day_return=0.0,
        fees_today=0.0,
        funding_total=0.0,
        unrealised_pnl=0.0,
    )

    with pytest.raises(ValueError, match="track"):
        execute_live_plan._persist_run_result(
            json_out=latest_path,
            payload={"status": "ok"},
            journal_file=journal_path,
            entry=entry,
            state_file=state_path,
            key=(
                "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090"
                "|2026-11-13|target-a|2026-11-15"
            ),
            status="ok",
            report=ExecutionReport(signal_date="2026-11-13"),
        )

    assert not latest_path.exists()
    assert not journal_path.exists()
    assert json.loads(state_path.read_text(encoding="utf-8")) == original_state


def test_protect_only_rejects_state_from_a_different_track_before_network(
    tmp_path: Path, monkeypatch
) -> None:
    from atlas20.derivatives.live_chain import LS104_G175_M090_SPEC

    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps(
            {
                "last_key": "PR2026-11-LS45-H5-LS23-PROFITLOCK-STRONGER21|old",
                "active_event": {
                    "track_spec": "PR2026-11-LS45-H5-LS23-PROFITLOCK-STRONGER21",
                    "signal_date": "2026-11-13",
                },
            }
        ),
        encoding="utf-8",
    )
    args = argparse.Namespace(
        live=True,
        spec=LS104_G175_M090_SPEC,
        state_file=state_path,
        symbol_map=tmp_path / "symbols.csv",
        journal_file=tmp_path / "journal.csv",
        leverage=4.0,
        max_gross_multiple=1.75,
        max_margin_utilization=0.90,
        long_buffer=0.50,
        short_buffer=0.50,
        short_stop_loss_pct=0.20,
        cost_bps=20.0,
        catchup_hours=0.25,
        max_quote_age_seconds=120.0,
        equity_floor=20.0,
        min_rebalance_usdt=5.0,
        max_mark_staleness_hours=30.0,
    )
    monkeypatch.setattr(
        execute_live_plan,
        "load_symbol_map",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("network setup must not start with cross-track state")
        ),
    )

    with pytest.raises(SystemExit, match="track"):
        execute_live_plan._protect_only_main(args)


def test_protect_only_rejects_an_active_event_not_bound_to_the_manifest(
    tmp_path: Path, monkeypatch
) -> None:
    from atlas20.derivatives.live_chain import (
        LS104_G175_M090_FROZEN_CONFIG,
        LS104_G175_M090_MANIFEST_TOP_LEVEL,
        LS104_G175_M090_SPEC,
    )

    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "tracked_spec": LS104_G175_M090_SPEC,
                "frozen_config": LS104_G175_M090_FROZEN_CONFIG,
                **LS104_G175_M090_MANIFEST_TOP_LEVEL,
                "targets_sha256": "manifest-target",
            }
        ),
        encoding="utf-8",
    )
    state_path = tmp_path / "state.json"
    key = f"{LS104_G175_M090_SPEC}|2026-11-13|stale-target|2026-11-15"
    state_path.write_text(
        json.dumps(
            {
                "last_key": key,
                "runs": [{"key": key}],
                "active_event": {
                    "track_spec": LS104_G175_M090_SPEC,
                    "signal_date": "2026-11-13",
                    "targets_sha256": "stale-target",
                },
            }
        ),
        encoding="utf-8",
    )
    args = argparse.Namespace(
        live=True,
        spec=LS104_G175_M090_SPEC,
        state_file=state_path,
        manifest_file=manifest,
        targets_file=tmp_path / "oos_targets.csv",
        symbol_map=tmp_path / "symbols.csv",
        journal_file=tmp_path / "journal.csv",
        leverage=4.0,
        max_gross_multiple=1.75,
        max_margin_utilization=0.90,
        long_buffer=0.50,
        short_buffer=0.50,
        short_stop_loss_pct=0.20,
        cost_bps=20.0,
        catchup_hours=0.25,
        max_quote_age_seconds=120.0,
        equity_floor=20.0,
        min_rebalance_usdt=5.0,
        max_mark_staleness_hours=30.0,
    )
    monkeypatch.setattr(
        execute_live_plan,
        "load_symbol_map",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("network setup must not start with a stale active event")
        ),
    )

    with pytest.raises(SystemExit, match="targets_sha256"):
        execute_live_plan._protect_only_main(args)


def test_reconcile_only_rejects_state_from_a_different_track_before_network(
    tmp_path: Path, monkeypatch
) -> None:
    from atlas20.derivatives.live_chain import LS104_G175_M090_SPEC

    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps(
            {
                "last_key": "PR2026-11-LS45-H5-LS23-PROFITLOCK-STRONGER21|old",
                "active_event": {
                    "track_spec": "PR2026-11-LS45-H5-LS23-PROFITLOCK-STRONGER21",
                    "signal_date": "2026-11-13",
                },
            }
        ),
        encoding="utf-8",
    )
    args = execute_live_plan.parse_args(
        [
            "--live",
            "--reconcile-only",
            "--spec",
            LS104_G175_M090_SPEC,
            "--state-file",
            str(state_path),
            "--symbol-map",
            str(tmp_path / "symbols.csv"),
        ]
    )
    monkeypatch.setattr(
        execute_live_plan,
        "load_symbol_map",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("network setup must not start with cross-track state")
        ),
    )

    with pytest.raises(SystemExit, match="track"):
        execute_live_plan._reconcile_only_main(args)


def test_state_track_issue_rejects_non_empty_state_without_a_key() -> None:
    issue = execute_live_plan._state_track_issue(
        {"account_fingerprint": "account-a"},
        "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090",
    )

    assert issue is not None
    assert "last_key" in issue


def test_state_track_issue_rejects_a_malformed_track_key() -> None:
    spec = "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090"

    issue = execute_live_plan._state_track_issue(
        {
            "last_key": f"{spec}|old",
            "runs": [{"key": f"{spec}|old"}],
        },
        spec,
    )

    assert issue is not None
    assert "malformed" in issue


def test_state_track_issue_rejects_an_invalid_run_date() -> None:
    spec = "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090"

    issue = execute_live_plan._state_track_issue(
        {
            "last_key": f"{spec}|2026-11-13|target-a|not-a-date",
            "runs": [{"key": f"{spec}|2026-11-13|target-a|not-a-date"}],
        },
        spec,
    )

    assert issue is not None
    assert "invalid date" in issue


def test_state_track_issue_rejects_cross_track_run_history() -> None:
    spec = "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090"
    current = f"{spec}|2026-11-13|target-a|2026-11-15"

    issue = execute_live_plan._state_track_issue(
        {
            "last_key": current,
            "runs": [
                {"key": current},
                {
                    "key": (
                        "PR2026-11-LS45-H5-LS23-PROFITLOCK-STRONGER21"
                        "|2026-11-13|target-b|2026-11-15"
                    )
                },
            ],
        },
        spec,
    )

    assert issue is not None
    assert "runs[1]" in issue
    assert "another track" in issue


def test_state_track_issue_rejects_cross_track_active_event() -> None:
    spec = "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090"
    current = f"{spec}|2026-11-13|target-a|2026-11-15"

    issue = execute_live_plan._state_track_issue(
        {
            "last_key": current,
            "runs": [{"key": current}],
            "active_event": {
                "track_spec": "PR2026-11-LS45-H5-LS23-PROFITLOCK-STRONGER21",
                "signal_date": "2026-11-13",
                "targets_sha256": "target-a",
            },
        },
        spec,
    )

    assert issue is not None
    assert "active_event" in issue
    assert "another track" in issue


def test_state_track_issue_rejects_active_event_without_a_track_identity() -> None:
    spec = "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090"
    current = f"{spec}|2026-11-13|target-a|2026-11-15"

    issue = execute_live_plan._state_track_issue(
        {
            "last_key": current,
            "runs": [{"key": current}],
            "active_event": {"signal_date": "2026-11-13"},
        },
        spec,
    )

    assert issue is not None
    assert "active_event" in issue
    assert "track" in issue


def test_state_track_issue_requires_a_runs_array() -> None:
    spec = "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090"

    issue = execute_live_plan._state_track_issue(
        {
            "last_key": f"{spec}|2026-11-13|target-a|2026-11-15",
            "runs": None,
        },
        spec,
    )

    assert issue is not None
    assert "runs" in issue


@pytest.mark.parametrize("override", ["prices-file", "instruments-file"])
def test_live_execution_rejects_offline_market_overrides_before_loading_targets(
    tmp_path: Path, monkeypatch, override: str
) -> None:
    args = execute_live_plan.parse_args(
        [
            "--live",
            "--require-isolated",
            f"--{override}",
            str(tmp_path / f"{override}.json"),
        ]
    )
    loaded_targets = False

    def fail_if_targets_are_loaded(*_args, **_kwargs):
        nonlocal loaded_targets
        loaded_targets = True
        raise AssertionError("offline market overrides must be rejected before target loading")

    monkeypatch.setattr(execute_live_plan, "load_latest_targets", fail_if_targets_are_loaded)

    with pytest.raises(SystemExit, match=override):
        execute_live_plan._main(args)

    assert loaded_targets is False


def test_state_is_persisted_before_notification_and_leaves_telegram_unsent_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from atlas20.derivatives.live_chain import LS104_G175_M090_SPEC

    state_path = tmp_path / "state.json"
    entry = JournalEntry(
        date="2026-10-31",
        run_at_utc="2026-10-31T03:06:16+00:00",
        signal_date="2026-10-30",
        equity=100.0,
        position_value=0.0,
        cash=100.0,
        day_pnl=0.0,
        day_return=0.0,
        fees_today=0.0,
        funding_total=0.0,
        unrealised_pnl=0.0,
    )

    def fail_publication(**kwargs: object) -> None:
        assert state_path.exists()
        raise RuntimeError("newer execution evidence")

    monkeypatch.setattr(execute_live_plan, "publish_capital_handoff", fail_publication)

    def fail_notification() -> None:
        assert state_path.exists()
        raise RuntimeError("telegram unavailable")

    persist = getattr(execute_live_plan, "_persist_run_result")
    run_key = f"{LS104_G175_M090_SPEC}|2026-10-30|sha|2026-10-31"
    persist(
        json_out=tmp_path / "latest.json",
        payload={"status": "ok"},
        journal_file=tmp_path / "journal.csv",
        entry=entry,
        state_file=state_path,
        key=run_key,
        status="ok",
        report=ExecutionReport(signal_date="2026-10-30"),
        notify=fail_notification,
    )

    persisted = execute_live_plan._read_state(state_path)
    assert persisted["last_key"] == run_key
    assert persisted["last_status"] == "ok"
    assert persisted.get("telegram_sent_key") is None
    assert "telegram unavailable" in persisted["telegram_last_error"]
    assert "newer execution evidence" in persisted["handoff_publication_warning"]
    assert len(persisted["runs"]) == 1


def test_persisted_state_records_the_bitget_account_fingerprint(tmp_path: Path) -> None:
    entry = JournalEntry(
        date="2026-10-31",
        run_at_utc="2026-10-31T03:06:16+00:00",
        signal_date="2026-10-30",
        equity=100.0,
        position_value=0.0,
        cash=100.0,
        day_pnl=0.0,
        day_return=0.0,
        fees_today=0.0,
        funding_total=0.0,
        unrealised_pnl=0.0,
    )
    state_path = tmp_path / "state.json"

    execute_live_plan._persist_run_result(
        json_out=tmp_path / "latest.json",
        payload={"status": "ok"},
        journal_file=tmp_path / "journal.csv",
        entry=entry,
        state_file=state_path,
        key="SPEC|2026-10-30|2026-10-31",
        status="ok",
        report=ExecutionReport(signal_date="2026-10-30"),
        account_fp="account-fingerprint",
    )

    latest = json.loads((tmp_path / "latest.json").read_text(encoding="utf-8"))
    assert latest["run_at_utc"] == entry.run_at_utc
    assert json.loads(state_path.read_text(encoding="utf-8"))["account_fingerprint"] == "account-fingerprint"


def test_successful_notification_records_the_sent_execution_key(tmp_path: Path) -> None:
    entry = JournalEntry(
        date="2026-10-31",
        run_at_utc="2026-10-31T03:06:16+00:00",
        signal_date="2026-10-30",
        equity=100.0,
        position_value=0.0,
        cash=100.0,
        day_pnl=0.0,
        day_return=0.0,
        fees_today=0.0,
        funding_total=0.0,
        unrealised_pnl=0.0,
    )
    state_path = tmp_path / "state.json"
    key = "SPEC|2026-10-30|target-hash|2026-10-31"
    sent: list[bool] = []

    execute_live_plan._persist_run_result(
        json_out=tmp_path / "latest.json",
        payload={"status": "ok"},
        journal_file=tmp_path / "journal.csv",
        entry=entry,
        state_file=state_path,
        key=key,
        status="ok",
        report=ExecutionReport(signal_date="2026-10-30"),
        notify=lambda: sent.append(True),
    )

    assert sent == [True]
    assert json.loads(state_path.read_text(encoding="utf-8"))["telegram_sent_key"] == key


def test_same_day_retry_preserves_the_earlier_filled_trade(tmp_path: Path) -> None:
    from atlas20.derivatives.live_journal import load_journal

    journal_path = tmp_path / "journal.csv"
    state_path = tmp_path / "state.json"
    base = {
        "date": "2026-10-31",
        "run_at_utc": "2026-10-31T03:06:16+00:00",
        "signal_date": "2026-10-30",
        "equity": 100.0,
        "position_value": 0.0,
        "cash": 100.0,
        "day_pnl": 0.0,
        "day_return": 0.0,
        "funding_total": 0.0,
        "unrealised_pnl": 0.0,
    }
    first = JournalEntry(
        **base,
        fees_today=0.06,
        trades=[
            {
                "order_id": "order-1",
                "symbol": "NEARUSDT",
                "action": "OPEN",
                "side": "buy",
                "qty": 10.0,
                "fee": 0.06,
                "status": "filled",
            }
        ],
        notes=["first attempt"],
    )
    second = JournalEntry(
        **{**base, "run_at_utc": "2026-10-31T04:06:16+00:00"},
        fees_today=0.0,
        trades=[],
        notes=["retry completed"],
    )

    persist = execute_live_plan._persist_run_result
    persist(
        json_out=tmp_path / "latest.json",
        payload={"status": "partial"},
        journal_file=journal_path,
        entry=first,
        state_file=state_path,
        key="SPEC|2026-10-30|2026-10-31",
        status="partial",
        report=ExecutionReport(signal_date="2026-10-30"),
    )
    persist(
        json_out=tmp_path / "latest.json",
        payload={"status": "ok"},
        journal_file=journal_path,
        entry=second,
        state_file=state_path,
        key="SPEC|2026-10-30|2026-10-31",
        status="ok",
        report=ExecutionReport(signal_date="2026-10-30"),
    )

    row = load_journal(journal_path).iloc[0]
    assert json.loads(row["trades"])[0]["order_id"] == "order-1"
    assert row["fees_today"] == pytest.approx(0.06)
    assert json.loads(row["notes"]) == ["first attempt", "retry completed"]


def test_same_day_retry_carries_prior_flow_and_adds_only_new_flow(tmp_path: Path) -> None:
    from atlas20.derivatives.live_journal import append_capital_flow, load_journal, upsert_entry

    journal_path = tmp_path / "journal.csv"
    flow_path = tmp_path / "capital_flows.csv"
    append_capital_flow(
        flow_path,
        timestamp_utc="2026-11-04T10:00:00+00:00",
        amount_usdt=400.0,
        note="deposit",
    )
    upsert_entry(
        journal_path,
        JournalEntry(
            date="2026-11-04",
            run_at_utc="2026-11-04T11:00:00+00:00",
            signal_date="2026-11-03",
            equity=500.0,
            position_value=0.0,
            cash=500.0,
            day_pnl=None,
            day_return=None,
            fees_today=0.0,
            funding_total=0.0,
            unrealised_pnl=0.0,
            capital_flow=400.0,
            notes=["外部资金流 +400.00 USDT（已从盈亏中剔除）"],
        ),
    )
    append_capital_flow(
        flow_path,
        timestamp_utc="2026-11-04T12:00:00+00:00",
        amount_usdt=25.0,
        note="deposit",
    )

    journal = load_journal(journal_path)
    flow = execute_live_plan._capital_flow_for_run(
        journal,
        flow_path,
        run_at=datetime(2026, 11, 4, 13, 0, tzinfo=timezone.utc),
    )

    assert flow == pytest.approx(425.0)


def test_same_day_retry_replaces_stale_capital_flow_note() -> None:
    previous = JournalEntry(
        date="2026-11-04",
        run_at_utc="2026-11-04T11:00:00+00:00",
        signal_date="2026-11-03",
        equity=500.0,
        position_value=0.0,
        cash=500.0,
        day_pnl=None,
        day_return=None,
        fees_today=0.0,
        funding_total=0.0,
        unrealised_pnl=0.0,
        capital_flow=400.0,
        notes=["外部资金流 +400.00 USDT（已从盈亏中剔除）", "first attempt"],
    )
    current = JournalEntry(
        date="2026-11-04",
        run_at_utc="2026-11-04T13:00:00+00:00",
        signal_date="2026-11-03",
        equity=525.0,
        position_value=0.0,
        cash=525.0,
        day_pnl=None,
        day_return=None,
        fees_today=0.0,
        funding_total=0.0,
        unrealised_pnl=0.0,
        capital_flow=425.0,
        notes=["外部资金流 +425.00 USDT（已从盈亏中剔除）", "retry"],
    )

    merged = execute_live_plan._merge_same_day_entry(previous.as_row(), current)

    assert merged.notes == [
        "first attempt",
        "外部资金流 +425.00 USDT（已从盈亏中剔除）",
        "retry",
    ]


def test_same_day_retry_replaces_a_stale_signal_age_note() -> None:
    previous = JournalEntry(
        date="2026-11-14",
        run_at_utc="2026-11-14T01:11:48+00:00",
        signal_date="2026-11-06",
        equity=499.6,
        position_value=0.0,
        cash=499.6,
        day_pnl=None,
        day_return=None,
        fees_today=0.0,
        funding_total=0.0,
        unrealised_pnl=0.0,
        capital_flow=0.0,
        notes=[
            "最新信号事件在 8 天前（事件驱动策略，无变化＝继续持有；"
            "若与回测不一致请跑 make audit-live）",
            "stable context",
        ],
    )
    current = JournalEntry(
        date="2026-11-14",
        run_at_utc="2026-11-14T14:14:40+00:00",
        signal_date="2026-11-13",
        equity=499.6,
        position_value=120.0,
        cash=379.6,
        day_pnl=None,
        day_return=None,
        fees_today=0.0,
        funding_total=0.0,
        unrealised_pnl=0.0,
        capital_flow=0.0,
        notes=["retry with the current signal"],
    )

    merged = execute_live_plan._merge_same_day_entry(previous.as_row(), current)

    assert merged.notes == ["stable context", "retry with the current signal"]


def test_same_day_retry_does_not_erase_funding_from_an_earlier_snapshot() -> None:
    previous = JournalEntry(
        date="2026-11-15",
        run_at_utc="2026-11-15T06:35:00+00:00",
        signal_date="2026-11-13",
        equity=496.6,
        position_value=262.6,
        cash=364.2,
        day_pnl=None,
        day_return=None,
        fees_today=0.08,
        funding_total=-0.00636286,
        unrealised_pnl=-2.8,
        trades=[
            {
                "order_id": "earlier-fill",
                "status": "filled",
                "fee": 0.32,
            }
        ],
        notes=[],
    )
    current = JournalEntry(
        date="2026-11-15",
        run_at_utc="2026-11-15T09:20:55+00:00",
        signal_date="2026-11-13",
        equity=493.3,
        position_value=268.5,
        cash=355.5,
        day_pnl=None,
        day_return=None,
        fees_today=0.24,
        funding_total=0.0,
        unrealised_pnl=-0.47,
        notes=["reopened from frozen quantities"],
    )

    merged = execute_live_plan._merge_same_day_entry(previous.as_row(), current)

    assert merged.funding_total == pytest.approx(-0.00636286)
    assert merged.fees_today == pytest.approx(0.32)


def test_external_deposit_is_excluded_from_daily_pnl() -> None:
    report = ExecutionReport(
        signal_date="2026-11-03",
        equity_before=501.0,
        equity_after=501.0,
        balance_after=501.0,
    )

    entry = execute_live_plan._journal_entry(
        report,
        signal_date="2026-11-03",
        run_at=datetime(2026, 11, 4, 11, 15, tzinfo=timezone.utc),
        prev_equity=100.0,
        capital_flow=400.0,
        warnings=[],
    )

    assert entry.day_pnl == pytest.approx(1.0)
    assert entry.day_return == pytest.approx(0.002)
    assert entry.capital_flow == pytest.approx(400.0)


class _OneWayShortClient:
    def account_assets(self):
        return {"usdtEquity": "100", "assets": [{"coin": "USDT", "available": "100"}]}

    def current_positions(self):
        return [
            {
                "symbol": "NEARUSDT",
                "total": "-2",
                "posSide": "net",
                "avgPrice": "5",
                "markPrice": "5",
                "positionBalance": "5",
            }
        ]


def test_one_way_negative_position_is_recorded_as_short() -> None:
    account = account_state_from_bitget(
        _OneWayShortClient(),  # type: ignore[arg-type]
        {"near": "NEARUSDT"},
    )

    assert account.positions["near"].side == "short"
    assert account.positions["near"].size == pytest.approx(2.0)


def test_journal_records_a_one_way_negative_position_as_a_signed_short() -> None:
    report = ExecutionReport(
        signal_date="2026-11-13",
        equity_before=100.0,
        equity_after=100.0,
        positions_after=[
            {
                "asset": "near",
                "symbol": "NEARUSDT",
                "total": "-20",
                "posSide": "net",
                "avgPrice": "5",
                "markPrice": "5",
            }
        ],
    )

    entry = execute_live_plan._journal_entry(
        report,
        signal_date="2026-11-13",
        run_at=datetime(2026, 11, 14, 3, 5, tzinfo=timezone.utc),
        prev_equity=None,
        capital_flow=0.0,
        warnings=[],
    )

    assert entry.positions[0]["side"] == "short"
    assert entry.positions[0]["qty"] == pytest.approx(20.0)
    assert entry.positions[0]["weight"] == pytest.approx(-1.0)


def test_journal_records_the_normalized_stop_used_by_the_live_position() -> None:
    report = ExecutionReport(
        signal_date="2026-11-13",
        equity_before=100.0,
        equity_after=100.0,
        positions_after=[
            {
                "asset": "near",
                "symbol": "NEARUSDT",
                "total": "20",
                "posSide": "short",
                "avgPrice": "5.5",
                "markPrice": "5.5",
            }
        ],
        normalized_short_stops={"NEARUSDT": 6.6},
    )

    entry = execute_live_plan._journal_entry(
        report,
        signal_date="2026-11-13",
        run_at=datetime(2026, 11, 14, 3, 5, tzinfo=timezone.utc),
        prev_equity=None,
        capital_flow=0.0,
        warnings=[],
    )

    assert entry.positions[0]["normalized_stop_loss"] == pytest.approx(6.6)


def test_journal_funding_total_is_a_delta_not_a_cumulative_snapshot() -> None:
    report = ExecutionReport(
        signal_date="2026-11-03",
        equity_before=100.0,
        equity_after=100.0,
        positions_after=[
            {
                "asset": "near",
                "symbol": "NEARUSDT",
                "total": "20",
                "posSide": "long",
                "avgPrice": "5",
                "markPrice": "5",
                "totalFunding": "-0.13",
            }
        ],
    )
    previous = {
        "positions": json.dumps(
            [
                {
                    "symbol": "NEARUSDT",
                    "side": "long",
                    "qty": 20.0,
                    "funding_cumulative": -0.10,
                }
            ]
        )
    }

    entry = execute_live_plan._journal_entry(
        report,
        signal_date="2026-11-03",
        run_at=datetime(2026, 11, 4, 3, 5, tzinfo=timezone.utc),
        prev_equity=100.0,
        capital_flow=0.0,
        warnings=[],
        previous=previous,
    )

    assert entry.funding_total == pytest.approx(-0.03)
    assert entry.positions[0]["funding_cumulative"] == pytest.approx(-0.13)


def test_journal_counts_the_full_funding_of_a_new_position_cycle() -> None:
    report = ExecutionReport(
        signal_date="2026-11-03",
        equity_before=100.0,
        equity_after=100.0,
        positions_after=[
            {
                "asset": "near",
                "symbol": "NEARUSDT",
                "total": "20",
                "posSide": "short",
                "avgPrice": "5",
                "markPrice": "5",
                "totalFunding": "-0.08",
            }
        ],
        fills=[
            OrderFill(
                asset="near",
                symbol="NEARUSDT",
                action="OPEN",
                side="sell",
                stop_loss=6.0,
                requested_size=20.0,
                filled_size=20.0,
                avg_price=5.0,
                notional=100.0,
                fee=0.06,
                fee_coin="USDT",
                order_id="1",
                status="filled",
                position_side="short",
            )
        ],
    )
    previous = {
        "positions": json.dumps(
            [{"symbol": "NEARUSDT", "side": "long", "qty": 20.0, "funding_cumulative": -0.5}]
        )
    }

    entry = execute_live_plan._journal_entry(
        report,
        signal_date="2026-11-03",
        run_at=datetime(2026, 11, 4, 3, 5, tzinfo=timezone.utc),
        prev_equity=100.0,
        capital_flow=0.0,
        warnings=[],
        previous=previous,
    )

    assert entry.funding_total == pytest.approx(-0.08)


def test_track_bootstrap_keeps_inherited_funding_as_a_baseline_only() -> None:
    report = ExecutionReport(
        signal_date="2026-11-14",
        equity_before=500.0,
        equity_after=500.0,
        positions_after=[
            {
                "asset": "near",
                "symbol": "NEARUSDT",
                "total": "9",
                "posSide": "short",
                "avgPrice": "3.2",
                "markPrice": "3.0",
                "totalFunding": "0.125",
            }
        ],
    )

    entry = execute_live_plan._journal_entry(
        report,
        signal_date="2026-11-14",
        run_at=datetime(2026, 11, 15, 1, 5, tzinfo=timezone.utc),
        prev_equity=None,
        capital_flow=0.0,
        warnings=[],
        bootstrap_track=True,
    )

    assert entry.funding_total == 0.0
    assert entry.positions[0]["funding_cumulative"] == pytest.approx(0.125)


def test_journal_includes_funding_from_a_position_closed_during_the_day() -> None:
    report = ExecutionReport(
        signal_date="2026-11-03",
        equity_before=100.0,
        equity_after=100.0,
        positions_after=[],
    )
    previous = {
        "positions": json.dumps(
            [{"symbol": "NEARUSDT", "side": "long", "qty": 20.0, "funding_cumulative": -0.10}]
        )
    }

    entry = execute_live_plan._journal_entry(
        report,
        signal_date="2026-11-03",
        run_at=datetime(2026, 11, 4, 3, 5, tzinfo=timezone.utc),
        prev_equity=100.0,
        capital_flow=0.0,
        warnings=[],
        previous=previous,
        closed_position_funding={"NEARUSDT": -0.04},
    )

    assert entry.funding_total == pytest.approx(-0.04)


def test_journal_does_not_apply_the_previous_funding_baseline_twice() -> None:
    report = ExecutionReport(
        signal_date="2026-11-03",
        equity_before=100.0,
        equity_after=100.0,
        positions_after=[],
    )
    previous = {
        "positions": json.dumps(
            [{"symbol": "NEARUSDT", "side": "long", "qty": 20.0, "funding_cumulative": -0.10}]
        )
    }

    entry = execute_live_plan._journal_entry(
        report,
        signal_date="2026-11-03",
        run_at=datetime(2026, 11, 4, 3, 5, tzinfo=timezone.utc),
        prev_equity=100.0,
        capital_flow=0.0,
        warnings=[],
        previous=previous,
        closed_position_funding={"NEARUSDT": -0.04},
    )

    assert entry.funding_total == pytest.approx(-0.04)


def test_closed_funding_history_only_counts_a_finished_position_cycle() -> None:
    previous = {
        "positions": json.dumps(
            [{"symbol": "NEARUSDT", "side": "long", "qty": 20.0, "funding_cumulative": -0.10}]
        )
    }
    history = [
        {
            "symbol": "NEARUSDT",
            "posSide": "long",
            "updatedTime": "1793750400000",
            "totalFunding": "-0.04",
        }
    ]

    funding, notes = execute_live_plan._closed_funding_from_history(
        history,
        previous=previous,
        current_positions=[],
        fills=[],
        previous_run_at="2026-11-03T03:05:00+00:00",
        run_at="2026-11-04T03:05:00+00:00",
    )

    assert funding == {"NEARUSDT": pytest.approx(-0.04)}
    assert notes == []


def test_closed_funding_history_subtracts_only_the_carryover_cycle_baseline() -> None:
    previous = {
        "positions": json.dumps(
            [{"symbol": "NEARUSDT", "side": "long", "qty": 20.0, "funding_cumulative": -0.10}]
        )
    }
    previous_at = pd.Timestamp("2026-11-03T03:05:00+00:00")
    run_at = pd.Timestamp("2026-11-04T03:05:00+00:00")
    history = [
        {
            "positionId": "carryover",
            "symbol": "NEARUSDT",
            "posSide": "long",
            "createdTime": int((previous_at - pd.Timedelta(days=1)).timestamp() * 1000),
            "updatedTime": int((previous_at + pd.Timedelta(hours=9)).timestamp() * 1000),
            "totalFunding": "-0.14",
        },
        {
            "positionId": "intraday-reopen",
            "symbol": "NEARUSDT",
            "posSide": "long",
            "createdTime": int((previous_at + pd.Timedelta(hours=10)).timestamp() * 1000),
            "updatedTime": int((run_at - pd.Timedelta(hours=1)).timestamp() * 1000),
            "totalFunding": "-0.02",
        },
    ]

    funding, notes = execute_live_plan._closed_funding_from_history(
        history,
        previous=previous,
        current_positions=[],
        fills=[],
        previous_run_at=previous_at,
        run_at=run_at,
    )

    assert funding == {"NEARUSDT": pytest.approx(-0.06)}
    assert notes == []


def test_closed_funding_history_is_not_needed_for_a_position_that_still_held() -> None:
    previous = {
        "positions": json.dumps(
            [{"symbol": "NEARUSDT", "side": "long", "qty": 20.0, "funding_cumulative": -0.10}]
        )
    }

    funding, notes = execute_live_plan._closed_funding_from_history(
        [
            {
                "symbol": "NEARUSDT",
                "posSide": "long",
                "updatedTime": "1793750400000",
                "totalFunding": "-0.04",
            }
        ],
        previous=previous,
        current_positions=[{"symbol": "NEARUSDT", "posSide": "long", "total": "20"}],
        fills=[],
        previous_run_at="2026-11-03T03:05:00+00:00",
        run_at="2026-11-04T03:05:00+00:00",
    )

    assert funding == {}
    assert notes == []


def test_external_close_funding_uses_the_close_timestamp_when_snapshot_is_later() -> None:
    class HistoryClient:
        def position_history(self, **kwargs):
            return [
                {
                    "positionId": "external-close-cycle",
                    "symbol": "NEARUSDT",
                    "posSide": "short",
                    "createdTime": "1794665688412",
                    "updatedTime": "1794733334207",
                    "totalFunding": "-0.01318370",
                }
            ]

    report = ExecutionReport(
        signal_date="2026-11-13",
        equity_before=493.5,
        equity_after=493.5,
        positions_after=[],
        fills=[
            _venue_stop_fill(
                action="EXTERNAL_CLOSE",
                stop_loss=None,
                requested_stop_loss=None,
                reason="external_venue_order",
                strategy_order_id="",
                triggered_at="2026-11-15T09:02:14.206000+00:00",
            )
        ],
    )

    funding, notes = execute_live_plan._closed_funding_for_report(
        HistoryClient(),
        previous={
            "run_at_utc": "2026-11-15T09:20:55+00:00",
            "positions": "[]",
        },
        report=report,
        run_at=datetime(2026, 11, 15, 9, 27, tzinfo=timezone.utc),
    )

    assert funding == {"NEARUSDT": pytest.approx(-0.01318370)}
    assert notes == []


def test_execution_window_refuses_to_trade_before_the_signal_hint() -> None:
    error = execute_live_plan._execution_window_error(
        execution_hint=datetime(2026, 11, 4, 3, 0, tzinfo=timezone.utc),
        now=datetime(2026, 11, 4, 2, 59, tzinfo=timezone.utc),
        catchup_hours=0.25,
        allow_late=False,
    )

    assert error is not None
    assert "not due" in error


def test_execution_window_does_not_reject_a_current_plan_merely_for_being_late() -> None:
    """Elapsed clock time is not stale data; identity and freshness gates decide that."""

    hint = datetime(2026, 11, 4, 1, 5, tzinfo=timezone.utc)
    now = datetime(2026, 11, 4, 17, 21, tzinfo=timezone.utc)

    assert execute_live_plan._execution_window_error(
        execution_hint=hint, now=now, catchup_hours=0.25, allow_late=False
    ) is None


def test_live_execution_requires_a_manifest_even_for_a_recent_event_book(
    tmp_path: Path, monkeypatch
) -> None:
    from scripts import execute_live_plan

    now = datetime.now(timezone.utc)
    signal_date = pd.Timestamp(now - pd.Timedelta(hours=3))
    event_hint = signal_date + pd.Timedelta(days=1, hours=3)
    monkeypatch.setattr(
        execute_live_plan,
        "load_latest_targets",
        lambda _, **_kwargs: (
            signal_date,
            event_hint,
            pd.DataFrame([{"asset": "near", "target_weight": 0.0}]),
        ),
    )
    args = execute_live_plan.parse_args(
        [
            "--live",
            "--manifest-file",
            str(tmp_path / "missing-manifest.json"),
            "--allow-late-execution",
        ]
    )

    with pytest.raises(SystemExit, match="manifest"):
        execute_live_plan._main(args)


def test_live_execution_rejects_a_manifest_without_evaluation_dates(
    tmp_path: Path, monkeypatch
) -> None:
    from scripts import execute_live_plan

    now = datetime.now(timezone.utc)
    signal_date = pd.Timestamp(now - pd.Timedelta(hours=27))
    execution_hint = signal_date + pd.Timedelta(days=1, hours=3)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(_valid_manifest_payload(last_mark=now.isoformat())),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        execute_live_plan,
        "load_latest_targets",
        lambda _, **_kwargs: (
            signal_date,
            execution_hint,
            pd.DataFrame([{"asset": "near", "target_weight": 0.0}]),
        ),
    )
    monkeypatch.setattr(
        execute_live_plan,
        "load_symbol_map",
        lambda _: (_ for _ in ()).throw(RuntimeError("continued past manifest")),
    )
    args = execute_live_plan.parse_args(["--manifest-file", str(manifest)])

    with pytest.raises(SystemExit, match="manifest"):
        execute_live_plan._main(args)


def test_manifest_event_freshness_requires_today_s_new_target_row() -> None:
    signal_date = pd.Timestamp("2026-11-13T00:00:00Z")

    assert execute_live_plan._target_event_is_fresh(
        signal_date, {"signal_end_date": "2026-11-13"}
    )
    assert not execute_live_plan._target_event_is_fresh(
        signal_date, {"signal_end_date": "2026-11-14"}
    )


def test_live_execution_uses_the_daily_manifest_hint_for_an_unchanged_event_book(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("ATLAS20_TRACK_PROFILE", "ls45-g125")
    from scripts import execute_live_plan

    now = datetime.now(timezone.utc)
    event_signal_date = pd.Timestamp(now - pd.Timedelta(days=8))
    event_hint = event_signal_date + pd.Timedelta(days=1, hours=3)
    signal_end = (now - pd.Timedelta(hours=27)).date()
    targets = tmp_path / "oos_targets.csv"
    targets.write_text(
        "signal_date,execution_hint,asset,target_weight,change_weight,action\n"
        "2026-11-13T00:00:00Z,2026-11-14T01:05:00Z,near,0.0,0.0,CLOSE\n",
        encoding="utf-8",
    )
    from atlas20.derivatives.live_chain import file_sha256

    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            _valid_manifest_payload(
                last_mark=now.isoformat(),
                index_end_date=signal_end.isoformat(),
                signal_end_date=signal_end.isoformat(),
                targets_file=targets.name,
                targets_sha256=file_sha256(targets),
            )
        ),
        encoding="utf-8",
    )
    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps(
            {
                "last_key": (
                    "PR2026-11-LS45-H5-LS23-PROFITLOCK-STRONGER21|"
                    f"{event_signal_date.date()}|{file_sha256(targets)}|{signal_end.isoformat()}"
                ),
                "last_status": "ok",
                "runs": [],
                "active_event": {
                    "track_spec": "PR2026-11-LS45-H5-LS23-PROFITLOCK-STRONGER21",
                    "signal_date": str(event_signal_date.date()),
                    "targets_sha256": file_sha256(targets),
                    "position_status": "ok",
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        execute_live_plan,
        "load_latest_targets",
        lambda _, **_kwargs: (
            event_signal_date,
            event_hint,
            pd.DataFrame([{"asset": "near", "target_weight": 0.0}]),
        ),
    )
    seen: list[pd.Timestamp] = []

    def stop_at_window_check(*, execution_hint, **_kwargs):
        seen.append(pd.Timestamp(execution_hint))
        return "stop after capturing the effective execution hint"

    monkeypatch.setattr(execute_live_plan, "_execution_window_error", stop_at_window_check)
    args = execute_live_plan.parse_args(
        ["--manifest-file", str(manifest), "--targets-file", str(targets), "--state-file", str(state_path)]
    )

    with pytest.raises(SystemExit, match="stop after capturing"):
        execute_live_plan._main(args)

    assert seen == [
        pd.Timestamp(signal_end, tz="UTC") + pd.Timedelta(days=1, hours=1, minutes=5)
    ]


def test_execution_lock_allows_only_one_live_process(tmp_path) -> None:
    from scripts.execute_live_plan import _acquire_execution_lock, _release_execution_lock

    path = tmp_path / "execution.lock"
    first = _acquire_execution_lock(path)
    second = _acquire_execution_lock(path)

    assert first is not None
    assert second is None

    _release_execution_lock(first)
    third = _acquire_execution_lock(path)
    assert third is not None
    _release_execution_lock(third)


def _attempt_order(action: str, reduce_only: bool) -> OrderIntent:
    return OrderIntent(
        asset="near",
        symbol="NEARUSDT",
        action=action,
        side="sell" if reduce_only else "buy",
        size=1.0,
        price=5.0,
        notional=5.0,
        reduce_only=reduce_only,
        reason="test",
    )


def test_equity_floor_keeps_risk_reducing_orders_and_blocks_new_risk() -> None:
    close = _attempt_order("CLOSE", True)
    increase = _attempt_order("INCREASE", False)
    plan = ExecutionPlan(
        equity=10.0,
        leverage=2.0,
        target_margin_ratio=0.515,
        orders=[close, increase],
        margin_intents=[
            MarginIntent("near", "NEARUSDT", "long", "add", 1.0, "test")
        ],
        warnings=[],
        target_notional={"near": 50.0},
        expected_gross_notional=50.0,
        expected_margin=25.75,
    )

    filtered, blocked = execute_live_plan._apply_equity_floor(plan, floor_usdt=20.0)

    assert filtered.orders == [close]
    assert filtered.margin_intents == []
    assert blocked == [increase]
    assert any("below" in warning and "risk-reducing" in warning for warning in filtered.warnings)


def test_execution_attempt_prefix_changes_only_after_a_run_was_persisted() -> None:
    key = "SPEC|2026-11-13|2026-11-14"
    first = execute_live_plan._attempt_client_oid_prefix(key, {"runs": []})
    crashed = execute_live_plan._attempt_client_oid_prefix(
        key,
        {"runs": [{"key": "OTHER|2026-11-13|2026-11-14", "status": "partial"}]},
    )
    retried = execute_live_plan._attempt_client_oid_prefix(
        key,
        {"runs": [{"key": key, "status": "partial"}]},
    )

    assert crashed == first
    assert retried != first


def test_execution_attempt_prefix_uses_the_monotonic_attempt_counter() -> None:
    key = "SPEC|2026-11-13|2026-11-14"
    first = execute_live_plan._attempt_client_oid_prefix(key, {"runs": []})
    after_counter = execute_live_plan._attempt_client_oid_prefix(
        key,
        {
            "runs": [],
            "attempt_counts": {key: 41},
        },
    )

    assert after_counter != first


@pytest.mark.parametrize("counter", ["oops", -1, 1.5, float("inf")])
def test_execution_attempt_prefix_rejects_a_corrupt_counter(counter: object) -> None:
    key = "SPEC|2026-11-13|2026-11-14"

    with pytest.raises(ValueError, match="attempt_counts"):
        execute_live_plan._attempt_client_oid_prefix(
            key,
            {"runs": [], "attempt_counts": {key: counter}},
        )


def test_execution_attempt_prefix_rejects_a_non_object_counter_map() -> None:
    with pytest.raises(ValueError, match="attempt_counts"):
        execute_live_plan._attempt_client_oid_prefix(
            "SPEC|2026-11-13|2026-11-14",
            {"runs": [], "attempt_counts": []},
        )


def test_execution_attempt_prefix_is_scoped_to_the_bitget_account() -> None:
    key = "SPEC|2026-11-13|2026-11-14"

    account_a = execute_live_plan._attempt_client_oid_prefix(key, {"runs": []}, account_fp="account-a")
    account_b = execute_live_plan._attempt_client_oid_prefix(key, {"runs": []}, account_fp="account-b")

    assert account_a != account_b


def test_live_executor_fatal_error_writes_json_and_notifies(tmp_path, monkeypatch) -> None:
    from scripts import execute_live_plan

    monkeypatch.setenv("ATLAS20_TELEGRAM_BOT_TOKEN", "token")
    monkeypatch.setenv("ATLAS20_TELEGRAM_CHAT_ID", "123")
    sent: list[str] = []
    monkeypatch.setattr(
        execute_live_plan,
        "_main",
        lambda args: (_ for _ in ()).throw(RuntimeError("exchange unavailable")),
    )
    monkeypatch.setattr(
        execute_live_plan,
        "send_telegram_message",
        lambda message, **kwargs: sent.append(message),
    )
    out = tmp_path / "latest.json"

    code = execute_live_plan.main(
        [
            "--live",
            "--require-isolated",
            "--notify",
            "--json-out",
            str(out),
            "--lock-file",
            str(tmp_path / "execution.lock"),
        ]
    )

    assert code == 1
    assert sent and "exchange unavailable" in sent[0]
    assert json.loads(out.read_text(encoding="utf-8"))["status"] == "error"


def test_fatal_execution_message_is_short_and_keeps_raw_error_out_of_telegram() -> None:
    from scripts.execute_live_plan import _format_fatal_execution_message

    message = _format_fatal_execution_message(
        spec=(
            "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-"
            "S050-G175-M090"
        ),
        error=SystemExit(
            "data audit failed before live execution: panel.last_completed_day: "
            "panel does not reach 2026-11-23; marks.1inch.required_bar: missing"
        ),
        now=datetime(2026, 11, 25, 1, 5, tzinfo=timezone.utc),
    )

    assert "Atlas20 执行失败" in message
    assert "时间：2026-11-25 09:05 北京" in message
    assert "策略：LS104-G175-M090" in message
    assert "原因：盘前数据未到最新完整日" in message
    assert "panel.last_completed_day" not in message
    assert len(message.splitlines()) <= 6


def test_live_entrypoint_requires_explicit_isolated_mode(tmp_path, monkeypatch) -> None:
    called = False

    def unexpectedly_run(_args):
        nonlocal called
        called = True
        return 0

    monkeypatch.setattr(execute_live_plan, "_main", unexpectedly_run)

    code = execute_live_plan.main(
        [
            "--live",
            "--json-out",
            str(tmp_path / "latest.json"),
            "--lock-file",
            str(tmp_path / "execution.lock"),
        ]
    )

    assert code == 1
    assert called is False


def test_protect_only_bypasses_target_replanning_but_obeys_the_kill_switch(
    tmp_path: Path, monkeypatch
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        execute_live_plan,
        "_protect_only_main",
        lambda _args: calls.append("protect") or 0,
    )
    monkeypatch.setattr(
        execute_live_plan,
        "load_latest_targets",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("protect-only loaded a new target plan")
        ),
    )
    code = execute_live_plan.main(
        [
            "--live",
            "--require-isolated",
            "--protect-only",
            "--kill-switch",
            str(tmp_path / "missing.kill"),
            "--json-out",
            str(tmp_path / "protect.json"),
            "--lock-file",
            str(tmp_path / "execution.lock"),
        ]
    )
    assert code == 0
    assert calls == ["protect"]

    kill = tmp_path / "KILL"
    kill.write_text("stop", encoding="utf-8")
    blocked = execute_live_plan.main(
        [
            "--live",
            "--require-isolated",
            "--protect-only",
            "--kill-switch",
            str(kill),
            "--json-out",
            str(tmp_path / "protect-error.json"),
            "--lock-file",
            str(tmp_path / "execution.lock"),
        ]
    )
    assert blocked == 1
    assert calls == ["protect"]


def test_reconcile_only_runs_before_the_kill_switch_and_places_no_orders(
    tmp_path: Path, monkeypatch
) -> None:
    kill = tmp_path / "KILL"
    kill.write_text("stop new risk", encoding="utf-8")
    calls: list[str] = []
    monkeypatch.setattr(
        execute_live_plan,
        "_reconcile_only_main",
        lambda _args: calls.append("reconcile") or 0,
    )
    monkeypatch.setattr(
        execute_live_plan,
        "execute_plan",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("reconcile-only planned an order")
        ),
    )

    code = execute_live_plan.main(
        [
            "--live",
            "--reconcile-only",
            "--kill-switch",
            str(kill),
            "--lock-file",
            str(tmp_path / "execution.lock"),
        ]
    )

    assert code == 0
    assert calls == ["reconcile"]


def test_lock_acquisition_failure_also_writes_a_fatal_report(tmp_path, monkeypatch) -> None:
    from scripts import execute_live_plan

    monkeypatch.setattr(
        execute_live_plan,
        "_acquire_execution_lock",
        lambda _: (_ for _ in ()).throw(OSError("lock unavailable")),
    )
    out = tmp_path / "latest.json"

    code = execute_live_plan.main(
        [
            "--live",
            "--require-isolated",
            "--json-out",
            str(out),
            "--lock-file",
            str(tmp_path / "execution.lock"),
        ]
    )

    assert code == 1
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["status"] == "error"
    assert "lock unavailable" in payload["error"]


def test_dry_run_does_not_take_the_live_execution_lock(tmp_path, monkeypatch) -> None:
    from scripts import execute_live_plan

    monkeypatch.setattr(
        execute_live_plan,
        "_acquire_execution_lock",
        lambda _: (_ for _ in ()).throw(AssertionError("dry run took the live lock")),
    )
    monkeypatch.setattr(execute_live_plan, "_main", lambda args: 0)

    code = execute_live_plan.main(
        ["--lock-file", str(tmp_path / "execution.lock")]
    )

    assert code == 0


def test_fatal_notification_survives_an_unwritable_latest_path(tmp_path, monkeypatch) -> None:
    from scripts import execute_live_plan

    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x", encoding="utf-8")
    sent: list[str] = []
    monkeypatch.setenv("ATLAS20_TELEGRAM_BOT_TOKEN", "token")
    monkeypatch.setenv("ATLAS20_TELEGRAM_CHAT_ID", "123")
    monkeypatch.setattr(
        execute_live_plan,
        "_main",
        lambda args: (_ for _ in ()).throw(RuntimeError("execution failed")),
    )
    monkeypatch.setattr(
        execute_live_plan,
        "send_telegram_message",
        lambda message, **kwargs: sent.append(message),
    )

    code = execute_live_plan.main(
        [
            "--live",
            "--require-isolated",
            "--notify",
            "--json-out",
            str(blocker / "latest.json"),
            "--lock-file",
            str(tmp_path / "execution.lock"),
        ]
    )

    assert code == 1
    assert sent and "execution failed" in sent[0]


def test_stamp_assets_overrides_a_venue_alias_with_the_model_asset() -> None:
    from scripts import execute_live_plan

    stamped = execute_live_plan._stamp_assets(
        [{"symbol": "TRXUSDT", "asset": "TRX", "total": "10"}],
        {"tron": "TRXUSDT"},
    )

    assert stamped[0]["asset"] == "tron"


def test_execution_key_changes_when_the_target_book_changes() -> None:
    first = execute_live_plan._execution_key(
        "spec",
        "2026-11-06",
        "2026-11-14",
        "target-a",
    )
    second = execute_live_plan._execution_key(
        "spec",
        "2026-11-06",
        "2026-11-14",
        "target-b",
    )

    assert first.endswith("|2026-11-14")
    assert second.endswith("|2026-11-14")
    assert first != second


def test_active_event_targets_store_quantities_at_the_event_size() -> None:
    from atlas20.derivatives.execution import ContractSpec

    plan = ExecutionPlan(
        equity=500.0,
        leverage=2.0,
        target_margin_ratio=0.515,
        orders=[],
        margin_intents=[],
        warnings=[],
        target_notional={"near": 50.0},
        expected_gross_notional=50.0,
        expected_margin=25.75,
        signed_target_notional={"near": -50.0},
    )

    quantities = execute_live_plan._event_target_quantities(
        plan,
        {"near": -0.1},
        {"near": ContractSpec("NEARUSDT")},
        {"near": 5.0},
    )

    assert quantities == {"NEARUSDT": pytest.approx(10.0)}


def _venue_stop_fill(**overrides):
    payload = {
        "asset": "near",
        "symbol": "NEARUSDT",
        "action": "CLOSE",
        "side": "buy",
        "stop_loss": 6.0,
        "requested_size": 10.0,
        "filled_size": 10.0,
        "avg_price": 6.1,
        "notional": 61.0,
        "fee": 0.0366,
        "fee_coin": "USDT",
        "order_id": "executed-stop-1",
        "status": "filled",
        "position_side": "short",
        "requested_stop_loss": 6.0,
        "stop_trigger_by": "mark",
        "stop_order_type": "market",
        "reason": "venue_strategy_stop",
        "strategy_order_id": "strategy-stop-1",
        "triggered_at": "2026-11-15T00:00:00+00:00",
    }
    payload.update(overrides)
    return OrderFill(**payload)


def test_venue_stop_fill_must_match_the_open_journal_short_cycle() -> None:
    errors = execute_live_plan._venue_stop_reconciliation_errors(
        [_venue_stop_fill()],
        expected_stops={"NEARUSDT": 6.0},
        expected_short_qty={"NEARUSDT": 10.0},
    )

    assert errors == []


def test_venue_stop_fill_with_no_journaled_short_cycle_is_a_failure() -> None:
    errors = execute_live_plan._venue_stop_reconciliation_errors(
        [_venue_stop_fill()],
        expected_stops={},
        expected_short_qty={},
    )

    assert len(errors) == 1
    assert "no open journal short" in errors[0]["error"]


class _StopHistoryClient:
    def __init__(self, trigger_ms: int = 1_794_700_800_000) -> None:
        self.trigger_ms = int(trigger_ms)
        self.strategy_window = None
        self.order_window = None

    def strategy_order_history(self, **kwargs):
        self.strategy_window = kwargs
        return [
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
                "updatedTime": str(self.trigger_ms),
            }
        ]

    def order_history_all(self, **kwargs):
        self.order_window = kwargs
        return [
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
                "createdTime": str(self.trigger_ms + 5),
                "updatedTime": str(self.trigger_ms + 6),
                "clientOid": "generated-close",
            }
        ]


def test_recovery_imports_a_strategy_stop_once_and_links_it_to_the_short_cycle() -> None:
    journal = pd.DataFrame(
        [
            JournalEntry(
                date="2026-11-14",
                run_at_utc="2026-11-14T16:38:00+00:00",
                signal_date="2026-11-13",
                equity=500.0,
                position_value=50.0,
                cash=450.0,
                day_pnl=0.0,
                day_return=0.0,
                fees_today=0.0,
                funding_total=0.0,
                unrealised_pnl=0.0,
                positions=[
                    {
                        "symbol": "NEARUSDT",
                        "side": "short",
                        "qty": 10.0,
                        "normalized_stop_loss": 6.0,
                    }
                ],
                trades=[
                    {
                        "order_id": "entry-1",
                        "symbol": "NEARUSDT",
                        "action": "OPEN",
                        "side": "sell",
                        "qty": 10.0,
                        "status": "filled",
                        "stop_loss": 6.0,
                        "requested_stop_loss": 6.0,
                        "stop_trigger_by": "mark",
                        "stop_order_type": "market",
                    }
                ],
            ).as_row()
        ]
    )
    client = _StopHistoryClient()

    fills, errors = execute_live_plan._recover_venue_stop_fills(
        client,
        journal=journal,
        state={"last_run_at": "2026-11-14T16:38:00+00:00"},
        symbol_assets={"NEARUSDT": "near"},
        run_at=datetime(2026, 11, 15, 1, 5, tzinfo=timezone.utc),
    )

    assert errors == []
    assert [fill.order_id for fill in fills] == ["executed-stop-1"]
    assert fills[0].reason == "venue_strategy_stop"
    assert client.strategy_window["start_time_ms"] < 1794700800000
    assert client.order_window["end_time_ms"] > 1794700800000


def test_recovery_imports_an_unmatched_manual_close_from_order_history() -> None:
    class ExternalClient:
        def strategy_order_history(self, **kwargs):
            return []

        def order_history_all(self, **kwargs):
            return [
                {
                    "orderId": "manual-close-1",
                    "clientOid": "1505786230590259207",
                    "symbol": "NEARUSDT",
                    "posSide": "short",
                    "side": "buy",
                    "orderStatus": "filled",
                    "qty": "21",
                    "cumExecQty": "21",
                    "avgPrice": "3.1552",
                    "cumExecValue": "66.2592",
                    "feeDetail": [{"fee": "0.03975552", "feeCoin": "USDT"}],
                    "createdTime": "1794733334205",
                    "updatedTime": "1794733334206",
                }
            ]

    fills, errors = execute_live_plan._recover_venue_stop_fills(
        ExternalClient(),
        journal=pd.DataFrame(columns=["trades"]),
        state={"last_run_at": "2026-11-15T06:35:00+00:00"},
        symbol_assets={"NEARUSDT": "near"},
        run_at=datetime(2026, 11, 15, 9, 10, tzinfo=timezone.utc),
    )

    assert errors == []
    assert len(fills) == 1
    fill = fills[0]
    assert fill.order_id == "manual-close-1"
    assert fill.reason == "external_venue_order"
    assert fill.action == "EXTERNAL_CLOSE"
    assert fill.asset == "near"
    assert fill.filled_size == pytest.approx(21.0)
    assert fill.avg_price == pytest.approx(3.1552)
    assert fill.fee == pytest.approx(0.03975552)


def test_external_one_way_reduce_only_buy_is_classified_as_a_short_close() -> None:
    fills = execute_live_plan._external_order_fills(
        [
            {
                "orderId": "one-way-close-1",
                "clientOid": "manual-one-way",
                "symbol": "NEARUSDT",
                "side": "buy",
                "reduceOnly": "YES",
                "orderStatus": "filled",
                "qty": "5",
                "cumExecQty": "5",
                "avgPrice": "3.2",
                "cumExecValue": "16",
                "feeDetail": [{"fee": "0.01", "feeCoin": "USDT"}],
                "updatedTime": "1794733334206",
            }
        ],
        known_order_ids=set(),
        matched_order_ids=set(),
        symbol_assets={"NEARUSDT": "near"},
    )

    assert len(fills) == 1
    assert fills[0].position_side == "short"
    assert fills[0].action == "EXTERNAL_CLOSE"


def test_external_fill_with_malformed_fee_is_reported_not_silently_zeroed() -> None:
    errors: list[dict] = []
    fills = execute_live_plan._external_order_fills(
        [
            {
                "orderId": "manual-bad-fee",
                "clientOid": "manual",
                "symbol": "NEARUSDT",
                "side": "buy",
                "posSide": "short",
                "orderStatus": "filled",
                "qty": "5",
                "cumExecQty": "5",
                "avgPrice": "3.2",
                "cumExecValue": "16",
                "feeDetail": [{"fee": "oops", "feeCoin": "USDT"}],
                "updatedTime": "1794733334206",
            }
        ],
        known_order_ids=set(),
        matched_order_ids=set(),
        symbol_assets={"NEARUSDT": "near"},
        errors=errors,
    )

    assert len(fills) == 1
    assert fills[0].fee == 0.0
    assert len(errors) == 1
    assert "fee could not be reconciled" in errors[0]["error"]


def test_journal_preserves_strategy_stop_provenance() -> None:
    report = ExecutionReport(
        signal_date="2026-11-13",
        equity_before=500.0,
        equity_after=500.0,
        positions_after=[],
        fills=[_venue_stop_fill()],
    )

    entry = execute_live_plan._journal_entry(
        report,
        signal_date="2026-11-13",
        run_at=datetime(2026, 11, 15, 1, 5, tzinfo=timezone.utc),
        prev_equity=500.0,
        capital_flow=0.0,
        warnings=[],
    )

    trade = entry.trades[0]
    assert trade["reason"] == "venue_strategy_stop"
    assert trade["strategy_order_id"] == "strategy-stop-1"
    assert trade["triggered_at"] == "2026-11-15T00:00:00+00:00"


def test_active_event_record_freezes_signal_date_and_position_targets() -> None:
    from atlas20.derivatives.execution import ContractSpec

    plan = ExecutionPlan(
        equity=500.0,
        leverage=2.0,
        target_margin_ratio=0.515,
        orders=[],
        margin_intents=[],
        warnings=[],
        target_notional={"near": 50.0},
        expected_gross_notional=50.0,
        expected_margin=25.75,
        signed_target_notional={"near": -50.0},
    )

    record = execute_live_plan._active_event_record(
        plan,
        {"near": -0.1},
        {"near": ContractSpec("NEARUSDT")},
        {"near": 5.0},
        track_spec="PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090",
        signal_date=pd.Timestamp("2026-11-13T00:00:00Z"),
        target_identity="sha256:target",
        execution_hint=pd.Timestamp("2026-11-14T01:05:00Z"),
        applied_at="2026-11-14T01:10:00+00:00",
        failures=[],
    )

    assert record["signal_date"] == "2026-11-13"
    assert record["targets_sha256"] == "sha256:target"
    assert record["track_spec"] == "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090"
    assert record["position_status"] == "ok"
    assert record["target_quantities"] == {"NEARUSDT": pytest.approx(10.0)}


def test_margin_only_failure_keeps_event_position_application_ok() -> None:
    failures = [
        {
            "symbol": "NEARUSDT",
            "action": "MARGIN",
            "side": "short",
            "size": "1",
            "error": "margin rejected",
        }
    ]

    assert execute_live_plan._position_application_failures(failures) == []


def test_persisted_state_keeps_the_active_target_event(tmp_path: Path) -> None:
    entry = JournalEntry(
        date="2026-11-14",
        run_at_utc="2026-11-14T16:38:00+00:00",
        signal_date="2026-11-13",
        equity=500.0,
        position_value=50.0,
        positions=[{"symbol": "NEARUSDT", "side": "long", "qty": 10.0}],
        cash=450.0,
        day_pnl=0.0,
        day_return=0.0,
        fees_today=0.0,
        funding_total=0.0,
        unrealised_pnl=0.0,
    )
    state_path = tmp_path / "state.json"
    active_event = {
        "track_spec": "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090",
        "signal_date": "2026-11-13",
        "targets_sha256": "sha256:target",
        "target_quantities": {"NEARUSDT": 10.0},
        "position_status": "ok",
        "stopped_symbols": {},
    }

    execute_live_plan._persist_run_result(
        json_out=tmp_path / "latest.json",
        payload={"status": "ok"},
        journal_file=tmp_path / "journal.csv",
        entry=entry,
        state_file=state_path,
        key="SPEC|2026-11-13|2026-11-14",
        status="ok",
        report=ExecutionReport(signal_date="2026-11-13"),
        account_fp="account-fingerprint",
        active_event=active_event,
    )

    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["active_event"] == active_event


def test_active_event_records_confirmed_venue_stop_without_clearing_target_book() -> None:
    event = {
        "signal_date": "2026-11-13",
        "target_quantities": {"NEARUSDT": 10.0},
        "stopped_symbols": {},
    }

    merged = execute_live_plan._record_stopped_fills(
        event,
        [_venue_stop_fill()],
    )

    assert merged["target_quantities"] == {"NEARUSDT": 10.0}
    assert merged["stopped_symbols"] == {
        "NEARUSDT": {
            "order_id": "executed-stop-1",
            "strategy_order_id": "strategy-stop-1",
            "triggered_at": "2026-11-15T00:00:00+00:00",
            "quantity": 10.0,
            "requested_quantity": 10.0,
            "stop_loss": 6.0,
            "stop_trigger_by": "mark",
            "stop_order_type": "market",
        }
    }


def test_current_reconciliation_stop_blocks_reopen_even_before_event_applied_at() -> None:
    event = {
        "applied_at": "2026-11-15T01:06:00+00:00",
        "stopped_symbols": {},
    }

    merged = execute_live_plan._record_stopped_fills(
        event,
        [_venue_stop_fill(triggered_at="2026-11-15T00:30:00+00:00")],
        include_before_application=True,
    )

    assert merged["stopped_symbols"]["NEARUSDT"]["order_id"] == "executed-stop-1"


def test_new_target_event_does_not_mark_a_prior_cycle_stop_as_current() -> None:
    event = {
        "signal_date": "2026-11-15",
        "applied_at": "2026-11-15T01:05:00+00:00",
        "target_quantities": {"NEARUSDT": 9.0},
        "stopped_symbols": {},
    }

    merged = execute_live_plan._record_stopped_fills(
        event,
        [_venue_stop_fill()],
    )

    assert merged["stopped_symbols"] == {}


def test_stop_recovery_uses_its_last_successful_high_water_mark() -> None:
    trigger_ms = int(
        pd.Timestamp("2026-11-14T10:00:00Z").timestamp() * 1000
    )
    journal = pd.DataFrame(
        [
            JournalEntry(
                date="2026-11-14",
                run_at_utc="2026-11-14T16:38:00+00:00",
                signal_date="2026-11-13",
                equity=500.0,
                position_value=50.0,
                cash=450.0,
                day_pnl=0.0,
                day_return=0.0,
                fees_today=0.0,
                funding_total=0.0,
                unrealised_pnl=0.0,
                positions=[
                    {
                        "symbol": "NEARUSDT",
                        "side": "short",
                        "qty": 10.0,
                        "normalized_stop_loss": 6.0,
                    }
                ],
                trades=[
                    {
                        "order_id": "entry-1",
                        "symbol": "NEARUSDT",
                        "action": "OPEN",
                        "side": "sell",
                        "qty": 10.0,
                        "status": "filled",
                        "stop_loss": 6.0,
                        "requested_stop_loss": 6.0,
                        "stop_trigger_by": "mark",
                        "stop_order_type": "market",
                    }
                ],
            ).as_row()
        ]
    )
    client = _StopHistoryClient(trigger_ms=trigger_ms)

    fills, errors = execute_live_plan._recover_venue_stop_fills(
        client,
        journal=journal,
        state={
            "last_run_at": "2026-11-14T16:38:00+00:00",
            "stop_reconciliation_through": "2026-11-14T00:00:00+00:00",
        },
        symbol_assets={"NEARUSDT": "near"},
        run_at=datetime(2026, 11, 15, 1, 5, tzinfo=timezone.utc),
    )

    assert errors == []
    assert len(fills) == 1
    assert client.strategy_window["start_time_ms"] <= trigger_ms


def test_stop_recovery_rescans_a_late_arriving_history_row_beyond_one_hour() -> None:
    trigger_ms = int(
        pd.Timestamp("2026-11-14T10:00:00Z").timestamp() * 1000
    )
    journal = pd.DataFrame(
        [
            JournalEntry(
                date="2026-11-14",
                run_at_utc="2026-11-14T09:00:00+00:00",
                signal_date="2026-11-13",
                equity=500.0,
                position_value=50.0,
                cash=450.0,
                day_pnl=0.0,
                day_return=0.0,
                fees_today=0.0,
                funding_total=0.0,
                unrealised_pnl=0.0,
                positions=[
                    {
                        "symbol": "NEARUSDT",
                        "side": "short",
                        "qty": 10.0,
                        "normalized_stop_loss": 6.0,
                    }
                ],
                trades=[
                    {
                        "order_id": "entry-1",
                        "symbol": "NEARUSDT",
                        "action": "OPEN",
                        "side": "sell",
                        "qty": 10.0,
                        "status": "filled",
                        "stop_loss": 6.0,
                        "requested_stop_loss": 6.0,
                        "stop_trigger_by": "mark",
                        "stop_order_type": "market",
                    }
                ],
            ).as_row()
        ]
    )
    client = _StopHistoryClient(trigger_ms=trigger_ms)

    fills, errors = execute_live_plan._recover_venue_stop_fills(
        client,
        journal=journal,
        state={
            "last_run_at": "2026-11-14T16:00:00+00:00",
            "stop_reconciliation_through": "2026-11-14T16:00:00+00:00",
        },
        symbol_assets={"NEARUSDT": "near"},
        run_at=datetime(2026, 11, 14, 17, 0, tzinfo=timezone.utc),
    )

    assert errors == []
    assert len(fills) == 1
    assert client.strategy_window["start_time_ms"] <= trigger_ms


def test_persisted_state_advances_stop_reconciliation_high_water(tmp_path: Path) -> None:
    entry = JournalEntry(
        date="2026-11-15",
        run_at_utc="2026-11-15T01:05:00+00:00",
        signal_date="2026-11-13",
        equity=500.0,
        position_value=50.0,
        positions=[{"symbol": "NEARUSDT", "side": "long", "qty": 10.0}],
        cash=450.0,
        day_pnl=0.0,
        day_return=0.0,
        fees_today=0.0,
        funding_total=0.0,
        unrealised_pnl=0.0,
    )
    state_path = tmp_path / "state.json"

    execute_live_plan._persist_run_result(
        json_out=tmp_path / "latest.json",
        payload={"status": "ok"},
        journal_file=tmp_path / "journal.csv",
        entry=entry,
        state_file=state_path,
        key="SPEC|2026-11-13|2026-11-15",
        status="ok",
        report=ExecutionReport(signal_date="2026-11-13"),
        stop_reconciliation_through="2026-11-15T01:06:00+00:00",
    )

    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["stop_reconciliation_through"] == "2026-11-15T01:06:00+00:00"
    assert state["last_run_mode"] == "execution"
    assert state["runs"][-1]["mode"] == "execution"


def test_dry_run_does_not_write_live_state_or_journal(tmp_path: Path, monkeypatch) -> None:
    from atlas20.derivatives.execution import AccountState

    class _Client:
        def account_info(self):
            return {
                "userId": "dry-run-user",
                "permType": "read_and_write",
                "permissions": ["uta_trade", "uta_mgt"],
            }

        def account_assets(self):
            return {"usdtEquity": "100", "assets": [{"coin": "USDT", "available": "100"}]}

        def current_positions(self):
            return []

    prices = tmp_path / "prices.json"
    prices.write_text("{}", encoding="utf-8")
    state = tmp_path / "state.json"
    journal = tmp_path / "journal.csv"
    latest = tmp_path / "latest.json"
    # At 00:00–01:04 UTC yesterday's event is legitimately not due yet.
    class _Due(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 22, 1, 5, 1, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr(execute_live_plan, "datetime", _Due)
    signal_date = pd.Timestamp("2026-12-21", tz="UTC")

    monkeypatch.setenv("ATLAS20_BITGET_API_KEY", "test-key")
    monkeypatch.setenv("ATLAS20_BITGET_SECRET_KEY", "test-secret")
    monkeypatch.setenv("ATLAS20_BITGET_PASSPHRASE", "test-pass")
    monkeypatch.setattr(execute_live_plan, "BitgetPrivateClient", lambda _: _Client())
    monkeypatch.setattr(
        execute_live_plan,
        "load_latest_targets",
        lambda _, **_kwargs: (
            signal_date,
            signal_date + pd.Timedelta(days=1, hours=1, minutes=5),
            pd.DataFrame(columns=["asset", "target_weight"]),
        ),
    )
    monkeypatch.setattr(execute_live_plan, "load_symbol_map", lambda _: {})
    monkeypatch.setattr(execute_live_plan, "fetch_public_instruments", lambda _: [])
    monkeypatch.setattr(execute_live_plan, "specs_from_instruments", lambda *_: {})
    monkeypatch.setattr(
        execute_live_plan,
        "account_state_from_bitget",
        lambda *_: AccountState(equity=100.0, available_margin=100.0),
    )
    monkeypatch.setattr(
        execute_live_plan,
        "_persist_run_result",
        lambda **_: (_ for _ in ()).throw(
            AssertionError("dry run wrote live state")
        ),
    )
    monkeypatch.setattr(
        execute_live_plan,
        "_event_completion_issues",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("dry run compared planned orders with the untouched venue book")
        ),
    )

    args = execute_live_plan.parse_args(
        [
            "--allow-late-execution",
            "--allow-stale-signal",
            "--manifest-file",
            str(tmp_path / "missing-manifest.json"),
            "--prices-file",
            str(prices),
            "--state-file",
            str(state),
            "--journal-file",
            str(journal),
            "--json-out",
            str(latest),
            "--kill-switch",
            str(tmp_path / "missing.kill"),
        ]
    )

    assert execute_live_plan._main(args) == 0
    assert not state.exists()
    assert not journal.exists()
    assert not latest.exists()



def test_next_day_partial_event_wires_frozen_quantities_into_the_plan(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("ATLAS20_TRACK_PROFILE", "ls45-g125")
    from atlas20.derivatives.execution import AccountState, ContractSpec

    class _Client:
        def account_info(self):
            return {"userId": "account-a"}

        def current_positions(self):
            return []

    signal_date = pd.Timestamp.now(tz="UTC").normalize() - pd.Timedelta(days=2)
    execution_hint = signal_date + pd.Timedelta(days=1, hours=1, minutes=5)
    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps(
            {
                "account_fingerprint": "account-a",
                "last_key": (
                    "PR2026-11-LS45-H5-LS23-PROFITLOCK-STRONGER21"
                    "|2026-11-13|target-a|2026-11-15"
                ),
                "last_status": "partial",
                "runs": [
                    {
                        "key": (
                            "PR2026-11-LS45-H5-LS23-PROFITLOCK-STRONGER21"
                            "|2026-11-13|target-a|2026-11-15"
                        )
                    }
                ],
                "active_event": {
                    "track_spec": "PR2026-11-LS45-H5-LS23-PROFITLOCK-STRONGER21",
                    "signal_date": str(signal_date.date()),
                    "targets_sha256": "",
                    "execution_hint": execution_hint.isoformat(),
                    "applied_at": (execution_hint + pd.Timedelta(minutes=1)).isoformat(),
                    "equity_at_execution": 500.0,
                    "target_weights": {"near": -0.1},
                    "prices": {"near": 5.0},
                    "target_quantities": {"NEARUSDT": 10.0},
                    "position_status": "partial",
                    "position_failures": [{"symbol": "*", "action": "VERIFY"}],
                    "stopped_symbols": {},
                },
            }
        ),
        encoding="utf-8",
    )
    prices = tmp_path / "prices.json"
    prices.write_text(json.dumps({"NEARUSDT": 5.0}), encoding="utf-8")
    seen: dict = {}

    def capture_plan(account, targets, specs, prices_by_asset, **kwargs):
        seen.update(
            account=account,
            targets=targets,
            prices=prices_by_asset,
            kwargs=kwargs,
        )
        return ExecutionPlan(
            equity=account.equity,
            leverage=2.0,
            target_margin_ratio=0.515,
            orders=[],
            margin_intents=[],
            warnings=[],
            target_notional={},
            expected_gross_notional=0.0,
            expected_margin=0.0,
            signed_target_notional={},
        )

    monkeypatch.setenv("ATLAS20_BITGET_API_KEY", "test-key")
    monkeypatch.setenv("ATLAS20_BITGET_SECRET_KEY", "test-secret")
    monkeypatch.setenv("ATLAS20_BITGET_PASSPHRASE", "test-pass")
    monkeypatch.setattr(execute_live_plan, "BitgetPrivateClient", lambda _: _Client())
    monkeypatch.setattr(execute_live_plan, "account_fingerprint", lambda _: "account-a")
    monkeypatch.setattr(
        execute_live_plan,
        "load_latest_targets",
        lambda _, **_kwargs: (
            signal_date,
            signal_date + pd.Timedelta(days=1, hours=1, minutes=5),
            pd.DataFrame([{"asset": "near", "target_weight": -0.1}]),
        ),
    )
    monkeypatch.setattr(execute_live_plan, "load_symbol_map", lambda _: {"near": "NEARUSDT"})
    monkeypatch.setattr(execute_live_plan, "fetch_public_instruments", lambda _: [])
    monkeypatch.setattr(
        execute_live_plan,
        "specs_from_instruments",
        lambda *_: {"near": ContractSpec("NEARUSDT", min_order_qty=1.0)},
    )
    monkeypatch.setattr(
        execute_live_plan,
        "account_state_from_bitget",
        lambda *_: AccountState(equity=500.0, available_margin=0.0),
    )
    monkeypatch.setattr(execute_live_plan, "build_execution_plan", capture_plan)
    monkeypatch.setattr(execute_live_plan, "_event_completion_issues", lambda *_, **__: [])

    args = execute_live_plan.parse_args(
        [
            "--allow-late-execution",
            "--allow-stale-signal",
            "--manifest-file",
            str(tmp_path / "missing-manifest.json"),
            "--prices-file",
            str(prices),
            "--state-file",
            str(state_path),
            "--journal-file",
            str(tmp_path / "journal.csv"),
            "--json-out",
            str(tmp_path / "latest.json"),
            "--kill-switch",
            str(tmp_path / "missing.kill"),
        ]
    )

    assert execute_live_plan._main(args) == 0
    assert seen["kwargs"]["rebalance_to_target"] is True
    assert seen["kwargs"]["target_quantities"] == {"near": -10.0}


def test_rolled_back_target_event_is_rejected_before_network_setup(
    tmp_path: Path, monkeypatch
) -> None:
    """A target older than the applied event must fail before any venue access.

    A strictly newer event is now applied even when its execution day has
    passed, so the pre-network guard has to key on an actual rollback: the
    target predating the active event, or a restated hash for the same date.
    """
    monkeypatch.setenv("ATLAS20_TRACK_PROFILE", "ls45-g125")

    from atlas20.derivatives.live_chain import (
        LS45_G125_FROZEN_CONFIG,
        LS45_G125_MANIFEST_TOP_LEVEL,
        LS45_G125_SPEC,
        file_sha256,
    )

    targets = tmp_path / "oos_targets.csv"
    targets.write_text(
        "signal_date,execution_hint,asset,target_weight,change_weight,action\n"
        "2026-11-20T00:00:00Z,2026-11-21T01:05:00Z,near,-0.125,-0.125,OPEN\n",
        encoding="utf-8",
    )
    target_identity = file_sha256(targets)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "tracked_spec": LS45_G125_SPEC,
                "frozen_config": LS45_G125_FROZEN_CONFIG,
                **LS45_G125_MANIFEST_TOP_LEVEL,
                "signal_end_date": "2026-11-21",
                "index_end_date": "2026-11-21",
                "last_mark": datetime.now(timezone.utc).isoformat(),
                "targets_file": targets.name,
                "targets_sha256": target_identity,
                "data_fingerprint": "sha256:current",
                "data_audit_passed": True,
            }
        ),
        encoding="utf-8",
    )
    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps(
            {
                "active_event": {
                    "track_spec": LS45_G125_SPEC,
                    # Newer than the 2026-11-20 target row: a rollback.
                    "signal_date": "2026-11-27",
                    "targets_sha256": "old-target",
                    "target_weights": {"near": -0.1},
                    "target_quantities": {"NEARUSDT": 10.0},
                    "position_status": "ok",
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(execute_live_plan, "_read_state", lambda _path: json.loads(state_path.read_text()))
    monkeypatch.setattr(execute_live_plan, "_require_existing_state_payload", lambda *_args: None)
    monkeypatch.setattr(execute_live_plan, "_require_state_track", lambda *_args: None)
    monkeypatch.setattr(
        execute_live_plan,
        "_executable_universe_commitment_issue",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        execute_live_plan,
        "audit_derivatives_data",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("data audit must not start for a rolled-back event")
        ),
    )
    monkeypatch.setattr(
        execute_live_plan,
        "load_symbol_map",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("market setup must not start for a rolled-back event")
        ),
    )
    monkeypatch.setattr(
        execute_live_plan,
        "BitgetPrivateClient",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("venue access must not start for a rolled-back event")
        ),
    )
    args = execute_live_plan.parse_args(
        [
            "--live",
            "--require-isolated",
            "--allow-late-execution",
            "--allow-stale-signal",
            "--force",
            "--spec",
            LS45_G125_SPEC,
            "--targets-file",
            str(targets),
            "--manifest-file",
            str(manifest),
            "--state-file",
            str(state_path),
            "--journal-file",
            str(tmp_path / "journal.csv"),
            "--json-out",
            str(tmp_path / "latest.json"),
            "--kill-switch",
            str(tmp_path / "missing.kill"),
        ]
    )

    with pytest.raises(SystemExit, match="stale target event"):
        execute_live_plan._main(args)

def test_event_plan_mode_uses_frozen_quantities_only_for_a_partial_active_event() -> None:
    partial = {
        "signal_date": "2026-11-13",
        "targets_sha256": "target-a",
        "position_status": "partial",
    }
    complete = {**partial, "position_status": "ok"}

    assert execute_live_plan._event_plan_mode(
        fresh_target_event=True, active_event=None
    ) == "fresh"
    assert execute_live_plan._event_plan_mode(
        fresh_target_event=True, active_event=partial
    ) == "complete"
    assert execute_live_plan._event_plan_mode(
        fresh_target_event=False, active_event=partial
    ) == "complete"
    assert execute_live_plan._event_plan_mode(
        fresh_target_event=False, active_event=complete
    ) == "maintain"


def test_event_quantities_force_every_stopped_symbol_flat() -> None:
    quantities = execute_live_plan._signed_event_target_quantities(
        {
            "target_weights": {"near": -0.0625, "zcash": -0.07},
            "target_quantities": {"NEARUSDT": 9.0, "ZECUSDT": 0.035},
        },
        {"near": "NEARUSDT", "zcash": "ZECUSDT"},
        {"NEARUSDT": {"order_id": "stop-1"}},
    )

    assert quantities == {"near": 0.0, "zcash": pytest.approx(-0.035)}


def test_event_target_quantities_survive_a_blocked_plan_leg() -> None:
    plan = ExecutionPlan(
        equity=500.0,
        leverage=2.0,
        target_margin_ratio=0.515,
        orders=[],
        margin_intents=[],
        warnings=[],
        target_notional={},
        expected_gross_notional=0.0,
        expected_margin=0.0,
        signed_target_notional={},
    )

    quantities = execute_live_plan._event_target_quantities(
        plan,
        {"near": -0.1},
        {"near": execute_live_plan.ContractSpec("NEARUSDT")},
        {"near": 5.0},
    )

    assert quantities == {"NEARUSDT": pytest.approx(10.0)}


def test_same_event_record_retry_preserves_first_application_and_stops() -> None:
    from atlas20.derivatives.execution import ContractSpec

    plan = ExecutionPlan(
        equity=500.0,
        leverage=2.0,
        target_margin_ratio=0.515,
        orders=[],
        margin_intents=[],
        warnings=[],
        target_notional={"near": 50.0},
        expected_gross_notional=50.0,
        expected_margin=25.75,
        signed_target_notional={"near": -50.0},
    )
    prior = {
        "track_spec": "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090",
        "signal_date": "2026-11-13",
        "targets_sha256": "target-a",
        "execution_hint": "2026-11-14T01:05:00+00:00",
        "applied_at": "2026-11-14T01:06:00+00:00",
        "equity_at_execution": 500.0,
        "target_weights": {"near": -0.1},
        "prices": {"near": 5.0},
        "target_quantities": {"NEARUSDT": 10.0},
        "position_status": "ok",
        "position_failures": [],
        "stopped_symbols": {
            "NEARUSDT": {
                "order_id": "executed-stop-1",
                "strategy_order_id": "strategy-stop-1",
                "triggered_at": "2026-11-15T00:00:00+00:00",
                "quantity": 10.0,
            }
        },
    }

    record = execute_live_plan._active_event_record(
        plan,
        {"near": -0.1},
        {"near": ContractSpec("NEARUSDT")},
        {"near": 5.0},
        track_spec="PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090",
        signal_date=pd.Timestamp("2026-11-13T00:00:00Z"),
        target_identity="target-a",
        execution_hint=pd.Timestamp("2026-11-14T01:05:00Z"),
        applied_at="2026-11-15T01:06:00+00:00",
        failures=[],
        previous=prior,
    )

    assert record["applied_at"] == prior["applied_at"]
    assert record["stopped_symbols"] == prior["stopped_symbols"]


def test_event_completion_uses_the_effective_risk_overlay_quantity() -> None:
    issues = execute_live_plan._event_completion_issues(
        {
            "target_weights": {"near": -0.1},
            "target_quantities": {"NEARUSDT": 10.0},
            "prices": {"near": 5.0},
            "stopped_symbols": {},
            "risk_overlay": {
                "target_quantities": {"NEARUSDT": 4.0},
                "reason": "risk_cap_scaled",
            },
        },
        positions=[
            {
                "symbol": "NEARUSDT",
                "posSide": "short",
                "total": "4",
                "markPrice": "5",
            }
        ],
        symbol_assets={"NEARUSDT": "near"},
        specs_by_symbol={"NEARUSDT": execute_live_plan.ContractSpec("NEARUSDT")},
    )

    assert issues == []


def test_risk_overlay_uses_planned_cap_without_erasing_an_unrelated_missing_leg() -> None:
    from atlas20.derivatives.execution import ContractSpec, build_execution_plan

    event = {"target_weights": {"near": 0.9, "zcash": 0.1},
             "target_quantities": {"NEARUSDT": 100.0, "ZECUSDT": 7.0}}
    specs = {symbol: ContractSpec(symbol, quantity_multiplier=1) for symbol in ("NEARUSDT", "ZECUSDT")}
    assets = {"NEARUSDT": "near", "ZECUSDT": "zcash"}
    held = PositionState(asset="near", symbol="NEARUSDT", side="long", size=100,
                         entry_price=2, mark_price=2, margin=103)
    plan = build_execution_plan(
        AccountState(equity=100, available_margin=0, positions={"near": held}),
        event["target_weights"], {a: specs[sym] for sym, a in assets.items()},
        {"near": 2, "zcash": 3}, target_quantities={"near": 100, "zcash": 7},
        max_gross_exposure=125, rebalance_to_target=False,
    )
    assert plan.risk_cap_quantities == {"near": 62.0}
    quantities = execute_live_plan._risk_overlay_quantities(
        event, capped_quantities=plan.risk_cap_quantities, symbol_assets=assets,
    )
    assert quantities == {"NEARUSDT": 62.0, "ZECUSDT": 7.0}
    event["risk_overlay"] = {"reason": "risk_cap_scaled", "target_quantities": quantities}
    issues = execute_live_plan._event_completion_issues(
        event, positions=[{"symbol": "NEARUSDT", "posSide": "long", "total": "95"}],
        symbol_assets=assets, specs_by_symbol=specs,
    )
    assert any("NEARUSDT" in issue for issue in issues)
    assert any("ZECUSDT" in issue for issue in issues)


def test_risk_overlay_does_not_erase_cash_starved_orders_or_raise_a_prior_cap() -> None:
    from atlas20.derivatives.execution import ContractSpec, build_execution_plan

    plan = build_execution_plan(
        AccountState(equity=100, available_margin=10), {"near": 1.0},
        {"near": ContractSpec("NEARUSDT", quantity_multiplier=1)}, {"near": 2},
        max_gross_exposure=80, max_margin_utilization=0.9,
    )
    assert plan.signed_target_notional["near"] < 80
    assert plan.risk_cap_quantities == {"near": 40}
    event = {"target_weights": {"near": 1.0}, "target_quantities": {"NEARUSDT": 50},
             "risk_overlay": {"reason": "risk_cap_scaled", "target_quantities": {"NEARUSDT": 30}}}
    assert execute_live_plan._risk_overlay_quantities(
        event, capped_quantities=plan.risk_cap_quantities, symbol_assets={"NEARUSDT": "near"},
    ) == {"NEARUSDT": 30.0}


def test_protect_only_completes_a_stopped_leg_that_the_overlay_already_zeroed() -> None:
    active_event = {
        "target_weights": {"near": -0.1, "zcash": -0.07},
        "target_quantities": {"NEARUSDT": 10.0, "ZECUSDT": 7.0},
        "prices": {"near": 5.0, "zcash": 10.0},
        "stopped_symbols": {
            "ZECUSDT": {
                "order_id": "stop-1",
                "strategy_order_id": "strategy-1",
                "quantity": 7.0,
            }
        },
        "risk_overlay": {
            "target_quantities": {"NEARUSDT": 4.0, "ZECUSDT": 0.0},
            "reason": "risk_cap_scaled",
        },
    }

    issues = execute_live_plan._event_completion_issues(
        active_event,
        positions=[
            {
                "symbol": "NEARUSDT",
                "posSide": "short",
                "total": "4",
                "markPrice": "5",
            }
        ],
        symbol_assets={"NEARUSDT": "near", "ZECUSDT": "zcash"},
        specs_by_symbol={
            "NEARUSDT": execute_live_plan.ContractSpec("NEARUSDT"),
            "ZECUSDT": execute_live_plan.ContractSpec("ZECUSDT"),
        },
    )

    assert issues == []


def test_event_completion_check_flags_a_wrong_signed_position() -> None:
    issues = execute_live_plan._event_completion_issues(
        {
            "target_weights": {"near": -0.1},
            "target_quantities": {"NEARUSDT": 10.0},
            "prices": {"near": 5.0},
            "stopped_symbols": {},
        },
        positions=[
            {
                "symbol": "NEARUSDT",
                "posSide": "long",
                "total": "10",
                "markPrice": "5",
            }
        ],
        symbol_assets={"NEARUSDT": "near"},
        specs_by_symbol={"NEARUSDT": execute_live_plan.ContractSpec("NEARUSDT")},
    )

    assert issues == ["NEARUSDT 目标数量 10 vs 实际 10"]



class _ReconcileStopClient:
    def __init__(self, trigger_ms: int) -> None:
        self.trigger_ms = trigger_ms

    def account_assets(self):
        return {
            "usdtEquity": "500.03",
            "assets": [{"coin": "USDT", "available": "469.00", "balance": "500.03"}],
        }

    def current_positions(self):
        return []

    def strategy_order_history(self, **_kwargs):
        return [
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
                "updatedTime": str(self.trigger_ms),
            }
        ]

    def order_history_all(self, **_kwargs):
        return [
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
                "createdTime": str(self.trigger_ms),
                "updatedTime": str(self.trigger_ms),
            }
        ]

    def position_history(self, **_kwargs):
        return [
            {
                "positionId": "near-short-cycle",
                "symbol": "NEARUSDT",
                "posSide": "short",
                "createdTime": str(self.trigger_ms - 172_800_000),
                "updatedTime": str(self.trigger_ms),
                "totalFunding": "0.01",
            }
        ]


def test_reconcile_only_status_never_upgrades_an_incomplete_run() -> None:
    assert execute_live_plan._reconcile_only_status(
        previous_status="partial",
        active_event={"position_status": "ok"},
        stop_errors=[],
    ) == "partial"
    assert execute_live_plan._reconcile_only_status(
        previous_status="ok",
        active_event={"position_status": "partial"},
        stop_errors=[],
    ) == "partial"
    assert execute_live_plan._reconcile_only_status(
        previous_status="ok",
        active_event={"position_status": "ok"},
        stop_errors=[],
    ) == "ok"


def test_reconcile_only_imports_a_post_execution_stop_once_and_attributes_funding(
    tmp_path: Path,
) -> None:
    from atlas20.derivatives.live_journal import load_journal, upsert_entry

    trigger = pd.Timestamp("2026-11-15T02:00:00Z")
    trigger_ms = int(trigger.timestamp() * 1000)
    journal_path = tmp_path / "journal.csv"
    previous = JournalEntry(
        date="2026-11-14",
        run_at_utc="2026-11-14T01:06:00+00:00",
        signal_date="2026-11-13",
        equity=500.0,
        position_value=61.0,
        cash=439.0,
        day_pnl=0.0,
        day_return=0.0,
        fees_today=0.01,
        funding_total=0.004,
        unrealised_pnl=0.0,
        positions=[
            {
                "symbol": "NEARUSDT",
                "side": "short",
                "qty": 10.0,
                "normalized_stop_loss": 6.0,
                "funding_cumulative": 0.004,
            }
        ],
        trades=[
            {
                "order_id": "near-open-prior-day",
                "symbol": "NEARUSDT",
                "action": "OPEN",
                "side": "sell",
                "qty": 10.0,
                "status": "filled",
                "stop_loss": 6.0,
                "requested_stop_loss": 6.0,
                "stop_trigger_by": "mark",
                "stop_order_type": "market",
            }
        ],
    )
    current = JournalEntry(
        date="2026-11-15",
        run_at_utc="2026-11-15T01:06:00+00:00",
        signal_date="2026-11-13",
        equity=500.0,
        position_value=61.0,
        cash=439.0,
        day_pnl=0.0,
        day_return=0.0,
        fees_today=0.0,
        funding_total=0.0,
        unrealised_pnl=0.0,
        positions=previous.positions,
        trades=[
            {
                "order_id": "near-open",
                "symbol": "NEARUSDT",
                "action": "OPEN",
                "side": "sell",
                "qty": 10.0,
                "status": "filled",
                "stop_loss": 6.0,
                "requested_stop_loss": 6.0,
                "stop_trigger_by": "mark",
                "stop_order_type": "market",
            }
        ],
    )
    upsert_entry(journal_path, previous)
    upsert_entry(journal_path, current)
    state_path = tmp_path / "state.json"
    active_event = {
            "track_spec": "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090",
        "signal_date": "2026-11-13",
        "targets_sha256": "target-a",
        "execution_hint": "2026-11-15T01:05:00+00:00",
        "applied_at": "2026-11-15T01:06:00+00:00",
        "equity_at_execution": 500.0,
        "target_weights": {"near": -0.1},
        "prices": {"near": 6.0},
        "target_quantities": {"NEARUSDT": 10.0},
        "position_status": "ok",
        "position_failures": [],
        "stopped_symbols": {},
    }
    state = {
        "account_fingerprint": "account-a",
        "last_key": (
            "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090"
            "|2026-11-13|target-a|2026-11-15"
        ),
        "last_status": "ok",
        "last_run_at": "2026-11-15T01:06:00+00:00",
            "runs": [
                {
                    "key": (
                        "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090"
                        "|2026-11-13|target-a|2026-11-15"
                    )
                }
            ],
        "active_event": active_event,
        "stop_reconciliation_through": "2026-11-15T01:06:00+00:00",
    }
    state_path.write_text(json.dumps(state), encoding="utf-8")
    args = execute_live_plan.parse_args(
        [
            "--live",
            "--reconcile-only",
            "--spec",
            "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090",
            "--state-file",
            str(state_path),
            "--journal-file",
            str(journal_path),
            "--json-out",
            str(tmp_path / "reconcile.json"),
            "--capital-flows-file",
            str(tmp_path / "flows.csv"),
        ]
    )
    client = _ReconcileStopClient(trigger_ms)
    run_at = trigger.to_pydatetime() + pd.Timedelta(minutes=5)

    code = execute_live_plan._reconcile_live_stops_from_context(
        args,
        client=client,
        state=state,
        symbol_assets={"NEARUSDT": "near"},
        account_fp="account-a",
        run_at=run_at,
    )

    assert code == 0
    journal = load_journal(journal_path)
    row = journal.loc[journal["date"].astype(str) == "2026-11-15"].iloc[-1]
    trades = json.loads(row["trades"])
    close_trades = [trade for trade in trades if trade.get("reason") == "venue_strategy_stop"]
    assert len(close_trades) == 1
    assert close_trades[0]["order_id"] == "executed-stop-1"
    assert any(trade.get("order_id") == "near-open" for trade in trades)
    assert float(row["funding_total"]) == pytest.approx(0.006)
    reconciled_state = json.loads(state_path.read_text(encoding="utf-8"))
    assert reconciled_state["active_event"]["stopped_symbols"]["NEARUSDT"]["order_id"] == "executed-stop-1"
    assert reconciled_state["stop_reconciliation_through"] == run_at.isoformat()

    second_code = execute_live_plan._reconcile_live_stops_from_context(
        args,
        client=client,
        state=reconciled_state,
        symbol_assets={"NEARUSDT": "near"},
        account_fp="account-a",
        run_at=run_at + pd.Timedelta(minutes=5),
    )

    assert second_code == 0
    journal = load_journal(journal_path)
    row = journal.loc[journal["date"].astype(str) == "2026-11-15"].iloc[-1]
    trades = json.loads(row["trades"])
    close_trades = [trade for trade in trades if trade.get("reason") == "venue_strategy_stop"]
    assert len(close_trades) == 1


def test_live_manifest_matches_the_pinned_ls104_spec() -> None:
    from atlas20.derivatives.live_chain import (
        LS104_G175_M090_FROZEN_CONFIG,
        LS104_G175_M090_MANIFEST_TOP_LEVEL,
        LS104_G175_M090_SPEC,
    )

    manifest = {
        "tracked_spec": LS104_G175_M090_SPEC,
        "frozen_config": LS104_G175_M090_FROZEN_CONFIG,
        **LS104_G175_M090_MANIFEST_TOP_LEVEL,
    }

    assert execute_live_plan._manifest_spec_issues(
        manifest,
        _manifest_args(
            spec=LS104_G175_M090_SPEC,
            max_gross_multiple=1.75,
            leverage=4.0,
            max_margin_utilization=0.90,
        ),
    ) == []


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
def test_live_manifest_cannot_override_the_pinned_ls104_profile(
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
    arg_values = {
        "spec": LS104_G175_M090_SPEC,
        "max_gross_multiple": 1.75,
        "cost_bps": 20.0,
        "leverage": 4.0,
        "max_margin_utilization": 0.90,
    }
    arg_values[arg_name] = forged_value
    args = _manifest_args(**arg_values)

    assert execute_live_plan._manifest_spec_issues(manifest, args)


def test_live_manifest_rejects_ls104_with_a_two_x_venue_leverage() -> None:
    from atlas20.derivatives.live_chain import (
        LS104_G175_M090_FROZEN_CONFIG,
        LS104_G175_M090_MANIFEST_TOP_LEVEL,
        LS104_G175_M090_SPEC,
    )

    manifest = {
        "tracked_spec": LS104_G175_M090_SPEC,
        "frozen_config": LS104_G175_M090_FROZEN_CONFIG,
        **LS104_G175_M090_MANIFEST_TOP_LEVEL,
    }

    issues = execute_live_plan._manifest_spec_issues(
        manifest,
        _manifest_args(
            spec=LS104_G175_M090_SPEC,
            max_gross_multiple=1.75,
            leverage=2.0,
            max_margin_utilization=0.90,
        ),
    )

    assert any("leverage=2" in issue for issue in issues)


def test_bootstrap_track_can_apply_one_non_current_event_to_an_empty_track_only() -> None:
    assert execute_live_plan._event_plan_mode(
        fresh_target_event=False,
        active_event=None,
        bootstrap_track=True,
    ) == "fresh"
    assert execute_live_plan._event_plan_mode(
        fresh_target_event=False,
        active_event={"position_status": "ok"},
        bootstrap_track=True,
    ) == "maintain"


def test_bootstrap_track_rejects_reused_state_journal_or_unhashed_manifest() -> None:
    manifest = {"targets_sha256": "target-a"}
    assert execute_live_plan._bootstrap_track_issues(
        requested=True,
        state={},
        journal=pd.DataFrame(),
        manifest=manifest,
    ) == []
    assert execute_live_plan._bootstrap_track_issues(
        requested=True,
        state={"last_key": "old"},
        journal=pd.DataFrame(),
        manifest=manifest,
    )
    assert execute_live_plan._bootstrap_track_issues(
        requested=True,
        state={},
        journal=pd.DataFrame([{"date": "2026-11-14"}]),
        manifest=manifest,
    )
    assert execute_live_plan._bootstrap_track_issues(
        requested=True,
        state={},
        journal=pd.DataFrame(),
        manifest={},
    )


def test_protect_only_cannot_upgrade_a_partial_execution_to_ok() -> None:
    """A risk-reduction pass must not suppress the scheduled full retry."""

    assert (
        execute_live_plan._protect_only_status(
            previous_status="partial", failures=[]
        )
        == "partial"
    )
    assert (
        execute_live_plan._protect_only_status(previous_status="ok", failures=[])
        == "ok"
    )
    assert (
        execute_live_plan._protect_only_status(
            previous_status="ok",
            failures=[{"symbol": "NEARUSDT", "action": "CLOSE"}],
        )
        == "partial"
    )


def test_same_day_retry_replaces_funding_with_the_full_day_recomputation() -> None:
    previous = JournalEntry(
        date="2026-11-15",
        run_at_utc="2026-11-15T06:35:00+00:00",
        signal_date="2026-11-13",
        equity=496.6,
        position_value=262.6,
        cash=364.2,
        day_pnl=None,
        day_return=None,
        fees_today=0.0,
        funding_total=-0.01,
        unrealised_pnl=-2.8,
        trades=[],
        notes=[],
    )
    current = JournalEntry(
        date="2026-11-15",
        run_at_utc="2026-11-15T09:20:55+00:00",
        signal_date="2026-11-13",
        equity=493.3,
        position_value=268.5,
        cash=355.5,
        day_pnl=None,
        day_return=None,
        fees_today=0.0,
        funding_total=-0.03,
        unrealised_pnl=-0.47,
        trades=[],
        notes=[],
    )

    merged = execute_live_plan._merge_same_day_entry(previous.as_row(), current)

    # current is computed against the previous *day's* cumulative funding, not
    # the earlier same-day snapshot, so it is the full-day amount and replaces
    # the stale row.  Summing would double count the open-position delta.
    assert merged.funding_total == pytest.approx(-0.03)


def test_delayed_target_event_is_not_rejected_only_because_it_is_late() -> None:
    """The owned event and current inputs matter, not an arbitrary elapsed-hours limit."""
    hint = pd.Timestamp("2026-11-21T01:05:00Z")
    now = pd.Timestamp("2026-11-23T02:00:00Z")

    assert execute_live_plan._event_plan_mode(
        fresh_target_event=False,
        active_event={"position_status": "ok", "signal_date": "2026-11-13"},
        target_signal_date="2026-11-20",
        manifest_signal_end_date="2026-11-21",
    ) == "execute"
    assert (
        execute_live_plan._execution_window_error(
            execution_hint=hint,
            now=now,
            catchup_hours=0.25,
            allow_late=False,
        )
        is None
    )


def test_same_target_event_is_not_pending_when_data_advances() -> None:
    """An unchanged book is a normal maintenance day, not a missed event."""

    assert execute_live_plan._event_plan_mode(
        fresh_target_event=False,
        active_event={"position_status": "ok", "signal_date": "2026-11-20"},
        target_signal_date="2026-11-20",
        manifest_signal_end_date="2026-11-21",
    ) == "maintain"


def test_latest_target_event_with_an_old_active_event_is_executed() -> None:
    """A target event on the manifest day must not hide behind maintain."""

    assert execute_live_plan._event_plan_mode(
        fresh_target_event=True,
        active_event={"position_status": "ok", "signal_date": "2026-11-13"},
        target_signal_date="2026-11-20",
        manifest_signal_end_date="2026-11-20",
    ) == "execute"


def test_fresh_target_event_remains_fresh_under_the_new_arguments() -> None:
    assert execute_live_plan._event_plan_mode(
        fresh_target_event=True,
        active_event=None,
        target_signal_date="2026-11-21",
        manifest_signal_end_date="2026-11-21",
    ) == "fresh"


def test_unapplied_newer_event_is_applied_on_a_later_cycle() -> None:
    """A newer event is applied even when its execution day already passed.

    An event-driven ledger only appends a row when the book changes, so a newer
    event stays the newest row while the evaluated data day keeps advancing.
    Refusing it would leave the account on the previous event forever, which is
    what blocked the 2026-12-04 event.  Late execution is still gated by the
    execution-window check, which requires an explicit operator override.
    """

    assert execute_live_plan._event_plan_mode(
        fresh_target_event=False,
        active_event={"position_status": "ok", "signal_date": "2026-11-13"},
        target_signal_date="2026-11-20",
        manifest_signal_end_date="2026-11-21",
    ) == "execute"


def test_target_ledger_ahead_of_the_manifest_is_pending() -> None:
    """Do not apply a target row from a mixed ledger/manifest snapshot."""

    assert execute_live_plan._event_plan_mode(
        fresh_target_event=False,
        active_event={"position_status": "ok", "signal_date": "2026-11-19"},
        target_signal_date="2026-11-21",
        manifest_signal_end_date="2026-11-20",
    ) == "pending"


def test_latest_target_event_with_older_active_uses_a_fresh_event_execution() -> None:
    """The current manifest event may execute even when the old active hash differs."""

    active_event = {
        "position_status": "ok",
        "signal_date": "2026-11-13",
        "targets_sha256": "old-target",
    }
    assert execute_live_plan._event_plan_mode(
        fresh_target_event=True,
        active_event=active_event,
        target_signal_date="2026-11-20",
        target_identity="new-target",
        manifest_signal_end_date="2026-11-20",
    ) == "execute"


def test_stale_restated_target_is_not_executable_on_a_later_manifest_day() -> None:
    stale_active = {
        "position_status": "ok",
        "signal_date": "2026-11-27",
        "targets_sha256": "ea13cf9259083d8e3d3fb31ea0a91dce2472b348af318f38d555d6f4447da33e",
    }

    assert execute_live_plan._event_plan_mode(
        fresh_target_event=False,
        active_event=stale_active,
        target_signal_date="2026-11-27",
        target_identity="87e9b758f0ca7608373d42f0e96974e85f08bc85d612b14f4c4754cd5176a9e4",
        manifest_signal_end_date="2026-11-28",
    ) == "stale"


def test_stale_restated_target_is_rejected_before_network_setup(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("ATLAS20_TRACK_PROFILE", "ls104-g175-m090")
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
            _valid_manifest_payload(
                tracked_spec=LS104_G175_M090_SPEC,
                frozen_config=LS104_G175_M090_FROZEN_CONFIG,
                **LS104_G175_M090_MANIFEST_TOP_LEVEL,
                targets_file=targets.name,
                targets_sha256=file_sha256(targets),
                data_fingerprint="sha256:test",
                data_audit_passed=True,
                last_mark="2026-11-29T00:00:00+00:00",
                signal_end_date="2026-11-28",
                index_end_date="2026-11-28",
            )
        ),
        encoding="utf-8",
    )
    state = {
        "active_event": {
            "track_spec": LS104_G175_M090_SPEC,
            "signal_date": "2026-11-27",
            "targets_sha256": "ea13cf9259083d8e3d3fb31ea0a91dce2472b348af318f38d555d6f4447da33e",
            "position_status": "ok",
        }
    }
    monkeypatch.setattr(execute_live_plan, "_read_state", lambda _path: state)
    monkeypatch.setattr(
        execute_live_plan,
        "_require_existing_state_payload",
        lambda *_args: None,
    )
    monkeypatch.setattr(execute_live_plan, "_require_state_track", lambda *_args: None)
    monkeypatch.setattr(
        execute_live_plan,
        "_executable_universe_commitment_issue",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        execute_live_plan,
        "audit_derivatives_data",
        lambda *_args, **_kwargs: type(
            "_Audit",
            (),
            {
                "passed": True,
                "hard_failures": [],
                "provenance": {"fingerprint": "sha256:test"},
            },
        )(),
    )
    monkeypatch.setattr(
        execute_live_plan,
        "load_symbol_map",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("stale target must fail before market setup")
        ),
    )
    monkeypatch.setattr(
        execute_live_plan,
        "BitgetPrivateClient",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("stale target must fail before venue access")
        ),
    )
    argv = [
        "--live",
        "--require-isolated",
        "--spec",
        LS104_G175_M090_SPEC,
        "--targets-file",
        str(targets),
        "--manifest-file",
        str(manifest),
        "--state-file",
        str(tmp_path / "state.json"),
        "--leverage",
        "4.0",
        "--max-gross-multiple",
        "1.75",
        "--max-margin-utilization",
        "0.90",
        "--allow-late-execution",
        "--allow-stale-signal",
        "--force",
    ]

    with pytest.raises(SystemExit, match="stale target event"):
        execute_live_plan._main(execute_live_plan.parse_args(argv))


def test_delayed_newer_target_is_executable_despite_changed_identity() -> None:
    """A newer event with a new hash is an event to apply, not a restatement.

    The 2026-11-27 restatement was the same signal date carrying two hashes.
    A strictly newer signal date is a different event entirely, so its changed
    identity is expected rather than suspicious.
    """
    active_event = {
        "position_status": "ok",
        "signal_date": "2026-11-27",
        "targets_sha256": "ea13cf9259083d8e3d3fb31ea0a91dce2472b348af318f38d555d6f4447da33e",
    }

    assert execute_live_plan._event_plan_mode(
        fresh_target_event=False,
        active_event=active_event,
        target_signal_date="2026-11-29",
        target_identity="87e9b758f0ca7608373d42f0e96974e85f08bc85d612b14f4c4754cd5176a9e4",
        manifest_signal_end_date="2026-11-30",
    ) == "execute"


def test_stale_event_identity_fails_before_timing_checks(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("ATLAS20_TRACK_PROFILE", "ls104-g175-m090")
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
            _valid_manifest_payload(
                tracked_spec=LS104_G175_M090_SPEC,
                frozen_config=LS104_G175_M090_FROZEN_CONFIG,
                **LS104_G175_M090_MANIFEST_TOP_LEVEL,
                targets_file=targets.name,
                targets_sha256=file_sha256(targets),
                data_fingerprint="sha256:test",
                data_audit_passed=True,
                last_mark=datetime.now(timezone.utc).isoformat(),
                signal_end_date="2026-11-27",
                index_end_date="2026-11-27",
            )
        ),
        encoding="utf-8",
    )
    state = {
        "active_event": {
            "track_spec": LS104_G175_M090_SPEC,
            "signal_date": "2026-11-27",
            "targets_sha256": "ea13cf9259083d8e3d3fb31ea0a91dce2472b348af318f38d555d6f4447da33e",
            "position_status": "ok",
        }
    }
    monkeypatch.setattr(execute_live_plan, "_read_state", lambda _path: state)
    monkeypatch.setattr(
        execute_live_plan,
        "_require_existing_state_payload",
        lambda *_args: None,
    )
    monkeypatch.setattr(execute_live_plan, "_require_state_track", lambda *_args: None)
    monkeypatch.setattr(
        execute_live_plan,
        "_executable_universe_commitment_issue",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        execute_live_plan,
        "audit_derivatives_data",
        lambda *_args, **_kwargs: type(
            "_Audit",
            (),
            {
                "passed": True,
                "hard_failures": [],
                "provenance": {"fingerprint": "sha256:test"},
            },
        )(),
    )
    monkeypatch.setattr(
        execute_live_plan,
        "_execution_window_error",
        lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("stale target must fail before the timing window")
        ),
    )
    monkeypatch.setattr(
        execute_live_plan,
        "load_symbol_map",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("stale target must fail before market setup")
        ),
    )
    argv = [
        "--live",
        "--require-isolated",
        "--spec",
        LS104_G175_M090_SPEC,
        "--targets-file",
        str(targets),
        "--manifest-file",
        str(manifest),
        "--state-file",
        str(tmp_path / "state.json"),
        "--leverage",
        "4.0",
        "--max-gross-multiple",
        "1.75",
        "--max-margin-utilization",
        "0.90",
        "--allow-late-execution",
        "--allow-stale-signal",
        "--force",
    ]

    with pytest.raises(SystemExit, match="stale target event"):
        execute_live_plan._main(execute_live_plan.parse_args(argv))


def test_persisted_run_records_the_frozen_quantity_anchor(tmp_path) -> None:
    """Each run row must persist the event's quantity anchor.

    ``audit_live_track`` proves the anchor was not rewritten by comparing the
    per-run ``target_quantities``.  If the executor never writes it, that audit
    can never fire and the immutability invariant is unproven.
    """
    from types import SimpleNamespace

    from scripts import execute_live_plan

    active_event = {
        "signal_date": "2026-11-27",
        "targets_sha256": "hash",
        "target_quantities": {"AVAXUSDT": 9.9, "XMRUSDT": 0.15},
    }
    report = SimpleNamespace(fills=[], failures=[])
    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps(
            {
                "last_key": "spec|2026-11-27|hash|2026-11-28",
                "runs": [],
                "attempt_counts": {},
            }
        ),
        encoding="utf-8",
    )

    execute_live_plan._write_state(
        path=state_path,
        key="spec|2026-11-27|hash|2026-11-29",
        status="ok",
        report=report,
        active_event=active_event,
        mode="execution",
    )

    persisted = json.loads(state_path.read_text(encoding="utf-8"))
    runs = persisted.get("runs")
    assert isinstance(runs, list) and runs
    assert runs[-1]["target_quantities"] == active_event["target_quantities"]


def test_newer_event_is_executable_when_data_has_advanced() -> None:
    """A brand-new event must not be blocked just because data moved on.

    An event-driven ledger only appends a row when the book changes, so the
    newest target date is normally older than the manifest's evaluated data day.
    The ``target_date < manifest_date`` branch used to return "stale" before the
    active-date comparison ever ran, which permanently blocked the 2026-12-04
    event: it could never catch up with a data day that keeps advancing.

    "Stale" is reserved for a target that predates the applied event or whose
    hash was restated for that date.
    """
    active = {
        "signal_date": "2026-11-27",
        "targets_sha256": "old-sha",
        "position_status": "ok",
    }

    for manifest_day in ("2026-12-04", "2026-12-05", "2026-12-07"):
        assert execute_live_plan._event_plan_mode(
            fresh_target_event=manifest_day == "2026-12-04",
            active_event=active,
            target_signal_date="2026-12-04",
            target_identity="new-sha",
            manifest_signal_end_date=manifest_day,
        ) == "execute"


def test_target_older_than_the_active_event_is_still_stale() -> None:
    """A rollback to an older event must remain a hard failure."""
    active = {
        "signal_date": "2026-12-04",
        "targets_sha256": "new-sha",
        "position_status": "ok",
    }

    assert execute_live_plan._event_plan_mode(
        fresh_target_event=False,
        active_event=active,
        target_signal_date="2026-11-27",
        target_identity="old-sha",
        manifest_signal_end_date="2026-12-05",
    ) == "stale"


def test_restated_hash_for_the_same_date_is_still_stale() -> None:
    """The 2026-11-27 restatement guard must keep working."""
    active = {
        "signal_date": "2026-11-27",
        "targets_sha256": "old-sha",
        "position_status": "ok",
    }

    assert execute_live_plan._event_plan_mode(
        fresh_target_event=False,
        active_event=active,
        target_signal_date="2026-11-27",
        target_identity="different-sha",
        manifest_signal_end_date="2026-12-05",
    ) == "stale"


def test_target_ahead_of_the_manifest_is_still_pending() -> None:
    """A mixed snapshot must stay fail-closed."""
    active = {
        "signal_date": "2026-11-27",
        "targets_sha256": "old-sha",
        "position_status": "ok",
    }

    assert execute_live_plan._event_plan_mode(
        fresh_target_event=True,
        active_event=active,
        target_signal_date="2026-12-06",
        target_identity="new-sha",
        manifest_signal_end_date="2026-12-05",
    ) == "pending"


def test_scheduled_execution_requires_the_exact_preparation_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from atlas20.derivatives.live_chain import LS104_G175_M090_SPEC
    from scripts.live_execution_preparation import publish_preparation
    from tests.live_receipt_inputs import candle_commitments
    monkeypatch.setenv("ATLAS20_TRACK_PROFILE", "ls104-g175-m090")
    args = execute_live_plan.parse_args(
        [
            "--live",
            "--require-isolated",
            "--require-prepared",
            "--spec",
            LS104_G175_M090_SPEC,
            "--targets-file",
            str(tmp_path / "targets.csv"),
            "--manifest-file",
            str(tmp_path / "manifest.json"),
            "--prepared-receipt",
            str(tmp_path / "prepared.json"),
        ]
    )
    targets = tmp_path / "targets.csv"
    targets.write_text("targets")
    import hashlib
    manifest = {
        "signal_end_date": "2026-12-09",
        "targets_sha256": hashlib.sha256(b"targets").hexdigest(),
        **candle_commitments(tmp_path),
        "tracked_spec": LS104_G175_M090_SPEC,
        "index_end_date": "2026-12-09",
        "data_audit_passed": True,
        "data_fingerprint": "sha256:" + "d" * 64,
    }
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    publish_preparation(
        receipt_path=tmp_path / "prepared.json",
        targets_file=targets,
        manifest_file=tmp_path / "manifest.json",
        track="ls104-g175-m090",
        spec=LS104_G175_M090_SPEC,
        prepared_at="2026-12-10T00:20:00+00:00",
    )
    execute_live_plan._require_prepared_inputs(
        args,
        manifest=manifest,
        execution_hint=pd.Timestamp("2026-12-10T01:05:00Z"),
        now=pd.Timestamp("2026-12-10T01:05:00Z"),
    )
    for when in ("2026-12-11T01:05:00Z", "2026-12-10T00:19:59Z"):
        with pytest.raises(SystemExit, match="execution day|future"):
            execute_live_plan._require_prepared_inputs(
                args, manifest=manifest, execution_hint=pd.Timestamp("2026-12-10T01:05:00Z"),
                now=pd.Timestamp(when),
            )
    with pytest.raises(SystemExit, match="manifest.*changed"):
        execute_live_plan._require_prepared_inputs(
            args, manifest=manifest, execution_hint=pd.Timestamp("2026-12-10T01:05:00Z"),
            manifest_sha256="0" * 64, now=pd.Timestamp("2026-12-10T01:05:00Z"),
        )
    (tmp_path / "prepared.json").unlink()
    with pytest.raises(SystemExit, match="prepared receipt"):
        execute_live_plan._require_prepared_inputs(
            args,
            manifest=manifest,
            execution_hint=pd.Timestamp("2026-12-10T01:05:00Z"),
            now=pd.Timestamp("2026-12-10T01:05:00Z"),
        )


def test_manual_catchup_may_use_a_receipt_refreshed_after_the_fill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from atlas20.derivatives.live_chain import LS104_G175_M090_SPEC
    from scripts.live_execution_preparation import publish_preparation
    from tests.live_receipt_inputs import candle_commitments
    monkeypatch.setenv("ATLAS20_TRACK_PROFILE", "ls104-g175-m090")
    args = execute_live_plan.parse_args(
        [
            "--live", "--require-isolated", "--require-prepared", "--allow-late-execution", "--spec", LS104_G175_M090_SPEC,
            "--targets-file", str(tmp_path / "targets.csv"),
            "--manifest-file", str(tmp_path / "manifest.json"),
            "--prepared-receipt", str(tmp_path / "prepared.json"),
        ]
    )
    (tmp_path / "targets.csv").write_text("targets")
    import hashlib
    manifest = {
        "signal_end_date": "2026-12-09",
        "targets_sha256": hashlib.sha256(b"targets").hexdigest(),
        **candle_commitments(tmp_path),
        "tracked_spec": LS104_G175_M090_SPEC,
        "index_end_date": "2026-12-09",
        "data_audit_passed": True,
        "data_fingerprint": "sha256:" + "d" * 64,
    }
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    publish_preparation(
        receipt_path=tmp_path / "prepared.json",
        targets_file=tmp_path / "targets.csv",
        manifest_file=tmp_path / "manifest.json",
        track="ls104-g175-m090", spec=LS104_G175_M090_SPEC,
        prepared_at="2026-12-10T12:00:00+00:00",
    )
    execute_live_plan._require_prepared_inputs(
        args, manifest=manifest, execution_hint=pd.Timestamp("2026-12-10T01:05:00Z"),
        now=pd.Timestamp("2026-12-10T12:00:01Z"),
    )


def test_held_execution_lock_fails_closed_and_notifies_without_overwriting_latest_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    latest = tmp_path / "latest.json"
    latest.write_text('{"status": "ok", "signal_date": "2026-12-09"}\n', encoding="utf-8")
    sent: list[str] = []

    monkeypatch.setenv("ATLAS20_TELEGRAM_BOT_TOKEN", "bot-token")
    monkeypatch.setenv("ATLAS20_TELEGRAM_CHAT_ID", "123456")
    monkeypatch.setattr(execute_live_plan, "_acquire_execution_lock", lambda _: None)
    monkeypatch.setattr(
        execute_live_plan,
        "send_telegram_message",
        lambda message, **_: sent.append(message),
    )

    code = execute_live_plan.main(
        [
            "--live",
            "--notify",
            "--require-isolated",
            "--json-out",
            str(latest),
            "--lock-file",
            str(tmp_path / "execution.lock"),
        ]
    )

    assert code == 1
    assert len(sent) == 1
    assert "执行锁被占用" in sent[0]
    assert json.loads(latest.read_text(encoding="utf-8"))["status"] == "ok"


def test_execution_lock_wait_succeeds_when_lock_releases_within_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts = 0
    fake_handle = object()
    clock = [0.0]

    def flaky_acquire(_path: Path):
        nonlocal attempts
        attempts += 1
        return fake_handle if attempts >= 3 else None

    def fake_sleep(seconds: float) -> None:
        clock[0] += seconds

    monkeypatch.setattr(execute_live_plan, "_acquire_execution_lock", flaky_acquire)
    handle = execute_live_plan._acquire_execution_lock_with_wait(
        tmp_path / "execution.lock",
        wait_seconds=10.0,
        poll_seconds=2.0,
        sleep_fn=fake_sleep,
        clock_fn=lambda: clock[0],
    )

    assert handle is fake_handle
    assert attempts == 3


def test_below_floor_suppresses_margin_only_topups() -> None:
    plan = ExecutionPlan(
        equity=10.0, leverage=4.0, target_margin_ratio=0.515,
        orders=[], margin_intents=[MarginIntent("near", "NEARUSDT", "long", "add", 1.0, "test")],
        warnings=[], target_notional={"near": 5.0}, expected_gross_notional=5.0, expected_margin=2.575,
    )
    filtered, blocked = execute_live_plan._apply_equity_floor(plan, floor_usdt=20.0)
    assert not blocked
    assert not filtered.margin_intents
    assert filtered.warnings


def test_bootstrap_cannot_trade_ledger_ahead_of_manifest() -> None:
    assert execute_live_plan._event_plan_mode(
        fresh_target_event=False, active_event=None, bootstrap_track=True,
        target_signal_date="2026-12-22", manifest_signal_end_date="2026-12-21",
    ) == "pending"


def test_same_day_missing_event_hash_cannot_authorize_completion() -> None:
    assert execute_live_plan._event_plan_mode(
        fresh_target_event=True, active_event={"signal_date": "2026-12-21", "position_status": "partial"},
        target_signal_date="2026-12-21", target_identity="new-book", manifest_signal_end_date="2026-12-21",
    ) == "stale"


def test_collar_rechecks_wall_time_without_explicit_clock() -> None:
    stamp = pd.Timestamp.now(tz="UTC") - pd.Timedelta(minutes=10)
    old = ExecutionQuote("XUSDT", 1, 1, 1, 1, 10, 10, stamp, stamp)
    assert not execute_live_plan._fresh_collar_quotes({"XUSDT": old}, max_age_seconds=120)


def test_optional_quote_outage_preserves_full_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    def outage(*args, **kwargs):
        raise QuoteError("ticker offline")

    monkeypatch.setattr(execute_live_plan, "fetch_execution_quotes", outage)
    prices, quotes, warnings = execute_live_plan._live_quote_snapshot(
        object(), {"XUSDT"}, required_symbols=set(),  # type: ignore[arg-type]
    )
    assert prices == quotes == {}
    assert warnings
    with pytest.raises(QuoteError, match="ticker offline"):
        execute_live_plan._live_quote_snapshot(object(), {"XUSDT"})  # type: ignore[arg-type]


def test_direct_l106_uses_isolated_artifacts_and_requires_receipt_even_with_force(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from atlas20.derivatives.live_chain import L106_PURELONG_G125_M090_SPEC

    monkeypatch.delenv("ATLAS20_TRACK_PROFILE", raising=False)
    args = execute_live_plan.parse_args(["--live", "--spec", L106_PURELONG_G125_M090_SPEC, "--force"])
    assert args.state_file == Path("data/l106_g125_execution_state.json")
    assert args.journal_file == Path("reports/l106_live_g125_live/journal.csv")
    assert args.json_out == Path("reports/l106_live_g125_live/latest.json")
    assert args.prepared_receipt == Path("reports/l106_live_g125_live/prepared.json")
    assert args.kill_switch == Path("data/l106_g125_execution.KILL")
    assert args.targets_file == Path("reports/l106_live_g125/oos_targets.csv")
    assert args.manifest_file == Path("reports/l106_live_g125/manifest.json")
    assert args.lock_file == Path("data/derivatives_execution.lock")
    assert args.require_prepared


def test_current_live_profile_requires_pinned_ready_inputs(tmp_path: Path) -> None:
    from atlas20.derivatives.live_chain import L106_PURELONG_G125_M090_SPEC
    from atlas20.derivatives.top50_readiness import load_ready_top20
    from scripts.run_derivatives_shadow import _executable_universe_evidence
    from tests.test_top50_readiness import _write_ready_payload

    ready_path, panel, metadata, symbol_map = _write_ready_payload(tmp_path)
    manifest = {"tracked_spec": L106_PURELONG_G125_M090_SPEC, "signal_end_date": "2026-11-15"}
    check = execute_live_plan._executable_universe_commitment_issue
    assert check(manifest, current_ready_path=ready_path)
    evidence = _executable_universe_evidence(load_ready_top20(ready_path))
    manifest["executable_universe"] = evidence
    kwargs = dict(current_ready_path=ready_path, panel_path=panel, symbol_map_path=symbol_map)
    assert check(manifest, **kwargs) is None
    assert check({**manifest, "signal_end_date": "2026-11-16"}, **kwargs)
    assert check({**manifest, "executable_universe": {**evidence, "members": []}}, **kwargs)
    metadata.write_text("coin_id\nchanged\n")
    assert check(manifest, **kwargs)


@pytest.mark.parametrize("changes", [
    {"target_quantities": {"NEARUSDT": -1}},
    {"target_quantities": {"NEARUSDT": True}},
    {"target_quantities": {"NEARUSDT": 1, "ETHUSDT": 1}},
    {"target_quantities": {"NEARUSDT": 0}},
    {"target_weights": {"near": True}},
    {"risk_overlay": "corrupt"},
    {"risk_overlay": {"reason": "other", "target_quantities": {"NEARUSDT": 1}}},
    {"risk_overlay": {"reason": "risk_cap_scaled", "target_quantities": {"NEARUSDT": 2}}},
])
def test_execution_cannot_complete_an_invalid_frozen_event(changes) -> None:
    event = {"target_weights": {"near": .1}, "target_quantities": {"NEARUSDT": 1}, **changes}
    with pytest.raises(ValueError):
        execute_live_plan._signed_event_target_quantities(
            event, {"near": "NEARUSDT", "eth": "ETHUSDT"}, {}
        )


def test_documented_hard_risk_exit_can_flatten_a_long_leg() -> None:
    event = {"target_weights": {"near": .1}, "target_quantities": {"NEARUSDT": 1},
             "prices": {"near": 5}, "stopped_symbols": {}, "risk_overlay": {
                 "reason": "risk_cap_scaled", "applied_at": "2026-11-15T01:07:00Z",
                 "target_quantities": {"NEARUSDT": 0},
             }}
    assert not execute_live_plan._event_completion_issues(
        event, positions=[], symbol_assets={"NEARUSDT": "near"},
        specs_by_symbol={"NEARUSDT": execute_live_plan.ContractSpec("NEARUSDT")},
    )


def _long_close_fill(**overrides):
    fields = dict(
        asset="near", symbol="NEARUSDT", action="CLOSE", side="sell", position_side="long",
        requested_size=10.0, filled_size=10.0, avg_price=6.1, notional=61.0, fee=0.0366,
        fee_coin="USDT", order_id="closed-1", stop_loss=None, status="filled",
        triggered_at="2026-11-15T00:00:00+00:00",
    )
    return OrderFill(**{**fields, **overrides})


def _entry_for_reconciliation(*, positions=None, fills=None, previous=None, closed=None, prior_trades=None):
    return execute_live_plan._journal_entry(
        ExecutionReport(
            signal_date="2026-11-13", equity_before=100.0, equity_after=100.0,
            positions_after=positions or [], fills=fills or [],
        ),
        signal_date="2026-11-13", run_at=datetime(2026, 11, 15, 9, tzinfo=timezone.utc),
        prev_equity=100.0, capital_flow=0.0, warnings=[], previous=previous,
        closed_position_funding=closed, prior_trades=prior_trades,
    )


@pytest.mark.parametrize(("status", "filled"), [("canceled", 0.0), ("partially_filled", 2.0)])
@pytest.mark.parametrize("retry", [False, True])
def test_unfinished_close_keeps_the_funding_baseline(status, filled, retry) -> None:
    previous = {"positions": json.dumps([{
        "symbol": "NEARUSDT", "side": "long", "qty": 10, "funding_cumulative": -0.40,
    }])}
    positions = [{"symbol": "NEARUSDT", "posSide": "long", "total": str(10 - filled),
                  "totalFunding": "-0.45", "avgPrice": "5", "markPrice": "5"}]
    fill = _long_close_fill(status=status, filled_size=filled, requested_size=10)
    earlier = _entry_for_reconciliation(fills=[fill])
    entry = _entry_for_reconciliation(
        previous=previous, positions=positions, fills=[] if retry else [fill],
        prior_trades=earlier.trades if retry else [],
    )
    if retry:
        entry = execute_live_plan._merge_same_day_entry(earlier.as_row(), entry)
    assert entry.funding_total == pytest.approx(-0.05)
    assert entry.reset_symbols == ()
    assert execute_live_plan._closed_funding_from_history(
        [], previous=previous, current_positions=positions, fills=[fill],
        previous_run_at="2026-11-14T09:00:00Z", run_at=entry.run_at_utc,
    ) == ({}, [])


def test_closed_funding_is_scoped_to_evidenced_cycles_and_each_symbols_window() -> None:
    def cycle(symbol, when, amount):
        return {"symbol": symbol, "posSide": "long", "totalFunding": amount,
                "updatedTime": pd.Timestamp(when).value // 10**6}

    funding, notes = execute_live_plan._closed_funding_from_history(
        [cycle("NEARUSDT", "2026-11-15T00:00:00Z", 0.1),
         cycle("BTCUSDT", "2026-11-15T08:30:00Z", 10),
         cycle("ETHUSDT", "2026-11-15T04:00:00Z", 20),
         cycle("ETHUSDT", "2026-11-15T08:15:00Z", 0.2)],
        previous={"positions": "[]"}, current_positions=[],
        fills=[_long_close_fill(), _long_close_fill(symbol="ETHUSDT", triggered_at="")],
        previous_run_at="2026-11-15T08:00:00Z", run_at="2026-11-15T09:00:00Z",
    )
    assert notes == []
    assert funding == pytest.approx({"NEARUSDT": 0.1, "ETHUSDT": 0.2})


def test_same_day_reconciliation_can_explicitly_net_funding_to_zero() -> None:
    previous = _entry_for_reconciliation(closed={"NEARUSDT": -0.04})
    current = _entry_for_reconciliation(closed={"NEARUSDT": -0.04, "ETHUSDT": 0.04})
    assert execute_live_plan._merge_same_day_entry(previous.as_row(), current).funding_total == 0.0


@pytest.mark.parametrize("parent_first", [True, False])
def test_same_day_recovered_child_preserves_complete_maker_parent(parent_first) -> None:
    from dataclasses import replace

    parent = {"order_id": "b", "client_oid": "c-b", "symbol": "NEARUSDT", "side": "buy",
              "qty": 10, "fee": 0.06, "child_order_ids": ["a", "b"],
              "child_client_oids": ["c-a", "c-b"]}
    children = [{"order_id": "b", "client_oid": "c-b", "symbol": "NEARUSDT", "side": "buy",
                 "qty": 4, "fee": 0.02},
                {"client_oid": "c-a", "symbol": "NEARUSDT", "side": "buy", "qty": 6, "fee": 0.04}]
    entry = _entry_for_reconciliation()
    first, last = ([parent], children) if parent_first else (children, [parent])
    merged = execute_live_plan._merge_same_day_entry(
        replace(entry, trades=first).as_row(), replace(entry, trades=last),
    )
    assert merged.trades == [parent]
    assert merged.fees_today == pytest.approx(0.06)


def test_same_day_merge_refuses_conflicting_trade_identities() -> None:
    from dataclasses import replace

    entry = _entry_for_reconciliation(fills=[_long_close_fill()])
    with pytest.raises(ValueError, match="conflict"):
        execute_live_plan._merge_same_day_entry(
            entry.as_row(), replace(entry, trades=[dict(entry.trades[0], symbol="BTCUSDT")]),
        )


def test_older_retry_does_not_overwrite_latest_before_rejecting_journal(tmp_path: Path) -> None:
    from dataclasses import replace

    latest = tmp_path / "latest.json"
    entry = _entry_for_reconciliation()
    kwargs = dict(json_out=latest, journal_file=tmp_path / "journal.csv",
                  state_file=tmp_path / "state.json", key="SPEC|2026-11-13|2026-11-15",
                  status="ok", report=ExecutionReport(signal_date=entry.signal_date))
    execute_live_plan._persist_run_result(**kwargs, payload={"result": "fresh"}, entry=entry)
    before = latest.read_bytes()
    with pytest.raises(ValueError, match="newer"):
        execute_live_plan._persist_run_result(
            **kwargs, payload={"result": "older"},
            entry=replace(entry, run_at_utc="2026-11-15T08:59:59+00:00"),
        )
    assert latest.read_bytes() == before


@pytest.mark.parametrize("status", [None, "unknown", "OK", ""])
def test_invalid_active_position_status_cannot_authorize_reopening(status) -> None:
    assert execute_live_plan._event_plan_mode(
        active_event={"signal_date": "2026-11-13", "targets_sha256": "t", "position_status": status},
        fresh_target_event=False, target_signal_date="2026-11-13", target_identity="t",
        manifest_signal_end_date="2026-11-14",
    ) == "stale"


@pytest.mark.parametrize(("status", "qty"), [("filled", 2), ("canceled", 1), ("cancelled", 0)])
def test_daily_long_only_reconciles_actual_external_sales_without_strategy_history(status, qty) -> None:
    class Venue:
        def order_history_all(self, **kwargs):
            return [{
                "orderId": "manual-1", "clientOid": "external-1", "symbol": "NEARUSDT",
                "posSide": "long", "side": "sell", "reduceOnly": "YES", "orderStatus": status,
                "qty": "2", "cumExecQty": str(qty), "avgPrice": "5",
                "feeDetail": [{"feeCoin": "USDT", "fee": "-0.003"}],
            }]

    fills, errors = execute_live_plan._recover_venue_stop_fills(
        Venue(), journal=pd.DataFrame(), state={}, symbol_assets={"NEARUSDT": "near"},
        run_at=datetime(2026, 12, 22, 1, 5, tzinfo=timezone.utc), long_only=True,
    )
    assert not errors
    if not qty:
        assert not fills
    else:
        assert len(fills) == 1
        assert fills[0].action == "EXTERNAL_CLOSE"
        assert fills[0].position_side == "long"
        assert fills[0].filled_size == qty
        assert fills[0].requested_size == 2
        assert fills[0].fee == pytest.approx(-.003)
        assert bool(execute_live_plan._completed_close_symbol(fills[0])) == (qty == 2)


@pytest.mark.parametrize(('filled', 'requested'), [(True, 1), (2, False), (2, 0), (1, -1), (None, 1)])
def test_invalid_close_sizes_cannot_prove_funding_cycle_completion(filled, requested) -> None:
    trade = {
        'action': 'CLOSE', 'status': 'filled', 'symbol': 'NEARUSDT',
        'filled_size': filled, 'requested_size': requested,
    }
    assert not execute_live_plan._completed_close_symbol(trade)


def test_manual_fill_deduplication_does_not_confuse_client_and_venue_ids() -> None:
    class Venue:
        def order_history_all(self, **kwargs):
            return [{"orderId": "earlier-client", "clientOid": "other", "symbol": "NEARUSDT",
                     "posSide": "long", "side": "sell", "orderStatus": "filled", "qty": "1",
                     "avgPrice": "5", "feeCoin": "USDT", "fee": "0.003"}]

    trades = [{"order_id": "original-order", "client_oid": "earlier-client"}]
    journal = pd.DataFrame([{"trades": json.dumps(trades), "positions": "[]",
                             "date": "2026-12-21", "run_at_utc": "2026-12-21T01:05:00Z"}])
    fills, errors = execute_live_plan._recover_venue_stop_fills(
        Venue(), journal=journal, state={"last_run_at": "2026-12-21T01:05:00Z"},
        symbol_assets={"NEARUSDT": "near"},
        run_at=datetime(2026, 12, 22, 1, 5, tzinfo=timezone.utc), long_only=True,
    )
    assert not errors
    assert [fill.order_id for fill in fills] == ["earlier-client"]


def test_history_failure_preserves_fresh_long_event_and_only_executes_sales() -> None:
    from atlas20.derivatives.execution import ContractSpec, build_execution_plan

    held = {
        asset: PositionState(asset=asset, symbol=symbol, side="long", size=4,
                             entry_price=5, mark_price=5, margin=10.30)
        for asset, symbol in (("near", "NEARUSDT"), ("other", "OTHERUSDT"))
    }
    specs = {a: ContractSpec(p.symbol, quantity_multiplier=1) for a, p in held.items()}
    prices = {a: 5.0 for a in held}
    weights = {"near": 0.6}
    plan = build_execution_plan(
        AccountState(equity=100, available_margin=75, positions=held), weights, specs, prices,
        block_new_risk=True, rebalance_to_target=True, max_gross_multiple=1.25,
    )
    assert [(o.asset, o.side, o.size) for o in plan.orders] == [("other", "sell", 4)]
    assert not plan.margin_intents
    assert plan.expected_margin == pytest.approx(10.30)
    assert plan.signed_target_notional == {"near": 20.0}
    record = execute_live_plan._active_event_record(
        plan, weights, specs, prices, track_spec=execute_live_plan.L106_PURELONG_G125_M090_SPEC,
        signal_date=pd.Timestamp("2026-12-21T00:00:00Z"), target_identity="t1",
        execution_hint=pd.Timestamp("2026-12-22T01:05:00Z"),
        applied_at="2026-12-22T01:05:00Z", failures=[{"action": "VERIFY"}],
    )
    assert record["position_status"] == "partial"
    assert record["target_quantities"] == {"NEARUSDT": 12}
    quantities = execute_live_plan._signed_event_target_quantities(
        record, {a: p.symbol for a, p in held.items()}, {}, expected_weights=weights,
    )
    retry = build_execution_plan(
        AccountState(equity=95, available_margin=82, positions={"near": held["near"]}),
        weights, specs, prices, target_quantities=quantities, max_gross_multiple=1.25,
    )
    assert [(o.action, o.side, o.size) for o in retry.orders] == [("INCREASE", "buy", 8)]


def _previous_long_order(action="OPEN", tag="m", *, attempt=0, client_account="account-a"):
    from atlas20.derivatives.live_executor import _child_client_oid, _client_oid

    key = execute_live_plan._execution_key(
        execute_live_plan.L106_PURELONG_G125_M090_SPEC, "2026-12-21", "2026-12-22", "target-a",
    )
    prefix = execute_live_plan._attempt_client_oid_prefix(key, {}, account_fp=client_account)
    buy = action in {"OPEN", "INCREASE"}
    kwargs = dict(symbol="NEARUSDT", action=action, side="buy" if buy else "sell",
                  pos_side="long", reduce_only=not buy)
    if tag == "o":
        oid = _client_oid(prefix, purpose="order", **kwargs)
    else:
        oid = _child_client_oid(prefix, tag_char=tag, attempt=attempt, **kwargs)
    state = {
        "account_fingerprint": "account-a", "last_key": key,
        "last_run_at": "2026-12-22T01:06:00Z", "attempt_counts": {key: 1},
        "runs": [{"key": key, "status": "partial", "mode": "execution", "maker_max_reprices": 7},
                 {"key": key, "status": "partial", "mode": "reconcile_only"}],
    }
    row = {"orderId": "late1", "clientOid": oid, "symbol": "NEARUSDT", "posSide": "long",
           "side": kwargs["side"], "orderStatus": "canceled", "qty": "12", "cumExecQty": "8",
           "avgPrice": "5", "feeDetail": [{"feeCoin": "USDT", "fee": "-0.008"}],
           "updatedTime": str(int(pd.Timestamp("2026-12-22T01:05:45Z").timestamp() * 1000))}
    return state, row


def _recover_late_orders(state, rows, prior_trades=None):
    class Venue:
        def order_history_all(self, **kwargs):
            return rows

    journal = pd.DataFrame([{"trades": json.dumps(prior_trades or []), "positions": "[]",
                             "date": "2026-12-22", "run_at_utc": "2026-12-22T01:06:00Z"}])
    return execute_live_plan._recover_venue_stop_fills(
        Venue(), journal=journal, state=state, symbol_assets={"NEARUSDT": "near"},
        run_at=datetime(2026, 12, 22, 1, 10, tzinfo=timezone.utc), long_only=True,
    )


@pytest.mark.parametrize(("action", "tag", "attempt"), [
    ("OPEN", "m", 0), ("INCREASE", "m", 7), ("REDUCE", "c", 0), ("CLOSE", "k", 0),
    ("INCREASE", "c", 3), ("CLOSE", "k", 4),
    ("INCREASE", "o", 0),
])
def test_previous_long_attempt_recovers_delayed_order_exactly_once(action, tag, attempt) -> None:
    state, row = _previous_long_order(action, tag, attempt=attempt)
    fills, errors = _recover_late_orders(state, [row, row])
    assert not errors
    assert len(fills) == 1
    fill = fills[0]
    assert (fill.action, fill.position_side, fill.status) == (action, "long", "partially_filled")
    assert (fill.requested_size, fill.filled_size, fill.notional) == (12, 8, 40)
    assert fill.fee == pytest.approx(-0.008)
    assert fill.triggered_at == "2026-12-22T01:05:45+00:00"
    assert not execute_live_plan._completed_close_symbol(fill)
    assert _recover_late_orders(state, [row], [fill.as_dict()]) == ([], [])
    parent = {"order_id": "parent", "child_order_ids": ["late1"], "child_client_oids": [row["clientOid"]]}
    assert _recover_late_orders(state, [row], [parent]) == ([], [])


def test_prior_long_history_ignores_another_account_track_and_uncommitted_attempt() -> None:
    state, row = _previous_long_order()
    _, unrelated = _previous_long_order(client_account="another-account")
    key = state["last_key"]
    other = key.replace(execute_live_plan.L106_PURELONG_G125_M090_SPEC, "OTHER")
    state["runs"].append({"key": other, "status": "partial", "mode": "execution"})
    next_oid = execute_live_plan._attempt_client_oid_prefix(key, state, account_fp="account-a")
    other_oid = execute_live_plan._attempt_client_oid_prefix(other, {}, account_fp="account-a")
    assert _recover_late_orders(state, [
        unrelated, {**row, "orderId": "current", "clientOid": next_oid + row["clientOid"][23:]},
        {**row, "orderId": "other", "clientOid": other_oid + row["clientOid"][23:]},
    ]) == ([], [])


@pytest.mark.parametrize("corrupt", [{"feeDetail": []}, {"side": "sell"}, {"qty": "1"},
                                     {"cumExecQty": "nan"}, {"avgPrice": "NaN"}])
def test_inconsistent_prior_attempt_cannot_be_recorded_as_a_free_or_wrong_trade(corrupt) -> None:
    state, row = _previous_long_order()
    fills, errors = _recover_late_orders(state, [{**row, **corrupt}])
    assert not fills
    assert len(errors) == 1 and errors[0]["action"] == "VERIFY"


def test_old_attempt_state_excludes_reconcile_only_and_respects_truncated_history() -> None:
    state, row = _previous_long_order()
    key = state["last_key"]
    assert execute_live_plan._prior_attempt_count({"runs": state["runs"]}, key) == 1
    state["attempt_counts"][key] = 45
    prefix = execute_live_plan._attempt_client_oid_prefix(
        key, {"attempt_counts": {key: 44}}, account_fp="account-a",
    )
    fills, errors = _recover_late_orders(state, [{**row, "clientOid": prefix + row["clientOid"][23:]}])
    assert not errors and len(fills) == 1


@pytest.mark.parametrize('corrupt', [
    {'cumExecQty': None}, {'cumExecQty': ''}, {'cumExecQty': False},
    {'qty': 0}, {'avgPrice': 0, 'price': '7'},
])
def test_prior_fill_must_have_real_quantity_and_execution_price(corrupt) -> None:
    state, row = _previous_long_order()
    fills, errors = _recover_late_orders(state, [{**row, **corrupt}])
    assert not fills and errors


def test_previously_zero_fill_does_not_hide_a_late_sale() -> None:
    state, row = _previous_long_order('REDUCE')
    previous = {'order_id': 'late1', 'client_oid': row['clientOid'], 'qty': 0, 'status': 'canceled'}
    fills, errors = _recover_late_orders(state, [row], [previous])
    assert not errors and len(fills) == 1
    assert fills[0].filled_size == 8 and fills[0].fee == pytest.approx(-0.008)


def test_same_day_partial_receipt_is_replaced_by_the_final_cumulative_quantity() -> None:
    state, row = _previous_long_order()
    previous = {'order_id': 'late1', 'client_oid': row['clientOid'], 'qty': 4,
                'status': 'partially_filled', 'symbol': 'NEARUSDT', 'side': 'buy', 'fee': -0.004}
    fills, errors = _recover_late_orders(state, [row], [previous])
    assert not errors and len(fills) == 1
    updated = _entry_for_reconciliation(fills=fills)
    merged = execute_live_plan._merge_same_day_entry({'trades': json.dumps([previous])}, updated)
    assert [trade['qty'] for trade in merged.trades] == [8]
    assert merged.fees_today == pytest.approx(-0.008)


@pytest.mark.parametrize('manual', [True, False])
@pytest.mark.parametrize('retry', [True, False])
def test_filled_sale_with_a_residual_long_preserves_prior_funding_without_cycle_evidence(manual, retry) -> None:
    previous = {'positions': json.dumps([{
        'symbol': 'NEARUSDT', 'side': 'long', 'qty': 10, 'funding_cumulative': -0.40,
    }])}
    positions = [{'symbol': 'NEARUSDT', 'posSide': 'long', 'total': '8',
                  'totalFunding': '-0.45', 'avgPrice': '5', 'markPrice': '5'}]
    fill = _long_close_fill(action='EXTERNAL_CLOSE' if manual else 'CLOSE',
                            reason='external_venue_order' if manual else 'prior_execution_receipt',
                            requested_size=2, filled_size=2)
    earlier = _entry_for_reconciliation(fills=[fill])
    entry = _entry_for_reconciliation(
        previous=previous, positions=positions, fills=[] if retry else [fill],
        prior_trades=earlier.trades if retry else [],
    )
    if retry:
        entry = execute_live_plan._merge_same_day_entry(earlier.as_row(), entry)
    assert entry.funding_total == pytest.approx(-0.05)
    assert entry.reset_symbols == ()


def test_a_net_sale_on_the_long_book_is_a_reduction_even_without_reduce_only_flag() -> None:
    state, row = _previous_long_order('REDUCE')
    fills, errors = _recover_late_orders(state, [{**row, 'clientOid': 'manual', 'posSide': 'net'}])
    assert not errors and len(fills) == 1
    assert fills[0].action == 'EXTERNAL_CLOSE' and fills[0].position_side == 'long'


@pytest.mark.parametrize("qty", ["0.0", "0.00", "0.000", "0E-8"])
def test_formatted_zero_prior_child_needs_no_price(qty):
    state, row = _previous_long_order()
    assert _recover_late_orders(state, [dict(row, cumExecQty=qty, avgPrice="")]) == ([], [])


@pytest.mark.parametrize("tag", ["o", "c", "k"])
def test_cutover_short_close_must_match_previous_intent(tag):
    from atlas20.derivatives.live_executor import _child_client_oid, _client_oid

    state, row = _previous_long_order()
    prefix = row["clientOid"][:23]
    identity = dict(symbol="NEARUSDT", action="CLOSE", side="buy", pos_side="short", reduce_only=True)
    oid = (_client_oid(prefix, purpose="order", **identity) if tag == "o" else
           _child_client_oid(prefix, tag_char=tag, attempt=1, **identity))
    row.update(clientOid=oid, posSide="short", side="buy", reduceOnly="no")
    fills, errors = _recover_late_orders(state, [row])
    assert not errors and [(f.action, f.position_side, f.side) for f in fills] == [("CLOSE", "short", "buy")]
    for invalid in (dict(row, side="sell"), dict(row, posSide="long")):
        fills, errors = _recover_late_orders(state, [invalid])
        assert not fills and errors


def _maker_race_fixture():
    state, maker = _previous_long_order()
    _, taker = _previous_long_order(tag="c")
    taker.update(orderId="sibling", qty="2", cumExecQty="2", orderStatus="filled",
                 feeDetail=[{"feeCoin": "USDT", "fee": "-0.002"}])
    children = [
        {"order_id": r["orderId"], "client_oid": r["clientOid"], "qty": qty, "leg_type": leg,
         "avg_price": 5, "notional": qty * 5, "fee": -qty * 0.001, "fee_coin": "USDT"}
        for r, qty, leg in [(maker, 4, "post_only"), (taker, 2, "ioc_collar")]
    ]
    trade = {
        "order_id": "sibling", "client_oid": taker["clientOid"], "symbol": "NEARUSDT",
        "action": "OPEN", "side": "buy", "position_side": "long", "execution_mode": "maker_first",
        "qty": 6, "requested_size": 10, "avg_price": 5, "notional": 30, "fee": -0.006,
        "maker_filled_qty": 4, "taker_filled_qty": 2, "status": "partially_filled",
        "child_order_ids": [c["order_id"] for c in children], "child_fills": children,
        "child_client_oids": [c["client_oid"] for c in children],
    }
    return state, maker, taker, trade


@pytest.mark.parametrize("changed", [0, 1])
@pytest.mark.parametrize("use_client", [True, False])
def test_maker_conflict_omits_only_changed_child_including_parent_alias(changed, use_client):
    _, maker, taker, trade = _maker_race_fixture()
    history = [dict(maker, cumExecQty="4"), taker]
    history[changed]["cumExecQty"] = "1.5"  # smaller is also a conflict
    if use_client:
        del history[changed]["orderId"]
    journal = pd.DataFrame([{"date": "2026-12-22", "trades": json.dumps([trade])}])
    known = execute_live_plan._recorded_long_orders(journal, history, "2026-12-22")
    sibling = trade["child_fills"][1 - changed]
    assert known == ({sibling["order_id"]}, {sibling["client_oid"]})
    with pytest.raises(ValueError, match="conflicting cumulative quantity"):
        execute_live_plan._recorded_long_orders(journal, history, "2026-12-23")


def test_maker_quantity_tolerance_and_missing_venue_history_keep_both_siblings():
    _, maker, _, trade = _maker_race_fixture()
    journal = pd.DataFrame([{"date": "2026-12-22", "trades": json.dumps([trade])}])
    history = [dict(maker, cumExecQty="4.0000000009")]
    assert execute_live_plan._recorded_long_orders(journal, history, "2026-12-23") == (
        set(trade["child_order_ids"]), set(trade["child_client_oids"]),
    )


@pytest.mark.parametrize("bad", [
    {"cumExecQty": v} for v in (True, -1, "nan", "inf", "", None)
] + [{"symbol": "BTCUSDT"}, {"side": "sell"}, {"clientOid": "wrong"}, {"orderId": "wrong"}])
def test_maker_child_conflicting_evidence_fails_closed(bad):
    _, maker, _, trade = _maker_race_fixture()
    journal = pd.DataFrame([{"date": "2026-12-22", "trades": json.dumps([trade])}])
    with pytest.raises(ValueError):
        execute_live_plan._recorded_long_orders(journal, [{**maker, **bad}], "2026-12-22")


def test_maker_race_refreshes_parent_and_journal_once_with_cumulative_venue_evidence():
    state, maker, taker, trade = _maker_race_fixture()
    maker.update(avgPrice="5.5", cumExecValue="44")
    fills, errors = _recover_late_orders(state, [maker, taker, maker], [trade])
    assert not errors and len(fills) == 1
    updated = _entry_for_reconciliation(fills=fills)
    merged = execute_live_plan._merge_same_day_entry({"trades": json.dumps([trade])}, updated)
    assert len(merged.trades) == 1
    final = merged.trades[0]
    assert final["order_id"] == "sibling" and final["status"] == "filled"
    assert [child["qty"] for child in final["child_fills"]] == [8, 2]
    assert final["child_fills"][1] == trade["child_fills"][1]
    assert (final["qty"], final["maker_filled_qty"], final["taker_filled_qty"]) == (10, 8, 2)
    assert (final["avg_price"], final["notional"]) == (5.4, 54.0)
    assert merged.fees_today == pytest.approx(-0.010)
    assert _recover_late_orders(state, [maker, taker], merged.trades) == ([], [])
    execute_live_plan.validate_journal_entry(merged)


def test_later_receipt_is_not_reimported_due_to_an_earlier_zero_fill():
    _, row = _previous_long_order()
    receipt = {"order_id": row["orderId"], "client_oid": row["clientOid"], "qty": 8}
    journal = pd.DataFrame([
        {"date": "2026-12-21", "trades": json.dumps([{**receipt, "qty": 0}])},
        {"date": "2026-12-22", "trades": json.dumps([receipt])},
    ])
    assert execute_live_plan._recorded_long_orders(journal, [row], "2026-12-23") == (
        {row["orderId"]}, {row["clientOid"]},
    )


@pytest.mark.parametrize("case", ["side", "different_ids", "different_clients", "different_qty", "missing_size"])
def test_ambiguous_maker_recovery_never_picks_a_history_row_by_page_order(case):
    state, maker, taker, trade = _maker_race_fixture()
    history = [maker, taker]
    if case == "side":
        maker["posSide"] = "short"
        maker["cumExecQty"] = "4"
    elif case == "missing_size":
        del trade["requested_size"]
    else:
        change = {"different_ids": {"orderId": "conflicting"},
                  "different_clients": {"clientOid": "conflicting"},
                  "different_qty": {"cumExecQty": "4"}}[case]
        history.append({**maker, **change})
    with pytest.raises(ValueError):
        _recover_late_orders(state, history, [trade])


@pytest.mark.parametrize("reverse", [False, True])
def test_two_late_maker_children_replace_one_parent_and_preserve_cash_and_position_evidence(reverse):
    state, maker, taker, trade = _maker_race_fixture()
    maker.update(cumExecQty="7", avgPrice="6", cumExecValue="42", feeDetail=[{"feeCoin": "USDT", "fee": "-0.007"}])
    taker.update(qty="3", cumExecQty="3", feeDetail=[{"feeCoin": "USDT", "fee": "-0.003"}])
    fills, errors = _recover_late_orders(state, [taker, maker] if reverse else [maker, taker], [trade])
    assert not errors and len(fills) == 1
    fill = fills[0]
    assert (fill.filled_size, fill.avg_price, fill.notional) == (10, 5.7, 57.0)
    assert (fill.maker_filled_qty, fill.taker_filled_qty) == (7, 3)
    assert fill.fee == pytest.approx(-0.01)
    assert fill.order_id == taker["orderId"] and fill.client_oid == taker["clientOid"]
    journal = pd.DataFrame([{"date": "2026-12-22", "trades": json.dumps([trade]), "positions": "[]"}])
    for held in (9.0, 10.0):
        assert bool(execute_live_plan.long_position_shortfalls(
            journal, {"NEARUSDT": held}, [fill.as_dict()],
        )) == (held < 10)
    merged = execute_live_plan._merge_same_day_entry(journal.iloc[0].to_dict(), _entry_for_reconciliation(fills=fills))
    execute_live_plan.validate_journal_entry(merged)
    assert _recover_late_orders(state, [maker, taker], merged.trades) == ([], [])


def test_native_fee_and_overfill_on_a_late_child_block_new_risk_without_losing_execution():
    state, maker, taker, trade = _maker_race_fixture()
    maker.update(cumExecQty="9", feeDetail=[{"feeCoin": "BGB", "fee": "-0.02"}])
    fills, errors = _recover_late_orders(state, [maker, taker], [trade])
    assert len(errors) == 2 and all(err["action"] == "VERIFY" for err in errors)
    assert len(fills) == 1 and fills[0].filled_size == 11
    assert fills[0].fee == pytest.approx(-0.002)
    assert fills[0].unvalued_fees == fills[0].child_fills[0]["unvalued_fees"] == {"BGB": -0.02}
    merged = execute_live_plan._merge_same_day_entry(
        {"trades": json.dumps([trade])}, _entry_for_reconciliation(fills=fills),
    )
    execute_live_plan.validate_journal_entry(merged)
    assert merged.trades[0]["unvalued_fees"] == {"BGB": -0.02}


@pytest.mark.parametrize("change", [
    {"cumExecQty": "3"}, {"cumExecValue": "500"}, {"cumExecValue": "NaN"},
    {"orderStatus": "live"}, {"feeDetail": []}, {"orderStatus": "filled", "qty": "12"},
])
def test_unverified_maker_updates_cannot_pass_reconciliation(change):
    state, maker, taker, trade = _maker_race_fixture()
    with pytest.raises(ValueError):
        _recover_late_orders(state, [{**maker, **change}, taker], [trade])


def test_new_child_cumulative_fill_invalidates_previous_dust_receipt():
    state, maker, taker, trade = _maker_race_fixture()
    trade["dust_adjustment"] = {"settled_size": 6, "child_fills": trade["child_fills"]}
    fills, errors = _recover_late_orders(state, [maker, taker], [trade])
    assert len(errors) == 1 and errors[0]["action"] == "VERIFY"
    merged = execute_live_plan._merge_same_day_entry(
        {"trades": json.dumps([trade])}, _entry_for_reconciliation(fills=fills),
    )
    assert merged.trades[0]["qty"] == 10
    assert "dust_adjustment" not in merged.trades[0]
    execute_live_plan.validate_journal_entry(merged)
