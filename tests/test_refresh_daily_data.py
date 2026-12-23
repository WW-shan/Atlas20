"""The refresh job must be overlap-free and free on a day that needs no work.

The daily refresh is part of one sequential production chain. Its panel lock
still prevents overlapping writers, and a current panel skips redundant work.
There is no arbitrary wall-clock cutoff: true provider failures stop the chain.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from datetime import date
import json
import logging
import os
from pathlib import Path
import time
from typing import Any
import weakref

from filelock import FileLock
import numpy as np
import pandas as pd
import pytest

from atlas20.config import load_config, load_sector_config
from atlas20.data import processor
from atlas20.data.cache_merge import merge_by_fetch_order
from atlas20.data.coinmarketcap import CoinMarketCapClient
from scripts import build_datasets, download_data, refresh_daily_data


@pytest.mark.parametrize("clear_memory", [True, False])
def test_panel_cache_invalidates_a_preserved_mtime_interior_edit(tmp_path: Path, clear_memory: bool) -> None:
    from atlas20.data.fast_panel_cache import clear_memory_panel_cache, read_panel_cached

    path = tmp_path / "panel.csv"
    row = b"2026-12-17,bitcoin,100000\n"
    path.write_bytes(b"date,coin_id,price\n" + row * 8000)
    original = path.stat()
    assert read_panel_cached(path).loc[4000, "price"] == 100000
    if clear_memory:
        clear_memory_panel_cache()
    with path.open("r+b") as stream:
        stream.seek(len(b"date,coin_id,price\n") + len(row) * 4000)
        stream.write(row.replace(b"100000", b"100001"))
    os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert read_panel_cached(path).loc[4000, "price"] == 100001


def _write_panel(path: Path, days: list[str]) -> Path:
    pd.DataFrame({"date": days}).to_csv(path, index=False)
    return path


def test_crosscheck_false_text_does_not_exempt_a_stale_active_asset(tmp_path: Path) -> None:
    path = _write_panel(tmp_path / "panel.csv", ["2026-10-15"])
    pd.DataFrame({
        "crosscheck_primary_ended": ["False", "1"],
        "crosscheck_reason": ["secondary_stale", "secondary_stale"],
        "symbol": ["BTC", "OLD"], "coin_id": ["bitcoin", "inactive"],
    }).to_csv(tmp_path / "data_quality.csv", index=False)
    reason = refresh_daily_data._panel_incomplete_reason(path)
    assert reason and "BTC" in reason and "OLD" not in reason


@pytest.mark.parametrize(("timestamp", "ready"), [
    ("2026-10-15T00:30:00+08:00", False), ("2026-10-16T00:30:00+08:00", True),
])
def test_anchor_precheck_uses_utc_dates(tmp_path: Path, timestamp: str, ready: bool) -> None:
    path = tmp_path / "coinmarketcap" / "history"
    path.mkdir(parents=True)
    (path / "1_2026.json").write_text(json.dumps([{
        "timeOpen": timestamp, "quote": {"close": 500, "marketCap": 500000},
    }]))
    config = tmp_path / "config.yaml"
    config.write_text(Path("config/base.yaml").read_text().replace("raw_dir: data/raw", f"raw_dir: {tmp_path}"))
    result, _ = refresh_daily_data._cmc_anchors_have_completed_day(
        str(config), pd.Timestamp("2026-10-15").date()
    )
    assert result is ready


def _args(tmp_path: Path, panel: Path, *, force: bool = False, **overrides: str) -> list[str]:
    argv = {
        "--panel": str(panel),
        "--lock": str(tmp_path / "refresh.lock"),
        "--now": "2026-10-16T03:05:00+00:00",
    }
    argv.update({"--" + key.replace("_", "-"): value for key, value in overrides.items()})
    args = [item for pair in argv.items() for item in pair]
    if force:
        args.append("--force")
    return args


def test_current_panel_skips_the_download(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        refresh_daily_data,
        "run_refresh",
        lambda config, *, force=False: calls.append(config),
    )
    panel = _write_panel(tmp_path / "panel.csv", ["2026-10-14", "2026-10-15"])

    assert refresh_daily_data.main(_args(tmp_path, panel)) == 0
    assert calls == [], "a current panel must not pay for a redundant refresh"


def test_lagging_panel_refreshes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    panel = _write_panel(tmp_path / "panel.csv", ["2026-10-13", "2026-10-14"])

    def fake_refresh(config: str, *, force: bool = False) -> None:
        calls.append(config)
        _write_panel(panel, ["2026-10-13", "2026-10-14", "2026-10-15"])

    monkeypatch.setattr(refresh_daily_data, "run_refresh", fake_refresh)

    assert refresh_daily_data.main(_args(tmp_path, panel)) == 0
    assert calls == ["config/base.yaml"]


def test_refresh_has_no_wall_clock_deadline() -> None:
    """The sequential job stops on real failures, not because a clock arrived."""

    source = Path(refresh_daily_data.__file__).read_text()
    assert "deadline-utc" not in source
    assert "SIGALRM" not in source


def test_refresh_fails_if_the_build_did_not_reach_the_completed_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A partial provider day must fail the data node, not become a stale handoff."""

    panel = _write_panel(tmp_path / "panel.csv", ["2026-10-14"])

    def fake_refresh(_config: str, *, force: bool = False) -> None:
        # The build leaves the panel short because a live asset is unverified.
        _write_panel(panel, ["2026-10-14"])

    monkeypatch.setattr(refresh_daily_data, "run_refresh", fake_refresh)

    code = refresh_daily_data.main(_args(tmp_path, panel))

    assert code == 3


def test_missing_panel_refreshes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    panel = tmp_path / "absent.csv"

    def fake_refresh(config: str, *, force: bool = False) -> None:
        calls.append(config)
        _write_panel(panel, ["2026-10-15"])

    monkeypatch.setattr(refresh_daily_data, "run_refresh", fake_refresh)

    assert refresh_daily_data.main(_args(tmp_path, panel)) == 0
    assert calls == ["config/base.yaml"]


def test_sibling_refresh_blocks_a_second_download(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        refresh_daily_data,
        "run_refresh",
        lambda config, *, force=False: calls.append(config),
    )
    panel = _write_panel(tmp_path / "panel.csv", ["2026-10-14"])
    lock_path = tmp_path / "refresh.lock"

    held = FileLock(str(lock_path))
    held.acquire(timeout=0)
    try:
        code = refresh_daily_data.main(_args(tmp_path, panel))
    finally:
        held.release()

    assert code == 0
    assert calls == [], "a held lock must not start a second download"


