"""The macOS launchd jobs must prepare, trade and check *after* the close.

launchd reads ``StartCalendarInterval`` in the host's local time zone, not
UTC. The checked-in plists target this workstation (Asia/Shanghai, UTC+8):
08:18 Beijing = 00:18 UTC pre-fill preparation (no orders), a single 09:05
Beijing = 01:05 UTC execution attempt, and a 19:00 Beijing = 11:00 UTC
read-only health monitor. Getting this conversion wrong would silently trade a
day early, so the schedule and ``RunAtLoad=false`` safety contracts are pinned
here alongside ``make install-launchd`` / ``make status-launchd``.
"""

from __future__ import annotations

from datetime import datetime, timezone
import os
import plistlib
from pathlib import Path
import shutil
import stat
import subprocess
import sys
from zoneinfo import ZoneInfo

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PREPARE_PLIST = PROJECT_ROOT / "ops" / "com.atlas20.derivatives-prepare.plist"
EXECUTE_PLIST = PROJECT_ROOT / "ops" / "com.atlas20.derivatives-execute.plist"
MONITOR_PLIST = PROJECT_ROOT / "ops" / "com.atlas20.live-monitor.plist"
# The zone of the machine the checked-in plists are installed on.
PLIST_LOCAL_ZONE = ZoneInfo("Asia/Shanghai")


def _scheduled_utc_times(plist_path: Path) -> list[tuple[int, int]]:
    payload = plistlib.loads(plist_path.read_bytes())
    raw = payload["StartCalendarInterval"]
    entries = raw if isinstance(raw, list) else [raw]
    times = []
    for entry in entries:
        local = datetime(
            2026, 1, 15, entry["Hour"], entry["Minute"], tzinfo=PLIST_LOCAL_ZONE
        )
        utc = local.astimezone(timezone.utc)
        times.append((utc.hour, utc.minute))
    return times


def _scheduled_utc_time(plist_path: Path) -> tuple[int, int]:
    times = _scheduled_utc_times(plist_path)
    assert len(times) == 1
    return times[0]


def test_derivatives_job_fires_at_documented_utc_time():
    assert _scheduled_utc_times(EXECUTE_PLIST)[0] == (1, 5)


def test_monitor_fires_after_the_daily_rebalance():
    execute = max(_scheduled_utc_times(EXECUTE_PLIST))
    monitor = _scheduled_utc_time(MONITOR_PLIST)
    assert monitor == (11, 0)
    assert monitor > execute, "the read-only check must see a finished rebalance"


def test_derivatives_job_has_one_execution_attempt_per_day() -> None:
    assert _scheduled_utc_times(EXECUTE_PLIST) == [(1, 5)]


def test_prepare_wrapper_delegates_only_preparation_to_make() -> None:
    script = (PROJECT_ROOT / "ops" / "run_derivatives_prepare.sh").read_text()
    makefile = (PROJECT_ROOT / "Makefile").read_text()
    chain = makefile.split("\nprepare-live-ls104:", 1)[1].split("\n\n", 1)[0]
    commands = [
        "scripts/refresh_daily_data.py",
        "$(MAKE) derivatives-live-data",
        "$(MAKE) top50-readiness",
        "$(MAKE) derivatives-ls104-signal",
        "$(MAKE) audit-data-chain",
        "$(MAKE) audit-data-ls104",
        "$(MAKE) audit-symbols-ls104",
        "$(MAKE) audit-contract-specs-ls104",
        "$(MAKE) audit-signal-ls104",
        "$(MAKE) publish-live-preparation-ls104",
    ]
    positions = [chain.index(command) for command in commands]
    assert positions == sorted(positions)
    assert "execute-live-plan-ls104" not in chain
    assert '/usr/bin/make "$PREPARE_TARGET"' in script
    assert "execute_live_plan.py" not in script


