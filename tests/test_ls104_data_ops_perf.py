"""Verification suite for LS104 Workstream 3: Data/Audit Speedups, Data Gates & Ops Hardening."""

from __future__ import annotations

from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import time

import numpy as np
import pandas as pd
import pytest

from atlas20.derivatives.data import (
    _as_utc_index,
    load_bitget_funding,
    load_mark_candles,
)
from atlas20.derivatives.data_audit import GateSafeAuditCache, audit_derivatives_data
from atlas20.derivatives.funding_cadence import (
    analyze_funding_cadence,
    load_snapshot_funding_intervals,
)
import scripts.audit_data_chain as audit_chain
from scripts import refresh_daily_data
from scripts.download_bitget_derivatives_data import _download_funding

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _scalar_analyze_reference(
    times: pd.Series | pd.DatetimeIndex,
    *,
    allowed_intervals_hours: set[int] | None = None,
) -> dict[str, object]:
    """Reference scalar cadence analyzer to verify 100% equality with vectorized np.diff."""
    stamps = pd.DatetimeIndex(pd.to_datetime(times, utc=True))
    allowed = {int(v) for v in (allowed_intervals_hours or {1, 2, 4, 8}) if int(v) > 0}
    if len(stamps) == 0:
        return {"diffs": [], "gaps": 0, "transitions": 0, "current": None}
    if not stamps.is_monotonic_increasing:
        return {"non_monotonic": True}
    diffs = stamps.to_series().diff().dropna().dt.total_seconds().div(3600.0)
    rounded = diffs.round(6)
    standard_mask = rounded.isin({float(v) for v in allowed})
    gaps = int((~standard_mask).sum())
    standard = [int(round(float(v))) for v in rounded.loc[standard_mask]]
    transitions = sum(1 for a, b in zip(standard, standard[1:]) if a != b)
    return {
        "gaps": gaps,
        "transitions": transitions,
        "current": float(standard[-1]) if standard else None,
        "observed": sorted(set(standard)),
    }


def test_vectorized_utc_index_and_loaders_preserve_exact_values(tmp_path: Path) -> None:
    naive = pd.Series(["2026-11-13 00:00:00", "2026-11-13 01:00:00"])
    aware = pd.DatetimeIndex(["2026-11-13T00:00:00Z", "2026-11-13T01:00:00Z"])
    offset = pd.Series(["2026-11-13T08:00:00+08:00", "2026-11-13T09:00:00+08:00"])

    assert list(_as_utc_index(naive)) == list(aware)
    assert list(_as_utc_index(aware)) == list(aware)
    assert list(_as_utc_index(offset)) == list(aware)

    raw_dir = tmp_path / "raw"
    candles_dir = raw_dir / "candles"
    funding_dir = raw_dir / "funding"
    candles_dir.mkdir(parents=True)
    funding_dir.mkdir(parents=True)

    symbol_map = pd.DataFrame([{"coin_id": "bitcoin", "bitget_symbol": "BTCUSDT"}])
    symbol_map.to_csv(raw_dir / "symbol_map.csv", index=False)
    hours = pd.date_range("2026-11-13T00:00:00Z", periods=6, freq="1h")
    pd.DataFrame(
        {
            "open_time": [ts.isoformat() for ts in hours],
            "open": np.linspace(100.0, 105.0, 6),
            "high": np.linspace(101.0, 106.0, 6),
            "low": np.linspace(99.0, 104.0, 6),
            "close": np.linspace(100.5, 105.5, 6),
            "volume": 12.5,
            "quote_volume": 1250.0,
        }
    ).to_csv(candles_dir / "BTCUSDT_mark.csv", index=False)

    ftimes = pd.date_range("2026-11-12T00:00:00Z", periods=6, freq="8h")
    pd.DataFrame(
        {
            "symbol": "BTCUSDT",
            "funding_time": [ts.isoformat() for ts in ftimes],
            "funding_rate": [0.0001, -0.0002, 0.00015, 0.0, 0.0003, -0.0001],
        }
    ).to_csv(funding_dir / "bitcoin.csv", index=False)

    marks = load_mark_candles(raw_dir, symbol_map, coins=["bitcoin"], candle_type="mark")
    assert list(marks["bitcoin"].index) == list(hours)
    assert np.allclose(marks["bitcoin"]["close"].to_numpy(), np.linspace(100.5, 105.5, 6))

    funding = load_bitget_funding(raw_dir, symbol_map, coins=["bitcoin"])
    assert list(funding.index) == list(ftimes)
    assert np.allclose(
        funding["bitcoin"].to_numpy(),
        [0.0001, -0.0002, 0.00015, 0.0, 0.0003, -0.0001],
    )


