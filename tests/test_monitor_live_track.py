from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path

import pytest

from atlas20.derivatives.live_journal import (
    JournalEntry,
    append_capital_flow,
    load_journal,
    upsert_entry,
)
from scripts.monitor_live_track import (
    _audit_command,
    _audit_failure_details,
    _audit_metrics,
    _event_position_issues,
    _execution_freshness,
    _format_monitor_issue,
    _format_monitor_message,
    _gross_ratio,
    _ledger_change,
)


def test_execution_freshness_rejects_a_partial_last_run(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    state_file.write_text(
        json.dumps(
            {
                "last_key": "SPEC|2026-10-30|2026-10-31",
                "last_status": "partial",
                "last_run_at": "2026-10-31T03:06:16+00:00",
            }
        ),
        encoding="utf-8",
    )

    fresh, detail = _execution_freshness(
        state_file,
        datetime(2026, 10, 31, 5, 0, tzinfo=timezone.utc),
    )

    assert fresh is False
    assert "partial" in detail


def test_execution_freshness_labels_reconcile_runs_as_runs_not_trades(
    tmp_path: Path,
) -> None:
    state_file = tmp_path / "state.json"
    state_file.write_text(
        json.dumps(
            {
                "last_key": "SPEC|2026-10-30|2026-10-31",
                "last_status": "ok",
                "last_run_at": "2026-10-31T03:06:16+00:00",
            }
        ),
        encoding="utf-8",
    )

    fresh, detail = _execution_freshness(
        state_file,
        datetime(2026, 10, 31, 5, 0, tzinfo=timezone.utc),
    )

    assert fresh is True
    assert "2026-10-31 11:06 北京" in detail
    assert "reconcile" not in detail


def test_execution_freshness_does_not_accept_a_protect_only_as_today_s_execution(
    tmp_path: Path,
) -> None:
    state_file = tmp_path / "state.json"
    state_file.write_text(
        json.dumps(
            {
                "last_key": "SPEC|2026-10-30|2026-10-30",
                "last_status": "ok",
                "last_run_mode": "protect_only",
                "last_run_at": "2026-10-31T04:00:00+00:00",
                "runs": [
                    {
                        "key": "SPEC|2026-10-30|2026-10-30",
                        "status": "ok",
                        "mode": "protect_only",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    fresh, detail = _execution_freshness(
        state_file,
        datetime(2026, 10, 31, 8, 0, tzinfo=timezone.utc),
    )

    assert fresh is False
    assert "今日执行未成功" in detail


def test_monitor_message_is_short_and_removes_internal_check_wording() -> None:
    message = _format_monitor_message(
        now=datetime(2026, 11, 25, 11, 0, tzinfo=timezone.utc),
        equity=521.8,
        gross=232.4,
        ratio=232.4 / 521.8,
        day_pnl=-7.93,
        signal_date="2026-11-20",
        execution_detail="execution · 2026-11-25 09:05 北京",
        issues=[
            "全链路核对失败：无计划外持仓 — HYPE, NEAR",
            "今天没有成功的 execution 运行（最后成功：2026-11-25T01:05:00+00:00）",
        ],
    )

    assert "🩺 Atlas20 巡检 · 2026-11-25 19:00 北京" in message
    assert "权益：521.80 USDT" in message
    assert "仓位：232.40 USDT（0.45x）" in message
    assert "计划外持仓：HYPE、NEAR" in message
    assert "今日执行未成功" in message
    assert "全链路核对失败" not in message
    assert "最后成功" not in message
    assert len(message.splitlines()) <= 11


def test_monitor_issue_collapses_internal_audit_text() -> None:
    issue = _format_monitor_issue(
        "全链路核对失败：数据可靠性审计 — "
        "funding.bitcoin-cash.settlement_coverage: missing 1 expected settlement"
    )

    assert issue == "资金费数据不完整"


def test_execution_freshness_accepts_a_protect_only_after_a_real_execution(
    tmp_path: Path,
) -> None:
    state_file = tmp_path / "state.json"
    state_file.write_text(
        json.dumps(
            {
                "last_key": "SPEC|2026-10-30|2026-10-31",
                "last_status": "ok",
                "last_run_mode": "protect_only",
                "last_run_at": "2026-10-31T04:00:00+00:00",
                "runs": [
                    {
                        "key": "SPEC|2026-10-30|2026-10-31",
                        "status": "ok",
                        "mode": "execution",
                    },
                    {
                        "key": "SPEC|2026-10-30|2026-10-31",
                        "status": "ok",
                        "mode": "protect_only",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    fresh, _ = _execution_freshness(
        state_file,
        datetime(2026, 10, 31, 8, 0, tzinfo=timezone.utc),
    )

    assert fresh is True


def test_ledger_change_excludes_a_deposit_made_after_the_last_row(tmp_path: Path) -> None:
    journal_path = tmp_path / "journal.csv"
    flows_path = tmp_path / "capital_flows.csv"
    upsert_entry(
        journal_path,
        JournalEntry(
            date="2026-11-04",
            run_at_utc="2026-11-04T03:06:00+00:00",
            signal_date="2026-11-03",
            equity=99.68,
            position_value=0.0,
            cash=99.68,
            day_pnl=0.0,
            day_return=0.0,
            fees_today=0.0,
            funding_total=0.0,
            unrealised_pnl=0.0,
        ),
    )
    append_capital_flow(
        flows_path,
        timestamp_utc="2026-11-04T11:15:00+00:00",
        amount_usdt=400.0,
        note="deposit",
    )

    change = _ledger_change(
        load_journal(journal_path),
        flows_path,
        equity=499.68,
        now=datetime(2026, 11, 4, 11, 30, tzinfo=timezone.utc),
    )

    assert change == 0.0


def test_audit_subprocess_uses_the_configured_capital_flows_file(tmp_path: Path) -> None:
    json_out = tmp_path / "audit.json"
    flows = tmp_path / "capital_flows.csv"

    command = _audit_command(json_out, flows)

    assert command[command.index("--capital-flows-file") + 1] == str(flows)


def test_alert_names_the_failed_audit_check() -> None:
    detail = _audit_failure_details(
        {
            "hard_failures": 1,
            "checks": [
                {"check": "台账最新一行 = 当前账户", "ok": False, "hard": True, "detail": "差 400"},
                {"check": "mark 数据新鲜", "ok": True, "hard": True, "detail": "1.1h"},
            ],
        }
    )

    assert "台账最新一行 = 当前账户" in detail
    assert "差 400" in detail
    assert "mark 数据新鲜" not in detail


def test_failed_check_does_not_repeat_the_word_passed_in_its_label() -> None:
    detail = _audit_failure_details(
        {
            "checks": [
                {
                    "check": "数据可靠性审计通过",
                    "ok": False,
                    "hard": True,
                    "detail": "funding settlement missing",
                }
            ]
        }
    )

    assert "数据可靠性审计" in detail
    assert "数据可靠性审计通过 —" not in detail
    assert "funding settlement missing" in detail


def test_missing_audit_payload_never_becomes_zero_equity() -> None:
    assert _audit_metrics({}) == (None, None)
    assert _audit_metrics({"equity": "499.68", "position_value": 0}) == (499.68, 0.0)


def test_audit_process_failure_reports_its_exit_code_and_stderr() -> None:
    detail = _audit_failure_details(
        {},
        exit_code=1,
        stderr="requests.exceptions.SSLError: EOF occurred in violation of protocol",
    )

    assert "退出码 1" in detail
    assert "SSLError" in detail


def test_gross_ratio_is_unknown_when_equity_is_zero() -> None:
    assert _gross_ratio(gross=0.0, equity=0.0) is None
    assert _gross_ratio(gross=25.0, equity=100.0) == 0.25


def test_monitor_defaults_belong_to_the_ls45_live_book() -> None:
    from scripts import monitor_live_track

    assert monitor_live_track.DEFAULT_STATE_FILE == Path(
        "data/ls45_g125_execution_state.json"
    )
    assert monitor_live_track.DEFAULT_OUT == Path(
        "reports/ls45_live_g125_live/health.json"
    )


def test_monitor_compares_signed_short_notional_to_the_signed_target() -> None:
    import pytest
    from scripts import monitor_live_track

    positions = [
        {"symbol": "NEARUSDT", "total": "20", "posSide": "short", "markPrice": "5"},
        {"symbol": "TRXUSDT", "total": "-10", "posSide": "net", "markPrice": "2"},
    ]

    actual = monitor_live_track._position_notional(
        positions,
        {"near": "NEARUSDT", "tron": "TRXUSDT"},
    )

    assert actual["near"] == pytest.approx(-100.0)
    assert actual["tron"] == pytest.approx(-20.0)


def test_monitor_compares_frozen_event_quantity_not_drifting_notional_weight() -> None:
    from atlas20.derivatives.execution import ContractSpec

    state = {
        "active_event": {
            "target_quantities": {"HYPEUSDT": 1.0, "ZECUSDT": 0.074},
            "target_weights": {"hyperliquid": -0.125, "zcash": -0.125},
            "prices": {"hyperliquid": 67.0, "zcash": 900.0},
            "stopped_symbols": {},
        }
    }
    positions = [
        {"symbol": "HYPEUSDT", "total": "1", "posSide": "short", "markPrice": "68"},
        {"symbol": "ZECUSDT", "total": "0.074", "posSide": "short", "markPrice": "910"},
    ]

    issues = _event_position_issues(
        state,
        positions,
        {"hyperliquid": "HYPEUSDT", "zcash": "ZECUSDT"},
        {
            "hyperliquid": ContractSpec("HYPEUSDT", min_order_qty=0.1),
            "zcash": ContractSpec("ZECUSDT", min_order_qty=0.001),
        },
    )

    assert issues == []


def test_monitor_flags_a_partial_event_quantity_and_an_extra_leg() -> None:
    from atlas20.derivatives.execution import ContractSpec

    state = {
        "active_event": {
            "target_quantities": {"HYPEUSDT": 1.0},
            "target_weights": {"hyperliquid": -0.125},
            "prices": {"hyperliquid": 67.0},
            "stopped_symbols": {},
        }
    }
    positions = [
        {"symbol": "HYPEUSDT", "total": "0.5", "posSide": "short", "markPrice": "68"},
        {"symbol": "ZECUSDT", "total": "0.074", "posSide": "short", "markPrice": "910"},
    ]

    issues = _event_position_issues(
        state,
        positions,
        {"hyperliquid": "HYPEUSDT", "zcash": "ZECUSDT"},
        {
            "hyperliquid": ContractSpec("HYPEUSDT", min_order_qty=0.1),
            "zcash": ContractSpec("ZECUSDT", min_order_qty=0.001),
        },
    )

    assert any("HYPEUSDT" in issue for issue in issues)
    assert any("ZECUSDT" in issue and "计划外" in issue for issue in issues)


def test_monitor_accepts_a_frozen_all_cash_target() -> None:
    """An empty target_quantities map is valid when the event is 100% cash."""

    state = {
        "active_event": {
            "target_quantities": {},
            "target_weights": {},
            "prices": {"zcash": 740.6},
            "stopped_symbols": {},
        }
    }

    issues = _event_position_issues(
        state,
        positions=[],
        symbol_map={"zcash": "ZECUSDT"},
        specs={},
    )

    assert issues == []


def test_monitor_does_not_infer_cash_from_missing_weights() -> None:
    assert _event_position_issues({'active_event': {'target_quantities': {}}}, [], {}, {})


def test_monitor_still_rejects_a_missing_quantity_anchor_for_a_non_cash_book() -> None:
    state = {
        "active_event": {
            "target_weights": {"zcash": -0.125},
            "prices": {"zcash": 740.6},
            "stopped_symbols": {},
        }
    }

    issues = _event_position_issues(
        state,
        positions=[],
        symbol_map={"zcash": "ZECUSDT"},
        specs={},
    )

    assert issues == ["执行状态 active target event 缺少冻结目标数量"]


def test_audit_timeout_becomes_a_diagnostic_instead_of_an_unhandled_exception(tmp_path, monkeypatch) -> None:
    import subprocess
    from scripts import monitor_live_track

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="audit", timeout=180)

    monkeypatch.setattr(monitor_live_track.subprocess, "run", timeout)

    code, payload, stderr = monitor_live_track._run_audit(tmp_path / "flows.csv")

    assert code == 124
    assert payload == {}
    assert "timed out" in stderr


def test_monitor_can_persist_the_audit_payload_for_operators(tmp_path, monkeypatch) -> None:
    import subprocess
    from scripts import monitor_live_track

    audit_out = tmp_path / "audit.json"

    def fake_run(command, *, cwd, capture_output, text, timeout):
        assert "--json-out" in command
        json_path = Path(command[command.index("--json-out") + 1])
        json_path.write_text(
            json.dumps({"hard_failures": 0, "equity": 500.0, "spec": monitor_live_track.DEFAULT_SPEC}),
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(command, 0, "ok", "")

    monkeypatch.setattr(monitor_live_track.subprocess, "run", fake_run)

    code, payload, stderr = monitor_live_track._run_audit(
        tmp_path / "flows.csv",
        audit_out=audit_out,
    )

    assert code == 0
    assert payload["equity"] == 500.0
    assert stderr == ""
    assert audit_out.exists()


def test_monitor_unexpected_failure_is_written_and_notified(tmp_path, monkeypatch) -> None:
    from scripts import monitor_live_track

    monkeypatch.setenv("ATLAS20_TELEGRAM_BOT_TOKEN", "token")
    monkeypatch.setenv("ATLAS20_TELEGRAM_CHAT_ID", "123")
    sent: list[str] = []

    def fail(*args, **kwargs):
        raise RuntimeError("venue unavailable")

    def capture(message, **kwargs):
        sent.append(message)

    monkeypatch.setattr(monitor_live_track, "_run_audit", fail)
    monkeypatch.setattr(monitor_live_track, "send_telegram_message", capture)
    out = tmp_path / "health.json"

    code = monitor_live_track.main(["--notify", "--quiet", "--out", str(out)])

    assert code == 1
    assert sent and "venue unavailable" in sent[0]
    assert json.loads(out.read_text(encoding="utf-8"))["issues"]


def test_audit_command_carries_the_ls104_paths_and_spec(tmp_path: Path) -> None:
    from scripts import monitor_live_track
    from atlas20.derivatives.live_chain import LS104_G175_M090_SPEC

    command = monitor_live_track._audit_command(
        tmp_path / "audit.json",
        tmp_path / "flows.csv",
        spec=LS104_G175_M090_SPEC,
        targets_file=Path("reports/ls45_live_g175/oos_targets.csv"),
        manifest_file=Path("reports/ls45_live_g175/manifest.json"),
        state_file=Path("data/ls45_g175_execution_state.json"),
        journal_file=Path("reports/ls45_live_g175_live/journal.csv"),
        prior_track_registry=Path(
            "reports/ls45_live_g175_live/prior_track_order_registry.json"
        ),
    )

    assert command[command.index("--spec") + 1] == LS104_G175_M090_SPEC
    assert command[command.index("--targets-file") + 1] == "reports/ls45_live_g175/oos_targets.csv"
    assert command[command.index("--manifest-file") + 1] == "reports/ls45_live_g175/manifest.json"
    assert command[command.index("--state-file") + 1] == "data/ls45_g175_execution_state.json"
    assert command[command.index("--journal-file") + 1] == "reports/ls45_live_g175_live/journal.csv"
    assert (
        command[command.index("--prior-track-registry") + 1]
        == "reports/ls45_live_g175_live/prior_track_order_registry.json"
    )


def test_audit_subprocess_forwards_the_acknowledged_restatement_registry(
    tmp_path: Path,
) -> None:
    """The monitor must pass the registry through to the audit subprocess.

    ``audit_live_track`` downgrades a registered historical restatement to a
    note.  If the monitor does not forward the flag, its audit subprocess exits
    with a usage error and the 19:00 node reports a broken chain instead of a
    healthy account.
    """
    json_out = tmp_path / "audit.json"
    flows = tmp_path / "capital_flows.csv"
    registry = tmp_path / "acknowledged_restatements.json"

    command = _audit_command(
        json_out,
        flows,
        acknowledged_restatements=registry,
    )

    assert command[command.index("--acknowledged-restatements") + 1] == str(registry)


def test_audit_subprocess_omits_the_registry_when_not_configured(
    tmp_path: Path,
) -> None:
    """An unconfigured registry must not add a dangling flag."""
    json_out = tmp_path / "audit.json"
    flows = tmp_path / "capital_flows.csv"

    command = _audit_command(json_out, flows)

    assert "--acknowledged-restatements" not in command


def test_monitor_catches_nonzero_system_exit_and_notifies(
    tmp_path: Path, monkeypatch
) -> None:
    from scripts import monitor_live_track

    monkeypatch.setenv("ATLAS20_TELEGRAM_BOT_TOKEN", "token")
    monkeypatch.setenv("ATLAS20_TELEGRAM_CHAT_ID", "chat-a,chat-b")
    monkeypatch.setenv("ATLAS20_TELEGRAM_API_BASE", "https://telegram.local.test")
    calls: list[tuple[str, str]] = []

    def abort_with_system_exit(*args, **kwargs):
        raise SystemExit("corrupt targets ledger")

    def fake_send(message: str, *, token: str, chat_id: str, api_base: str = "") -> None:
        assert token == "token"
        if chat_id == "chat-a":
            raise RuntimeError("chat-a blocked bot")
        calls.append((chat_id, api_base))

    monkeypatch.setattr(monitor_live_track, "_run_audit", abort_with_system_exit)
    monkeypatch.setattr(monitor_live_track, "send_telegram_message", fake_send)
    out = tmp_path / "health.json"

    code = monitor_live_track.main(["--notify", "--quiet", "--out", str(out)])

    assert code == 1
    assert calls == [("chat-b", "https://telegram.local.test")]
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["spec"] == monitor_live_track.configured_live_profile().spec
    assert any("SystemExit" in item and "corrupt targets ledger" in item for item in payload["issues"])


def test_monitor_selects_the_live_specs_own_state_and_reports() -> None:
    from scripts import monitor_live_track

    profile = monitor_live_track.live_track_profile('l106-purelong-g125-m090')
    args = monitor_live_track.parse_args(['--spec', profile.spec])
    assert args.state_file == profile.state_path('execution_state.json')
    assert args.out == profile.live_dir / 'health.json'
    assert args.audit_out == profile.live_dir / 'audit.json'
    assert args.targets_file == profile.signal_dir / 'oos_targets.csv'
    assert args.manifest_file == profile.signal_dir / 'manifest.json'
    assert args.journal_file == profile.live_dir / 'journal.csv'


def test_monitor_refuses_future_execution_and_nonfinite_values(tmp_path: Path) -> None:
    state = tmp_path / 'state.json'
    state.write_text(json.dumps({'last_run_at': '2026-12-23T01:05:00+00:00',
                                 'last_status': 'ok', 'last_key': 'SPEC|2026-12-22|2026-12-22'}))
    assert not _execution_freshness(state, datetime(2026, 12, 22, 11, tzinfo=timezone.utc))[0]
    assert _audit_metrics({'equity': 'nan', 'position_value': True}) == (None, None)


@pytest.mark.parametrize("new_output", [None, "{}", "[]", '{"spec": "other"}', "bad-json"])
def test_monitor_never_reuses_an_old_audit(tmp_path, monkeypatch, new_output):
    import subprocess
    from scripts import monitor_live_track as monitor

    audit = tmp_path / "audit.json"
    old = json.dumps({"spec": monitor.DEFAULT_SPEC, "hard_failures": 0, "equity": 500.0})
    audit.write_text(old)

    def run(command, **kwargs):
        if new_output is not None:
            Path(command[command.index("--json-out") + 1]).write_text(new_output)
        return subprocess.CompletedProcess(command, 2 if new_output is None else 0, "", "")

    monkeypatch.setattr(monitor.subprocess, "run", run)
    code, payload, detail = monitor._run_audit(tmp_path / "flows.csv", audit_out=audit)
    assert code and not payload and detail
    assert audit.read_text() == old
    assert list(tmp_path.iterdir()) == [audit]


def test_fresh_negative_audit_is_published_with_the_same_symbol_map(tmp_path, monkeypatch):
    import subprocess
    from scripts import monitor_live_track as monitor

    audit = tmp_path / "audit.json"
    symbol_map = tmp_path / "map.csv"
    result = {"spec": monitor.DEFAULT_SPEC, "hard_failures": 1, "equity": 100.0}

    def run(command, **kwargs):
        path = Path(command[command.index("--json-out") + 1])
        assert path != audit and path.parent == audit.parent
        assert command[command.index("--symbol-map") + 1] == str(symbol_map)
        path.write_text(json.dumps(result))
        return subprocess.CompletedProcess(command, 1, "", "failed check")

    monkeypatch.setattr(monitor.subprocess, "run", run)
    code, payload, detail = monitor._run_audit(tmp_path / "flows.csv", audit_out=audit, symbol_map=symbol_map)
    assert (code, payload, detail) == (1, result, "failed check")
    assert json.loads(audit.read_text()) == result


@pytest.mark.parametrize("changes", [
    {"key": "OTHER|2026-12-21|sha|2026-12-22"}, {"key": "2026-12-22"},
    {"ran_at": "2026-12-21T01:06:00Z"}, {"ran_at": "2026-12-22T12:00:00Z"}, {"ran_at": "NaT"},
])
def test_success_must_match_the_execution_day_and_track(tmp_path, changes):
    state = tmp_path / "state.json"
    key = "SPEC|2026-12-21|sha|2026-12-22"
    today = "2026-12-22T01:06:00Z"
    state.write_text(json.dumps({"last_status": "ok", "last_run_at": today, "last_key": key,
                                 "runs": [{"mode": "execution", "status": "ok", "key": key,
                                           "ran_at": today, **changes}]}))
    assert not _execution_freshness(state, datetime(2026, 12, 22, 11, tzinfo=timezone.utc))[0]


@pytest.mark.parametrize("case", [
    "dip", "new_mark", "severe_move", "new_qty", "entry", "missing", "failed", "boolean", "same_time",
])
def test_monitor_requires_unchanged_live_book_and_matched_audit_marks(case):
    from scripts.monitor_live_track import _passive_gross_ok

    row = {"symbol": "A", "posSide": "long", "total": 6.25, "avgPrice": 100, "markPrice": 98}
    state = {
        "last_status": "ok", "last_run_at": "2026-12-21T01:05:30Z",
        "active_event": {"target_quantities": {"A": 6.25}, "position_status": "ok"},
    }
    audit = {
        "positions": [row], "hard_failures": 0, "checked_at": "2026-12-21T11:00:00Z",
        "equity": 487.5, "position_value": 612.5,
    }
    live = dict(row)
    if case == "new_mark":
        live["markPrice"] = 98.2
    elif case == "severe_move":
        live["markPrice"] = 59.99  # beyond 1.50x on the second read
    elif case == "boolean":
        audit["hard_failures"] = False
    elif case == "new_qty":
        live["total"] = 6.250000002
    elif case == "entry":
        live["avgPrice"] = 110
    elif case == "missing":
        del audit["positions"]
    elif case == "failed":
        audit["hard_failures"] = 1
    elif case == "same_time":
        audit["checked_at"] = state["last_run_at"]
    assert _passive_gross_ok(audit, state, [live], max_gross=1.25) == (case in {"dip", "new_mark"})