def test_execution_wrapper_requires_the_preparation_receipt() -> None:
    script = (PROJECT_ROOT / "ops" / "run_derivatives_daily.sh").read_text()
    makefile = (PROJECT_ROOT / "Makefile").read_text()
    execute = makefile.split("\nexecute-live-plan-ls104:", 1)[1].split("\n\n", 1)[0]
    assert "--require-prepared" in execute
    assert "--prepared-receipt $(LS104_PREPARED)" in execute
    assert '/usr/bin/make "$LIVE_TARGET"' in script
    assert "derivatives-live-ls104:" not in makefile.split("prepare-live-ls104:", 1)[0].split("execute-live-plan-ls104:", 1)[1]
    prepare = PROJECT_ROOT / "ops" / "com.atlas20.derivatives-prepare.plist"
    assert _scheduled_utc_times(prepare) == [(0, 18)]


def test_live_chain_alias_preserves_manual_prepare_then_execute_order() -> None:
    makefile = (PROJECT_ROOT / "Makefile").read_text()
    chain = makefile.split("\nderivatives-live-ls104:", 1)[1].split("\n\n", 1)[0]
    assert chain.index("prepare-live-ls104") < chain.index("execute-live-plan-ls104")
    assert "scripts/refresh_daily_data.py" not in chain
    assert "audit-signal-ls104" not in chain


def test_monitor_is_the_only_post_execution_node() -> None:
    monitor = PROJECT_ROOT / "ops" / "com.atlas20.live-monitor.plist"
    assert _scheduled_utc_times(monitor) == [(11, 0)]
    script = (PROJECT_ROOT / "ops" / "run_live_monitor.sh").read_text(encoding="utf-8")
    assert "scripts/monitor_live_track.py" in script
    assert "scripts/execute_live_plan.py" not in script
    assert "refresh_daily_data.py" not in script


def _wrapper_project_root(wrapper_path: Path) -> str:
    """The deployed path the wrapper itself declares, e.g. /Users/ww/Project/Atlas20.

    The plists hard-code the path of the machine they are installed on, so a
    test running in a CI checkout (a different absolute path) must compare
    against what the checked-in wrapper declares, not against its own
    checkout root.
    """
    script = wrapper_path.read_text(encoding="utf-8")
    prefix = 'PROJECT_ROOT="'
    for line in script.splitlines():
        if line.startswith(prefix) and line.endswith('"'):
            return line[len(prefix) : -1]
    raise AssertionError(f"{wrapper_path.name} does not declare PROJECT_ROOT")


def _assert_launchd_contract(
    plist_path: Path, wrapper_path: Path, log_name: str, *, run_at_load: bool
) -> None:
    payload = plistlib.loads(plist_path.read_bytes())
    project_root = _wrapper_project_root(wrapper_path)
    assert payload["ProgramArguments"] == [
        "/bin/zsh",
        f"{project_root}/ops/{wrapper_path.name}",
    ]
    assert payload["WorkingDirectory"] == project_root
    assert Path(payload["ProgramArguments"][1]).name == wrapper_path.name
    assert payload["RunAtLoad"] is run_at_load
    assert payload["ThrottleInterval"] == 300
    assert payload["StandardOutPath"].startswith("/")
    assert payload["StandardOutPath"].endswith(f"Library/Logs/{log_name}")
    assert payload["StandardErrorPath"] == payload["StandardOutPath"]


def test_prepare_plist_runs_the_wrapper_outside_shell_rc_files():
    _assert_launchd_contract(
        PREPARE_PLIST,
        PROJECT_ROOT / "ops" / "run_derivatives_prepare.sh",
        "atlas20-derivatives-prepare.log",
        run_at_load=False,
    )


def test_execute_plist_runs_the_wrapper_outside_shell_rc_files():
    _assert_launchd_contract(
        EXECUTE_PLIST,
        PROJECT_ROOT / "ops" / "run_derivatives_daily.sh",
        "atlas20-derivatives-execute.log",
        run_at_load=False,
    )


def test_monitor_plist_runs_the_wrapper_outside_shell_rc_files():
    _assert_launchd_contract(
        MONITOR_PLIST,
        PROJECT_ROOT / "ops" / "run_live_monitor.sh",
        "atlas20-live-monitor.log",
        run_at_load=False,
    )