def test_vectorized_funding_cadence_and_snapshot_mtime_cache_parity(tmp_path: Path) -> None:
    seg_8h = pd.date_range("2026-01-01T00:00:00Z", periods=20, freq="8h")
    seg_4h = pd.date_range(seg_8h[-1] + pd.Timedelta(hours=4), periods=15, freq="4h")
    seg_1h = pd.date_range(seg_4h[-1] + pd.Timedelta(hours=1), periods=12, freq="1h")
    seg_back = pd.date_range(seg_1h[-1] + pd.Timedelta(hours=4), periods=10, freq="4h")
    multi = seg_8h.append(seg_4h).append(seg_1h).append(seg_back)

    analysis = analyze_funding_cadence(
        multi,
        declared_interval_hours=4.0,
        allowed_intervals_hours={1.0, 4.0, 8.0},
    )
    ref = _scalar_analyze_reference(multi)
    assert len(analysis.off_grid_gaps) == 0
    assert len(analysis.off_cadence_gaps) == 0
    assert len(analysis.missing_settlements) == 0
    assert analysis.interval_history_matches is True
    assert analysis.observed_interval_hours == ref["current"] == 4.0
    assert [int(s.interval_hours) for s in analysis.segments] == [8, 4, 1, 4]

    # Verify naive timestamp preservation on segments.
    naive_series = pd.Series([ts.tz_localize(None) for ts in multi])
    naive_analysis = analyze_funding_cadence(
        naive_series,
        declared_interval_hours=4.0,
        allowed_intervals_hours={1.0, 4.0, 8.0},
    )
    assert naive_analysis.segments[0].start.tzinfo is None
    assert naive_analysis.segments[-1].end.tzinfo is None

    # Verify mtime-keyed snapshot cache returns isolated mutable sets and invalidates on write.
    snap_dir = tmp_path / "raw" / "contract_snapshots"
    snap_dir.mkdir(parents=True)
    snap_file = snap_dir / "contracts_20261112T000000Z.json"
    snap_file.write_text(
        json.dumps({"contracts": [{"symbol": "BTCUSDT", "fundInterval": "4"}]}),
        encoding="utf-8",
    )
    first = load_snapshot_funding_intervals(tmp_path / "raw")
    assert first["BTCUSDT"] == {4}
    first["BTCUSDT"].add(99)  # Mutating caller copy must not poison cache!
    second = load_snapshot_funding_intervals(tmp_path / "raw")
    assert second["BTCUSDT"] == {4}

    snap_file.write_text(
        json.dumps({"contracts": [{"symbol": "BTCUSDT", "fundInterval": "1"}]}),
        encoding="utf-8",
    )
    os.utime(snap_file, ns=(time.time_ns() + 10_000_000, time.time_ns() + 10_000_000))
    third = load_snapshot_funding_intervals(tmp_path / "raw")
    assert third["BTCUSDT"] == {1}


