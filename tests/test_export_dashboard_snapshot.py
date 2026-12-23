"""Tests for the zero-RAM dashboard_snapshot.json & capital_handoff.json exporter."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from atlas20.api.data_access.live_dashboard import clear_live_dashboard_cache
from atlas20.api.schemas import LiveDashboardPayload, LiveHandoffPayload
from atlas20.api.services.real_impl import RealConsoleService
from atlas20.api.settings import get_settings
from scripts.export_dashboard_snapshot import export_dashboard_snapshot, main as export_main

from tests.handoff_inputs import commit_execution, prepare

PROJECT_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _reset_caches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("atlas20.api.data_access.live_dashboard._utc_now",
                        lambda: datetime(2026, 12, 22, 1, 6, tzinfo=timezone.utc), raising=False)
    monkeypatch.setenv("ATLAS20_PEER_ARB_URL", "")
    monkeypatch.delenv("ATLAS20_TRACK_PROFILE", raising=False)
    clear_live_dashboard_cache()
    get_settings.cache_clear()


def _seed_synthetic_workspace(root: Path) -> None:
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "config" / "track.env").write_text(
        "ATLAS20_TRACK_PROFILE=l106-purelong-g125-m090\n",
        encoding="utf-8",
    )
    shutil.copy2(PROJECT_ROOT / "config" / "base.yaml", root / "config" / "base.yaml")

    processed = root / "data" / "processed"
    processed.mkdir(parents=True, exist_ok=True)
    dates = (
        [f"2026-08-{d:02d}" for d in range(1, 32)]
        + [f"2026-09-{d:02d}" for d in range(1, 31)]
        + [f"2026-10-{d:02d}" for d in range(1, 32)]
        + [f"2026-11-{d:02d}" for d in range(1, 31)]
        + [f"2026-12-{d:02d}" for d in range(1, 22)]
    )
    rows = ["date,coin_id,symbol,name,price,volume_usd,market_cap"]
    coins = [
        ("bitcoin", "BTC", "Bitcoin", 90000.0, 1_800_000_000_000.0),
        ("ethereum", "ETH", "Ethereum", 3000.0, 350_000_000_000.0),
        ("solana", "SOL", "Solana", 150.0, 70_000_000_000.0),
        ("near", "NEAR", "NEAR", 4.0, 6_000_000_000.0),
    ]
    for idx, dt in enumerate(dates):
        for cid, sym, name, base_px, mcap in coins:
            drift = (1.0 - 0.004 * idx) if cid == "bitcoin" else (1.0 - 0.001 * idx)
            rows.append(f"{dt},{cid},{sym},{name},{round(base_px * max(0.2, drift), 4)},50000000.0,{mcap}")
    (processed / "panel_daily.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")

    sig_dir = root / "reports" / "l106_live_g125"
    live_dir = root / "reports" / "l106_live_g125_live"
    sig_dir.mkdir(parents=True, exist_ok=True)
    live_dir.mkdir(parents=True, exist_ok=True)
    (sig_dir / "oos_targets.csv").write_text(
        "signal_date,execution_hint,asset,side,target_weight,target_notional_per_1k,change_weight,change_notional_per_1k,action\n"
        "2026-11-10 00:00:00+00:00,2026-11-11 01:05:00+00:00,near,flat,0.0,0.0,-0.2,-200.0,CLOSE\n",
        encoding="utf-8",
    )
    prepare(root, day="2026-12-21")
    commit_execution(root, event="2026-11-10", ran_at="2026-12-22T01:05:30Z")
    (live_dir / "latest.json").write_text(
        json.dumps(
            {
                "status": "ok",
                "spec": "PR2026-12-L106-PURELONG-SMOOTH-G125-M090",
                "mode": "execution",
                "signal_date": "2026-11-10",
                "execution_hint": "2026-12-22 01:05:00+00:00",
                "run_at_utc": "2026-12-22 01:05:01+00:00",
                "report": {
                    "signal_date": "2026-11-10",
                    "failures": [],
                    "equity_after": 520.5,
                    "available_after": 520.5,
                    "position_value": 0.0,
                    "margin_mode": "isolated",
                    "positions_after": [],
                    "fills": [],
                },
            }
        ),
        encoding="utf-8",
    )


def test_export_dashboard_snapshot_atomic_write_and_schema_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_synthetic_workspace(tmp_path)

    snap_path, handoff_path, payload = export_dashboard_snapshot(project_root=tmp_path)

    assert snap_path == (tmp_path / "reports" / "l106_live_g125_live" / "dashboard_snapshot.json").resolve()
    assert handoff_path == (tmp_path / "reports" / "l106_live_g125_live" / "capital_handoff.json").resolve()
    assert snap_path.is_file()
    assert handoff_path.is_file()

    # No leftover temporary files from atomic write.
    leftovers = list(snap_path.parent.glob("*.tmp"))
    assert leftovers == []

    # Both written files validate cleanly against Pydantic API contracts.
    validated_dash = LiveDashboardPayload.model_validate_json(snap_path.read_text(encoding="utf-8"))
    validated_handoff = LiveHandoffPayload.model_validate_json(handoff_path.read_text(encoding="utf-8"))
    assert validated_dash.model_dump(mode="json") == payload
    assert validated_handoff.model_dump(mode="json") == payload["handoff"]

    # Exact structural parity with ConsoleService.get_live_dashboard().model_dump(mode="json").
    monkeypatch.setenv("ATLAS20_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("ATLAS20_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setenv("ATLAS20_REPORT_ROOT", str(tmp_path / "reports"))
    monkeypatch.setenv("ATLAS20_PEER_ARB_URL", "")
    get_settings.cache_clear()
    clear_live_dashboard_cache()

    svc_dump = RealConsoleService().get_live_dashboard().model_dump(mode="json")
    assert {k: v for k, v in payload.items() if k != "cache_meta"} == {
        k: v for k, v in svc_dump.items() if k != "cache_meta"
    }
    assert validated_handoff.active_track == "l106-purelong-g125-m090"
    assert validated_handoff.regime_state == "IDLE_CASH_READY"
    assert validated_handoff.idle_allocatable_usdt == pytest.approx(520.5)


def test_export_revokes_and_restores_cash_after_corrupt_audit(tmp_path: Path) -> None:
    _seed_synthetic_workspace(tmp_path)
    audit = tmp_path / "reports/l106_live_g125_live/audit.json"
    valid = json.dumps({
        "spec": "PR2026-12-L106-PURELONG-SMOOTH-G125-M090",
        "checked_at": "2026-12-22T01:05:45Z", "hard_failures": 0,
        "equity": 520.5, "available": 400, "isolated_margin": 0, "position_value": 0,
    })

    def publish(contents: str) -> dict:
        audit.write_text(contents)
        snapshot, receipt, payload = export_dashboard_snapshot(project_root=tmp_path)
        assert json.loads(snapshot.read_text())["handoff"] == json.loads(receipt.read_text()) == payload["handoff"]
        return payload["handoff"]

    ready = publish(valid)
    assert ready["regime_state"] == "IDLE_CASH_READY"
    assert ready["idle_allocatable_usdt"] == 400
    assert ready["as_of_utc"] == "2026-12-22T01:05:45+00:00"
    revoked = publish("{")
    assert revoked["regime_state"] == "WARMUP_DRAIN"
    assert revoked["idle_allocatable_usdt"] == 0
    assert revoked["as_of_utc"] == "2026-12-22T01:06:00+00:00"
    assert publish(valid) == ready


def test_dashboard_cache_isolates_first_and_cached_reads(tmp_path: Path) -> None:
    from atlas20.api.data_access.live_dashboard import load_live_dashboard, load_live_handoff
    from atlas20.api.settings import Settings

    _seed_synthetic_workspace(tmp_path)
    settings = Settings(
        project_root=tmp_path, report_root=tmp_path / "reports", data_root=tmp_path / "data", peer_arb_url=""
    )
    for cached in (False, True):
        dashboard = load_live_dashboard(settings)
        assert dashboard["cache_meta"]["cached"] is cached
        assert dashboard["handoff"]["idle_allocatable_usdt"] == 520.5
        assert dashboard["gates"]
        dashboard["handoff"]["idle_allocatable_usdt"] = -1
        dashboard["gates"].clear()
        handoff = load_live_handoff(settings)
        assert handoff["idle_allocatable_usdt"] == 520.5
        handoff["idle_allocatable_usdt"] = -2
    assert load_live_dashboard(settings)["gates"]
    assert load_live_handoff(settings)["idle_allocatable_usdt"] == 520.5


def test_export_rechecks_execution_state_in_the_selected_data_root(tmp_path: Path) -> None:
    _seed_synthetic_workspace(tmp_path)
    selected = tmp_path / "alternate"
    shutil.copytree(tmp_path / "data" / "processed", selected / "processed")

    def export_budget() -> float:
        _, path, payload = export_dashboard_snapshot(project_root=tmp_path, data_root=selected)
        assert json.loads(path.read_text()) == payload["handoff"]
        return float(payload["handoff"]["idle_allocatable_usdt"])

    assert export_budget() == 0
    state_path = commit_execution(
        tmp_path, event="2026-11-10", ran_at="2026-12-22T01:05:30Z",
        state_file=selected / "l106_g125_execution_state.json",
    )
    assert export_budget() == 520.5
    state = json.loads(state_path.read_text())
    state["last_status"] = "partial"
    state_path.write_text(json.dumps(state))
    assert export_budget() == 0


def test_export_dashboard_snapshot_cli_and_gitignore(
    tmp_path: Path,
) -> None:
    _seed_synthetic_workspace(tmp_path)
    rc = export_main(["--project-root", str(tmp_path), "--quiet"])
    assert rc == 0
    assert (tmp_path / "reports" / "l106_live_g125_live" / "dashboard_snapshot.json").is_file()
    assert (tmp_path / "reports" / "l106_live_g125_live" / "capital_handoff.json").is_file()

    live = tmp_path / "reports/l106_live_g125_live"
    dashboard = LiveDashboardPayload.model_validate_json((live / "dashboard_snapshot.json").read_text())
    handoff = LiveHandoffPayload.model_validate_json((live / "capital_handoff.json").read_text())
    assert dashboard.account.active_track == handoff.active_track == "l106-purelong-g125-m090"

    for rel in (
        "reports/l106_live_g125_live/dashboard_snapshot.json",
        "reports/l106_live_g125_live/capital_handoff.json",
        "reports/ls45_live_g175_live/dashboard_snapshot.json",
        "reports/ls45_live_g175_live/capital_handoff.json",
        "reports/ls45_live_g125_live/dashboard_snapshot.json",
        "reports/ls45_live_g125_live/capital_handoff.json",
    ):
        ignored = subprocess.run(
            ["git", "check-ignore", "-q", rel],
            cwd=PROJECT_ROOT,
            check=False,
        )
        assert ignored.returncode == 0, f"{rel} must be covered by .gitignore"


def test_export_dashboard_snapshot_isolates_rollback_track_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rollback profiles must write to their own live_dir and never overwrite l106_live_g125_live."""
    _seed_synthetic_workspace(tmp_path)
    l106_snap, l106_handoff, _ = export_dashboard_snapshot(project_root=tmp_path)
    l106_snap_before = l106_snap.read_text(encoding="utf-8")
    l106_handoff_before = l106_handoff.read_text(encoding="utf-8")

    monkeypatch.setenv("ATLAS20_TRACK_PROFILE", "ls104-g175-m090")
    ls104_snap, ls104_handoff, ls104_payload = export_dashboard_snapshot(project_root=tmp_path)
    assert ls104_snap == (tmp_path / "reports" / "ls45_live_g175_live" / "dashboard_snapshot.json").resolve()
    assert ls104_handoff == (tmp_path / "reports" / "ls45_live_g175_live" / "capital_handoff.json").resolve()
    assert ls104_payload["account"]["active_track"] == "ls104-g175-m090"
    assert l106_snap.read_text(encoding="utf-8") == l106_snap_before
    assert l106_handoff.read_text(encoding="utf-8") == l106_handoff_before


