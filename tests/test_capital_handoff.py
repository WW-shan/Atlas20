"""The external cash controller must only see verified, spendable balances."""

from datetime import date, timedelta
import json
from pathlib import Path
from typing import Any

import pytest

from atlas20.derivatives.live_chain import LIVE_TRACK_PROFILES
from scripts.live_execution_preparation import build_capital_handoff_payload as build
from tests.handoff_inputs import HEADER, OPEN, SPEC, TRACK, commit_execution, prepare


def _args(root: Path, targets: str = "", track: str = TRACK) -> dict[str, Any]:
    profile = LIVE_TRACK_PROFILES[track]
    signal = root / profile.signal_dir
    signal.mkdir(parents=True, exist_ok=True)
    (signal / "oos_targets.csv").write_text(HEADER + targets)
    args = prepare(root, track=track)
    if track == TRACK:
        commit_execution(root)
    return args


def _latest(*, positions: list[dict[str, Any]] | None = None, **report: Any) -> dict[str, Any]:
    return {
        "spec": SPEC,
        "status": "ok",
        "mode": "execution",
        "signal_date": "2026-12-20",
        "execution_hint": "2026-12-21T01:05:00Z",
        "run_at_utc": "2026-12-21T01:05:01Z",
        "plan": {"equity": 2000.0},
        "report": {
            "signal_date": "2026-12-20",
            "failures": [],
            "positions_after": positions or [],
            "equity_after": 1000.0,
            "balance_after": 1000.0,
            "available_after": 500.0,
            **report,
        },
    }


def _leg(**kwargs: Any) -> dict[str, Any]:
    return {
        "symbol": "BTCUSDT",
        "asset": "bitcoin",
        "total": "1",
        "avgPrice": "500",
        "markPrice": "500",
        "positionBalance": "257.5",
        "marginMode": "isolated",
        "posSide": "long",
        **kwargs,
    }


def _panel(root: Path) -> None:
    panel = root / "data/processed/panel_daily.csv"
    panel.parent.mkdir(parents=True)
    rows = ["date,coin_id,symbol,name,price,volume_usd,market_cap"]
    for offset in range(124, -1, -1):
        day = date(2026, 12, 20) - timedelta(days=offset)
        rows.append(f"{day},bitcoin,BTC,Bitcoin,{800 + offset * 3},1000000000,800000000000")
    panel.write_text("\n".join(rows) + "\n")


def _assert_blocked(handoff: dict[str, Any]) -> None:
    assert handoff["idle_allocatable_usdt"] == 0
    assert handoff["idle_allocatable_fraction"] == 0
    assert handoff["regime_state"] == "WARMUP_DRAIN"


@pytest.mark.parametrize(
    "invalid",
    [
        "missing",
        "broken",
        "earlier_attempt",
        "older_report",
        "different_run_start",
        "different_checkpoint",
        "missing_checkpoint",
        "inconsistent_event",
        "future",
        "old_day",
        "wrong_event",
        "wrong_hash",
        "wrong_track",
        "partial",
        "failed_retry",
        "maintenance_only",
        "execution_errors",
        "no_runs",
    ],
)
def test_latest_alone_cannot_release_cash_without_a_committed_execution(tmp_path: Path, invalid: str) -> None:
    args = _args(tmp_path)
    _panel(tmp_path)
    latest = _latest()
    path = commit_execution(tmp_path)
    assert build(**args, active_latest_doc=latest)["idle_allocatable_usdt"] == 500
    state = json.loads(path.read_text())
    run = state["runs"][0]
    if invalid == "missing":
        path.unlink()
    elif invalid == "broken":
        path.write_text("{")
    else:
        if invalid in ("earlier_attempt", "future"):
            when = "01:05:00" if invalid == "earlier_attempt" else "01:06:10"
            run["ran_at"] = state["last_run_at"] = f"2026-12-21T{when}Z"
        elif invalid == "older_report":
            state["runs"].insert(0, {**run, "ran_at": "2026-12-21T01:05:22Z"})
        elif invalid in ("different_run_start", "different_checkpoint", "missing_checkpoint"):
            if invalid == "different_run_start":
                run["run_at_utc"] = "2026-12-21T01:05:21Z"
            elif invalid == "different_checkpoint":
                state["stop_reconciliation_through"] = "2026-12-21T01:05:19Z"
            else:
                del state["stop_reconciliation_through"]
        elif invalid == "inconsistent_event":
            state["active_event"]["targets_sha256"] = "0" * 64
        elif invalid in ("old_day", "wrong_event", "wrong_hash", "wrong_track"):
            parts = run["key"].split("|")
            field = ["wrong_track", "wrong_event", "wrong_hash", "old_day"].index(invalid)
            parts[field] = ["other", "2026-12-18", "0" * 64, "2026-12-20"][field]
            run["key"] = state["last_key"] = "|".join(parts)
        elif invalid == "failed_retry":
            state["last_status"] = "partial"
            state["last_run_at"] = "2026-12-21T01:05:45Z"
            state["runs"].append({**run, "status": "partial", "ran_at": state["last_run_at"]})
        elif invalid == "partial":
            run["status"] = "partial"
        elif invalid == "maintenance_only":
            run["mode"] = state["last_run_mode"] = "reconcile_only"
        elif invalid == "execution_errors":
            run["failures"] = [{"action": "VERIFY"}]
        else:
            state.pop("runs")
        path.write_text(json.dumps(state))
    _assert_blocked(build(**args, active_latest_doc=latest))


def test_handoff_uses_only_the_selected_state_file(tmp_path: Path) -> None:
    args = _args(tmp_path, OPEN)
    args.update(active_latest_doc=_latest(positions=[_leg()]), state_file=tmp_path / "custom.json")
    _assert_blocked(build(**args))
    commit_execution(tmp_path, state_file=args["state_file"])
    (tmp_path / LIVE_TRACK_PROFILES[TRACK].state_path("execution_state.json")).unlink()
    assert build(**args)["regime_state"] == "ACTIVE_TREND"


def test_custom_signal_paths_never_inherit_default_execution_state(tmp_path: Path) -> None:
    args = _args(tmp_path, OPEN)
    args["active_latest_doc"] = _latest(positions=[_leg()])
    alternate = tmp_path / "alternate"
    alternate.mkdir()
    for name in ("targets_file", "manifest_file"):
        new = alternate / args[name].name
        new.write_bytes(args[name].read_bytes())
        args[name] = new
    _assert_blocked(build(**args))
    args["state_file"] = commit_execution(tmp_path, state_file=alternate / "state.json")
    assert build(**args)["regime_state"] == "ACTIVE_TREND"


