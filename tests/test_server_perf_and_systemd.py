"""Verification suite for Linux cloud server readiness, systemd timers, and 08:18 pipeline performance."""

from __future__ import annotations

import configparser
from datetime import datetime, time as dt_time, timezone
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import time

import pandas as pd

from atlas20.data.fast_panel_cache import (
    clear_memory_panel_cache,
    compute_panel_identity,
    fast_panel_last_day,
    read_panel_cached,
)
from scripts import audit_market_cap_gaps
from scripts.resolve_signal_end_date import (
    _panel_last_day_utc,
    resolve_signal_end_date,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
OPS_DIR = PROJECT_ROOT / "ops"
SYSTEMD_DIR = OPS_DIR / "systemd"


def _available_shells() -> list[str]:
    shells = [shutil.which("sh") or "/bin/sh"]
    zsh = shutil.which("zsh")
    if zsh is not None:
        shells.append(zsh)
    return shells


def _parse_systemd_unit(path: Path) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.optionxform = str  # type: ignore[assignment]
    parser.read_string(path.read_text(encoding="utf-8"))
    return parser


def _pandas_reference_signal_end_date(
    *,
    panel: Path,
    raw_dir: Path,
    execution_utc: dt_time = dt_time(1, 5),
    now: datetime | None = None,
) -> pd.Timestamp:
    """Original full-read pandas implementation to prove 0-diff parity."""

    frame = pd.read_csv(panel, usecols=["date"])
    if frame.empty:
        raise ValueError(f"panel has no rows: {panel}")
    values = pd.to_datetime(frame["date"], utc=True, errors="coerce").dropna()
    if values.empty:
        raise ValueError(f"panel has no valid dates: {panel}")
    panel_last = pd.Timestamp(values.max()).normalize()

    candle_dir = Path(raw_dir) / "candles"
    last_mark: pd.Timestamp | None = None
    for mark_path in sorted(candle_dir.glob("*_mark.csv")):
        try:
            mframe = pd.read_csv(mark_path, usecols=["open_time"])
        except (OSError, ValueError, pd.errors.ParserError, pd.errors.EmptyDataError):
            continue
        if mframe.empty:
            continue
        mvals = pd.to_datetime(
            mframe["open_time"], utc=True, format="mixed", errors="coerce"
        ).dropna()
        if mvals.empty:
            continue
        cand = pd.Timestamp(mvals.max())
        if last_mark is None or cand > last_mark:
            last_mark = cand
    if last_mark is None:
        raise ValueError(f"no mark candles under {candle_dir}")

    moment = pd.Timestamp(now or datetime.now(timezone.utc))
    moment = moment.tz_localize("UTC") if moment.tzinfo is None else moment.tz_convert("UTC")
    last_completed = moment.normalize() - pd.Timedelta(days=1)
    if panel_last >= last_completed and last_mark >= last_completed:
        return panel_last
    required_clock = datetime.combine(last_mark.date(), execution_utc, tzinfo=timezone.utc)
    if last_mark >= pd.Timestamp(required_clock):
        mark_signal_day = pd.Timestamp(last_mark.date(), tz="UTC") - pd.Timedelta(days=1)
    else:
        mark_signal_day = pd.Timestamp(last_mark.date(), tz="UTC") - pd.Timedelta(days=2)
    return min(panel_last, mark_signal_day)


def test_relocated_ops_wrappers_auto_detect_project_root_and_support_linux_utc_and_shanghai(
    tmp_path: Path,
) -> None:
    """Relocated copies of ops/run_*.sh must resolve PROJECT_ROOT from $0 without ATLAS20_PROJECT_ROOT."""

    relocated = tmp_path / "srv" / "atlas20-cloud"
    (relocated / "ops").mkdir(parents=True)
    (relocated / "config").mkdir(parents=True)
    (relocated / "scripts").mkdir(parents=True)

    for script_name in (
        "run_derivatives_prepare.sh",
        "run_derivatives_daily.sh",
        "run_live_monitor.sh",
        "run_dashboard_server.sh",
    ):
        src = OPS_DIR / script_name
        dst = relocated / "ops" / script_name
        shutil.copy2(src, dst)
        dst.chmod(0o755)

    shutil.copy2(
        PROJECT_ROOT / "scripts" / "notify_live_failure.py",
        relocated / "scripts" / "notify_live_failure.py",
    )
    (relocated / "config" / "track.env").write_text(
        "ATLAS20_TRACK_PROFILE=l106-purelong-g125-m090\n",
        encoding="utf-8",
    )
    (relocated / "Makefile").write_text(
        "prepare-live-l106:\n"
        '\t@printf "PREPARE_PWD=%s\\n" "$$PWD"\n'
        "execute-live-plan-l106:\n"
        '\t@printf "EXECUTE_PWD=%s\\n" "$$PWD"\n',
        encoding="utf-8",
    )
    (relocated / "scripts" / "monitor_live_track.py").write_text(
        "import os, pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "out = pathlib.Path(args[args.index('--out') + 1])\n"
        "out.parent.mkdir(parents=True, exist_ok=True)\n"
        "out.write_text('{\"issues\": []}', encoding='utf-8')\n"
        "print('MONITOR_PWD=' + os.getcwd())\n",
        encoding="utf-8",
    )

    cfg = tmp_path / "etc_atlas20"
    cfg.mkdir()
    (cfg / "bitget.env").write_text("", encoding="utf-8")
    (cfg / "telegram.env").write_text("", encoding="utf-8")

    base_env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in {
            "ATLAS20_PROJECT_ROOT",
            "ATLAS20_TRACK_PROFILE",
            "ATLAS20_ENFORCE_SHANGHAI_TZ",
        }
    }
    base_env.update(
        {
            "ATLAS20_CONFIG_DIR": str(cfg),
            "ATLAS20_MONITOR_PYTHON": sys.executable,
            "ATLAS20_PYTHON_BIN": sys.executable,
            "ATLAS20_EXECUTION_LOCK_FILE": str(tmp_path / "relocated.lock"),
        }
    )

    resolved_relocated = str(relocated.resolve())
    for shell in _available_shells():
        for tz_name in ("UTC", "Asia/Shanghai"):
            linux_env = {
                **base_env,
                "ATLAS20_HOST_OS": "Linux",
                "TZ": tz_name,
            }
            prep = subprocess.run(
                [shell, str(relocated / "ops" / "run_derivatives_prepare.sh")],
                cwd=tmp_path,
                env=linux_env,
                check=False,
                capture_output=True,
                text=True,
            )
            assert prep.returncode == 0, f"{shell} TZ={tz_name}: {prep.stderr}"
            assert f"PREPARE_PWD={resolved_relocated}" in prep.stdout

            exe = subprocess.run(
                [shell, str(relocated / "ops" / "run_derivatives_daily.sh")],
                cwd=tmp_path,
                env=linux_env,
                check=False,
                capture_output=True,
                text=True,
            )
            assert exe.returncode == 0, f"{shell} TZ={tz_name}: {exe.stderr}"
            assert f"EXECUTE_PWD={resolved_relocated}" in exe.stdout

            mon = subprocess.run(
                [shell, str(relocated / "ops" / "run_live_monitor.sh")],
                cwd=tmp_path,
                env=linux_env,
                check=False,
                capture_output=True,
                text=True,
            )
            assert mon.returncode == 0, f"{shell} TZ={tz_name}: {mon.stderr}"
            assert f"MONITOR_PWD={resolved_relocated}" in mon.stdout

            dash = subprocess.run(
                [
                    shell,
                    str(relocated / "ops" / "run_dashboard_server.sh"),
                    "--print-command",
                ],
                cwd=tmp_path,
                env=linux_env,
                check=False,
                capture_output=True,
                text=True,
            )
            assert dash.returncode == 0, dash.stderr
            assert f"PROJECT_ROOT={resolved_relocated}" in dash.stdout
            assert "ATLAS20_PORT=8788" in dash.stdout
            assert "--root-path" in dash.stdout
            assert "ATLAS20_SERVE_WEB_DIST=1" in dash.stdout
            assert "ATLAS20_DISABLE_SCHEDULER=1" in dash.stdout
            assert "--workers 1" in dash.stdout
            assert "--no-access-log" in dash.stdout

            dash_subpath = subprocess.run(
                [
                    shell,
                    str(relocated / "ops" / "run_dashboard_server.sh"),
                    "--print-command",
                ],
                cwd=tmp_path,
                env={
                    **linux_env,
                    "ATLAS20_PORT": "9876",
                    "ATLAS20_ROOT_PATH": "/atlas20",
                },
                check=False,
                capture_output=True,
                text=True,
            )
            assert dash_subpath.returncode == 0, dash_subpath.stderr
            assert "--port 9876 --root-path /atlas20" in dash_subpath.stdout

        # Verify macOS Darwin launchd timezone guard STILL fails closed when TZ=UTC!
        darwin_utc_env = {
            **base_env,
            "ATLAS20_HOST_OS": "Darwin",
            "TZ": "UTC",
        }
        darwin_env_clean = {
            k: v
            for k, v in darwin_utc_env.items()
            if k not in {"PYTEST_CURRENT_TEST", "INVOCATION_ID"}
        }
        for wrapper in (
            "run_derivatives_prepare.sh",
            "run_derivatives_daily.sh",
            "run_live_monitor.sh",
        ):
            bad = subprocess.run(
                [shell, str(relocated / "ops" / wrapper)],
                cwd=tmp_path,
                env=darwin_env_clean,
                check=False,
                capture_output=True,
                text=True,
            )
            assert bad.returncode == 1
            assert "expected +0800" in bad.stderr