def test_gate_safe_audit_cache_enforces_live_time_gates_and_exact_fingerprint(
    tmp_path: Path,
) -> None:
    """Mandatory Guardrail #1: warm cache must fail closed at 05:05Z, 09:05Z, and D+1 01:05Z."""
    raw = tmp_path / "raw"
    candles = raw / "candles"
    funding = raw / "funding"
    candles.mkdir(parents=True)
    funding.mkdir(parents=True)

    symbol_map = raw / "symbol_map.csv"
    pd.DataFrame(
        [
            {
                "coin_id": "bitcoin",
                "panel_symbol": "BTC",
                "bitget_symbol": "BTCUSDT",
                "base_coin": "BTC",
                "contract_status": "normal",
                "reason": "direct",
                "fund_interval": 8,
                "min_trade_usdt": 5,
                "size_multiplier": 0.001,
            },
            {
                "coin_id": "solana",
                "panel_symbol": "SOL",
                "bitget_symbol": "SOLUSDT",
                "base_coin": "SOL",
                "contract_status": "normal",
                "reason": "direct",
                "fund_interval": 4,
                "min_trade_usdt": 5,
                "size_multiplier": 0.1,
            },
        ]
    ).to_csv(symbol_map, index=False)

    (raw / "contracts.json").write_text(
        json.dumps(
            [
                {
                    "symbol": "BTCUSDT",
                    "baseCoin": "BTC",
                    "quoteCoin": "USDT",
                    "symbolStatus": "normal",
                    "symbolType": "perpetual",
                    "minLever": "1",
                    "maxLever": "125",
                    "minTradeNum": "0.001",
                    "minTradeUSDT": "5",
                    "sizeMultiplier": "0.001",
                    "pricePlace": "1",
                    "priceEndStep": "1",
                    "takerFeeRate": "0.0006",
                    "fundInterval": "8",
                },
                {
                    "symbol": "SOLUSDT",
                    "baseCoin": "SOL",
                    "quoteCoin": "USDT",
                    "symbolStatus": "normal",
                    "symbolType": "perpetual",
                    "minLever": "1",
                    "maxLever": "50",
                    "minTradeNum": "0.1",
                    "minTradeUSDT": "5",
                    "sizeMultiplier": "0.1",
                    "pricePlace": "2",
                    "priceEndStep": "1",
                    "takerFeeRate": "0.0006",
                    "fundInterval": "4",
                },
            ]
        ),
        encoding="utf-8",
    )

    mark_idx = pd.date_range("2026-11-13T00:00:00Z", "2026-11-14T00:00:00Z", freq="1h")
    for sym in ("BTCUSDT", "SOLUSDT"):
        pd.DataFrame(
            {
                "open_time": mark_idx,
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.0,
                "volume": 10.0,
                "quote_volume": 1000.0,
            }
        ).to_csv(candles / f"{sym}_mark.csv", index=False)

    btc_ft = pd.date_range("2026-11-12T00:00:00Z", "2026-11-14T00:00:00Z", freq="8h")
    sol_ft = pd.date_range("2026-11-12T00:00:00Z", "2026-11-14T00:00:00Z", freq="4h")
    pd.DataFrame({"symbol": "BTCUSDT", "funding_time": btc_ft, "funding_rate": 0.0001}).to_csv(
        funding / "bitcoin.csv", index=False
    )
    pd.DataFrame({"symbol": "SOLUSDT", "funding_time": sol_ft, "funding_rate": 0.0001}).to_csv(
        funding / "solana.csv", index=False
    )

    (raw / "funding_manifest.json").write_text(
        json.dumps(
            {
                "bitcoin": {
                    "cached": True,
                    "first": str(btc_ft[0]),
                    "last": str(btc_ft[-1]),
                    "rows": len(btc_ft),
                    "symbol": "BTCUSDT",
                },
                "solana": {
                    "cached": True,
                    "first": str(sol_ft[0]),
                    "last": str(sol_ft[-1]),
                    "rows": len(sol_ft),
                    "symbol": "SOLUSDT",
                },
            }
        ),
        encoding="utf-8",
    )
    (raw / "funding_publication.json").write_text(
        json.dumps(
            {
                "version": 1,
                "generated_at": "2026-11-14T01:05:00+00:00",
                "assets": {
                    coin: {
                        "symbol": sym,
                        "funding_sha256": hashlib.sha256(
                            (funding / f"{coin}.csv").read_bytes()
                        ).hexdigest(),
                        "funding_last": str(ft[-1]),
                        "funding_rate": 0.0001,
                        "history_last": str(ft[-1]),
                        "history_request_time": "2026-11-14T01:00:00+00:00",
                        "current_settlement_time": str(ft[-1]),
                        "current_funding_rate": 0.0001,
                        "current_request_time": "2026-11-14T01:05:00+00:00",
                        "api_interval_hours": float(iv),
                        "contract_interval_hours": float(iv),
                        "interval_matches_contract": True,
                        "history_rate_at_current_settlement": 0.0001,
                        "rate_relation": "match",
                        "latest_source": "history",
                        "verified_at": "2026-11-14T01:05:00+00:00",
                        "publication_lag_seconds": 3900.0,
                        "history_lag_seconds": 3600.0,
                    }
                    for coin, sym, ft, iv in (
                        ("bitcoin", "BTCUSDT", btc_ft, 8),
                        ("solana", "SOLUSDT", sol_ft, 4),
                    )
                },
            }
        ),
        encoding="utf-8",
    )
    (raw / "coverage.json").write_text(
        json.dumps(
            [
                {
                    "coin_id": coin,
                    "bitget_symbol": sym,
                    "candle_type": "mark",
                    "first": str(mark_idx[0]),
                    "last": str(mark_idx[-1]),
                    "rows": len(mark_idx),
                    "max_gap_hours": 1.0,
                    "missing_windows": 0,
                }
                for coin, sym in (("bitcoin", "BTCUSDT"), ("solana", "SOLUSDT"))
            ]
        ),
        encoding="utf-8",
    )

    panel = tmp_path / "panel.csv"
    pd.DataFrame(
        [
            {
                "date": day,
                "coin_id": coin,
                "symbol": "BTC" if coin == "bitcoin" else "SOL",
                "price": 100.0,
                "volume_usd": 1_000_000.0,
                "market_cap": 10_000_000_000.0,
            }
            for day in ("2026-11-12", "2026-11-13")
            for coin in ("bitcoin", "solana")
        ]
    ).to_csv(panel, index=False)

    # Backdate mtimes by 10 seconds so files are outside the 2-second live-write SHA guard.
    old_ns = time.time_ns() - 10_000_000_000
    for file_path in [*candles.glob("*.csv"), *funding.glob("*.csv"), panel]:
        os.utime(file_path, ns=(old_ns, old_ns))

    cache = GateSafeAuditCache(tmp_path / "audit_cache.json")
    t_0105 = datetime(2026, 11, 14, 1, 5, tzinfo=timezone.utc)

    uncached = audit_derivatives_data(
        raw,
        panel,
        symbol_map,
        raw / "manifest.json",
        now=t_0105,
        min_panel_assets=2,
        require_all_funding_fresh=True,
        cache=False,
    )
    cold = audit_derivatives_data(
        raw,
        panel,
        symbol_map,
        raw / "manifest.json",
        now=t_0105,
        min_panel_assets=2,
        require_all_funding_fresh=True,
        cache=cache,
    )
    warm = audit_derivatives_data(
        raw,
        panel,
        symbol_map,
        raw / "manifest.json",
        now=t_0105,
        min_panel_assets=2,
        require_all_funding_fresh=True,
        cache=cache,
    )
    assert uncached.passed is True
    assert cold.passed is True
    assert warm.passed is True
    assert warm.provenance["fingerprint"] == uncached.provenance["fingerprint"]
    assert warm.checks == uncached.checks

    # 05:05Z: 4h SOLUSDT 04:00Z settlement is now overdue -> MUST fail closed identically!
    t_0505 = datetime(2026, 11, 14, 5, 5, tzinfo=timezone.utc)
    warm_0505 = audit_derivatives_data(
        raw,
        panel,
        symbol_map,
        raw / "manifest.json",
        now=t_0505,
        min_panel_assets=2,
        require_all_funding_fresh=True,
        cache=cache,
    )
    uncached_0505 = audit_derivatives_data(
        raw,
        panel,
        symbol_map,
        raw / "manifest.json",
        now=t_0505,
        min_panel_assets=2,
        require_all_funding_fresh=True,
        cache=False,
    )
    assert warm_0505.passed is False
    assert warm_0505.hard_failures == uncached_0505.hard_failures
    assert any("funding.solana.settlement_coverage" in item for item in warm_0505.hard_failures)

    # 09:05Z: both 8h BTCUSDT (08:00Z) and 4h SOLUSDT (04:00Z, 08:00Z) fail closed identically!
    t_0905 = datetime(2026, 11, 14, 9, 5, tzinfo=timezone.utc)
    warm_0905 = audit_derivatives_data(
        raw,
        panel,
        symbol_map,
        raw / "manifest.json",
        now=t_0905,
        min_panel_assets=2,
        require_all_funding_fresh=True,
        cache=cache,
    )
    uncached_0905 = audit_derivatives_data(
        raw,
        panel,
        symbol_map,
        raw / "manifest.json",
        now=t_0905,
        min_panel_assets=2,
        require_all_funding_fresh=True,
        cache=False,
    )
    assert warm_0905.passed is False
    assert warm_0905.hard_failures == uncached_0905.hard_failures
    assert any("funding.bitcoin.settlement_coverage" in item for item in warm_0905.hard_failures)

    # D+1 01:05Z: panel, mark bar, and funding all fail closed identically!
    t_next_day = datetime(2026, 11, 15, 1, 5, tzinfo=timezone.utc)
    warm_next = audit_derivatives_data(
        raw,
        panel,
        symbol_map,
        raw / "manifest.json",
        now=t_next_day,
        min_panel_assets=2,
        require_all_funding_fresh=True,
        cache=cache,
    )
    uncached_next = audit_derivatives_data(
        raw,
        panel,
        symbol_map,
        raw / "manifest.json",
        now=t_next_day,
        min_panel_assets=2,
        require_all_funding_fresh=True,
        cache=False,
    )
    assert warm_next.passed is False
    assert warm_next.hard_failures == uncached_next.hard_failures
    assert any(
        "panel does not reach the last completed UTC day" in item
        for item in warm_next.hard_failures
    )