@pytest.mark.parametrize("fail_at", [None, "upsert_entry", "_write_state"])
def test_executor_only_releases_cash_after_journal_and_state_are_durable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_at: str | None
) -> None:
    from datetime import datetime, timezone
    from unittest.mock import Mock

    from atlas20.derivatives.live_executor import ExecutionReport
    from scripts import execute_live_plan as executor

    args = _args(tmp_path)
    _panel(tmp_path)
    prior = tmp_path / LIVE_TRACK_PROFILES[TRACK].state_path("execution_state.json")
    event = json.loads(prior.read_text())["active_event"]
    prior.unlink()
    state_file = tmp_path / "custom-state.json"
    live = args["live_dir"]
    monkeypatch.setenv("ATLAS20_TRACK_PROFILE", TRACK)
    clock = Mock(wraps=datetime)
    clock.now.return_value = datetime(2026, 12, 21, 1, 5, 45, tzinfo=timezone.utc)
    monkeypatch.setattr(executor, "datetime", clock)
    report = ExecutionReport(
        signal_date="2026-12-20",
        equity_after=500,
        balance_after=500,
        available_after=500,
    )
    entry = executor._journal_entry(
        report,
        signal_date=report.signal_date,
        run_at=clock.now.return_value - timedelta(seconds=20),
        prev_equity=None,
        capital_flow=0,
        warnings=[],
    )
    digest = json.loads(args["manifest_file"].read_text())["targets_sha256"]

    def persist() -> None:
        executor._persist_run_result(
            json_out=live / "latest.json",
            journal_file=live / "journal.csv",
            state_file=state_file,
            payload={
                "spec": SPEC,
                "mode": "execution",
                "status": "ok",
                "report": report.as_dict(),
                "signal_date": report.signal_date,
            },
            key=executor._execution_key(SPEC, report.signal_date, entry.date, digest),
            active_event=event,
            stop_reconciliation_through=entry.run_at_utc,
            status="ok",
            report=report,
            entry=entry,
        )

    if fail_at is not None:
        monkeypatch.setattr(executor, fail_at, Mock(side_effect=OSError("write failed")))
        with pytest.raises(OSError, match="write failed"):
            persist()
        assert json.loads((live / "latest.json").read_text())["status"] == "ok"
        assert not state_file.exists()
        _assert_blocked(build(**args, state_file=state_file))
    else:
        persist()
        published = json.loads((live / "capital_handoff.json").read_text())
        assert published == build(**args, state_file=state_file)
        assert published["idle_allocatable_usdt"] == 500


@pytest.mark.parametrize("corruption", ["receipt", "hash", "target", "manifest", "future", "stale"])
def test_invalid_receipt_never_releases_cash(tmp_path: Path, corruption: str) -> None:
    args = _args(tmp_path)
    receipt = args["live_dir"] / "prepared.json"
    doc = json.loads(receipt.read_text())
    if corruption == "receipt":
        receipt.unlink()
        args["prepared_doc"] = doc
    elif corruption == "hash":
        doc.pop("targets_sha256")
        receipt.write_text(json.dumps(doc))
    elif corruption in ("target", "manifest"):
        args["targets_file" if corruption == "target" else "manifest_file"].unlink()
    elif corruption == "future":
        args["as_of_utc"] = "2026-12-21T00:17:59Z"
    else:
        args["as_of_utc"] = "2026-12-22T00:00:00Z"
    handoff = build(**args, active_latest_doc=_latest())
    assert handoff["prepared_manifest_ok"] is False
    _assert_blocked(handoff)


@pytest.mark.parametrize(
    "relative_path",
    [
        "warmup/candles/BTCUSDT_mark.csv",
        "execution/candles/BTCUSDT_market.csv",
        "warmup-market/candles/BTCUSDT_market.csv",
    ],
)
def test_prepared_status_is_revoked_when_a_source_candle_changes(
    tmp_path: Path, relative_path: str
) -> None:
    args = _args(tmp_path)
    _panel(tmp_path)

    before = build(**args)
    assert before["prepared_manifest_ok"] is True

    candle = tmp_path / relative_path
    candle.write_text(candle.read_text(encoding="utf-8") + "2026-12-10T23:00:00Z,101,102\n", encoding="utf-8")

    after = build(**args)
    assert after["prepared_manifest_ok"] is False
    assert after["idle_allocatable_usdt"] == 0


@pytest.mark.parametrize(
    "bad",
    [
        "status",
        "failures",
        "available",
        "positions",
        "stale",
        "wrong_spec",
        "future",
        "equity",
        "mark",
        "negative",
        "residual",
        "missing_run",
        "zero_lock",
        "other_event",
    ],
)
def test_account_failures_zero_cash_even_when_plan_or_wallet_is_positive(tmp_path: Path, bad: str) -> None:
    args = _args(tmp_path, "" if bad == "residual" else OPEN)
    latest = _latest(positions=[_leg()])
    report = latest["report"]
    if bad == "status":
        latest["status"] = "partial"
    elif bad == "failures":
        report["failures"] = [{"reason": "venue error"}]
    elif bad in ("available", "positions"):
        report.pop(f"{bad}_after")
    elif bad == "stale":
        latest["run_at_utc"] = "2026-12-20T01:06:00Z"
    elif bad == "wrong_spec":
        latest["spec"] = LIVE_TRACK_PROFILES["ls104-g175-m090"].spec
    elif bad == "future":
        latest["run_at_utc"] = "2026-12-21T01:07:00Z"
    elif bad == "equity":
        report["equity_after"] = 0
    elif bad == "negative":
        report["positions_after"][0].update(total=-1, posSide="net")
    elif bad == "mark":
        report["positions_after"][0].pop("markPrice")
    elif bad == "missing_run":
        latest.pop("run_at_utc")
    elif bad == "zero_lock":
        report["positions_after"][0]["positionBalance"] = 0
    elif bad == "other_event":
        latest["signal_date"] = "2026-12-19"
    handoff = build(**args, active_latest_doc=latest)
    _assert_blocked(handoff)
    if bad == "equity":
        assert handoff["account_equity_usdt"] == 0


