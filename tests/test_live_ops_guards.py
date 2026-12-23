"""Exercise the actual Make recipes with a disposable tree and inert Python stub."""

from __future__ import annotations

import fcntl
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _preview(
    root: Path, target: str, *args: str, **env: str
) -> subprocess.CompletedProcess[str]:
    shutil.copy2(ROOT / "Makefile", root / "Makefile")
    (root / "pyproject.toml").touch()
    python = root / ".venv/bin/python"
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_text("#!/bin/sh\nexit 0\n")
    python.chmod(0o755)
    (root / ".venv/.installed").touch()
    return subprocess.run(
        ["make", "-n", target, *args],
        cwd=root,
        env={
            "PATH": os.defpath,
            "HOME": str(root),
            "ATLAS20_TRACK_PROFILE": "l106-purelong-g125-m090",
            "L106_SIGNAL_END_DATE": "2026-12-21",
            "LS104_SIGNAL_END_DATE": "2026-12-21",
            **env,
        },
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    "target,variable",
    [
        ("top50-readiness", "TOP50_READINESS_LOCK"),
        ("execute-live-plan-l106", "L106_LOCK"),
        ("execute-live-plan-ls104", "LS104_LOCK"),
        ("protect-live-l106", "L106_LOCK"),
        ("reconcile-live-ls104", "LS104_LOCK"),
    ],
)
def test_ops_global_lock_matches_wrapper_even_with_local_override(
    tmp_path: Path,
    target: str,
    variable: str,
) -> None:
    lock = str(tmp_path / "shared job.lock")
    result = _preview(
        tmp_path, target, f"{variable}=stale.lock", ATLAS20_EXECUTION_LOCK_FILE=lock
    )
    assert result.returncode == 0, result.stderr
    args = shlex.split(result.stdout.replace("\\\n", " "))
    assert args[args.index("--lock-file") + 1] == lock
    default = _preview(tmp_path, target)
    assert "--lock-file data/derivatives_execution.lock" in default.stdout


@pytest.mark.parametrize("target", ["derivatives-live", "execute-plan-live"])
def test_manual_legacy_execution_uses_the_same_global_lock(
    tmp_path: Path, target: str
) -> None:
    lock = str(tmp_path / "operator's shared.lock")
    result = _preview(tmp_path, target, ATLAS20_EXECUTION_LOCK_FILE=lock)
    assert result.returncode == 0, result.stderr
    execution = result.stdout.rsplit("scripts/execute_live_plan.py", 1)[1]
    args = shlex.split(execution)
    assert "--lock-file" in args
    assert args[args.index("--lock-file") + 1] == lock


@pytest.mark.parametrize("held", ["0", "false", "1"])
def test_ops_top50_only_skips_lock_if_parent_holds_it(
    tmp_path: Path, held: str
) -> None:
    result = _preview(tmp_path, "top50-readiness", ATLAS20_EXECUTION_LOCK_HELD=held)
    assert result.returncode == 0, result.stderr
    assert ("--no-lock" in result.stdout) == (held == "1")
    assert ("--lock-file" in result.stdout) == (held != "1")


@pytest.mark.parametrize(
    "target", ["prepare-live-l106", "prepare-live-ls104", "derivatives-live-l106"]
)
@pytest.mark.parametrize("key", ["DERIVATIVES_LIVE_RAW_DIR", "TOP50_READINESS_REPORTS"])
def test_conflicting_live_data_paths_stop_before_first_job(
    tmp_path: Path,
    target: str,
    key: str,
) -> None:
    result = _preview(tmp_path, target, f"{key}=other")
    assert result.returncode != 0
    assert key in result.stderr
    assert "refresh_daily_data.py" not in result.stdout


def test_standalone_data_paths_and_equivalent_live_paths_are_supported(
    tmp_path: Path,
) -> None:
    data = _preview(
        tmp_path, "derivatives-live-data", "DERIVATIVES_LIVE_RAW_DIR=offline"
    )
    assert data.returncode == 0 and "--output-dir offline" in data.stdout
    top = _preview(tmp_path, "top50-readiness", "TOP50_READINESS_REPORTS=offline")
    assert top.returncode == 0 and "--reports-dir offline" in top.stdout
    live = _preview(
        tmp_path,
        "prepare-live-l106",
        f"DERIVATIVES_LIVE_RAW_DIR={tmp_path}/data/raw/bitget_derivatives/merged_oos_20261112",
        "TOP50_READINESS_REPORTS=./reports/top50_data_readiness/",
    )
    assert live.returncode == 0, live.stderr
    assert "live_execution_preparation.py" in live.stdout


@pytest.mark.parametrize("target", ["derivatives-live", "execute-plan-live", "execution-plan-live",
                                    "execute-plan", "execution-plan", "audit-live", "audit-symbols"])