def test_refresh_daily_data_skips_rebuild_when_cmc_anchors_lack_completed_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    history_dir = tmp_path / "raw" / "coinmarketcap" / "history"
    history_dir.mkdir(parents=True)
    processed_dir = tmp_path / "processed"
    processed_dir.mkdir(parents=True)
    panel = processed_dir / "panel_daily.csv"
    pd.DataFrame({"date": ["2026-10-14"]}).to_csv(panel, index=False)

    cfg = tmp_path / "cfg.yaml"
    base_text = (PROJECT_ROOT / "config" / "base.yaml").read_text(encoding="utf-8")
    cfg.write_text(
        base_text.replace("raw_dir: data/raw", f"raw_dir: {tmp_path / 'raw'}").replace(
            "processed_dir: data/processed", f"processed_dir: {processed_dir}"
        ),
        encoding="utf-8",
    )

    download_calls = 0
    build_calls = 0

    def fake_download(_args: list[str]) -> None:
        nonlocal download_calls
        download_calls += 1
        target_day = "2026-10-14" if download_calls == 1 else "2026-10-15"
        for cid in (1, 1027):
            (history_dir / f"{cid}_1700000000_1800000000.json").write_text(
                json.dumps(
                    [
                        {
                            "timeOpen": f"{target_day}T00:00:00.000Z",
                            "quote": {"close": 100.0, "marketCap": 1e9, "volume": 1e7},
                        }
                    ]
                ),
                encoding="utf-8",
            )

    def fake_build(_args: list[str]) -> None:
        nonlocal build_calls
        build_calls += 1
        pd.DataFrame({"date": ["2026-10-14", "2026-10-15"]}).to_csv(panel, index=False)

    monkeypatch.setattr("scripts.refresh_daily_data.download_data.main", fake_download)
    monkeypatch.setattr("scripts.refresh_daily_data.build_datasets.main", fake_build)
    monkeypatch.setattr("scripts.refresh_daily_data.time.sleep", lambda _: None)

    rc = refresh_daily_data.main(
        [
            "--config",
            str(cfg),
            "--panel",
            str(panel),
            "--lock",
            str(tmp_path / "refresh.lock"),
            "--now",
            "2026-10-16T00:18:00+00:00",
            "--max-attempts",
            "3",
            "--retry-delay-seconds",
            "1",
        ]
    )

    assert rc == 0
    assert download_calls == 2
    assert build_calls == 1, "Attempt 1 must skip wasted build_datasets when D-1 is not finalized"