def test_systemd_units_enforce_utc_schedules_non_persistent_trades_and_single_worker_dashboard() -> None:
    expected_timers = {
        "atlas20-prepare.timer": ("*-*-* 00:18:00 UTC", "false", "atlas20-prepare.service"),
        "atlas20-execute.timer": ("*-*-* 01:05:00 UTC", "false", "atlas20-execute.service"),
        "atlas20-monitor.timer": ("*-*-* 11:00:00 UTC", "true", "atlas20-monitor.service"),
    }
    for timer_name, (calendar, persistent, unit_name) in expected_timers.items():
        timer_path = SYSTEMD_DIR / timer_name
        assert timer_path.is_file(), f"missing {timer_name}"
        parsed = _parse_systemd_unit(timer_path)
        assert parsed["Timer"]["OnCalendar"] == calendar
        assert parsed["Timer"]["Persistent"] == persistent
        assert parsed["Timer"]["Unit"] == unit_name
        assert parsed["Install"]["WantedBy"] == "timers.target"

        service_path = SYSTEMD_DIR / unit_name
        assert service_path.is_file(), f"missing {unit_name}"
        svc = _parse_systemd_unit(service_path)
        assert svc["Service"]["Type"] == "oneshot"
        assert "[Install]" not in service_path.read_text(encoding="utf-8"), (
            f"{unit_name} must only be triggered by {timer_name}, not enabled at boot"
        )

    for low_prio_svc in ("atlas20-prepare.service", "atlas20-monitor.service"):
        svc_cfg = _parse_systemd_unit(SYSTEMD_DIR / low_prio_svc)["Service"]
        assert svc_cfg["Nice"] == "10"
        assert svc_cfg["CPUWeight"] == "25"
        assert svc_cfg["IOSchedulingClass"] == "best-effort"
        assert svc_cfg["MemoryMax"] == "600M"

    dash_path = SYSTEMD_DIR / "atlas20-dashboard.service"
    assert dash_path.is_file()
    dash_text = dash_path.read_text(encoding="utf-8")
    dash = _parse_systemd_unit(dash_path)
    assert dash["Service"]["Type"] == "simple"
    assert dash["Service"]["ExecStart"] == "/bin/sh /home/ubuntu/Atlas20/ops/run_dashboard_server.sh"
    assert dash["Service"]["MemoryMax"] == "180M"
    assert "Environment=ATLAS20_PORT=8788" in dash_text
    assert "Environment=ATLAS20_SERVE_WEB_DIST=1" in dash_text
    assert "Environment=ATLAS20_DISABLE_SCHEDULER=1" in dash_text
    assert dash["Install"]["WantedBy"] == "multi-user.target"