def test_ops_wrappers_invoke_snapshot_exporter_without_masking_primary_exit_codes(
    tmp_path: Path,
) -> None:
    """Best-effort post-hooks in prepare/daily/monitor must export snapshot AND preserve rc on failure."""
    proj = tmp_path / "proj"
    (proj / "ops").mkdir(parents=True)
    (proj / "config").mkdir(parents=True)
    (proj / "scripts").mkdir(parents=True)

    for script_name in (
        "run_derivatives_prepare.sh",
        "run_derivatives_daily.sh",
        "run_live_monitor.sh",
    ):
        dst = proj / "ops" / script_name
        shutil.copy2(PROJECT_ROOT / "ops" / script_name, dst)
        dst.chmod(0o755)

    shutil.copy2(
        PROJECT_ROOT / "scripts" / "notify_live_failure.py",
        proj / "scripts" / "notify_live_failure.py",
    )
    (proj / "config" / "track.env").write_text(
        "ATLAS20_TRACK_PROFILE=l106-purelong-g125-m090\n",
        encoding="utf-8",
    )

    export_log = tmp_path / "export_calls.log"
    # Stub exporter that logs invocation and exits non-zero to prove primary rc is NEVER masked!
    (proj / "scripts" / "export_dashboard_snapshot.py").write_text(
        "import os, pathlib, sys\n"
        f"with open({str(export_log)!r}, 'a', encoding='utf-8') as f:\n"
        "    f.write('EXPORT:' + ' '.join(sys.argv[1:]) + '\\n')\n"
        "raise SystemExit(int(os.environ.get('STUB_EXPORT_RC', '0')))\n",
        encoding="utf-8",
    )
    (proj / "scripts" / "monitor_live_track.py").write_text(
        "import os, pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "out = pathlib.Path(args[args.index('--out') + 1])\n"
        "out.parent.mkdir(parents=True, exist_ok=True)\n"
        "out.write_text('{\"issues\": []}', encoding='utf-8')\n"
        "raise SystemExit(int(os.environ.get('STUB_MONITOR_RC', '0')))\n",
        encoding="utf-8",
    )
    (proj / "Makefile").write_text(
        "prepare-live-l106:\n\t@exit $${STUB_MAKE_RC:-0}\n"
        "execute-live-plan-l106:\n\t@exit $${STUB_MAKE_RC:-0}\n",
        encoding="utf-8",
    )

    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / "bitget.env").write_text("", encoding="utf-8")
    (cfg / "telegram.env").write_text("", encoding="utf-8")

    env = {
        **os.environ,
        "ATLAS20_PROJECT_ROOT": str(proj),
        "ATLAS20_CONFIG_DIR": str(cfg),
        "ATLAS20_HOST_OS": "Linux",
        "ATLAS20_MONITOR_PYTHON": sys.executable,
        "ATLAS20_EXECUTION_LOCK_FILE": str(tmp_path / "hook.lock"),
    }
    env.pop("ATLAS20_TRACK_PROFILE", None)

    # 1. Primary succeeds, exporter crashes (rc=99) -> wrapper still exits 0!
    for wrapper in ("run_derivatives_prepare.sh", "run_derivatives_daily.sh", "run_live_monitor.sh"):
        res = subprocess.run(
            ["/bin/sh", str(proj / "ops" / wrapper)],
            cwd=tmp_path,
            env={**env, "STUB_MAKE_RC": "0", "STUB_MONITOR_RC": "0", "STUB_EXPORT_RC": "99"},
            check=False,
            capture_output=True,
            text=True,
        )
        assert res.returncode == 0, f"{wrapper} masked exit 0: {res.stderr}"

    # 2. Primary fails, exporter succeeds (rc=0) -> wrapper MUST preserve primary failure rc!
    prep_fail = subprocess.run(
        ["/bin/sh", str(proj / "ops" / "run_derivatives_prepare.sh")],
        cwd=tmp_path,
        env={**env, "STUB_MAKE_RC": "3", "STUB_EXPORT_RC": "0"},
        check=False,
        capture_output=True,
        text=True,
    )
    assert prep_fail.returncode == 2  # GNU make exits 2 when recipe fails

    daily_fail = subprocess.run(
        ["/bin/sh", str(proj / "ops" / "run_derivatives_daily.sh")],
        cwd=tmp_path,
        env={**env, "STUB_MAKE_RC": "4", "STUB_EXPORT_RC": "0"},
        check=False,
        capture_output=True,
        text=True,
    )
    assert daily_fail.returncode == 2

    mon_fail = subprocess.run(
        ["/bin/sh", str(proj / "ops" / "run_live_monitor.sh")],
        cwd=tmp_path,
        env={**env, "STUB_MONITOR_RC": "1", "STUB_EXPORT_RC": "0"},
        check=False,
        capture_output=True,
        text=True,
    )
    assert mon_fail.returncode == 1

    calls = export_log.read_text(encoding="utf-8").splitlines()
    assert len(calls) == 6
    assert all(f"--project-root {proj}" in line for line in calls)