def test_monitor_wrapper_is_read_only_and_notify_only():
    script = (PROJECT_ROOT / "ops" / "run_live_monitor.sh").read_text(encoding="utf-8")
    assert "bitget.env" in script
    assert "telegram.env" in script
    assert "scripts/monitor_live_track.py" in script
    assert "--notify" in script
    # The monitor must never place orders or run the trading chain.
    assert "execute-plan-live" not in script
    assert "place-order" not in script
    assert "ATLAS20_BITGET_API_KEY=" not in script
    assert "ATLAS20_TELEGRAM_BOT_TOKEN=" not in script


def test_monitor_wrapper_follows_the_persisted_track_profile():
    script = (PROJECT_ROOT / "ops" / "run_live_monitor.sh").read_text(encoding="utf-8")

    assert 'TRACK_ENV="$PROJECT_ROOT/config/track.env"' in script
    assert 'TRACK_ENV="$CONFIG_DIR/track.env"' not in script
    assert "l106-purelong-g125-m090" in script
    assert "reports/l106_live_g125/oos_targets.csv" in script
    assert "data/l106_g125_execution_state.json" in script
    assert "ls104-g175-m090" in script
    assert "reports/ls45_live_g175/oos_targets.csv" in script
    assert "data/ls45_g175_execution_state.json" in script
    assert "prior_track_order_registry.json" in script
    assert "--prior-track-registry" in script


KEEP_AWAKE_PLIST = PROJECT_ROOT / "ops" / "com.atlas20.keep-awake.plist"


def test_keep_awake_agent_is_a_login_persistent_system_sleep_guard():
    payload = plistlib.loads(KEEP_AWAKE_PLIST.read_bytes())

    assert payload["Label"] == "com.atlas20.keep-awake"
    assert payload["ProgramArguments"] == ["/usr/bin/caffeinate", "-dimsu"]
    assert payload["RunAtLoad"] is True
    assert payload["KeepAlive"] is True
    assert payload["ThrottleInterval"] == 30
    assert payload["StandardOutPath"] == payload["StandardErrorPath"]
    assert payload["StandardOutPath"].endswith("Library/Logs/atlas20-keep-awake.log")