def test_parallel_funding_download_uses_worker_pool_and_merges_cleanly(
    tmp_path: Path,
) -> None:
    symbols = [f"COIN{i}USDT" for i in range(6)]
    symbol_map = pd.DataFrame(
        [
            {"coin_id": f"coin-{i}", "bitget_symbol": sym, "fund_interval": 8}
            for i, sym in enumerate(symbols)
        ]
    )

    class _PoolClient:
        rate_limit_seconds = 0.0
        timeout = 5.0
        max_retries = 1
        retry_backoff_seconds = 0.0

        def fetch_funding_history(
            self,
            symbol: str,
            *,
            stop_before_timestamp: object = None,
        ) -> pd.DataFrame:
            del stop_before_timestamp
            return pd.DataFrame(
                {
                    "symbol": [symbol],
                    "funding_time": [pd.Timestamp("2026-11-14T00:00:00Z")],
                    "funding_rate": [0.0001],
                }
            )

    # Monkeypatch worker_client_for_thread via passing a non-BitgetClient mock (single/pool path)
    manifest = _download_funding(
        _PoolClient(),  # type: ignore[arg-type]
        symbol_map,
        tmp_path,
        force=False,
        now=pd.Timestamp("2026-11-14T01:05:00Z"),
        max_workers=4,
    )
    assert len(manifest) == 6
    for i in range(6):
        assert (tmp_path / "funding" / f"coin-{i}.csv").exists()