def test_preopen_reclaim_counts_prior_lock_and_adverse_float(tmp_path: Path) -> None:
    args = _args(tmp_path, OPEN)
    args["as_of_utc"] = "2026-12-21T00:18:00Z"
    latest = _latest(positions=[_leg(avgPrice=600)])
    latest["run_at_utc"] = "2026-12-20T01:05:01Z"
    latest["execution_hint"] = "2026-12-20T01:05:00Z"
    latest["signal_date"] = latest["report"]["signal_date"] = "2026-12-19"
    prior = commit_execution(
        tmp_path, event="2026-12-19", ran_at="2026-12-20T01:05:30Z", targets_sha256="e" * 64,
        weights={"bitcoin": 0.5},
    )
    h = build(**args, active_latest_doc=latest)
    assert h["regime_state"] == "PRE_OPEN_RECLAIM_WARNING"
    assert h["as_of_utc"] == "2026-12-21T00:18:00+00:00"
    assert h["target_gross_exposure"] == 1.0
    assert h["current_gross_exposure"] == 0.5
    # 515 target + 100 floating loss - 257.5 already locked.
    assert h["incremental_reclaim_fraction"] == pytest.approx(0.3575)
    assert h["idle_allocatable_usdt"] == h["idle_allocatable_fraction"] == 0
    prior.unlink()
    unverified = build(**args, active_latest_doc=latest)
    assert unverified["regime_state"] == "PRE_OPEN_RECLAIM_WARNING"
    assert unverified["incremental_reclaim_fraction"] == pytest.approx(0.515)
    args["as_of_utc"] = "2026-12-21T01:05:00Z"
    _assert_blocked(build(**args, active_latest_doc=latest))


def test_available_and_locked_margin_bound_active_budget(tmp_path: Path) -> None:
    args = _args(tmp_path, OPEN)
    locked = _leg(markPrice=1000, avgPrice=1100, positionBalance=650)
    h = build(**args, active_latest_doc=_latest(positions=[locked], available_after=350))
    assert h["regime_state"] == "ACTIVE_TREND"
    assert h["idle_allocatable_usdt"] == 250
    assert h["idle_allocatable_fraction"] == 0.25
    h = build(**args, active_latest_doc=_latest(positions=[locked], available_after=0))
    assert h["available_usdt"] == h["idle_allocatable_usdt"] == h["idle_allocatable_fraction"] == 0


def test_rollback_gross_includes_both_sides_of_only_the_latest_event(tmp_path: Path) -> None:
    args = _args(
        tmp_path,
        (
            "2026-12-20,2026-12-21T01:05:00Z,bitcoin,long,0.6,0.6,OPEN\n"
            "2026-12-20,2026-12-21T01:05:00Z,near,short,-0.4,-0.4,OPEN\n"
            "2026-12-18,2026-12-19T01:05:00Z,ethereum,long,0.8,0.8,OPEN\n"
        ),
        "ls104-g175-m090",
    )
    args["as_of_utc"] = "2026-12-21T00:18:00Z"
    h = build(**args)
    assert h["regime_state"] == "PRE_OPEN_RECLAIM_WARNING"
    assert h["latest_event_date"] == "2026-12-20"
    assert h["target_gross_exposure"] == 1
    assert h["incremental_reclaim_fraction"] == 0.515


@pytest.mark.parametrize(
    "row",
    [
        "2026-12-20,2026-12-21T01:05:00Z,near,short,-0.4,-0.4,OPEN\n",
        "2026-12-20,2026-12-21T01:05:00Z,near,long,NaN,0.4,OPEN\n",
        "2026-12-21,2026-12-22T01:05:00Z,near,long,0.4,0.4,OPEN\n",
        OPEN + OPEN,
    ],
)
def test_invalid_targets_cannot_advertise_flat_or_active(tmp_path: Path, row: str) -> None:
    h = build(**_args(tmp_path, row), active_latest_doc=_latest())
    assert h["prepared_manifest_ok"] is False
    _assert_blocked(h)


def test_flat_cash_needs_a_current_wakeup_price_and_same_track_monitor(tmp_path: Path) -> None:
    args = _args(tmp_path)
    args["as_of_utc"] = "2026-12-21T11:01:00Z"
    latest = _latest()
    _assert_blocked(build(**args, active_latest_doc=latest))
    _panel(tmp_path)
    audit = {
        "spec": SPEC,
        "hard_failures": 0,
        "equity": 600,
        "isolated_margin": 0,
        "available": 200,
        "position_value": 0,
        "checked_at": "2026-12-21T19:00:00+08:00",
    }
    audit_path = args["live_dir"] / "audit.json"
    audit_path.write_text(json.dumps(audit))
    h = build(**args, active_latest_doc=latest)
    assert h["regime_state"] == "IDLE_CASH_READY"
    assert h["account_equity_usdt"] == 600
    assert h["idle_allocatable_usdt"] == 200
    assert h["idle_allocatable_fraction"] == pytest.approx(1 / 3, abs=1e-6)
    patches: list[dict[str, Any]] = [
        {"equity": 0},
        {"hard_failures": 1},
        {"spec": "different"},
        {"available": None},
    ]
    for patch in patches:
        audit_path.write_text(json.dumps({**audit, **patch}))
        _assert_blocked(build(**args, active_latest_doc=latest))
    audit_path.write_text(json.dumps(audit))
    (args["live_dir"] / "health.json").write_text(
        json.dumps(
            {
                **audit,
                "checked_at": "2026-12-21T11:00:01Z",
                "issues": ["audit failed"],
                "audit_exit": 1,
            }
        )
    )
    _assert_blocked(build(**args, active_latest_doc=latest))