def test_persisted_track_profile_is_versioned_inside_the_project() -> None:
    profile_file = PROJECT_ROOT / "config" / "track.env"

    assert profile_file.is_file()
    profile_lines = [
        line.strip()
        for line in profile_file.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert profile_lines == ["ATLAS20_TRACK_PROFILE=l106-purelong-g125-m090"]
    for wrapper in (
        "run_derivatives_prepare.sh",
        "run_derivatives_daily.sh",
        "run_live_monitor.sh",
    ):
        script = (PROJECT_ROOT / "ops" / wrapper).read_text(encoding="utf-8")
        assert 'TRACK_ENV="$PROJECT_ROOT/config/track.env"' in script
        assert 'TRACK_ENV="$CONFIG_DIR/track.env"' not in script


def test_ls104_maintenance_targets_are_profile_bound() -> None:
    expected = {
        "protect-live-ls104": "--protect-only",
        "reconcile-live-ls104": "--reconcile-only",
    }

    for target, mode in expected.items():
        command = subprocess.check_output(
            ["make", "-n", target],
            cwd=PROJECT_ROOT,
            text=True,
        )
        assert "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090" in command
        assert "data/ls45_g175_execution_state.json" in command
        assert "reports/ls45_live_g175_live/journal.csv" in command
        assert mode in command


def test_wrappers_fail_closed_without_a_track_profile(tmp_path: Path) -> None:
    project = tmp_path / "project"
    config = tmp_path / "credentials"
    project.mkdir()
    config.mkdir()
    (config / "bitget.env").write_text("", encoding="utf-8")
    (config / "telegram.env").write_text("", encoding="utf-8")
    env = {
        **os.environ,
        "ATLAS20_PROJECT_ROOT": str(project),
        "ATLAS20_CONFIG_DIR": str(config),
    }
    env.pop("ATLAS20_TRACK_PROFILE", None)
    shells = [shutil.which("sh") or "/bin/sh"]
    zsh = shutil.which("zsh")
    if zsh is not None:
        shells.append(zsh)

    wrapper_shells = {
        "run_derivatives_prepare.sh": shells,
        "run_derivatives_daily.sh": shells,
        # Keep the POSIX path covered even on macOS, where zsh exists. This
        # catches shell builtins that work in launchd but not under CI's sh.
        "run_live_monitor.sh": shells,
    }
    for wrapper, selected_shells in wrapper_shells.items():
        for shell in selected_shells:
            result = subprocess.run(
                [shell, str(PROJECT_ROOT / "ops" / wrapper)],
                cwd=PROJECT_ROOT,
                env=env,
                check=False,
                capture_output=True,
                text=True,
            )
            assert result.returncode == 1, (
                f"{wrapper} under {Path(shell).name} must refuse to run without a profile: "
                f"stdout={result.stdout!r} stderr={result.stderr!r}"
            )
            assert "missing ATLAS20_TRACK_PROFILE" in result.stderr


def test_manual_full_chain_invokes_sequential_submakes() -> None:
    makefile = (PROJECT_ROOT / "Makefile").read_text()
    chain = makefile.split("\nderivatives-live-ls104:", 1)[1].split("\n\n", 1)[0]
    assert "$(MAKE) prepare-live-ls104" in chain
    assert "$(MAKE) execute-live-plan-ls104" in chain


def test_manual_wrapper_forwards_make_arguments() -> None:
    script = (PROJECT_ROOT / "ops" / "run_derivatives_daily.sh").read_text()
    assert '/usr/bin/make "$LIVE_TARGET" "$@"' in script
    assert "scripts/notify_live_failure.py" in script
    assert 'exit "$daily_rc"' in script


def test_prepare_wrapper_forwards_make_arguments_and_notifies_on_failure(
    tmp_path: Path,
) -> None:
    from scripts.notify_live_failure import format_stage_failure_message

    script = (PROJECT_ROOT / "ops" / "run_derivatives_prepare.sh").read_text()
    assert '/usr/bin/make "$PREPARE_TARGET" "$@"' in script
    assert "scripts/notify_live_failure.py" in script
    assert 'exit "$prepare_rc"' in script
    # In zsh, `status` is a read-only alias for `$?`; assigning it crashes launchd.
    assert "status=$?" not in script

    message = format_stage_failure_message(
        stage="08:18 盘前准备",
        profile="ls104-g175-m090",
        exit_code=3,
        now=datetime(2026, 12, 10, 0, 25, tzinfo=timezone.utc),
        log_hint="~/Library/Logs/atlas20-derivatives-prepare.log",
    )
    assert "08:18 盘前准备失败" in message
    assert "LS104-G175-M090" in message
    assert "退出码：3" in message

    # Execute the wrapper under both sh and zsh (launchd uses zsh, systemd uses sh)
    # against tiny temporary Makefiles to verify both exit 0 and failure exit codes
    # without touching the live data tree.
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / "bitget.env").write_text("", encoding="utf-8")
    (cfg / "telegram.env").write_text("", encoding="utf-8")
    ok_mk = tmp_path / "ok.mk"
    ok_mk.write_text("prepare-live-ls104:\n\t@true\n", encoding="utf-8")
    fail_mk = tmp_path / "fail.mk"
    fail_mk.write_text("prepare-live-ls104:\n\t@exit 3\n", encoding="utf-8")
    shells = [shutil.which("sh") or "/bin/sh"]
    zsh = shutil.which("zsh")
    if zsh is not None:
        shells.append(zsh)
    env = {
        **os.environ,
        "ATLAS20_CONFIG_DIR": str(cfg),
        "ATLAS20_TRACK_PROFILE": "ls104-g175-m090",
        "ATLAS20_EXECUTION_LOCK_FILE": str(tmp_path / "exec.lock"),
    }
    for shell in shells:
        ok = subprocess.run(
            [
                shell,
                str(PROJECT_ROOT / "ops" / "run_derivatives_prepare.sh"),
                "-f",
                str(ok_mk),
            ],
            cwd=PROJECT_ROOT,
            env=env,
            check=False,
            capture_output=True,
            text=True,
        )
        assert ok.returncode == 0, (
            f"{Path(shell).name} stub ok failed: stdout={ok.stdout!r} stderr={ok.stderr!r}"
        )
        assert "read-only variable" not in ok.stderr

        fail = subprocess.run(
            [
                shell,
                str(PROJECT_ROOT / "ops" / "run_derivatives_prepare.sh"),
                "-f",
                str(fail_mk),
            ],
            cwd=PROJECT_ROOT,
            env=env,
            check=False,
            capture_output=True,
            text=True,
        )
        assert fail.returncode == 2, (
            f"{Path(shell).name} expected make exit 2, got {fail.returncode}: "
            f"stdout={fail.stdout!r} stderr={fail.stderr!r}"
        )
        assert "08:18 盘前准备失败" in fail.stdout
        assert "read-only variable" not in fail.stderr