def test_generic_operator_commands_use_the_configured_track(tmp_path: Path, target: str) -> None:
    result = _preview(tmp_path, target)
    assert result.returncode == 0, result.stderr
    assert "--spec PR2026-12-L106-PURELONG-SMOOTH-G125-M090" in result.stdout
    assert "ls45_live_g125" not in result.stdout and "ls45_g125_execution" not in result.stdout
    if target in {"derivatives-live", "execute-plan-live"}:
        assert "--require-prepared" in result.stdout
        assert "--allow-late-execution" not in result.stdout
        assert "--kill-switch data/l106_g125_execution.KILL" in result.stdout
    if target == "derivatives-live":
        assert "--track l106-purelong-g125-m090" in result.stdout
        assert "--required-leverage 4.0" in result.stdout
        assert result.stdout.index("live_execution_preparation.py") < result.stdout.index("execute_live_plan.py")


@pytest.mark.parametrize("target", ["derivatives-live", "execute-plan-live", "audit-symbols"])
def test_unknown_generic_track_fails_before_invoking_any_operator_command(
    tmp_path: Path, target: str,
) -> None:
    result = _preview(tmp_path, target, ATLAS20_TRACK_PROFILE="other")
    assert result.returncode
    assert "scripts/" not in result.stdout


def _preparation_tree(root: Path) -> dict[str, str]:
    """Use a real flock, real wrapper and make, but replace every job with a probe."""

    shutil.copy2(ROOT / "Makefile", root / "Makefile")
    (root / "ops").mkdir()
    shutil.copy2(ROOT / "ops/run_derivatives_prepare.sh", root / "ops")
    (root / "pyproject.toml").touch()
    (root / ".venv/bin").mkdir(parents=True)
    (root / ".venv/bin/python").symlink_to(sys.executable)
    (root / ".venv/.installed").touch()
    scripts = root / "scripts"
    scripts.mkdir()
    probe = scripts / "probe.py"
    probe.write_text(
        """import fcntl, os, pathlib, sys
name = pathlib.Path(sys.argv[0]).name
with open('calls', 'a') as log:
    print(name, *sys.argv[1:], file=log)
lock = pathlib.Path(os.environ['PROBE_LOCK'])
with lock.open('a') as handle:
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        assert name != 'execute_live_plan.py', 'execution inherited the prepare lock'
    else:
        assert name == 'execute_live_plan.py', f'{name} ran without lock'
if name == 'run_top50_readiness.py':
    assert '--no-lock' in sys.argv
if name == os.environ.get('FAIL_JOB'):
    sys.exit(7)
"""
    )
    for job in (
        "refresh_daily_data", "download_bitget_derivatives_data", "run_top50_readiness",
        "run_ls45_live_signal", "audit_data_chain", "audit_derivatives_data",
        "audit_market_cap_gaps", "audit_venue_symbols", "audit_contract_spec_snapshots",
        "audit_signal_equivalence", "live_execution_preparation", "export_dashboard_snapshot",
        "execute_live_plan", "notify_live_failure",
    ):
        (scripts / f"{job}.py").symlink_to(probe)
    lock = str(root / "operator's shared.lock")
    return {
        "PATH": os.defpath,
        "HOME": str(root),
        "ATLAS20_TRACK_PROFILE": "l106-purelong-g125-m090",
        "L106_SIGNAL_END_DATE": "2026-12-21",
        "ATLAS20_EXECUTION_LOCK_FILE": lock,
        "ATLAS20_PREPARE_LOCK_WAIT_SECONDS": "0",
        "PROBE_LOCK": lock,
    }


@pytest.mark.parametrize("target", ["prepare-live-l106", "derivatives-live-l106", "derivatives-live"])
def test_manual_prepare_lock_contention_blocks_before_any_job(tmp_path: Path, target: str) -> None:
    env = _preparation_tree(tmp_path)
    with Path(env["PROBE_LOCK"]).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        proc = subprocess.run(
            ["make", target, "L106_LOCK=stale.lock"], cwd=tmp_path, env=env,
            text=True, capture_output=True, timeout=10,
        )
    assert proc.returncode != 0
    assert "timed out waiting for execution lock" in proc.stderr, proc.stderr
    assert "Error 75" in proc.stderr
    assert not (tmp_path / "calls").exists()