@pytest.mark.parametrize("failure", ["corrupt", "failed", "wrong_spec", "wrong_hash"])
def test_audit_revocation_and_repair_replace_the_published_cash_budget(tmp_path: Path, failure: str) -> None:
    from datetime import datetime

    from atlas20.derivatives.capital_handoff import read_handoff_state
    from scripts.live_execution_preparation import publish_capital_handoff

    args = _args(tmp_path)
    _panel(tmp_path)
    live = args.pop("live_dir")
    (live / "latest.json").write_text(json.dumps(_latest()))
    audit_path = live / "audit.json"
    receipt = live / "capital_handoff.json"
    audit = {
        "spec": SPEC,
        "hard_failures": 0,
        "equity": 600,
        "available": 522.3444,
        "isolated_margin": 0,
        "position_value": 0,
        "checked_at": "2026-12-21T01:22:40.992823Z",
    }

    def publish(at: str) -> dict[str, Any]:
        args["as_of_utc"] = at
        publish_capital_handoff(handoff_path=receipt, **args)
        return json.loads(receipt.read_text())

    audit_path.write_text(json.dumps(audit))
    ready = publish("2026-12-21T01:23:00Z")
    assert ready["regime_state"] == "IDLE_CASH_READY"
    assert ready["as_of_utc"] == "2026-12-21T01:22:40.992823+00:00"
    assert ready["idle_allocatable_usdt"] == 522.3444

    bad = {**audit, "checked_at": "2026-12-21T01:24:00Z"}
    if failure == "failed":
        bad["hard_failures"] = 1
    elif failure == "wrong_spec":
        bad["spec"] = "other"
    elif failure == "wrong_hash":
        bad["targets_sha256"] = "invalid"
    audit_path.write_text("{" if failure == "corrupt" else json.dumps(bad))
    revoked_at = "2026-12-21T01:25:00+00:00"
    revoked = publish(revoked_at)
    _assert_blocked(revoked)
    assert revoked["as_of_utc"] == revoked_at
    if failure != "corrupt":
        state = read_handoff_state(
            now=datetime.fromisoformat(revoked_at), track=TRACK, live_dir=live,
            manifest_path=args["manifest_file"], targets_path=args["targets_file"],
        )
        assert state.account_at == datetime.fromisoformat(bad["checked_at"])

    audit_path.write_text(json.dumps(audit))
    assert publish("2026-12-21T01:26:00Z") == ready
    audit_path.write_text(json.dumps({**audit, "checked_at": "2026-12-21T01:20:00Z"}))
    with pytest.raises(RuntimeError, match="refusing to replace newer handoff evidence"):
        publish("2026-12-21T01:27:00Z")
    assert json.loads(receipt.read_text()) == ready


@pytest.mark.parametrize("existing_state", ["WARMUP_DRAIN", "IDLE_CASH_READY"])
def test_stale_drain_preserves_newer_handoff_and_dashboard(tmp_path: Path, existing_state: str) -> None:
    from atlas20.derivatives.capital_handoff import publication_generation, publish_handoff_documents

    receipt = tmp_path / "capital_handoff.json"
    snapshot = tmp_path / "dashboard_snapshot.json"

    def publish(state: str, at: str) -> None:
        handoff = {"active_track": TRACK, "regime_state": state, "as_of_utc": at}
        publish_handoff_documents(
            publication_generation(receipt, snapshot), receipt, handoff, dashboard=(snapshot, {"handoff": handoff}),
        )

    publish(existing_state, "2026-12-23T01:06:00Z")
    before = receipt.read_bytes(), snapshot.read_bytes()
    with pytest.raises(RuntimeError, match="refusing to replace newer handoff evidence"):
        publish("WARMUP_DRAIN", "2026-12-23T00:18:30Z")
    assert (receipt.read_bytes(), snapshot.read_bytes()) == before


def test_paired_handoff_cannot_predate_its_own_account_snapshot(tmp_path: Path) -> None:
    from atlas20.derivatives.capital_handoff import publication_generation, publish_handoff_documents

    receipt = tmp_path / "capital_handoff.json"
    snapshot = tmp_path / "dashboard_snapshot.json"

    def publish(at: str) -> None:
        handoff = {"active_track": TRACK, "regime_state": "WARMUP_DRAIN", "as_of_utc": at}
        dashboard = {"account": {"as_of_utc": "2026-12-23T01:05:10Z"}, "handoff": handoff}
        publish_handoff_documents(
            publication_generation(receipt, snapshot), receipt, handoff, dashboard=(snapshot, dashboard),
        )

    publish("2026-12-23T01:06:00Z")
    with pytest.raises(ValueError, match="predates its dashboard account"):
        publish("2026-12-23T00:18:30Z")
    assert json.loads(receipt.read_text())["as_of_utc"] == "2026-12-23T01:06:00Z"
    assert json.loads(snapshot.read_text())["handoff"] == json.loads(receipt.read_text())


def test_fatal_execution_revokes_published_cash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import datetime
    from unittest.mock import Mock

    from scripts import execute_live_plan as executor
    from scripts.live_execution_preparation import publish_capital_handoff

    args = _args(tmp_path)
    _panel(tmp_path)
    live = args.pop("live_dir")
    latest = live / "latest.json"
    latest.write_text(json.dumps(_latest()))
    receipt = live / "capital_handoff.json"
    assert publish_capital_handoff(handoff_path=receipt, **args)["idle_allocatable_usdt"] == 500
    monkeypatch.setenv("ATLAS20_TRACK_PROFILE", TRACK)
    clock = Mock()
    clock.now.return_value = datetime.fromisoformat("2026-12-21T01:07:00+00:00")
    monkeypatch.setattr(executor, "datetime", clock)
    cli = executor.parse_args(["--live", "--spec", SPEC, "--json-out", str(latest)])
    cli.panel = args["panel_path"]
    cli.targets_file = args["targets_file"]
    cli.manifest_file = args["manifest_file"]
    cli.prepared_receipt = live / "prepared.json"
    cli.state_file = tmp_path / LIVE_TRACK_PROFILES[TRACK].state_path("execution_state.json")
    assert executor._handle_fatal_execution(cli, RuntimeError("exchange unavailable")) == 1
    assert json.loads(latest.read_text())["status"] == "error"
    _assert_blocked(json.loads(receipt.read_text()))


def test_load_live_handoff_isolates_nested_cached_values(monkeypatch: pytest.MonkeyPatch) -> None:
    from atlas20.api.data_access import live_dashboard
    from atlas20.api.settings import Settings

    cached = {"handoff": {"details": {"issues": ["audit failed"]}}}
    monkeypatch.setattr(live_dashboard, "load_live_dashboard", lambda settings: cached)
    settings = Settings()
    first = live_dashboard.load_live_handoff(settings)
    first["details"]["issues"].clear()
    assert live_dashboard.load_live_handoff(settings)["details"]["issues"] == ["audit failed"]