def test_manual_catchup_isolates_execute_args_from_top50_readiness() -> None:
    output = subprocess.check_output(
        ["make", "-n", "derivatives-live-ls104", "ARGS=--allow-late-execution"],
        cwd=PROJECT_ROOT,
        text=True,
    )
    readiness_block = output.split("scripts/run_top50_readiness.py", 1)[1].split(
        "scripts/run_ls45_live_signal.py", 1
    )[0]
    execute_block = output.split("scripts/execute_live_plan.py", 1)[1]
    assert "--allow-late-execution" not in readiness_block
    assert "--allow-late-execution" in execute_block
    assert "--lock-wait-seconds" in execute_block
    assert "--wait-for-live-funding-seconds" in output
    assert "--execution-utc 01:05" in output
    assert "--max-attempts" in output


def test_bare_manual_catchup_defaults_allow_late_execution() -> None:
    output = subprocess.check_output(
        ["make", "-n", "derivatives-live-ls104"],
        cwd=PROJECT_ROOT,
        text=True,
    )
    readiness_block = output.split("scripts/run_top50_readiness.py", 1)[1].split(
        "scripts/run_ls45_live_signal.py", 1
    )[0]
    execute_block = output.split("scripts/execute_live_plan.py", 1)[1]
    assert "--allow-late-execution" not in readiness_block
    assert "--allow-late-execution" in execute_block
    assert "--max-panel-lag-days 0" in output


def test_all_ops_scripts_are_executable_and_clean_under_sh_and_zsh() -> None:
    scripts = (
        "run_derivatives_prepare.sh",
        "run_derivatives_daily.sh",
        "run_live_monitor.sh",
        "protect_live_logs.sh",
    )
    shells = [shutil.which("sh") or "/bin/sh"]
    zsh = shutil.which("zsh")
    if zsh is not None:
        shells.append(zsh)
    for name in scripts:
        path = PROJECT_ROOT / "ops" / name
        assert path.is_file()
        assert os.access(path, os.X_OK), f"{name} must have chmod +x"
        text = path.read_text(encoding="utf-8")
        assert "status=$?" not in text
        for shell in shells:
            proc = subprocess.run(
                [shell, "-n", str(path)],
                check=False,
                capture_output=True,
                text=True,
            )
            assert proc.returncode == 0, (
                f"{name} failed syntax check under {Path(shell).name}: {proc.stderr}"
            )