def test_install_linux_server_dry_run_and_simulated_install_with_status_systemd(
    tmp_path: Path,
) -> None:
    installer = OPS_DIR / "install_linux_server.sh"
    assert os.access(installer, os.X_OK)
    for shell in _available_shells():
        syntax = subprocess.run([shell, "-n", str(installer)], capture_output=True, text=True)
        assert syntax.returncode == 0, syntax.stderr

    # 1. Dry-run succeeds on any OS without root or systemctl.
    dry = subprocess.run(
        [
            "/bin/sh",
            str(installer),
            "--dry-run",
            "--project-root",
            str(PROJECT_ROOT),
            "--config-dir",
            "/srv/atlas20-secrets",
            "--service-user",
            "ubuntu",
        ],
        cwd=PROJECT_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert dry.returncode == 0, dry.stderr
    assert "[DRY-RUN]" in dry.stdout
    assert "User=ubuntu" in dry.stdout
    assert "Environment=ATLAS20_CONFIG_DIR=/srv/atlas20-secrets" in dry.stdout

    # 2. Simulated install into tmp systemd dir + `make status-systemd` verification.
    systemd_out = tmp_path / "systemd_system"
    cfg_dir = tmp_path / "secrets"
    cfg_dir.mkdir()
    (cfg_dir / "bitget.env").write_text("KEY=1\n", encoding="utf-8")
    (cfg_dir / "telegram.env").write_text("TOK=1\n", encoding="utf-8")
    (cfg_dir / "bitget.env").chmod(0o644)

    enabled_dir = tmp_path / "enabled_units"
    enabled_dir.mkdir()
    fake_systemctl = tmp_path / "fake_systemctl.sh"
    fake_systemctl.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        f"STATE={str(enabled_dir)!r}\n"
        'cmd="$1"\n'
        "shift\n"
        'case "$cmd" in\n'
        "  daemon-reload) exit 0 ;;\n"
        "  enable)\n"
        '    for u in "$@"; do\n'
        '      case "$u" in -*) continue ;; esac\n'
        '      : > "$STATE/$u"\n'
        "    done\n"
        "    exit 0\n"
        "    ;;\n"
        "  disable)\n"
        '    for u in "$@"; do\n'
        '      case "$u" in -*) continue ;; esac\n'
        '      rm -f "$STATE/$u"\n'
        "    done\n"
        "    exit 0\n"
        "    ;;\n"
        "  is-enabled)\n"
        '    if [ -f "$STATE/$1" ]; then echo "enabled"; exit 0; fi\n'
        '    echo "disabled"; exit 1\n'
        "    ;;\n"
        "  list-timers) echo 'NEXT LEFT LAST PASSED UNIT ACTIVATES'; exit 0 ;;\n"
        "  *) exit 0 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    fake_systemctl.chmod(0o755)

    sim_reports = tmp_path / "sim_reports"
    install_env = {
        **os.environ,
        "ATLAS20_ALLOW_NON_LINUX_INSTALL": "1",
        "ATLAS20_REPORT_ROOT": str(sim_reports),
    }
    installed = subprocess.run(
        [
            "/bin/sh",
            str(installer),
            "--project-root",
            str(PROJECT_ROOT),
            "--config-dir",
            str(cfg_dir),
            "--systemd-dir",
            str(systemd_out),
            "--service-user",
            "atlas",
            "--systemctl",
            str(fake_systemctl),
            "--skip-venv",
            "--skip-web-build",
        ],
        cwd=PROJECT_ROOT,
        env=install_env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert installed.returncode == 0, installed.stderr
    assert (sim_reports / "l106_live_g125_live" / "dashboard_snapshot.json").is_file()
    assert (sim_reports / "l106_live_g125_live" / "capital_handoff.json").is_file()
    assert stat.S_IMODE((cfg_dir / "bitget.env").stat().st_mode) == 0o600
    assert stat.S_IMODE((cfg_dir / "telegram.env").stat().st_mode) == 0o600

    status_ok = subprocess.run(
        [
            "make",
            "status-systemd",
            f"SYSTEMCTL={fake_systemctl}",
            f"SYSTEMD_DIR={systemd_out}",
        ],
        cwd=PROJECT_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert status_ok.returncode == 0, status_ok.stderr

    # Mutating Persistent=true on execute timer MUST make status-systemd fail closed!
    exec_timer = systemd_out / "atlas20-execute.timer"
    exec_timer.write_text(
        exec_timer.read_text(encoding="utf-8").replace("Persistent=false", "Persistent=true"),
        encoding="utf-8",
    )
    status_bad = subprocess.run(
        [
            "make",
            "status-systemd",
            f"SYSTEMCTL={fake_systemctl}",
            f"SYSTEMD_DIR={systemd_out}",
        ],
        cwd=PROJECT_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert status_bad.returncode != 0
    assert "[UNSAFE]" in status_bad.stderr


def test_resolve_signal_end_date_tail_seek_speed_and_zero_diff_vs_full_scan(
    tmp_path: Path,
) -> None:
    """Prove <15ms tail seek on multi-MB panels AND 0-diff fallback on unsorted/coin-grouped CSVs."""

    raw_dir = tmp_path / "raw"
    candles = raw_dir / "candles"
    candles.mkdir(parents=True)
    mark_hours = pd.date_range("2026-12-18T00:00:00Z", "2026-12-21T01:00:00Z", freq="1h")
    pd.DataFrame(
        {
            "open_time": [ts.isoformat() for ts in mark_hours],
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.0,
        }
    ).to_csv(candles / "BTCUSDT_mark.csv", index=False)

    # 1. Build a >1.2 MB chronological panel (> 4x the 256 KB tail window).
    days = pd.date_range("2024-01-01", "2026-12-20", freq="1D")
    rows = [
        f"{d.strftime('%Y-%m-%d')},coin-{c},SYM{c},Asset {c},100.25,5000000.0,99999999.0\n"
        for d in days
        for c in range(20)
    ]
    sorted_panel = tmp_path / "sorted_panel.csv"
    with sorted_panel.open("w", encoding="utf-8") as handle:
        handle.write("date,coin_id,symbol,name,price,volume_usd,market_cap\n")
        handle.writelines(rows)
    assert sorted_panel.stat().st_size > 1_000_000

    # Warm filesystem page cache once, then assert < 15ms!
    _ = _panel_last_day_utc(sorted_panel)
    t0 = time.perf_counter()
    fast_res = resolve_signal_end_date(
        panel=sorted_panel,
        raw_dir=raw_dir,
        now=datetime(2026, 12, 21, 0, 20, tzinfo=timezone.utc),
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    ref_res = _pandas_reference_signal_end_date(
        panel=sorted_panel,
        raw_dir=raw_dir,
        now=datetime(2026, 12, 21, 0, 20, tzinfo=timezone.utc),
    )
    assert fast_res == ref_res == pd.Timestamp("2026-12-20", tz="UTC")
    assert elapsed_ms < 15.0, f"expected <15ms, got {elapsed_ms:.2f}ms"

    # 2. Coin-grouped / unsorted >1 MB panel where newest date sits near byte 0
    #    and the last 256 KB only contains delisted 2025 dates -> MUST fallback & match!
    coin_grouped = tmp_path / "coin_grouped_panel.csv"
    with coin_grouped.open("w", encoding="utf-8") as handle:
        handle.write("coin_id,date,price\n")
        # First coin reaches 2026-12-20 near the very top of the file:
        for d in pd.date_range("2026-01-01", "2026-12-20", freq="1D"):
            handle.write(f"bitcoin,{d.strftime('%Y-%m-%d')},95000.0\n")
        # Trailing >800 KB of older coins ending in 2025-06-30:
        old_days = pd.date_range("2024-01-01", "2025-06-30", freq="1D")
        for c in range(45):
            for d in old_days:
                handle.write(f"legacy-coin-{c},{d.strftime('%Y-%m-%d')},1.23\n")
    assert coin_grouped.stat().st_size > 600_000

    for probe_now in (
        datetime(2026, 12, 21, 0, 20, tzinfo=timezone.utc),
        datetime(2026, 12, 21, 1, 10, tzinfo=timezone.utc),
        datetime(2026, 12, 22, 0, 10, tzinfo=timezone.utc),
    ):
        got = resolve_signal_end_date(panel=coin_grouped, raw_dir=raw_dir, now=probe_now)
        expected = _pandas_reference_signal_end_date(
            panel=coin_grouped,
            raw_dir=raw_dir,
            now=probe_now,
        )
        assert got == expected
        assert fast_panel_last_day(coin_grouped) == datetime(2026, 12, 20).date()

    # 3. If real workspace data exists, verify 0-diff against full pandas scan too.
    real_panel = PROJECT_ROOT / "data" / "processed" / "panel_daily.csv"
    real_raw = PROJECT_ROOT / "data" / "raw" / "bitget_derivatives" / "merged_oos_20261112"
    if real_panel.is_file() and (real_raw / "candles").is_dir():
        now_check = datetime(2026, 12, 21, 0, 25, tzinfo=timezone.utc)
        assert resolve_signal_end_date(
            panel=real_panel,
            raw_dir=real_raw,
            now=now_check,
        ) == _pandas_reference_signal_end_date(
            panel=real_panel,
            raw_dir=real_raw,
            now=now_check,
        )


def test_fast_panel_cache_parity_and_instant_invalidation_on_size_mtime_and_inplace_edit(
    tmp_path: Path,
) -> None:
    clear_memory_panel_cache()
    panel_path = tmp_path / "panel_daily.csv"
    cache_dir = tmp_path / "cache"

    df_v1 = pd.DataFrame(
        [
            {
                "date": "2026-12-19",
                "coin_id": "bitcoin",
                "symbol": "BTC",
                "price": 100000.0,
                "volume_usd": 1e9,
                "market_cap": 2e12,
            },
            {
                "date": "2026-12-20",
                "coin_id": "bitcoin",
                "symbol": "BTC",
                "price": 101000.0,
                "volume_usd": 1.1e9,
                "market_cap": 2.02e12,
            },
        ]
    )
    df_v1.to_csv(panel_path, index=False)
    id_v1 = compute_panel_identity(panel_path)

    # Cold load writes binary cache; warm disk load & memory hit match pd.read_csv 100%.
    cold = read_panel_cached(panel_path, cache_dir=cache_dir)
    assert cold.equals(pd.read_csv(panel_path))
    assert any(cache_dir.glob("panel_*.pkl"))

    # Mutating returned DataFrame must NEVER corrupt cached copy.
    cold.loc[0, "price"] = -999.0
    mem_hit = read_panel_cached(panel_path, cache_dir=cache_dir)
    assert float(mem_hit.loc[0, "price"]) == 100000.0

    clear_memory_panel_cache()
    disk_hit = read_panel_cached(panel_path, cache_dir=cache_dir)
    assert disk_hit.equals(df_v1)

    # 1. Append row (byte_size changes) -> instant invalidation!
    df_v2 = pd.concat(
        [
            df_v1,
            pd.DataFrame(
                [
                    {
                        "date": "2026-12-21",
                        "coin_id": "bitcoin",
                        "symbol": "BTC",
                        "price": 105000.0,
                        "volume_usd": 1.2e9,
                        "market_cap": 2.1e12,
                    }
                ]
            ),
        ],
        ignore_index=True,
    )
    df_v2.to_csv(panel_path, index=False)
    loaded_v2 = read_panel_cached(panel_path, cache_dir=cache_dir)
    assert len(loaded_v2) == 3
    assert loaded_v2.equals(df_v2)

    # 2. Same-byte-size, forced-identical-mtime_ns in-place edit -> sha_head_tail catches it!
    st_before = panel_path.stat()
    raw_text = panel_path.read_text(encoding="utf-8")
    edited_text = raw_text.replace("105000.0", "109000.0")
    assert len(edited_text.encode("utf-8")) == st_before.st_size
    panel_path.write_text(edited_text, encoding="utf-8")
    os.utime(panel_path, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))

    id_after_inplace = compute_panel_identity(panel_path)
    assert id_after_inplace.byte_size == st_before.st_size
    assert id_after_inplace.mtime_ns == st_before.st_mtime_ns
    assert id_after_inplace.sha_head_tail != id_v1.sha_head_tail

    loaded_v3 = read_panel_cached(panel_path, cache_dir=cache_dir)
    assert float(loaded_v3.loc[2, "price"]) == 109000.0


def test_audit_market_cap_gaps_fast_iso_filter_preserves_timezone_edge_cases(
    tmp_path: Path,
) -> None:
    history = tmp_path / "history"
    history.mkdir()
    # Non-UTC +08:00 timestamp at 02:00+08:00 belongs to UTC day 2021-01-19, NOT 2021-01-20!
    (history / "6535_1610928000_1611187200.json").write_text(
        '[{"timeOpen": "2021-01-20T02:00:00+08:00", '
        '"quote": {"close": 2.0, "marketCap": 0.0, "circulatingSupply": 0.0}}]',
        encoding="utf-8",
    )
    panel = pd.DataFrame(
        [
            {"date": "2021-01-19", "coin_id": "near", "symbol": "NEAR", "market_cap": float("nan")},
            {"date": "2021-01-20", "coin_id": "near", "symbol": "NEAR", "market_cap": 100.0},
        ]
    )
    evidence, summary = audit_market_cap_gaps.build_market_cap_gap_evidence(
        panel,
        history_dir=history,
        cmc_ids={"NEAR": 6535},
    )
    assert summary["passed"] is True
    assert evidence.iloc[0]["date"] == "2021-01-19"
    assert evidence.iloc[0]["status"] == "provider_zero_supply"