def test_later_audit_reprices_margin_and_matches_api_and_disk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime, timezone

    from atlas20.api.data_access.live_dashboard import load_live_dashboard
    from atlas20.api.settings import Settings
    from scripts.live_execution_preparation import publish_capital_handoff

    args = _args(tmp_path, OPEN)
    now = datetime(2026, 12, 21, 11, 1, tzinfo=timezone.utc)
    args["as_of_utc"] = now.isoformat()
    live = args.pop("live_dir")
    (live / "latest.json").write_text(json.dumps(_latest(positions=[_leg()])))
    audit = {
        "spec": SPEC,
        "hard_failures": 0,
        "equity": 900,
        "isolated_margin": 550,
        "available": 250,
        "position_value": 800,
        "checked_at": "2026-12-21T19:00:00+08:00",
        "positions": [
            _leg(
                asset=None, posSide=None, avgPrice=900, markPrice=800, positionBalance=550, unrealisedPnl=-100
            )
        ],
    }
    (live / "audit.json").write_text(json.dumps(audit))
    (live / "health.json").write_text(
        json.dumps(
            {
                "spec": SPEC,
                "audit_exit": 0,
                "checked_at": "2026-12-21T11:00:10Z",
                "issues": [],
                "equity": 900,
                "position_value": 800,
            }
        )
    )
    handoff = publish_capital_handoff(handoff_path=live / "capital_handoff.json", **args)
    monkeypatch.setattr("atlas20.api.data_access.live_dashboard._utc_now", lambda: now)
    monkeypatch.setenv("ATLAS20_TRACK_PROFILE", TRACK)
    dashboard = load_live_dashboard(
        Settings(
            project_root=tmp_path,
            report_root=tmp_path / "reports",
            data_root=tmp_path / "data",
            peer_arb_url="",
        )
    )
    assert handoff == dashboard["handoff"] == json.loads((live / "capital_handoff.json").read_text())
    assert dashboard["account"]["equity_usdt"] == 900
    assert dashboard["account"]["cash_usdt"] == 250
    assert dashboard["account"]["locked_margin_usdt"] == 550
    assert dashboard["positions"][0]["mark_price"] == 800
    assert dashboard["positions"][0]["buffer_healthy"] is False
    assert handoff["incremental_reclaim_fraction"] == pytest.approx(13.5 / 900)
    assert handoff["idle_allocatable_usdt"] == pytest.approx(250 - 90 - 13.5)
    assert handoff["as_of_utc"] == "2026-12-21T11:00:10+00:00"


@pytest.mark.parametrize("corruption", ["long_hole", "duplicate", "partial", "future"])
def test_no_stale_or_short_window_btc_mean_can_unlock_idle_cash(tmp_path: Path, corruption: str) -> None:
    args = _args(tmp_path)
    _panel(tmp_path)
    panel = args["panel_path"]
    rows = panel.read_text().splitlines()
    if corruption == "long_hole":
        del rows[-6:-2]
    elif corruption == "duplicate":
        rows.append(rows[-1])
    elif corruption == "partial":
        rows.pop(1)
    else:
        rows[-1] = rows[-1].replace("2026-12-20", "2026-12-21")
    panel.write_text("\n".join(rows) + "\n")
    _assert_blocked(build(**args, active_latest_doc=_latest()))


def test_positive_target_without_settled_positions_cannot_unlock_idle_cash(tmp_path: Path) -> None:
    _assert_blocked(build(**_args(tmp_path, OPEN), active_latest_doc=_latest()))


@pytest.mark.parametrize("alias", [False, True])
def test_surplus_isolated_margin_cannot_pay_for_another_symbol(tmp_path: Path, alias: bool) -> None:
    asset = "Matic-Network" if alias else "BiTcOiN"
    targets = (
        f"2026-12-20,2026-12-21T01:05:00Z,{asset},long,0.5,0.1,OPEN\n"
        "2026-12-20,2026-12-21T01:05:00Z,ethereum,long,0.5,0.5,OPEN\n"
    )
    args = _args(tmp_path, targets)
    if alias:
        args = prepare(tmp_path, target_symbols={"matic-network": "POLUSDT", "ethereum": "ETHUSDT"})
    args["as_of_utc"] = "2026-12-21T00:18:00Z"
    leg = _leg(
        positionBalance=400,
        asset="polygon-ecosystem-token" if alias else "BITCOIN",
        symbol="polusdt" if alias else "BTCUSDT",
    )
    latest = _latest(positions=[leg])
    latest["run_at_utc"] = "2026-12-20T01:05:01Z"
    latest["signal_date"] = latest["report"]["signal_date"] = "2026-12-19"
    commit_execution(
        tmp_path, event="2026-12-19", ran_at="2026-12-20T01:05:30Z", targets_sha256="f" * 64,
        weights={leg["asset"].lower(): 0.5}, quantities={leg["symbol"].upper(): 1.0},
    )
    h = build(**args, active_latest_doc=latest)
    assert h["regime_state"] == "PRE_OPEN_RECLAIM_WARNING"
    assert h["incremental_reclaim_fraction"] == pytest.approx(0.2575)


@pytest.mark.parametrize("missing", ["audit", "positions"])
def test_monitor_cannot_confirm_a_nonempty_account_without_its_audit_legs(
    tmp_path: Path, missing: str
) -> None:
    args = _args(tmp_path, OPEN)
    args["as_of_utc"] = "2026-12-21T11:01:00Z"
    summary = {"spec": SPEC, "equity": 1000, "position_value": 500, "checked_at": "2026-12-21T11:00:00Z"}
    if missing != "audit":
        (args["live_dir"] / "audit.json").write_text(
            json.dumps(
                {
                    **summary,
                    "isolated_margin": 257.5,
                    "available": 500,
                    "hard_failures": 0,
                }
            )
        )
    (args["live_dir"] / "health.json").write_text(json.dumps({**summary, "issues": [], "audit_exit": 0}))
    _assert_blocked(build(**args, active_latest_doc=_latest(positions=[_leg()])))


def test_stale_or_wrong_spec_gate_reports_cannot_show_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import datetime, timezone

    from atlas20.api.data_access.live_dashboard import load_live_dashboard
    from atlas20.api.settings import Settings

    args = _args(tmp_path)
    live = args["live_dir"]
    now = datetime(2026, 12, 21, 11, 1, tzinfo=timezone.utc)
    monkeypatch.setattr("atlas20.api.data_access.live_dashboard._utc_now", lambda: now)
    monkeypatch.setenv("ATLAS20_TRACK_PROFILE", TRACK)
    settings = Settings(
        project_root=tmp_path, report_root=tmp_path / "reports", data_root=tmp_path / "data", peer_arb_url=""
    )
    (live / "latest.json").write_text(json.dumps(_latest()))
    (live / "health.json").write_text(
        json.dumps({"spec": SPEC, "checked_at": "2026-12-21T11:00:00Z", "audit_exit": 0})
    )
    equivalence = {
        "spec": SPEC,
        "expected_spec": SPEC,
        "end_date": "2026-12-20",
        "checked_at": "2026-12-21T00:45:00Z",
        "passed": True,
        "overlapping_rows": 4,
        "differing_rows": 0,
    }
    for change in ({}, {"spec": "wrong"}, {"end_date": "2026-12-19"}, {"checked_at": "2026-12-20T23:59:00Z"}):
        (live / "signal_equivalence.json").write_text(json.dumps({**equivalence, **change}))
        gates = {g["id"]: g for g in load_live_dashboard(settings)["gates"]}
        assert gates["monitor_1900"]["state"] != "ok"
        assert (gates["signal_equivalence"]["state"] == "ok") == (not change)


