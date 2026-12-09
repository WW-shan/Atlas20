"""The refresh job must be overlap-free and free on a day that needs no work.

The daily refresh is part of one sequential production chain. Its panel lock
still prevents overlapping writers, and a current panel skips redundant work.
There is no arbitrary wall-clock cutoff: true provider failures stop the chain.
"""

from __future__ import annotations

from filelock import FileLock
from pathlib import Path

import pandas as pd

from scripts import refresh_daily_data


def _write_panel(path: Path, days: list[str]) -> Path:
    pd.DataFrame({"date": days}).to_csv(path, index=False)
    return path


def _args(tmp_path: Path, panel: Path, *, force: bool = False, **overrides) -> list[str]:
    argv = {
        "--panel": str(panel),
        "--lock": str(tmp_path / "refresh.lock"),
        "--now": "2026-10-16T03:05:00+00:00",
    }
    argv.update(overrides)
    args = [item for pair in argv.items() for item in pair]
    if force:
        args.append("--force")
    return args


def test_current_panel_skips_the_download(tmp_path: Path, monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        refresh_daily_data,
        "run_refresh",
        lambda config, *, force=False: calls.append(config),
    )
    panel = _write_panel(tmp_path / "panel.csv", ["2026-10-14", "2026-10-15"])

    assert refresh_daily_data.main(_args(tmp_path, panel)) == 0
    assert calls == [], "a current panel must not pay for a redundant refresh"


def test_lagging_panel_refreshes(tmp_path: Path, monkeypatch) -> None:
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
    tmp_path: Path, monkeypatch
) -> None:
    """A partial provider day must fail the data node, not become a stale handoff."""

    panel = _write_panel(tmp_path / "panel.csv", ["2026-10-14"])

    def fake_refresh(_config: str, *, force: bool = False) -> None:
        # The build leaves the panel short because a live asset is unverified.
        _write_panel(panel, ["2026-10-14"])

    monkeypatch.setattr(refresh_daily_data, "run_refresh", fake_refresh)

    code = refresh_daily_data.main(_args(tmp_path, panel))

    assert code == 3


def test_missing_panel_refreshes(tmp_path: Path, monkeypatch) -> None:
    calls: list[str] = []
    panel = tmp_path / "absent.csv"

    def fake_refresh(config: str, *, force: bool = False) -> None:
        calls.append(config)
        _write_panel(panel, ["2026-10-15"])

    monkeypatch.setattr(refresh_daily_data, "run_refresh", fake_refresh)

    assert refresh_daily_data.main(_args(tmp_path, panel)) == 0
    assert calls == ["config/base.yaml"]


def test_sibling_refresh_blocks_a_second_download(tmp_path: Path, monkeypatch) -> None:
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


def test_freshness_is_rechecked_after_the_lock_is_taken(tmp_path: Path, monkeypatch) -> None:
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


def test_force_refresh_reaches_the_provider_downloader(tmp_path: Path, monkeypatch) -> None:
    calls: list[tuple[str, bool]] = []
    panel = _write_panel(tmp_path / "panel.csv", ["2026-10-15"])

    monkeypatch.setattr(
        refresh_daily_data,
        "run_refresh",
        lambda config, *, force=False: calls.append((config, force)),
    )

    assert refresh_daily_data.main(_args(tmp_path, panel, force=True)) == 0
    assert calls == [("config/base.yaml", True)]


def test_run_refresh_passes_force_to_download_data(monkeypatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(
        refresh_daily_data.download_data,
        "main",
        lambda args: calls.append(args),
    )
    monkeypatch.setattr(refresh_daily_data.build_datasets, "main", lambda args: None)

    refresh_daily_data.run_refresh("config/base.yaml", force=True)

    assert calls == [["--config", "config/base.yaml", "--force"]]


def test_panel_path_for_resolves_the_config_path() -> None:
    resolved = refresh_daily_data.panel_path_for("config/base.yaml")

    assert resolved.name == "panel_daily.csv"
    assert resolved.parent.name == "processed"