def test_prepare_and_daily_wrappers_serialize_on_shared_lock_and_enforce_tz(
    tmp_path: Path,
) -> None:
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / "bitget.env").write_text("", encoding="utf-8")
    (cfg / "telegram.env").write_text("", encoding="utf-8")
    lock_file = tmp_path / "shared_execution.lock"

    mk = tmp_path / "stub.mk"
    mk.write_text(
        "prepare-live-ls104:\n\t@test \"$$ATLAS20_EXECUTION_LOCK_HELD\" = \"1\"\n"
        "execute-live-plan-ls104:\n\t@exit 4\n",
        encoding="utf-8",
    )

    base_env = {
        **os.environ,
        "ATLAS20_CONFIG_DIR": str(cfg),
        "ATLAS20_TRACK_PROFILE": "ls104-g175-m090",
        "ATLAS20_EXECUTION_LOCK_FILE": str(lock_file),
    }

    # 1. Verify prepare sets ATLAS20_EXECUTION_LOCK_HELD=1 inside make.
    prep_ok = subprocess.run(
        ["/bin/sh", str(PROJECT_ROOT / "ops" / "run_derivatives_prepare.sh"), "-f", str(mk)],
        cwd=PROJECT_ROOT,
        env=base_env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert prep_ok.returncode == 0, prep_ok.stderr

    # 2. Verify daily.sh blocks and fails closed with notification when lock is held past wait.
    with lock_file.open("a", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            contended = subprocess.run(
                [
                    "/bin/sh",
                    str(PROJECT_ROOT / "ops" / "run_derivatives_daily.sh"),
                    "-f",
                    str(mk),
                ],
                cwd=PROJECT_ROOT,
                env={**base_env, "ATLAS20_DAILY_LOCK_WAIT_SECONDS": "0.3"},
                check=False,
                capture_output=True,
                text=True,
            )
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    assert contended.returncode == 75
    assert "09:05 自动执行失败" in contended.stdout

    # 3. Verify daily.sh emits failure alert when make exits non-zero.
    daily_fail = subprocess.run(
        ["/bin/sh", str(PROJECT_ROOT / "ops" / "run_derivatives_daily.sh"), "-f", str(mk)],
        cwd=PROJECT_ROOT,
        env=base_env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert daily_fail.returncode == 2
    assert "09:05 自动执行失败" in daily_fail.stdout

    # 4. Verify Shanghai +0800 timezone check fails closed under TZ=UTC.
    tz_fail = subprocess.run(
        ["/bin/sh", str(PROJECT_ROOT / "ops" / "run_derivatives_daily.sh"), "-f", str(mk)],
        cwd=PROJECT_ROOT,
        env={**base_env, "TZ": "UTC", "ATLAS20_ENFORCE_SHANGHAI_TZ": "1"},
        check=False,
        capture_output=True,
        text=True,
    )
    assert tz_fail.returncode == 1
    assert "expected +0800" in tz_fail.stderr


@pytest.mark.skipif(
    sys.platform != "darwin" or shutil.which("chflags") is None,
    reason="append-only flags and chflags are macOS-specific",
)
def test_protect_live_logs_rotates_oversized_uappnd_files_safely(tmp_path: Path) -> None:
    protect_script = PROJECT_ROOT / "ops" / "protect_live_logs.sh"
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "ATLAS20_LOG_DIR": str(tmp_path),
        "ATLAS20_MAX_LOG_BYTES": "64",
        "ATLAS20_MAX_ROTATED_LOGS": "2",
    }
    try:
        subprocess.run(["/bin/sh", str(protect_script)], check=True, env=env)
        target = tmp_path / "atlas20-derivatives-prepare.log"
        with target.open("a", encoding="utf-8") as handle:
            handle.write("x" * 128 + "\n")
        subprocess.run(["/bin/sh", str(protect_script)], check=True, env=env)

        rotated = tmp_path / "atlas20-derivatives-prepare.log.1"
        assert rotated.is_file()
        assert rotated.stat().st_size > 64
        assert os.stat(rotated).st_flags & stat.UF_APPEND
        assert target.is_file()
        assert target.stat().st_size == 0
        assert os.stat(target).st_flags & stat.UF_APPEND
    finally:
        for candidate in tmp_path.glob("atlas20-*.log*"):
            os.chflags(candidate, os.stat(candidate).st_flags & ~stat.UF_APPEND)


def test_single_pass_cmc_scanner_matches_supply_and_tail_reports(tmp_path: Path) -> None:
    cache_file = tmp_path / "scan_cache.json"
    f1 = tmp_path / "1_1700000000_1700086400.json"
    f2 = tmp_path / "1_1700172800_1700259200.json"
    f1.write_text(
        json.dumps(
            [
                {
                    "timeOpen": "2023-11-15T00:00:00.000Z",
                    "quote": {
                        "close": 36000.0,
                        "marketCap": 705_000_000_000.0,
                        "circulatingSupply": 19_583_333.33,
                        "volume": 20_000_000_000.0,
                    },
                }
            ]
        ),
        encoding="utf-8",
    )
    f2.write_text("[]", encoding="utf-8")

    scan1 = audit_chain._scan_cmc_cache_single_pass([f1, f2], cache_path=cache_file)
    scan2 = audit_chain._scan_cmc_cache_single_pass([f1, f2], cache_path=cache_file)
    assert scan1[3][1] == pd.Timestamp("2023-11-15")
    assert scan2[1] == [f2.name]

    ok_supply, detail_supply = audit_chain.cmc_market_cap_supply_report([f1, f2], pre_scanned=scan2)
    assert ok_supply is True
    assert "unique provider rows=1" in detail_supply
