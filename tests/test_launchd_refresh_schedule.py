"""There is no independent production data/signal timer to race execution."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_separate_refresh_and_signal_jobs_are_retired() -> None:
    assert not (ROOT / "ops/com.atlas20.daily-refresh.plist").exists()
    assert not (ROOT / "ops/com.atlas20.derivatives-refresh.plist").exists()
    assert not (ROOT / "ops/run_derivatives_data.sh").exists()
    assert not (ROOT / "ops/run_derivatives_data_inner.sh").exists()
    assert not (ROOT / "ops/run_derivatives_signal.sh").exists()
    assert (ROOT / "ops/com.atlas20.derivatives-prepare.plist").is_file()


def test_daily_refresh_runs_inside_the_single_execution_chain() -> None:
    wrapper = (ROOT / "ops/run_derivatives_daily.sh").read_text()
    assert '/usr/bin/make "$LIVE_TARGET"' in wrapper
    assert "run_node_deadline" not in wrapper
    assert "data_ready_receipt" not in wrapper