def test_freshness_is_rechecked_after_the_lock_is_taken(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A run that waited on a sibling must not download the same day again."""

    calls: list[str] = []
    monkeypatch.setattr(
        refresh_daily_data,
        "run_refresh",
        lambda config, *, force=False: calls.append(config),
    )
    panel = _write_panel(tmp_path / "panel.csv", ["2026-10-14"])
    answers = iter([True, False])
    monkeypatch.setattr(
        refresh_daily_data, "panel_lags_last_completed_day", lambda *args, **kwargs: next(answers)
    )

    assert refresh_daily_data.main(_args(tmp_path, panel)) == 0
    assert calls == [], "the second check must see the sibling's fresh panel"


def test_force_refresh_reaches_the_provider_downloader(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, bool]] = []
    panel = _write_panel(tmp_path / "panel.csv", ["2026-10-15"])

    monkeypatch.setattr(
        refresh_daily_data,
        "run_refresh",
        lambda config, *, force=False: calls.append((config, force)),
    )

    assert refresh_daily_data.main(_args(tmp_path, panel, force=True)) == 0
    assert calls == [("config/base.yaml", True)]


def test_run_refresh_passes_force_to_download_data(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(
        download_data,
        "main",
        lambda args: calls.append(args),
    )
    monkeypatch.setattr(build_datasets, "main", lambda args: None)

    refresh_daily_data.run_refresh("config/base.yaml", force=True)

    assert calls == [["--config", "config/base.yaml", "--force"]]


def test_panel_path_for_resolves_the_config_path() -> None:
    resolved = refresh_daily_data.panel_path_for("config/base.yaml")

    assert resolved.name == "panel_daily.csv"
    assert resolved.parent.name == "processed"


def test_refresh_retries_until_panel_reaches_completed_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    panel = _write_panel(tmp_path / "panel.csv", ["2026-10-14"])
    calls: list[bool] = []
    sleeps: list[float] = []

    def fake_refresh(_config: str, *, force: bool = False) -> None:
        calls.append(force)
        if len(calls) >= 2:
            _write_panel(panel, ["2026-10-14", "2026-10-15"])

    monkeypatch.setattr(refresh_daily_data, "run_refresh", fake_refresh)
    monkeypatch.setattr(time, "sleep", sleeps.append)

    code = refresh_daily_data.main(
        _args(
            tmp_path,
            panel,
            max_attempts="3", retry_delay_seconds="5",
        )
    )

    assert code == 0
    assert calls == [False, False]
    assert sleeps == [5.0]


def test_refresh_retries_on_transient_error_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    panel = _write_panel(tmp_path / "panel.csv", ["2026-10-14"])
    calls = 0
    sleeps: list[float] = []

    def flaky_refresh(_config: str, *, force: bool = False) -> None:
        nonlocal calls
        del force
        calls += 1
        if calls == 1:
            raise RuntimeError("transient provider outage")
        _write_panel(panel, ["2026-10-14", "2026-10-15"])

    monkeypatch.setattr(refresh_daily_data, "run_refresh", flaky_refresh)
    monkeypatch.setattr(time, "sleep", sleeps.append)

    code = refresh_daily_data.main(
        _args(
            tmp_path,
            panel,
            max_attempts="2", retry_delay_seconds="3",
        )
    )

    assert code == 0
    assert calls == 2
    assert sleeps == [3.0]


def test_refresh_retries_when_live_crosscheck_is_stale_in_data_quality(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    panel = _write_panel(tmp_path / "panel.csv", ["2026-10-14", "2026-10-15"])
    quality = tmp_path / "data_quality.csv"
    pd.DataFrame(
        [
            {
                "coin_id": "monero",
                "symbol": "XMR",
                "crosscheck_primary_ended": False,
                "crosscheck_reason": "secondary_stale",
            }
        ]
    ).to_csv(quality, index=False)

    calls = 0

    def fake_refresh(_config: str, *, force: bool = False) -> None:
        nonlocal calls
        del force
        calls += 1
        if calls == 2:
            pd.DataFrame(
                [
                    {
                        "coin_id": "monero",
                        "symbol": "XMR",
                        "crosscheck_primary_ended": False,
                        "crosscheck_reason": "ok",
                    }
                ]
            ).to_csv(quality, index=False)

    monkeypatch.setattr(refresh_daily_data, "run_refresh", fake_refresh)
    monkeypatch.setattr(time, "sleep", lambda _: None)

    code = refresh_daily_data.main(
        _args(
            tmp_path,
            panel,
            max_attempts="3", retry_delay_seconds="1",
        )
    )

    assert code == 0
    assert calls == 2


def test_refresh_does_not_skip_partial_volume_last_day_and_forces_refetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    panel = tmp_path / "panel.csv"
    rows = []
    for day_index in range(1, 16):
        day = f"2026-10-{day_index:02d}"
        vol = 100.0 if day_index == 15 else 1_000_000.0
        for coin_index in range(10):
            rows.append(
                {
                    "date": day,
                    "coin_id": f"coin-{coin_index}",
                    "volume_usd": vol,
                    "market_cap": 1e9,
                }
            )
    pd.DataFrame(rows).to_csv(panel, index=False)

    forces: list[bool] = []

    def fake_refresh(_config: str, *, force: bool = False) -> None:
        forces.append(force)
        fixed = pd.DataFrame(rows)
        fixed["volume_usd"] = 1_000_000.0
        fixed.to_csv(panel, index=False)

    monkeypatch.setattr(refresh_daily_data, "run_refresh", fake_refresh)

    code = refresh_daily_data.main(_args(tmp_path, panel))

    assert code == 0
    assert forces == [True]


def test_fetch_order_releases_windows_but_keeps_reverted_conflicts() -> None:
    refs: list[weakref.ReferenceType[Any]] = []

    def windows() -> Iterator[pd.DataFrame]:
        for i in range(50):
            # An accumulator may retain the current window, never the full input.
            assert sum(ref() is not None for ref in refs) <= 2
            frame = pd.DataFrame({
                "day": pd.to_datetime(["2026-12-03", "2026-12-01", "2026-12-01", "2026-12-02"]),
                "close": [3.0, 2.0 if i == 4 else 1.0, 1.0, 2.0],
                "vol": [np.nan, 7.0, 7.0, 8.0 if i < 49 else np.nan],
                "source": [f"window {i}"] * 4,
            })
            refs.append(weakref.ref(frame))
            yield frame

    result = merge_by_fetch_order(windows(), value_columns=["close", "vol"], date_column="day")
    assert (result.duplicate_dates, result.conflicting_dates) == (3, 2)
    assert result.examples == (
        "2026-12-01: close 1->1 (100 copies, oldest->newest)",
        "2026-12-02: vol 8->nan (50 copies, oldest->newest)",
    )
    assert result.frame["source"].tolist() == ["window 49"] * 3
    assert result.frame["close"].tolist() == [1.0, 2.0, 3.0]
    assert result.frame["vol"].isna().tolist() == [False, True, True]


def _quote(opening: str, close: float, cap: float | None = 50.0) -> dict[str, Any]:
    return {"timeOpen": opening, "quote": {
        "close": close, "marketCap": cap, "volume": 1_000_000.0, "circulatingSupply": 10.0,
    }}


def _window(directory: Path, name: str, rows: list[Any], stamp: int) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(json.dumps(rows), encoding="utf-8")
    os.utime(path, ns=(stamp, stamp))
    return path


def test_cmc_utc_day_and_later_valid_row_win_in_both_loaders(tmp_path: Path) -> None:
    history = tmp_path / "coinmarketcap" / "history"
    _window(history, "1_1_2.json", [
        _quote("2026-12-20T00:00:00Z", 3.0),
        _quote("2026-12-21T00:15:00+08:00", 5.0),
        _quote("2026-12-20T16:00:00Z", 0.0),
    ], 10)
    cfg = load_config("config/base.yaml")
    loaded = processor._read_cmc_history(tmp_path, 1)
    assert loaded.frame is not None
    assert loaded.frame["date"].tolist() == [pd.Timestamp("2026-12-20")]
    assert loaded.frame["price"].tolist() == [5.0]
    assert loaded.conflicting_duplicate_dates == 1
    client = CoinMarketCapClient(cfg.providers.coinmarketcap, tmp_path)
    frame = client.cached_history(1)
    assert frame["date"].dt.date.tolist() == [date(2026, 12, 20)]
    assert frame["close"].tolist() == [5.0]
    assert client.duplicate_conflicts == {1: 1}


def test_anchor_checks_newest_valid_close_even_if_its_cap_is_missing(tmp_path: Path) -> None:
    history = tmp_path / "coinmarketcap" / "history"
    day = "2026-12-21"
    _window(history, "1_a.json", [_quote(day, 4.0)], 100)
    _window(history, "1_z.json", [_quote(day, 5.0), _quote(day, 6.0, 0.0), _quote(day, 0.0)], 100)
    config = tmp_path / "config.yaml"
    config.write_text(Path("config/base.yaml").read_text().replace("raw_dir: data/raw", f"raw_dir: {tmp_path}"))
    assert refresh_daily_data._cmc_anchors_have_completed_day(str(config), date.fromisoformat(day)) == (
        False, ["bitcoin"]
    )


def test_raw_directory_scanned_once_and_append_reuses_verified_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    cfg = load_config("config/base.yaml")
    cfg.project_root = tmp_path
    cfg.start_date, cfg.end_date = "2026-12-20", "2026-12-21"
    cfg.data_quality.min_price_days = cfg.data_quality.min_market_cap_days = 2
    cfg.data_quality.cross_check_min_overlap_days = 2
    sectors = load_sector_config("config/sectors.yaml")
    raw = tmp_path / "data/raw"
    candidates = [
        {"id": s.lower(), "symbol": s, "cmc_id": i, "gateio_pair": f"{s}_USDT", "market_cap_rank": i}
        for i, s in [(1, "BTC"), (10, "ETH")]
    ]
    (raw / "coingecko").mkdir(parents=True)
    (raw / "coingecko/candidate_assets.json").write_text(json.dumps(candidates))
    history = raw / "coinmarketcap/history"
    gate = raw / "gateio/candles"
    binance = raw / "binance/candles"
    days = ["2026-12-20", "2026-12-21"]
    epochs = [int(pd.Timestamp(d, tz="UTC").timestamp()) for d in days]
    for i, s in [(1, "BTC"), (10, "ETH")]:
        _window(history, f"{i}_0_1.json", [_quote(d, float(i)) for d in days], 200)
        _window(gate, f"{s}_USDT_400.json", [[t, "1000000", str(i)] for t in epochs], 200)
        _window(binance, f"{s}USDT_a.json", [[t * 1000, 0, 0, 0, str(i), 0, 0, "1000000"] for t in epochs], 200)
    _window(history, "1_1_2.json", [_quote(days[1], 1.01)], 300)
    scans: Counter[Path] = Counter()
    reads: Counter[Path] = Counter()
    scandir, original_open = os.scandir, Path.open

    def count_scans(path: Any) -> Any:
        if isinstance(path, (str, Path)):
            scans[Path(path)] += 1
        return scandir(path)

    def count_reads(path: Path, *args: Any, **kwargs: Any) -> Any:
        if path.parent in (history, gate, binance):
            reads[path] += 1
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "scandir", count_scans)
    monkeypatch.setattr(Path, "open", count_reads)
    caplog.set_level(logging.WARNING)
    memory, _ = processor.build_processed_datasets(cfg, sectors, persist=False)
    assert not (tmp_path / "data/processed").exists()
    scans.clear()
    reads.clear()
    caplog.clear()
    original, _ = processor.build_processed_datasets(cfg, sectors)
    pd.testing.assert_frame_equal(memory, original, check_exact=True)
    assert [scans[p] for p in (history, gate, binance)] == [1, 1, 1]
    assert len(reads) == 7 and max(reads.values()) == 1
    processed = tmp_path / "data/processed"
    files = [processed / name for name in ("panel_daily.csv", "metadata.csv", "data_quality.csv")]
    expected = [path.read_bytes() for path in files]
    warnings = caplog.messages.copy()
    assert any("price 1->1.01" in s for s in warnings)
    caplog.clear()
    reads.clear()
    warm, _ = processor.build_processed_datasets(cfg, sectors)
    pd.testing.assert_frame_equal(warm, original, check_exact=True)
    assert warnings == caplog.messages
    assert not reads
    assert expected == [path.read_bytes() for path in files]
    before = {p: p.stat().st_mtime_ns for p in (processed / ".window_cache").iterdir()}
    readonly, metadata = processor.build_processed_datasets(cfg, sectors, persist=False)
    pd.testing.assert_frame_equal(readonly, original, check_exact=True)
    projected, audit_metadata = processor.build_processed_datasets(
        cfg, sectors, persist=False, market_data_only=True,
    )
    fields = ["date", "coin_id", "price", "volume_usd", "market_cap"]
    pd.testing.assert_frame_equal(projected, original[fields], check_exact=True)
    pd.testing.assert_frame_equal(audit_metadata, metadata, check_exact=True)
    with pytest.raises(ValueError, match="persist=False"):
        processor.build_processed_datasets(cfg, sectors, market_data_only=True)
    assert expected == [path.read_bytes() for path in files]
    assert not reads
    assert before == {p: p.stat().st_mtime_ns for p in (processed / ".window_cache").iterdir()}

    # An intervening revision must still appear when an append returns to the first value.
    tail = _window(history, "1_0_3.json", [_quote(days[1], 1.0)], 400)
    reads.clear()
    caplog.clear()
    amended, _ = processor.build_processed_datasets(cfg, sectors)
    assert reads == {tail: 1}
    assert any("price 1->1 (3 copies" in s for s in caplog.messages)
    assert amended.loc[amended["coin_id"] == "btc", "price"].tolist() == [1.0, 1.0]

    # A forced refresh may overwrite a file with the same name, mtime and size.
    _window(history, tail.name, [_quote(days[1], 1.1)], 400)
    changed, _ = processor.build_processed_datasets(cfg, sectors)
    assert changed.loc[changed["coin_id"] == "btc", "price"].tolist() == [1.0, 1.1]
    tail.unlink()
    restored, _ = processor.build_processed_datasets(cfg, sectors)
    pd.testing.assert_frame_equal(restored, original, check_exact=True)
    assert expected == [path.read_bytes() for path in files]


def test_completeness_scans_unsorted_history_but_only_returns_trailing_week(tmp_path: Path) -> None:
    path = tmp_path / "panel.csv"
    # The first row of the newest day and its other assets fall in separate chunks.
    old = "2023-03-01,old,1,1\n" * 35_000
    week = "".join(
        f"2026-12-{day:02},coin-{i},1000,10000\n"
        for day in range(21, 13, -1) for i in range(10)
    )
    header = "date,coin_id,volume_usd,market_cap\n"
    first, rest = week.split("\n", 1)
    path.write_text(header + first + "\n" + old + rest)
    frame = refresh_daily_data._read_completeness_panel(path)
    assert frame is not None and len(frame) == 80
    assert refresh_daily_data._panel_incomplete_reason(path) is None
    path.write_text(header + first + "\n" + old + week)
    assert "duplicate" in str(refresh_daily_data._panel_incomplete_reason(path))
    path.write_text(header + "invalid,old,100,100\n" + old + week)
    assert "invalid panel date" in str(refresh_daily_data._panel_incomplete_reason(path))


def test_regression_guard_checks_all_chunks_and_all_utc_offsets(tmp_path: Path) -> None:
    path = tmp_path / "panel.csv"
    path.write_text("date,coin_id\n" + "2026-12-20,btc\n" * 35_000 + "2026-12-20T21:00:00-08:00,btc\n")
    new = pd.DataFrame({"date": [pd.Timestamp("2026-12-20")], "coin_id": ["btc"]})
    with pytest.raises(RuntimeError, match="end date"):
        processor._guard_panel_regression(path, new)
    path.write_text("date,coin_id\n2026-12-20,eth\n" + "2026-12-20,btc\n" * 35_000)
    with pytest.raises(RuntimeError, match="eth"):
        processor._guard_panel_regression(path, new)


def test_stale_source_hidden_by_aggregate_unverified_blocks_live_handoff(tmp_path: Path) -> None:
    panel = _write_panel(tmp_path / "panel.csv", ["2026-12-21"])
    quality = tmp_path / "data_quality.csv"
    pd.DataFrame({
        "coin_id": ["btc", "eth", "old"], "crosscheck_primary_ended": [False, False, True],
        "crosscheck_reason": ["unverified", "ok", "unverified"],
        "crosscheck_gateio_reason": ["secondary_stale", "secondary_stale", "secondary_stale"],
        "crosscheck_binance_reason": ["no_overlap", "ok", "no_overlap"],
    }).to_csv(quality, index=False)
    reason = refresh_daily_data._panel_incomplete_reason(panel)
    assert reason and "btc" in reason and "eth" not in reason and "old" not in reason


def test_crosscheck_uses_last_valid_quote_after_mixed_utc_normalization() -> None:
    from atlas20.data.crosscheck import compare_daily_prices

    primary = pd.DataFrame({"date": ["2026-12-20", "2026-12-21"], "price": [10.0, 11.0]})
    secondary = pd.DataFrame({
        "date": ["2026-12-20", "2026-12-21T00:15:00+08:00", "2026-12-21T00:00:00Z"],
        "cg_price": [99.0, 10.0, 11.0],
    })
    result = compare_daily_prices(primary, secondary, min_overlap_days=2)
    assert result.passed and result.overlap_days == 2 and result.worst_gap == 0.0


def test_replacing_panel_releases_all_old_column_projections(tmp_path: Path) -> None:
    from atlas20.data.fast_panel_cache import clear_memory_panel_cache, read_panel_cached

    path = tmp_path / "panel.csv"
    path.write_text("date,coin_id,price\n2026-12-20,btc,1\n")
    clear_memory_panel_cache()
    old = weakref.ref(read_panel_cached(path, usecols=["coin_id", "price"], copy=False))
    path.write_text("date,coin_id,price\n2026-12-21,btc,2\n")
    assert read_panel_cached(path, usecols=["date"]).iloc[0, 0] == "2026-12-21"
    assert old() is None


def test_merge_supports_projection_without_date_or_audited_columns() -> None:
    days = pd.to_datetime(["2026-12-21", "2026-12-20", "2026-12-21"])
    frame = pd.DataFrame({"date": days, "label": ["old", "other", "new"]})
    merged = merge_by_fetch_order([frame], value_columns=[], columns=["label"])
    assert merged.frame.to_dict("list") == {"label": ["other", "new"]}
    assert (merged.duplicate_dates, merged.conflicting_dates, merged.examples) == (1, 0, ())


def test_mixed_utc_history_keeps_primary_over_migration_and_deduplicates_before_scoring() -> None:
    from atlas20.data.validation import summarize_market_history

    cfg = load_config("config/base.yaml")
    primary = pd.DataFrame({"date": ["2026-12-20"], "price": [1.0]})
    successor = pd.DataFrame({
        "date": ["2026-12-21T00:05:00+08:00", "2026-12-21T00:00:00Z"], "price": [2.0, 3.0],
    })
    result = processor._merge_primary_and_continuation(primary, successor)
    assert result["price"].tolist() == [1.0, 3.0]
    assert result["date"].tolist() == [pd.Timestamp("2026-12-20"), pd.Timestamp("2026-12-21")]
    history = pd.concat([successor, primary], ignore_index=True)
    checked = summarize_market_history("btc", "BTC", "Bitcoin", history, cfg.data_quality)
    assert checked.history["date"].tolist() == result["date"].tolist()
    assert checked.history["price"].tolist() == result["price"].tolist()


def test_offset_aware_request_labels_and_cmc_epoch_are_utc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from atlas20.data.binance import BinanceClient
    from atlas20.data.coinmarketcap import _to_epoch
    from atlas20.data.coinpaprika import _to_iso_date

    start = "2026-12-21T00:30:00+08:00"
    assert _to_epoch(start) == _to_epoch("2026-12-20T16:30:00Z")
    assert _to_iso_date(start) == "2026-12-20"
    cfg = load_config("config/base.yaml")
    client = BinanceClient(cfg.providers.binance, tmp_path)
    times: list[tuple[int, int]] = []

    def fake_fetch(pair: str, start_ms: int, end_ms: int) -> list[Any]:
        times.append((start_ms, end_ms))
        return []

    monkeypatch.setattr(client, "_fetch_range", fake_fetch)
    client.fetch_daily_candles("BTC", start=start, end=start)
    midnight = _to_epoch("2026-12-20") * 1000
    assert times == [(midnight, midnight + 86_400_000 - 1)]


def test_download_registers_own_windows_without_hiding_an_external_addition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from atlas20.data.raw_windows import raw_window_session

    cfg = load_config("config/base.yaml")
    history = tmp_path / "coinmarketcap/history"
    _window(history, "1_0_1.json", [_quote("2026-12-19", 1.0)], 1)
    with raw_window_session():
        client = CoinMarketCapClient(cfg.providers.coinmarketcap, tmp_path)
        assert client.cached_history(1)["close"].tolist() == [1.0]
        _window(history, "1_1_2.json", [_quote("2026-12-20", 2.0)], 2)
        monkeypatch.setattr(client, "_fetch_range", lambda *args: [_quote("2026-12-21", 3.0)])
        client.fetch_history(1, start="2026-12-21", end="2026-12-22", force=True)
        loaded = processor._read_cmc_history(tmp_path, 1)
        assert loaded.frame is not None
        assert loaded.frame["price"].tolist() == [1.0, 2.0, 3.0]


def test_window_cache_recovers_from_damage_and_backdated_insertions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from atlas20.data.raw_windows import WindowIndex

    history = tmp_path / "coinmarketcap/history"
    cache = tmp_path / "cache"
    index = WindowIndex(history)
    day = "2026-12-21"
    _window(history, "1_a.json", [_quote(day, 1.0)], 10)
    _window(history, "1_c.json", [_quote(day, 1.0)], 30)
    calls = 0
    original = index.manifest

    def count(key: str) -> Any:
        nonlocal calls
        calls += 1
        return original(key)

    monkeypatch.setattr(index, "manifest", count)

    def read() -> processor.CmcHistoryLoad:
        return processor._read_cmc_history(tmp_path, 1, index=index, cache_dir=cache)

    assert read().conflicting_duplicate_dates == 0
    calls = 0
    assert read().conflicting_duplicate_dates == 0
    assert calls == 1  # a verified hit never needs to re-stat the full history
    _window(history, "1_b.json", [_quote(day, 2.0)], 20)
    newest = read()
    assert newest.conflicting_duplicate_dates == 1
    assert newest.frame is not None and newest.frame["price"].tolist() == [1.0]
    slot, = cache.glob("*.cache")
    pristine = slot.read_bytes()
    slot.write_bytes(pristine[:-3])
    assert read().conflicting_duplicate_dates == 1
    assert slot.read_bytes() == pristine
    # A cache location that cannot be created must not block a raw rebuild.
    other = processor._read_cmc_history(tmp_path, 1, index=index, cache_dir=slot)
    assert other.frame is not None
    pd.testing.assert_frame_equal(other.frame, newest.frame, check_exact=True)


def test_binance_filters_only_the_winning_candle_and_reuses_unfiltered_cache(tmp_path: Path) -> None:
    from atlas20.data.binance import BinanceClient

    config = load_config("config/base.yaml").providers.binance
    config.min_daily_dollar_volume = 100.0
    client = BinanceClient(config, tmp_path, cache_dir=tmp_path / "cache")
    close = "0.1234567890123456789"
    _window(tmp_path / "binance/candles", "BTCUSDT_a.json", [
        [0, 0, 0, 0, close, 0, 0, "100"], [10, 0, 0, 0, "10", 0, 0, "99"],
        [20, 0, 0, 0, "bad", 0, 0, "1000"], ["bad", 0, 0, 0, "10", 0, 0, "200"],
    ], 1)
    first = client.load_daily_candles("BTC")
    assert first.empty  # A thin revision in the same payload supersedes the older print.
    pd.testing.assert_frame_equal(client.load_daily_candles("BTC"), first, check_exact=True)
    config.min_daily_dollar_volume = 99.0
    assert client.load_daily_candles("BTC")["binance_price"].tolist() == [10.0]
    assert client.duplicate_conflicts == {"BTCUSDT": 0}
    _window(tmp_path / "binance/candles", "BTCUSDT_0.json", [
        [0, 0, 0, 0, close, 0, 0, "98"],
    ], 2)
    assert client.load_daily_candles("BTC").empty
    assert client.duplicate_conflicts == {"BTCUSDT": 1}
    config.min_daily_dollar_volume = 98.0
    assert client.load_daily_candles("BTC")["binance_price"].tolist() == pd.to_numeric(pd.Series([close])).tolist()


def test_unusable_cmc_windows_do_not_certify_backfill_or_poison_cache(tmp_path: Path) -> None:
    cfg = load_config("config/base.yaml")
    history = tmp_path / "coinmarketcap/history"
    client = CoinMarketCapClient(cfg.providers.coinmarketcap, tmp_path, cache_dir=tmp_path / "cache")
    path = _window(history, "1_0_1.json", [
        None, {"timeOpen": "2026-12-21", "quote": []}, _quote("bad", 1.0),
        _quote("2026-12-21", 0.0), _quote("2026-12-21", float("inf")),
    ], 1)
    assert not client.has_backfill(1, start="2026-01-01")
    path.write_bytes(b"[{")
    assert client.cached_history(1).empty
    _window(history, path.name, [_quote("2026-12-21", 5.0)], 2)
    assert client.has_backfill(1, start="2026-01-01")
    assert client.cached_history(1)["close"].tolist() == [5.0]


def test_downloader_and_panel_share_cmc_reads_and_cap_revisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from atlas20.data.raw_windows import raw_window_session

    cfg = load_config("config/base.yaml")
    history, cache = tmp_path / "coinmarketcap/history", tmp_path / "cache"
    initial = _window(history, "1_a.json", [
        _quote("2026-12-19", 1.0), _quote("2026-12-20", 2.0), _quote("2026-12-21", 3.0, 0.0),
    ], 1)
    original_read = Path.read_bytes
    reads: list[Path] = []

    def read(path: Path) -> bytes:
        if path.parent == history:
            reads.append(path)
        return original_read(path)

    monkeypatch.setattr(Path, "read_bytes", read)
    with raw_window_session():
        client = CoinMarketCapClient(cfg.providers.coinmarketcap, tmp_path, cache_dir=cache)
        downloaded = client.cached_history(1)
        assert downloaded["market_cap"].isna().tolist() == [False, False, True]
        loaded = processor._read_cmc_history(tmp_path, 1, cache_dir=cache)
        assert loaded.frame is not None and pd.isna(loaded.frame["market_cap"].iloc[-1])
        assert reads == [initial]

        appended = _window(history, "1_b.json", [_quote("2026-12-20", 4.0, None)], 2)
        revised = client.cached_history(1)
        assert revised["close"].tolist() == [1.0, 4.0, 3.0]
        assert revised["market_cap"].isna().tolist() == [False, True, True]
        assert client.duplicate_conflicts[1] == 1
        updated = processor._read_cmc_history(tmp_path, 1, cache_dir=cache)
        assert updated.frame is not None and updated.frame["price"].tolist() == [1.0, 4.0, 3.0]
        assert updated.conflicting_duplicate_dates == 1
        assert reads == [initial, appended]

        # There is only one projection to invalidate and rebuild.
        slot, = cache.glob("*.cache")
        slot.unlink()
        _window(history, "1_c.json", [_quote("2026-12-22", 6.0)], 3)
        assert client.cached_history(1)["close"].tolist() == [1.0, 4.0, 3.0, 6.0]
        restored = processor._read_cmc_history(tmp_path, 1, cache_dir=cache)
        assert restored.frame is not None and restored.frame["price"].tolist() == [1.0, 4.0, 3.0, 6.0]
        assert restored.conflicting_duplicate_dates == 1


@pytest.mark.parametrize(("age", "lag"), [(8, True), (9, False)])
@pytest.mark.parametrize("cap", [None, 0.0, -1.0, float("inf")])
def test_cmc_provisional_cap_retry_uses_utc_and_recent_positive_caps(
    age: int, lag: bool, cap: float | None,
) -> None:
    from atlas20.data.coinmarketcap import _frame_from_rows

    end = pd.Timestamp("2026-12-23", tz="UTC")
    frame = _frame_from_rows([
        _quote((end - pd.Timedelta(days=age)).isoformat(), 2.0),
        _quote("2026-12-23T00:01:00+08:00", 3.0, cap),
    ])
    assert frame["close"].tolist() == [2.0, 3.0] and pd.isna(frame["market_cap"].iloc[-1])
    assert CoinMarketCapClient._lags_last_completed_day(frame, int(end.timestamp())) is lag


def test_cmc_same_name_provisional_cap_is_replaced_on_retry(tmp_path: Path) -> None:
    from unittest.mock import Mock

    cfg = load_config("config/base.yaml").providers.coinmarketcap
    client = CoinMarketCapClient(cfg, tmp_path, cache_dir=tmp_path / "cache")
    end = pd.Timestamp("2026-12-23", tz="UTC")
    start = end - pd.Timedelta(days=cfg.tail_refresh_days)
    provisional = [_quote("2026-12-21", 2.0), _quote("2026-12-22", 3.0, None)]
    revised = [_quote("2026-12-21", 2.0), _quote("2026-12-22", 4.0, 50.0)]
    fetch = Mock(side_effect=[provisional, revised])
    client._fetch_range = fetch  # type: ignore[method-assign]
    first = client.ensure_history(1, start=start, end=end)
    assert pd.isna(first["market_cap"].iloc[-1])
    second = client.ensure_history(1, start=start, end=end)
    assert second["market_cap"].iloc[-1] == 50.0 and second["close"].iloc[-1] == 4.0
    pd.testing.assert_frame_equal(client.ensure_history(1, start=start, end=end), second, check_exact=True)
    assert fetch.call_count == 2


@pytest.mark.parametrize("provider", ["gateio", "binance", "kucoin", "coinpaprika"])
@pytest.mark.parametrize(("age", "historical", "calls"), [
    (None, False, 2), (0, False, 1), (1, False, 2), (7, False, 2), (8, False, 1), (1, True, 1),
])
def test_secondary_retries_only_empty_and_provisional_windows(
    tmp_path: Path, provider: str, age: int | None, historical: bool, calls: int,
) -> None:
    from unittest.mock import Mock

    from atlas20.config import latest_completed_utc_day
    from atlas20.data.binance import BinanceClient
    from atlas20.data.coinpaprika import CoinPaprikaClient
    from atlas20.data.gateio import GateIOClient
    from atlas20.data.kucoin import KuCoinClient

    providers = load_config("config/base.yaml").providers
    end = latest_completed_utc_day() - pd.Timedelta(days=int(historical))
    start = end - pd.Timedelta(days=30)
    client: Any
    if provider == "gateio":
        client = GateIOClient(providers.gateio, tmp_path)
    elif provider == "binance":
        client = BinanceClient(providers.binance, tmp_path)
    elif provider == "kucoin":
        client = KuCoinClient(providers.kucoin, tmp_path)
    else:
        client = CoinPaprikaClient(providers.coinpaprika, tmp_path)
    client.config.rate_limit_seconds = 0.0
    fetch = client.fetch_daily_history if provider == "coinpaprika" else client.fetch_daily_candles

    def payload(days: list[int]) -> object:
        rows: list[Any] = []
        for offset in days:
            day = (end - pd.Timedelta(days=offset)).tz_localize("UTC")
            epoch = int(day.timestamp())
            if provider == "coinpaprika":
                rows.append({"timestamp": day.tz_convert("US/Pacific").isoformat(), "price": 10})
            elif provider == "binance":
                rows.append([epoch * 1000, 0, 0, 0, "10", 0, 0, "1000000"])
            else:
                rows.append([str(epoch), "1000000", "10", 0, 0, 0, "1000000"])
        return {"code": "200000", "data": rows} if provider == "kucoin" else rows

    response = Mock(ok=True, status_code=200)
    response.json.side_effect = [payload([] if age is None else [age, 20]), payload([0, 1])]
    client.session.get = Mock(return_value=response)
    fetch("BTC", start=start, end=end)
    if age is None:
        assert not list(tmp_path.rglob("*.json"))
    result = fetch("BTC", start=start, end=end)
    assert client.session.get.call_count == calls
    assert result["date"].max() == end - pd.Timedelta(days=(age or 0) if calls == 1 else 0)


def test_secondary_cache_requires_a_valid_target_when_any_row_is_recent(tmp_path: Path) -> None:
    from atlas20.config import latest_completed_utc_day
    from atlas20.data.raw_windows import cached_daily_rows

    path = tmp_path / "candles.json"
    end = latest_completed_utc_day()
    target = int(end.tz_localize("UTC").timestamp())
    day = 86_400

    def cached(*rows: list[Any]) -> list[Any] | None:
        path.write_text(json.dumps(rows), encoding="utf-8")
        return cached_daily_rows(path, end, units_per_day=day)

    old = [target - 8 * day, 0, "10"]
    today = [target, 0, "11"]
    future = [target + day, 0, "12"]
    assert cached(old) == [old]
    assert cached([target - 8 * day, 0, 0]) is None
    assert cached([target - 7 * day], old) is None
    assert cached(old, [target]) is None
    assert cached(old, [target, 0, True]) is None
    assert cached(old, [target + day, 0, "NaN"]) is None
    assert cached(future) is None
    assert cached(old, future) is None
    assert cached(today, future, old) == [today, future, old]
    # Gate.io's low cannot stand in for a missing close on a short candle.
    assert cached(old, [target, 0, "NaN", 12, 9]) is None


@pytest.mark.parametrize(("age", "hole", "force", "ended", "span"), [
    (1, None, False, False, 15), (30, None, False, False, 44), (31, None, False, False, 490),
    (1, 0, False, False, 490), (1, 90, False, False, 490), (1, 480, False, False, 25),
    (1, None, True, False, 490), (1, None, False, True, 490),
])
def test_venue_restatement_requires_real_contiguous_coverage_and_keeps_the_prefix(
    age: int, hole: int | None, force: bool, ended: bool, span: int,
) -> None:
    from unittest.mock import Mock

    end = pd.Timestamp("2026-12-22")
    start = end - pd.Timedelta(days=490)
    days = pd.date_range(start, end)
    cached = days[:-age]
    if hole is not None:
        cached = cached.delete(hole)
    client = Mock()
    client.continuation_symbol.return_value = None
    client.cached_candles_for_refresh.return_value = pd.DataFrame({"date": cached, "gate_price": 2.0}), cached
    client.fetch_daily_candles.return_value = pd.DataFrame({"date": days[-span - 1:], "gate_price": 3.0})
    frame = processor._fetch_venue_window(client, "BTC", start=start, end=end, force=force, feed_ended=ended)
    client.fetch_daily_candles.assert_called_once_with("BTC", start=days[-span - 1], end=end, force=force)
    assert frame["date"].tolist() == days.tolist()
    assert frame["gate_price"].tolist() == [2.0] * (490 - span) + [3.0] * (span + 1)
    assert client.cached_candles_for_refresh.call_count == int(not force and not ended)


def test_thin_binance_days_cover_downloads_without_certifying_prices(tmp_path: Path) -> None:
    from unittest.mock import patch

    from atlas20.data.binance import BinanceClient

    config = load_config("config/base.yaml").providers.binance
    config.min_daily_dollar_volume = 100.0
    client = BinanceClient(config, tmp_path, cache_dir=tmp_path / "slots")
    days = pd.date_range("2025-06-01", periods=491)
    raw = [[int(d.timestamp() * 1000), 0, 0, 0, 9, 0, 0, 100] for d in days[:-1]]
    raw[40][-1] = 50
    _window(tmp_path / "binance/candles", "BTCUSDT_a.json", raw, 1)
    fresh = [*raw[-15:], [int(days[-1].timestamp() * 1000), 0, 0, 0, 9, 0, 0, 100]]
    fresh[-2] = [*fresh[-2][:-1], 50]
    with patch.object(client, "_fetch_range", return_value=fresh) as request:
        frame = processor._fetch_venue_window(
            client, "BTC", start=days[0], end=days[-1], force=False, feed_ended=False,
        )
    assert request.call_args.args[1] == int(days[-16].timestamp() * 1000)
    assert frame["date"].tolist() == days.delete([40, 489]).tolist()
    pd.testing.assert_frame_equal(client.load_daily_candles("BTC"), frame, check_exact=True)


def test_sidecar_publication_skips_read_only_and_failed_atomic_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = tmp_path / "slots"
    cache.mkdir()
    _window(tmp_path / "coinmarketcap/history", "1_0_1.json", [_quote("2026-12-21", 1.0)], 1)
    cache.chmod(0o555)
    try:
        assert processor._read_cmc_history(tmp_path, 1, cache_dir=cache).frame is not None
        assert not list(cache.iterdir())
    finally:
        cache.chmod(0o755)

    def fail_replace(*args: object) -> None:
        raise OSError("read-only filesystem")

    monkeypatch.setattr(Path, "replace", fail_replace)
    assert processor._read_cmc_history(tmp_path, 1, cache_dir=cache).frame is not None
    assert not list(cache.iterdir())


def test_panel_cache_never_leaves_partial_files_or_writes_under_read_only_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from atlas20.data.fast_panel_cache import clear_memory_panel_cache, read_panel_cached

    panel = _write_panel(tmp_path / "panel.csv", ["2026-12-20"])
    parent = tmp_path / "readonly"
    parent.mkdir()
    parent.chmod(0o555)
    try:
        assert len(read_panel_cached(panel, cache_dir=parent / "cache")) == 1
        assert not list(parent.iterdir())
    finally:
        parent.chmod(0o755)

    def fail(*args: object) -> None:
        raise OSError("read-only filesystem")

    clear_memory_panel_cache()
    monkeypatch.setattr(os, "replace", fail)
    assert len(read_panel_cached(panel, cache_dir=parent)) == 1
    assert not list(parent.iterdir())


def test_three_cmc_audits_share_utc_revisions_and_invalidate_same_mtime_edits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from atlas20.derivatives.l107_shadow import build_cmc_daily_ohlcv
    from atlas20.universe.builder import prepare_market_data
    from scripts.audit_data_chain import _scan_cmc_cache_single_pass
    from scripts.audit_market_cap_gaps import build_market_cap_gap_evidence

    history = tmp_path / "coinmarketcap/history"
    panel = pd.DataFrame({
        "date": pd.date_range("2026-12-20", periods=2), "coin_id": "bitcoin", "symbol": "BTC",
        "price": 5.0, "volume_usd": 100.0, "market_cap": [np.nan, 50.0],
    })
    meta = pd.DataFrame({"symbol": ["BTC"], "name": ["Bitcoin"]}, index=pd.Index(["bitcoin"], name="coin_id"))
    market = prepare_market_data(panel, meta, load_config("config/base.yaml"))

    def candle(price: float, cap: float | None) -> dict[str, Any]:
        row = _quote("2026-12-21T00:30:00+08:00", price, cap)
        row["quote"].update(open=4, high=10, low=1, circulatingSupply=0 if cap == 0 else 10)
        return row

    older = _window(history, "1_2_3.json", [candle(9.0, 1e11)], 1_000_000_001)
    newer = _window(history, "1_0_4.json", [candle(8.0, 80.0), candle(5.0, 0.0)], 1_000_000_002)
    original = Path.open
    reads: list[str] = []

    def track(path: Path, *args: Any, **kwargs: Any) -> Any:
        if path.parent == history and (not args or "r" in args[0]):
            reads.append(path.name)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", track)
    scan = _scan_cmc_cache_single_pass([newer, older])
    assert scan[5].get(("2026-12-20", 1), 0.0) == 0.0
    assert scan[3] == {1: pd.Timestamp("2026-12-20")}
    evidence, summary = build_market_cap_gap_evidence(panel, history_dir=history, cmc_ids={"BTC": 1})
    assert summary["passed"] and evidence["raw_file"].tolist() == [newer.name]
    shadow = build_cmc_daily_ohlcv(market, panel, raw_dir=tmp_path, cmc_ids={"bitcoin": 1})
    assert shadow.close.iloc[0, 0] == 5.0 and pd.isna(shadow.close.iloc[1, 0])
    assert reads == [older.name, newer.name]
    _window(history, newer.name, [candle(8.0, 80.0), candle(6.0, 0.0)], 1_000_000_002)
    edited = build_cmc_daily_ohlcv(market, panel, raw_dir=tmp_path, cmc_ids={"bitcoin": 1})
    assert edited.close.iloc[0, 0] == 6.0
    newest = _window(history, "1_1_4.json", [candle(7.0, 70.0)], 1_000_000_002)
    reads.clear()
    revised = _scan_cmc_cache_single_pass([newer, newest, older])
    assert revised[5] == {("2026-12-20", 1): 70.0}
    assert revised[4][0] and reads == [newest.name]
    newest.unlink()
    assert _scan_cmc_cache_single_pass([older])[5] == {("2026-12-20", 1): 1e11}


def test_audit_retains_only_daily_leaders_after_resolving_all_revisions(tmp_path: Path) -> None:
    from scripts.audit_data_chain import _scan_cmc_cache_single_pass

    files = [
        _window(tmp_path, "1_2_3.json", [_quote("2026-12-20", 5.0, 500.0)], 1),
        _window(tmp_path, "1_0_4.json", [_quote("2026-12-20", 5.0, None)], 2),
        _window(tmp_path, "2_0_4.json", [_quote("2026-12-20", 5.0, 25.0)], 3),
        _window(tmp_path, "3_0_4.json", [_quote("2026-12-20", 5.0, 20.0)], 3),
        _window(tmp_path, "4_0_4.json", [_quote("2026-12-20", 5.0, 25.0)], 3),
    ]
    store = tmp_path / "audit"
    full = _scan_cmc_cache_single_pass(files, cache_path=store)
    top = _scan_cmc_cache_single_pass(files[::-1], cache_path=store, rank_limit=1)
    assert top[:5] == full[:5]
    assert top[5] == {("2026-12-20", 2): 25.0}
    assert len(full[5]) == 3
    for slot in (tmp_path / "audit.d").glob("*.cache"):
        slot.write_bytes(b"torn")
    assert _scan_cmc_cache_single_pass(files, cache_path=store) == full


def test_venue_audit_cache_replays_only_changed_inputs_and_respects_floor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scripts.audit_data_chain import _scan_venue_cache

    candles, cache = tmp_path / "candles", tmp_path / "audit"
    first = _window(candles, "A_1.json", [[0, 0, 0, 0, 1, 0, 0, 100]], 1)
    empty = _window(candles, "B_1.json", [], 2)
    original = Path.read_bytes
    reads: list[Path] = []

    def read(path: Path) -> bytes:
        if path.parent == candles:
            reads.append(path)
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", read)
    assert _scan_venue_cache(candles, cache, floor=100) == (2, [], [empty.name], [], {"A"})
    assert _scan_venue_cache(candles, cache, floor=100) == (2, [], [empty.name], [], {"A"})
    last = _window(candles, "A_2.json", [[0, 0, 0, 0, 1, 0, 0, 80]], 3)
    assert _scan_venue_cache(candles, cache, floor=100) == (3, [], [empty.name], [last.name], {"A"})
    assert reads == [first, empty, last]
    assert _scan_venue_cache(candles, cache, floor=80)[3] == []
    first.write_bytes(b"[")
    assert _scan_venue_cache(candles, cache, floor=100) == (3, [first.name], [empty.name], [last.name], set())
    first.unlink()
    assert _scan_venue_cache(candles, cache) == (2, [], [empty.name], [], set())


def test_audit_panel_comparison_aligns_utc_dates_and_counts_duplicate_keys() -> None:
    from scripts.audit_data_chain import panel_drift

    persisted = pd.DataFrame({
        "coin_id": ["btc", "eth"],
        "date": ["2026-12-20T02:00:00+08:00", "2026-12-19"],
        "price": [1.0, 2.0],
    })
    rebuilt = persisted.assign(date=pd.Timestamp("2026-12-19"))
    assert panel_drift(persisted, rebuilt)[0]
    assert panel_drift(persisted, rebuilt.iloc[::-1])[0]
    duplicated = pd.concat([rebuilt, rebuilt.iloc[:1]], ignore_index=True)
    ok, detail = panel_drift(duplicated, rebuilt)
    assert not ok and "rows only in the persisted panel=1" in detail
    ok, detail = panel_drift(rebuilt, duplicated)
    assert not ok and "rows only in the rebuild=1" in detail


def test_audits_normalize_mixed_dates_to_the_same_utc_day() -> None:
    from scripts.audit_market_cap_gaps import _parse_panel_dates

    from atlas20.derivatives.l107_shadow import _as_naive_day_index

    stamps = ["2026-12-19", "2026-12-20T02:00:00+08:00", "12/19/2026"]
    days = _parse_panel_dates(pd.Series(stamps))
    assert days.dt.strftime("%Y-%m-%d").tolist() == ["2026-12-19"] * 3
    assert _as_naive_day_index(pd.Index(stamps)).tolist() == [pd.Timestamp("2026-12-19")] * 3


def test_readiness_checks_true_utc_max_even_if_fast_tail_misses_an_interior_day(tmp_path: Path) -> None:
    panel = tmp_path / "panel.csv"
    header = "date,coin_id,volume_usd,market_cap\n"
    historical = "2020-01-01,btc,100,1000\n" * 20_000
    week = "".join(
        f"2026-10-{day:02},coin-{i},100,1000\n" for day in range(9, 17) for i in range(10)
    )
    # The target day is October 15. A complete October 16 is hidden before the tail.
    future = week[week.index("2026-10-16"):]
    panel.write_text(header + historical + future + historical + week.removesuffix(future))
    ready, reason = refresh_daily_data._panel_ready(panel, pd.Timestamp("2026-10-16T03:05:00Z"))
    assert not ready and reason is not None


def test_coingecko_deduplicates_each_midnight_series_before_joining() -> None:
    from atlas20.data.coingecko import daily_closes_from_market_chart

    midnight = int(pd.Timestamp("2026-12-21T00:00:00Z").timestamp() * 1000)
    # Mixed numeric and string timestamps can multiply rows or fail pandas' join.
    payload = {
        "prices": [[midnight, 1.0]] * 100 + [[str(midnight), 2.0], [midnight + 1, 99.0]],
        "market_caps": [[midnight, 5.0]] * 100 + [[midnight, 10.0]],
        "total_volumes": [[str(midnight), 10.0]] * 100 + [[midnight, 12.0]],
    }
    frame = daily_closes_from_market_chart(payload)
    assert frame.to_dict("records") == [{
        "date": pd.Timestamp("2026-12-20"), "cg_price": 2.0, "cg_market_cap": 10.0, "cg_volume_usd": 12.0,
    }]


def test_feed_ended_compares_utc_days_even_when_local_timestamps_sort_differently() -> None:
    history = pd.DataFrame({"date": ["2026-12-15T20:00:00-08:00", "2026-12-16T00:00:00+08:00"]})
    assert processor._last_print_date(history) == pd.Timestamp("2026-12-16")
    assert not processor._feed_ended(history, pd.Timestamp("2026-12-24T02:00:00+08:00"))
    assert processor._feed_ended(history, pd.Timestamp("2026-12-24T02:00:00Z"))


@pytest.mark.parametrize("damaged", ["panel.csv", "data_quality.csv"])
def test_readiness_rejects_an_unreadable_panel_or_audit_despite_a_current_tail(
    tmp_path: Path, damaged: str,
) -> None:
    panel = tmp_path / "panel.csv"
    # A valid date probe must not hide a damaged interior record in either file.
    history = "2025-01-01,btc,100,1000\n" * 20_000
    week = "".join(
        f"2026-10-{day:02},coin-{i},100,1000\n" for day in range(8, 16) for i in range(10)
    )
    panel.write_text("date,coin_id,volume_usd,market_cap\n" + history + week)
    quality = tmp_path / "data_quality.csv"
    quality.write_text("coin_id,crosscheck_reason,crosscheck_primary_ended\nbtc,ok,False\n")
    now = pd.Timestamp("2026-10-16T03:05:00Z")
    assert refresh_daily_data._panel_ready(panel, now) == (True, None)
    target = tmp_path / damaged
    raw = target.read_bytes()
    i = raw.index(b"btc", 20_000 if target == panel else 0)
    target.write_bytes(raw[:i] + b"b\xffc" + raw[i + 3:])
    assert refresh_daily_data.panel_end_date(panel) == date(2026, 10, 15)
    ready, reason = refresh_daily_data._panel_ready(panel, now)
    assert not ready and reason and damaged in reason


def test_unusable_last_coingecko_price_cannot_freeze_a_fresh_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from atlas20.data.coingecko import CoinGeckoClient

    config = load_config("config/base.yaml").providers.coingecko
    client = CoinGeckoClient(config, tmp_path)
    midnight = int(pd.Timestamp("2026-12-22T00:00:00Z").timestamp() * 1000)
    chart = client._cache_path("market_chart", "bitcoin_365d.json")
    chart.write_text(json.dumps({"prices": [[midnight - 86_400_000, 2.0], [midnight, "inf"]]}))

    def fetch(**kwargs: Any) -> dict[str, Any]:
        assert kwargs["force"]
        return {"prices": [[midnight, 3.0]]}

    monkeypatch.setattr(client, "_request_json", fetch)
    result = client.fetch_daily_market_chart("bitcoin", 365, min_latest_date="2026-12-21")
    assert result["cg_price"].tolist() == [3.0]


def test_paprika_catalog_streams_exact_json_and_keeps_previous_file_on_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from atlas20.config import CoinPaprikaConfig
    from atlas20.data.coinpaprika import CoinPaprikaClient

    client = CoinPaprikaClient(CoinPaprikaConfig(rate_limit_seconds=0.0), tmp_path)
    payload = [{"id": f"{i}-测试", "rank": i, "active": True} for i in range(1000)]
    expected = json.dumps(payload, indent=2).encode()
    response = SimpleNamespace(ok=True, json=lambda: payload)
    monkeypatch.setattr(client.session, "get", lambda *args, **kwargs: response)

    def no_full_string(*args: Any, **kwargs: Any) -> None:
        pytest.fail("the catalog must not allocate a second full JSON string")

    monkeypatch.setattr(json, "dumps", no_full_string)
    assert client.fetch_coins(force=True) == payload
    catalog = tmp_path / "coinpaprika/catalog/coins.json"
    assert catalog.read_bytes() == expected

    def fail_after_first_row(data: object, stream: Any, **kwargs: Any) -> None:
        stream.write("[{}")
        raise OSError("disk full")

    monkeypatch.setattr(json, "dump", fail_after_first_row)
    with pytest.raises(OSError, match="disk full"):
        client.fetch_coins(force=True)
    assert catalog.read_bytes() == expected
    assert list(catalog.parent.iterdir()) == [catalog]


def test_raw_rewrite_during_merge_does_not_publish_a_mixed_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    history, cache = tmp_path / "coinmarketcap/history", tmp_path / "cache"
    window = _window(history, "1_0_1.json", [_quote("2026-12-21", 1.0)], 1)
    original = Path.read_bytes

    def rewrite_after_read(path: Path) -> bytes:
        data = original(path)
        if path == window:
            _window(history, path.name, [_quote("2026-12-21", 2.0)], 2)
        return data

    monkeypatch.setattr(Path, "read_bytes", rewrite_after_read)
    with pytest.raises(RuntimeError, match="changed while reading"):
        processor._read_cmc_history(tmp_path, 1, cache_dir=cache)
    assert not list(cache.glob("*.cache"))


@pytest.mark.parametrize("seed", [10, 23, 81])
def test_streaming_merge_matches_full_stack_rows_and_conflict_evidence(seed: int) -> None:
    rng = np.random.default_rng(seed)
    days = pd.date_range("2026-12-01", periods=20)
    windows = [pd.DataFrame({
        "date": days.take(rng.integers(0, len(days), 45)),
        "close": rng.choice([2.0, 2.01, 3.14, np.nan], 45),
        "volume": rng.choice([-0.0, 0.0, 1e-12, 1e15, np.nan], 45),
        "file": i,
    }) for i in range(30)]
    stack = pd.concat(windows, ignore_index=True).sort_values("date", kind="stable")
    expected = stack.drop_duplicates("date", keep="last").reset_index(drop=True)
    columns = ["close", "volume"]
    actual = merge_by_fetch_order(iter(windows), value_columns=columns)
    pd.testing.assert_frame_equal(actual.frame, expected, check_exact=True)
    for col in columns:
        assert actual.frame[col].to_numpy().tobytes() == expected[col].to_numpy().tobytes()
    examples: list[str] = []
    duplicates = 0
    for day, group in stack.groupby("date"):
        duplicates += int(len(group) > 1)
        changes = [
            f"{col} {group[col].iloc[0]:.6g}->{group[col].iloc[-1]:.6g}"
            for col in columns if group[col].nunique(dropna=False) > 1
        ]
        if changes:
            examples.append(f"{day.date()}: " + ", ".join(changes) + f" ({len(group)} copies, oldest->newest)")
    assert actual.duplicate_dates == duplicates
    assert actual.conflicting_dates == len(examples)
    assert actual.examples == tuple(examples[:3])