def test_during_panel_refresh_a_new_execution_supersedes_old_idle_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime, timezone

    from atlas20.api.data_access import live_dashboard
    from atlas20.api.settings import Settings

    args = _args(tmp_path)
    _panel(tmp_path)
    live = args["live_dir"]
    latest = live / "latest.json"
    latest.write_text(json.dumps(_latest()))
    now = datetime(2026, 12, 21, 1, 6, tzinfo=timezone.utc)
    monkeypatch.setattr(live_dashboard, "_utc_now", lambda: now)
    monkeypatch.setenv("ATLAS20_REPORT_ROOT", str(tmp_path / "reports"))
    monkeypatch.setenv("ATLAS20_TRACK_PROFILE", TRACK)
    monkeypatch.delenv("ATLAS20_SKIP_HANDOFF_PERSIST", raising=False)
    original = live_dashboard.handoff_funnel
    replacement = _latest(available_after=0)
    replacement["run_at_utc"] = "2026-12-21T01:05:40Z"

    def refresh(*args: Any, **kwargs: Any) -> dict[str, Any]:
        monkeypatch.setattr(live_dashboard, "handoff_funnel", original)
        latest.write_text(json.dumps(replacement))
        return original(*args, **kwargs)

    monkeypatch.setattr(live_dashboard, "handoff_funnel", refresh)
    payload = live_dashboard.load_live_dashboard(
        Settings(
            project_root=tmp_path,
            report_root=tmp_path / "reports",
            data_root=tmp_path / "data",
            peer_arb_url="",
        )
    )
    on_disk = json.loads((live / "capital_handoff.json").read_text())
    assert on_disk == payload["handoff"]
    _assert_blocked(on_disk)
    assert on_disk["as_of_utc"] == now.isoformat()
    assert payload["account"]["cash_usdt"] == 0.0
    assert payload["account"]["as_of_utc"] == "2026-12-21T01:05:40+00:00"


@pytest.mark.parametrize("missing", ["active_event", "target_weights", "target_quantities", "run_quantities",
                                     "signal_date", "mode", "nested_signal", "different_anchor"])
def test_cash_requires_an_explicit_committed_cash_event(tmp_path: Path, missing: str) -> None:
    args = _args(tmp_path)
    _panel(tmp_path)
    path = commit_execution(tmp_path)
    state = json.loads(path.read_text())
    latest = _latest()
    if missing == "active_event":
        del state[missing]
    elif missing in {"target_weights", "target_quantities"}:
        del state["active_event"][missing]
    elif missing == "run_quantities":
        del state["runs"][-1]["target_quantities"]
    elif missing == "different_anchor":
        state["runs"][-1]["target_quantities"] = {"ETHUSDT": 1}
    elif missing == "nested_signal":
        del latest["report"]["signal_date"]
    else:
        del latest[missing]
    path.write_text(json.dumps(state))
    _assert_blocked(build(**args, active_latest_doc=latest))


def _two_leg_book(tmp_path: Path, *, frozen_map: bool = True):
    targets = (
        "2026-12-20,2026-12-21T01:05:00Z,bitcoin,long,0.5,0.5,OPEN\n"
        "2026-12-20,2026-12-21T01:05:00Z,ethereum,long,0.5,0.5,OPEN\n"
    )
    args = _args(tmp_path, targets)
    if frozen_map:
        args = prepare(tmp_path, target_symbols={"bitcoin": "BTCUSDT", "ethereum": "ETHUSDT"})
    path = commit_execution(tmp_path)
    legs = [_leg(), _leg(symbol="ETHUSDT", asset="ethereum")]
    return args, path, legs


@pytest.mark.parametrize("frozen_map", [False, True])
def test_every_target_leg_and_its_frozen_quantity_must_settle(tmp_path: Path, frozen_map: bool) -> None:
    args, path, legs = _two_leg_book(tmp_path, frozen_map=frozen_map)
    assert build(**args, active_latest_doc=_latest(positions=legs))["idle_allocatable_usdt"] > 0
    for positions in (
        legs[:1], legs[1:], [legs[0], {**legs[1], "total": 0.97}], [legs[0], {**legs[1], "total": 2.0}],
        [legs[0], {**legs[1], "symbol": "WRONGUSDT"}], [legs[0], {**legs[1], "asset": "wrong"}],
        [legs[0], {**legs[1], "total": -1.0, "posSide": "long"}],
    ):
        _assert_blocked(build(**args, active_latest_doc=_latest(positions=positions)))
    state = json.loads(path.read_text())
    state["active_event"]["target_weights"]["ethereum"] = 0.45
    path.write_text(json.dumps(state))
    _assert_blocked(build(**args, active_latest_doc=_latest(positions=legs)))


@pytest.mark.parametrize("zero_leg", [True, False])
def test_risk_overlay_can_only_reduce_the_committed_quantities(tmp_path: Path, zero_leg: bool) -> None:
    args, path, legs = _two_leg_book(tmp_path)
    state = json.loads(path.read_text())
    capped = 0.0 if zero_leg else 0.5
    current = legs[:1] if zero_leg else [legs[0], {**legs[1], "total": capped}]
    adjusted = _latest(positions=current)
    overlay = {"reason": "risk_cap_scaled", "applied_at": "2026-12-21T01:05:01Z",
               "target_quantities": {"BTCUSDT": 1, "ETHUSDT": capped}}
    state["active_event"]["risk_overlay"] = overlay
    path.write_text(json.dumps(state))
    assert build(**args, active_latest_doc=adjusted)["idle_allocatable_usdt"] > 0
    _assert_blocked(build(**args, active_latest_doc=_latest(positions=legs)))
    for change in (
        {"reason": "manual"}, {"applied_at": "2026-12-21T01:07:00Z"}, {"applied_at": "NaT"},
        {"target_quantities": {"BTCUSDT": 1}}, {"target_quantities": {"BTCUSDT": 1, "ETHUSDT": 2}},
    ):
        state["active_event"]["risk_overlay"] = {**overlay, **change}
        path.write_text(json.dumps(state))
        _assert_blocked(build(**args, active_latest_doc=adjusted))