def test_monitor_wrapper_enforces_tz_preserves_silence_when_healthy_and_alerts_on_crash(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    (project / "config").mkdir(parents=True)
    (project / "scripts").mkdir(parents=True)
    (project / "config" / "track.env").write_text(
        "ATLAS20_TRACK_PROFILE=ls104-g175-m090\n",
        encoding="utf-8",
    )
    stub_monitor = project / "scripts" / "monitor_live_track.py"
    stub_monitor.write_text(
        "import os, pathlib, sys\n"
        "mode = os.environ.get('STUB_MONITOR_MODE', 'healthy')\n"
        "args = sys.argv[1:]\n"
        "out = pathlib.Path(args[args.index('--out') + 1])\n"
        "if mode == 'healthy':\n"
        "    out.parent.mkdir(parents=True, exist_ok=True)\n"
        "    tmp = out.with_suffix('.tmp')\n"
        "    tmp.write_text('{\"issues\": []}', encoding='utf-8')\n"
        "    tmp.replace(out)\n"
        "    raise SystemExit(0)\n"
        "if mode == 'unhealthy_handled':\n"
        "    out.parent.mkdir(parents=True, exist_ok=True)\n"
        "    tmp = out.with_suffix('.tmp')\n"
        "    tmp.write_text('{\"issues\": [\"drift\"]}', encoding='utf-8')\n"
        "    tmp.replace(out)\n"
        "    raise SystemExit(1)\n"
        "if mode == 'import_crash':\n"
        "    raise SystemExit(1)\n"
        "raise SystemExit(2)\n",
        encoding="utf-8",
    )

    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / "bitget.env").write_text("", encoding="utf-8")
    (cfg / "telegram.env").write_text("", encoding="utf-8")

    python_bin = str(Path(sys.executable))
    base_env = {
        **os.environ,
        "ATLAS20_PROJECT_ROOT": str(project),
        "ATLAS20_CONFIG_DIR": str(cfg),
        "ATLAS20_MONITOR_PYTHON": python_bin,
    }
    base_env.pop("ATLAS20_TRACK_PROFILE", None)

    shells = [shutil.which("sh") or "/bin/sh"]
    zsh = shutil.which("zsh")
    if zsh is not None:
        shells.append(zsh)

    wrapper = PROJECT_ROOT / "ops" / "run_live_monitor.sh"
    for shell in shells:
        # 1. Healthy: exit 0, silence = healthy (no wrapper failure alert).
        healthy = subprocess.run(
            [shell, str(wrapper)],
            cwd=PROJECT_ROOT,
            env={**base_env, "STUB_MONITOR_MODE": "healthy"},
            check=False,
            capture_output=True,
            text=True,
        )
        assert healthy.returncode == 0, healthy.stderr
        assert "19:00 只读巡检失败" not in healthy.stdout

        # 2. Normal unhealthy detection (fresh health.json written + monitor notified):
        #    exits 1 without emitting a duplicate wrapper failure alert.
        handled = subprocess.run(
            [shell, str(wrapper)],
            cwd=PROJECT_ROOT,
            env={**base_env, "STUB_MONITOR_MODE": "unhealthy_handled"},
            check=False,
            capture_output=True,
            text=True,
        )
        assert handled.returncode == 1
        assert "19:00 只读巡检失败" not in handled.stdout

        # 3. Unexpected Python/import crash (exit 1 without fresh health.json):
        #    must NOT fail silently; wrapper emits stage failure alert!
        crash = subprocess.run(
            [shell, str(wrapper)],
            cwd=PROJECT_ROOT,
            env={**base_env, "STUB_MONITOR_MODE": "import_crash"},
            check=False,
            capture_output=True,
            text=True,
        )
        assert crash.returncode == 1
        assert "19:00 只读巡检失败" in crash.stdout

        # 4. Missing/broken .venv python: fails closed with exit 127 + alert.
        missing_venv = subprocess.run(
            [shell, str(wrapper)],
            cwd=PROJECT_ROOT,
            env={**base_env, "ATLAS20_MONITOR_PYTHON": str(tmp_path / "no_venv_python")},
            check=False,
            capture_output=True,
            text=True,
        )
        assert missing_venv.returncode == 127
        assert "19:00 只读巡检失败" in missing_venv.stdout

        # 5. Timezone mismatch on macOS: fails closed with exit 1 + alert.
        tz_bad = subprocess.run(
            [shell, str(wrapper)],
            cwd=PROJECT_ROOT,
            env={
                **base_env,
                "TZ": "UTC",
                "ATLAS20_ENFORCE_SHANGHAI_TZ": "1",
            },
            check=False,
            capture_output=True,
            text=True,
        )
        assert tz_bad.returncode == 1
        assert "expected +0800" in tz_bad.stderr
        assert "19:00 只读巡检失败" in tz_bad.stdout