def test_install_linux_server_defaults_to_zero_ram_snapshot_mode_and_supports_opt_in_web(
    tmp_path: Path,
) -> None:
    installer = PROJECT_ROOT / "ops" / "install_linux_server.sh"
    dry_default = subprocess.run(
        ["/bin/sh", str(installer), "--dry-run", "--project-root", str(PROJECT_ROOT)],
        cwd=PROJECT_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert dry_default.returncode == 0, dry_default.stderr
    assert "ENABLE_DASHBOARD=0" in dry_default.stdout

    dry_opt_in = subprocess.run(
        [
            "/bin/sh",
            str(installer),
            "--dry-run",
            "--project-root",
            str(PROJECT_ROOT),
            "--enable-standalone-web",
        ],
        cwd=PROJECT_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert dry_opt_in.returncode == 0, dry_opt_in.stderr
    assert "ENABLE_DASHBOARD=1" in dry_opt_in.stdout


@pytest.mark.parametrize("mode", ["unknown", "empty", "broken_config", "conflict", "same_file", "other_track", "alias"])
def test_export_rejects_invalid_track_or_overlapping_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    _seed_synthetic_workspace(tmp_path)
    live = tmp_path / "reports" / "l106_live_g125_live"
    other = tmp_path / "reports" / "ls45_live_g175_live"
    other.mkdir()
    prior = other / "capital_handoff.json"
    prior.write_text("preserve")
    output: Path | None = None
    if mode == "unknown":
        monkeypatch.setenv("ATLAS20_TRACK_PROFILE", "missing-track")
    elif mode == "empty":
        monkeypatch.setenv("ATLAS20_TRACK_PROFILE", " ")
    elif mode == "broken_config":
        (tmp_path / "config/track.env").write_text("# track deliberately missing\n")
    elif mode == "conflict":
        (tmp_path / "config/track.env").write_text(
            "ATLAS20_TRACK_PROFILE=ls45-g125\nATLAS20_TRACK_PROFILE=l106-purelong-g125-m090\n"
        )
    elif mode == "same_file":
        output = live / "dashboard_snapshot.json"
    elif mode == "other_track":
        output = prior
    else:
        output = tmp_path / "alias.json"
        output.symlink_to(prior)
    with pytest.raises(ValueError):
        export_dashboard_snapshot(project_root=tmp_path, handoff_out=output)
    assert prior.read_text() == "preserve"
    assert not (live / "dashboard_snapshot.json").exists()


@pytest.mark.parametrize("change", ["input", "newer_publication"])
def test_export_never_overwrites_a_newer_generation(tmp_path, change):
    _seed_synthetic_workspace(tmp_path)
    snap, handoff, original = export_dashboard_snapshot(project_root=tmp_path)
    before = snap.read_bytes()

    class Stale(RealConsoleService):
        def get_live_dashboard(self):
            result = super().get_live_dashboard()
            if change == "input":
                (snap.parent / "audit.json").write_text("{}")
            else:
                handoff.write_text(json.dumps({**original["handoff"], "as_of_utc": "2026-12-22T01:07:00Z"}))
            return result

    with pytest.raises(RuntimeError, match="changed|newer"):
        export_dashboard_snapshot(project_root=tmp_path, service=Stale())
    assert snap.read_bytes() == before
    if change == "newer_publication":
        assert json.loads(handoff.read_text())["as_of_utc"].endswith("01:07:00Z")


def test_export_rejects_older_evidence_even_before_build(tmp_path: Path) -> None:
    _seed_synthetic_workspace(tmp_path)
    snap, handoff, original = export_dashboard_snapshot(project_root=tmp_path)
    before = snap.read_bytes()
    newer = {**original["handoff"], "as_of_utc": "2027-01-01T00:00:00Z"}
    handoff.write_text(json.dumps(newer))
    with pytest.raises(RuntimeError, match="newer"):
        export_dashboard_snapshot(project_root=tmp_path)
    assert snap.read_bytes() == before and json.loads(handoff.read_text()) == newer