def test_current_audit_must_match_the_frozen_inputs_and_each_position(tmp_path: Path) -> None:
    import hashlib

    args, _path, legs = _two_leg_book(tmp_path)
    args.update(as_of_utc="2026-12-21T11:01:00Z", active_latest_doc=_latest(positions=legs))
    audit = {
        "spec": SPEC, "checked_at": "2026-12-21T11:00:00Z", "signal_date": "2026-12-20",
        "manifest_sha256": hashlib.sha256(args["manifest_file"].read_bytes()).hexdigest(),
        "targets_sha256": hashlib.sha256(args["targets_file"].read_bytes()).hexdigest(),
        "hard_failures": 0, "positions": legs, "equity": 1000, "available": 400,
        "isolated_margin": 515, "position_value": 1000,
    }
    path = args["live_dir"] / "audit.json"
    path.write_text(json.dumps(audit))
    assert build(**args)["idle_allocatable_usdt"] > 0
    for changes in (
        {"signal_date": "2026-12-19"}, {"targets_sha256": "0" * 64}, {"manifest_sha256": None},
        {"checked_at": "2026-12-21T01:05:25Z"},
        {"positions": legs[:1], "position_value": 500, "isolated_margin": 257.5},
        {"positions": [{**legs[0], "total": 1.5}, {**legs[1], "total": 0.5}]},
    ):
        path.write_text(json.dumps({**audit, **changes}))
        _assert_blocked(build(**args))


def test_frozen_symbol_map_keeps_renamed_assets_on_one_contract(tmp_path: Path) -> None:
    _args(tmp_path, (
        "2026-12-20,2026-12-21T01:05:00Z,matic-network,long,0.2,0.2,OPEN\n"
        "2026-12-20,2026-12-21T01:05:00Z,polygon-ecosystem-token,long,0.3,0.3,OPEN\n"
    ))
    args = prepare(tmp_path, target_symbols={"matic-network": "POLUSDT", "polygon-ecosystem-token": "POLUSDT"})
    commit_execution(tmp_path, weights={"polygon-ecosystem-token": 0.5}, quantities={"POLUSDT": 1})
    leg = _leg(symbol="POLUSDT", asset="polygon-ecosystem-token")
    assert build(**args, active_latest_doc=_latest(positions=[leg]))["idle_allocatable_usdt"] > 0
    _assert_blocked(build(**args, active_latest_doc=_latest(positions=[{**leg, "symbol": "MATICUSDT"}])))


def test_legacy_cutover_needs_matching_untimed_run_and_flat_audit(tmp_path):
    args = _args(tmp_path)
    _panel(tmp_path)
    state_path = commit_execution(tmp_path)
    state = json.loads(state_path.read_text())
    del state["runs"][-1]["run_at_utc"]
    state_path.write_text(json.dumps(state))
    latest = _latest(available_after=600)
    del latest["run_at_utc"]
    audit_path = args["live_dir"] / "audit.json"
    audit = dict(checked_at="2026-12-21T01:05:50Z", spec=SPEC, equity=522.34436122, hard_failures=0, position_value=0)
    audit_path.write_text(json.dumps(audit))
    h = build(**args, active_latest_doc=latest)
    assert h["regime_state"] == "IDLE_CASH_READY" and h["idle_allocatable_usdt"] == h["available_usdt"] == 522.3444
    for bad in ({"available": None}, {"position_value": 10}, {"hard_failures": 1}, {"isolated_margin": 0}):
        audit_path.write_text(json.dumps({**audit, **bad}))
        _assert_blocked(build(**args, active_latest_doc=latest))


def _prior_day(tmp_path, latest, weights):
    latest["run_at_utc"] = "2026-12-20T01:05:01Z"
    latest["signal_date"] = latest["report"]["signal_date"] = "2026-12-19"
    return commit_execution(tmp_path, event="2026-12-19", ran_at="2026-12-20T01:05:30Z", targets_sha256="e" * 64,
                            weights=weights)


@pytest.mark.parametrize("time", ["00:18:00", "01:04:59", "01:05:00"])
@pytest.mark.parametrize("active", [True, False])
def test_preopen_continuity_requires_a_committed_prior_day(tmp_path, time, active):
    args = _args(tmp_path, OPEN if active else "")
    _panel(tmp_path)
    args["as_of_utc"] = f"2026-12-21T{time}Z"
    latest = _latest(positions=[_leg(markPrice=1000, avgPrice=1000, positionBalance=515)] if active else [])
    prior = _prior_day(tmp_path, latest, {"bitcoin": 1.0} if active else {})
    h = build(**args, active_latest_doc=latest)
    if time == "01:05:00":
        _assert_blocked(h)
    else:
        assert h["regime_state"] == ("ACTIVE_TREND" if active else "IDLE_CASH_READY")
        assert h["idle_allocatable_usdt"] == (385 if active else 500)
    prior.unlink()
    assert not build(**args, active_latest_doc=latest)["idle_allocatable_usdt"]


@pytest.mark.parametrize("gross", [1.0, 0.8])
def test_preopen_rotation_releases_only_lock_net_of_losses_and_warns_on_shortfall(tmp_path, gross):
    args = _args(tmp_path, OPEN.replace("bitcoin,long,1,", f"ethereum,long,{gross},"))
    args["as_of_utc"] = "2026-12-21T00:35:00Z"
    latest = _latest(positions=[_leg(markPrice=1000, avgPrice=1100, positionBalance=515)], available_after=20)
    _prior_day(tmp_path, latest, {"bitcoin": 1})
    h = build(**args, active_latest_doc=latest)
    assert h["incremental_reclaim_fraction"] == pytest.approx(max(0, gross * 0.515 - 0.415))
    assert h["regime_state"] == "PRE_OPEN_RECLAIM_WARNING"
    assert h["idle_allocatable_usdt"] == 0


def test_required_margin_exposes_raw_losses_and_executable_cap(tmp_path):
    args = _args(tmp_path, OPEN)
    h = build(**args, active_latest_doc=_latest(positions=[_leg(markPrice=1000, avgPrice=1450, positionBalance=500)]))
    assert h["raw_required_margin_fraction"] == 0.965 and h["margin_cap_bound"]
    assert h["required_margin_fraction"] == 0.90
    assert h["idle_allocatable_usdt"] == 0