@pytest.mark.skipif(sys.platform != "darwin", reason="plutil and launchd targets are macOS-only")
def test_makefile_install_and_status_launchd_sync_validate_and_guard_run_at_load(
    tmp_path: Path,
) -> None:
    agents_dir = tmp_path / "LaunchAgents"
    state_dir = tmp_path / "loaded"
    state_dir.mkdir()
    calls_log = tmp_path / "launchctl_calls.log"
    fake_launchctl = tmp_path / "fake_launchctl.sh"
    fake_launchctl.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        f"STATE_DIR={str(state_dir)!r}\n"
        f"LOG={str(calls_log)!r}\n"
        'printf "%s\\n" "$*" >> "$LOG"\n'
        'cmd="$1"\n'
        'case "$cmd" in\n'
        "  bootout)\n"
        '    label="${2##*/}"\n'
        '    rm -f "$STATE_DIR/$label"\n'
        "    exit 0\n"
        "    ;;\n"
        "  bootstrap)\n"
        '    plist="$3"\n'
        '    base="$(basename "$plist")"\n'
        '    label="${base%.plist}"\n'
        '    : > "$STATE_DIR/$label"\n'
        "    exit 0\n"
        "    ;;\n"
        "  print)\n"
        '    label="${2##*/}"\n'
        '    if [ -f "$STATE_DIR/$label" ]; then\n'
        '      printf "\\tstate = not running\\n\\truns = 1\\n\\tlast exit code = 0\\n"\n'
        "      exit 0\n"
        "    fi\n"
        "    exit 113\n"
        "    ;;\n"
        "  *) exit 2 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    fake_launchctl.chmod(0o755)

    install = subprocess.run(
        [
            "make",
            "install-launchd",
            f"LAUNCHCTL={fake_launchctl}",
            "LAUNCHD_DOMAIN=gui/501",
            f"LAUNCHD_AGENTS_DIR={agents_dir}",
            "LAUNCHD_PROTECT_LOGS=0",
        ],
        cwd=PROJECT_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert install.returncode == 0, install.stderr

    checked_in = sorted((PROJECT_ROOT / "ops").glob("com.atlas20.*.plist"))
    assert len(checked_in) == 5
    for src in checked_in:
        dst = agents_dir / src.name
        assert dst.is_file()
        assert dst.read_bytes() == src.read_bytes()
        assert stat.S_IMODE(dst.stat().st_mode) == 0o644

    status_ok = subprocess.run(
        [
            "make",
            "status-launchd",
            f"LAUNCHCTL={fake_launchctl}",
            "LAUNCHD_DOMAIN=gui/501",
            f"LAUNCHD_AGENTS_DIR={agents_dir}",
        ],
        cwd=PROJECT_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert status_ok.returncode == 0, status_ok.stderr

    # Drift detection: mutating an installed plist makes status-launchd fail closed.
    drifted = agents_dir / "com.atlas20.derivatives-prepare.plist"
    drifted.write_text(
        drifted.read_text(encoding="utf-8").replace("<integer>18</integer>", "<integer>5</integer>"),
        encoding="utf-8",
    )
    status_drift = subprocess.run(
        [
            "make",
            "status-launchd",
            f"LAUNCHCTL={fake_launchctl}",
            "LAUNCHD_DOMAIN=gui/501",
            f"LAUNCHD_AGENTS_DIR={agents_dir}",
        ],
        cwd=PROJECT_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert status_drift.returncode != 0
    assert "[DRIFT]" in status_drift.stderr

    # RunAtLoad safety gate: refusing to bootstrap if any scheduled job sets RunAtLoad=true.
    bad_plist = tmp_path / "com.atlas20.derivatives-execute.plist"
    bad_payload = plistlib.loads(EXECUTE_PLIST.read_bytes())
    bad_payload["RunAtLoad"] = True
    bad_plist.write_bytes(plistlib.dumps(bad_payload))
    guarded_dir = tmp_path / "GuardedAgents"
    bad_install = subprocess.run(
        [
            "make",
            "install-launchd",
            f"LAUNCHCTL={fake_launchctl}",
            "LAUNCHD_DOMAIN=gui/501",
            f"LAUNCHD_AGENTS_DIR={guarded_dir}",
            f"LAUNCHD_PLISTS={bad_plist}",
            "LAUNCHD_PROTECT_LOGS=0",
        ],
        cwd=PROJECT_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert bad_install.returncode != 0
    assert "RunAtLoad must be false" in bad_install.stderr
    assert not guarded_dir.exists()