@pytest.mark.parametrize("target", ["prepare-live-l106", "derivatives-live-l106", "derivatives-live"])
def test_manual_prepare_holds_lock_until_publication_only(tmp_path: Path, target: str) -> None:
    env = _preparation_tree(tmp_path)
    proc = subprocess.run(
        ["make", target], cwd=tmp_path, env=env, text=True, capture_output=True, timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    calls = (tmp_path / "calls").read_text().splitlines()
    assert calls[0].startswith("refresh_daily_data.py ")
    assert any(line.startswith("live_execution_preparation.py ") for line in calls)
    assert not any(line.startswith("notify_live_failure.py") for line in calls)
    assert calls[-1].startswith("execute_live_plan.py ") == (target != "prepare-live-l106")
    assert ("--allow-late-execution" in calls[-1]) == (target == "derivatives-live-l106")


def test_manual_prepare_failure_releases_lock_without_publication_or_notification(
    tmp_path: Path,
) -> None:
    env = _preparation_tree(tmp_path)
    env["FAIL_JOB"] = "audit_data_chain.py"
    proc = subprocess.run(
        ["make", "derivatives-live-l106"], cwd=tmp_path, env=env,
        text=True, capture_output=True, timeout=15,
    )
    assert proc.returncode != 0
    assert (tmp_path / "calls").read_text().splitlines()[-1].startswith("audit_data_chain.py ")
    with Path(env["PROBE_LOCK"]).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)


@pytest.mark.parametrize("target", ["prepare-live-l106", "top50-readiness"])
def test_prepare_with_unverified_inherited_lock_does_not_run_jobs(
    tmp_path: Path, target: str,
) -> None:
    env = _preparation_tree(tmp_path)
    env["ATLAS20_EXECUTION_LOCK_HELD"] = "1"
    proc = subprocess.run(
        ["make", target], cwd=tmp_path, env=env,
        text=True, capture_output=True, timeout=10,
    )
    assert proc.returncode != 0
    assert "cannot verify inherited preparation lock" in proc.stderr
    assert not (tmp_path / "calls").exists()


@pytest.mark.parametrize("shell", ["/bin/sh", "/bin/zsh"])
def test_scheduler_inherits_same_lock_through_real_make(tmp_path: Path, shell: str) -> None:
    if not Path(shell).exists():
        pytest.skip(f"{shell} unavailable")
    env = _preparation_tree(tmp_path)
    (tmp_path / "bitget.env").touch()
    (tmp_path / "telegram.env").touch()
    env.update(
        ATLAS20_CONFIG_DIR=str(tmp_path), ATLAS20_HOST_OS="Linux", ATLAS20_SKIP_SNAPSHOT_EXPORT="1",
    )
    proc = subprocess.run(
        [shell, "ops/run_derivatives_prepare.sh"], cwd=tmp_path, env=env,
        text=True, capture_output=True, timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    calls = (tmp_path / "calls").read_text().splitlines()
    assert calls[0].startswith("refresh_daily_data.py ")
    assert calls[-2].startswith("live_execution_preparation.py ")
    assert calls[-1].startswith("export_dashboard_snapshot.py ")


def test_manual_prepare_retries_contended_default_lock_before_refresh(tmp_path: Path) -> None:
    env = _preparation_tree(tmp_path)
    del env["ATLAS20_EXECUTION_LOCK_FILE"]
    lock_path = tmp_path / "data/derivatives_execution.lock"
    lock_path.parent.mkdir()
    env.update(PROBE_LOCK=str(lock_path), ATLAS20_PREPARE_LOCK_WAIT_SECONDS="5")
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with subprocess.Popen(
            ["make", "prepare-live-l106"], cwd=tmp_path, env=env,
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) as proc:
            try:
                with pytest.raises(subprocess.TimeoutExpired):
                    proc.wait(timeout=0.4)
                assert not (tmp_path / "calls").exists()
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
            _, stderr = proc.communicate(timeout=15)
    assert proc.returncode == 0, stderr
    assert "live_execution_preparation.py" in (tmp_path / "calls").read_text()


@pytest.mark.parametrize("flags", ["-n", "-sn", "--dry-run"])
def test_manual_preview_does_not_touch_lock_or_start_jobs(tmp_path: Path, flags: str) -> None:
    env = _preparation_tree(tmp_path)
    proc = subprocess.run(
        ["make", flags, "derivatives-live-l106"], cwd=tmp_path, env=env,
        text=True, capture_output=True, timeout=10,
    )
    assert proc.returncode == 0, proc.stderr
    assert "scripts/refresh_daily_data.py" in proc.stdout
    assert "scripts/live_execution_preparation.py" in proc.stdout
    assert "scripts/execute_live_plan.py" in proc.stdout
    assert not Path(env["PROBE_LOCK"]).exists()
    assert not (tmp_path / "calls").exists()


def test_manual_prepare_uses_selected_python_and_make(tmp_path: Path) -> None:
    env = _preparation_tree(tmp_path)
    (tmp_path / ".venv/bin/python").unlink()
    runner = tmp_path / "make-probe"
    runner.write_text('#!/bin/sh\necho "$@" >> make-calls\nexec make "$@"\n')
    runner.chmod(0o755)
    proc = subprocess.run(
        ["make", "prepare-live-l106", f"PYTHON={sys.executable}", f"MAKE={runner}"],
        cwd=tmp_path, env=env, text=True, capture_output=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert "prepare-live-l106" in (tmp_path / "make-calls").read_text().splitlines()[0]
    assert "live_execution_preparation.py" in (tmp_path / "calls").read_text()