def test_handoff_allows_one_historical_btc_gap_with_fresh_decision(tmp_path: Path) -> None:
    args = _args(tmp_path)
    _panel(tmp_path)
    panel = args["panel_path"]
    rows = panel.read_text().splitlines()
    rows.pop(-3)
    panel.write_text("\n".join(rows) + "\n")
    assert build(**args, active_latest_doc=_latest())["regime_state"] == "IDLE_CASH_READY"


def test_preopen_retained_winner_does_not_reclaim_an_optional_ratchet(tmp_path):
    args = _args(tmp_path, OPEN)
    args['as_of_utc'] = '2026-12-21T00:35:00Z'
    latest = _latest(positions=[_leg(markPrice=1000)], available_after=110)
    _prior_day(tmp_path, latest, {'bitcoin': 1.0})
    h = build(**args, active_latest_doc=latest)
    assert h['regime_state'] == 'ACTIVE_TREND'
    assert h['incremental_reclaim_fraction'] == 0
    assert h['idle_allocatable_usdt'] == 10


def test_preopen_shrink_only_requires_protection_for_retained_quantity(tmp_path):
    args = _args(tmp_path, OPEN.replace('bitcoin,long,1,', 'bitcoin,long,0.5,'))
    args['as_of_utc'] = '2026-12-21T00:35:00Z'
    latest = _latest(positions=[_leg(markPrice=1000, avgPrice=1100, positionBalance=565)], available_after=120)
    _prior_day(tmp_path, latest, {'bitcoin': 1.0})
    h = build(**args, active_latest_doc=latest)
    assert h['raw_required_margin_fraction'] == pytest.approx(0.3075)
    assert h['incremental_reclaim_fraction'] == pytest.approx(0.025)
    assert h['regime_state'] == 'PRE_OPEN_RECLAIM_WARNING'


def test_handoff_distinguishes_execution_gross_from_passive_mark_drift(tmp_path):
    args = _args(tmp_path, OPEN.replace(",1,1,", ",1.25,1.25,"))
    latest = _latest(positions=[_leg(avgPrice=1250, markPrice=1250, positionBalance=644)])
    args.update(as_of_utc="2026-12-21T11:01:00Z", active_latest_doc=latest)
    path = args["live_dir"] / "audit.json"
    audit = {
        "spec": SPEC, "checked_at": "2026-12-21T11:00:00Z", "hard_failures": 0,
        "positions": [_leg(avgPrice=1250, markPrice=1240, positionBalance=644)],
        "equity": 990, "available": 300, "isolated_margin": 644, "position_value": 1240,
    }
    path.write_text(json.dumps(audit))
    assert build(**args)["regime_state"] == "ACTIVE_TREND"
    for change in ({"equity": 900}, {"equity": 800}, {"hard_failures": 1},
                   {"positions": [_leg(avgPrice=1400, markPrice=1240, positionBalance=644)]}):
        path.write_text(json.dumps({**audit, **change}))
        _assert_blocked(build(**args))
    path.write_text(json.dumps(audit))
    latest["report"]["equity_after"] = 999
    _assert_blocked(build(**args))


def test_open_from_flat_with_summary_receipt_requires_matching_committed_fills_and_new_audit(tmp_path):
    import hashlib

    _args(tmp_path, OPEN.replace(",1,1,", ",1.25,1.25,"))
    args = prepare(tmp_path, target_symbols={"bitcoin": "BTCUSDT"})
    state_path = commit_execution(tmp_path)
    state = json.loads(state_path.read_text())
    hashes = {
        "manifest_sha256": hashlib.sha256(args["manifest_file"].read_bytes()).hexdigest(),
        "targets_sha256": hashlib.sha256(args["targets_file"].read_bytes()).hexdigest(),
    }
    fill = {
        "symbol": "BTCUSDT", "side": "buy", "position_side": "long", "action": "OPEN",
        "filled_size": 1, "avg_price": 1250, "notional": 1250, "order_id": "123",
        "requested_size": 1, "status": "filled",
    }
    latest = _latest(gross_before=0, gross_after=1250, fills=[fill], live=True)
    latest.update(hashes)
    del latest["report"]["positions_after"]
    state["runs"][-1].update(gross_after=1250, equity_after=1000, available_after=500, fills=[fill])
    state_path.write_text(json.dumps(state))
    args.update(as_of_utc="2026-12-21T11:01:00Z", active_latest_doc=latest)
    path = args["live_dir"] / "audit.json"
    audit = {
        **hashes, "spec": SPEC, "signal_date": "2026-12-20", "checked_at": "2026-12-21T11:00:00Z",
        "hard_failures": 0, "positions": [_leg(asset=None, avgPrice=1250, markPrice=1240, positionBalance=644)],
        "equity": 990, "available": 300, "isolated_margin": 644, "position_value": 1240,
    }
    _assert_blocked(build(**args))
    path.write_text(json.dumps(audit))
    assert build(**args)["regime_state"] == "ACTIVE_TREND"
    for change in (
        {"checked_at": "2026-12-21T01:05:00Z"}, {"manifest_sha256": None}, {"hard_failures": 1},
        {"positions": [_leg(avgPrice=1400, markPrice=1240, positionBalance=644)]},
        {"positions": [_leg(total=1.12, avgPrice=1250, markPrice=1250)], "position_value": 1400},
        {"equity": 880},
    ):
        path.write_text(json.dumps({**audit, **change}))
        _assert_blocked(build(**args))
    path.write_text(json.dumps(audit))
    for change in (
        {"gross_before": 1}, {"gross_after": 1400}, {"gross_after": 1249}, {"live": False},
        {"dry_run": True}, {"DryRun": True},
        {"fills": []}, {"fills": [{**fill, "filled_size": 0.9}]}, {"positions_after": None},
    ):
        args["active_latest_doc"] = {**latest, "report": {**latest["report"], **change}}
        _assert_blocked(build(**args))
    # Even two identical summary records must explain the whole opening.
    for change in (
        {"gross_after": 0}, {"fills": [{**fill, "status": "partially_filled"}]},
        {"fills": [{**fill, "requested_size": 2}]}, {"fills": [{**fill, "qty": 0.9}]},
    ):
        state["runs"][-1].update(gross_after=1250, fills=[fill])
        state["runs"][-1].update(change)
        state_path.write_text(json.dumps(state))
        args["active_latest_doc"] = {**latest, "report": {**latest["report"], **change}}
        _assert_blocked(build(**args))
