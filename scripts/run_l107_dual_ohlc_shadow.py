"""Read-only prospective dual-OHLC shadow monitor CLI for ``L107-Shadow``.

Evaluates ``PR2026-12-L107-PURELONG-MINCORE-DUALOHLC-SHADOW``
(``Syn_MinCore_M23b_R4d``, ``0`` extra DOF) across both causal OHLCV arms
(``cmc_daily_ohlcv`` and ``bitget_1h_perp_ohlc``) alongside the frozen
``L106-Smooth`` live control, writing isolated shadow artifacts to
``reports/l107_shadow_mincore/`` without placing orders or touching any live
track state.
"""

# ruff: noqa: E402

from __future__ import annotations

import argparse
from collections.abc import Sequence
import os
from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_ROOT / "src"
for _candidate in (PROJECT_ROOT, SRC_DIR):
    if str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))

from atlas20.derivatives.l107_shadow import (
    ARM_BITGET_1H_PERP_OHLC,
    ARM_CMC_DAILY_OHLCV,
    ARM_L106_SMOOTH_CONTROL,
    L107_SHADOW_SPEC_ID,
    MIN_PROSPECTIVE_DAYS_DEFAULT,
    PROSPECTIVE_START_DEFAULT,
    L107ShadowRunResult,
    run_l107_dual_ohlc_shadow,
)
from atlas20.logging_utils import configure_logging

DEFAULT_RAW_DIR = Path("data/raw/bitget_derivatives/merged_oos_20261112")
DEFAULT_WARMUP_RAW_DIR = Path("data/raw/bitget_derivatives/merged_20261009")
DEFAULT_WARMUP_MARKET_RAW_DIR = Path("data/raw/bitget_derivatives/merged_market_20261009")
DEFAULT_TOP50_READINESS = Path("reports/top50_data_readiness/latest_ready.json")
DEFAULT_OUTPUT_DIR = Path("reports/l107_shadow_mincore")


def build_arg_parser() -> argparse.ArgumentParser:
    """Construct CLI parser for the isolated ``L107-Shadow`` dual-OHLC monitor."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--project-root",
        type=Path,
        default=PROJECT_ROOT,
        help="Atlas20 repository root (default: %(default)s)",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("config/base.yaml"),
        help="Research config YAML path (default: %(default)s)",
    )
    parser.add_argument(
        "--raw-dir",
        type=Path,
        default=DEFAULT_RAW_DIR,
        help="Bitget mark/funding OOS raw directory (default: %(default)s)",
    )
    parser.add_argument(
        "--warmup-raw-dir",
        type=Path,
        default=DEFAULT_WARMUP_RAW_DIR,
        help="Bitget mark warmup raw directory (default: %(default)s)",
    )
    parser.add_argument(
        "--market-raw-dir",
        type=Path,
        default=DEFAULT_RAW_DIR,
        help="Bitget 1h *_market.csv OOS raw directory (default: %(default)s)",
    )
    parser.add_argument(
        "--warmup-market-raw-dir",
        type=Path,
        default=DEFAULT_WARMUP_MARKET_RAW_DIR,
        help="Bitget 1h *_market.csv warmup raw directory (default: %(default)s)",
    )
    parser.add_argument(
        "--top50-readiness",
        type=Path,
        default=DEFAULT_TOP50_READINESS,
        help="Point-in-time executable Top-20 readiness JSON (default: %(default)s)",
    )
    parser.add_argument(
        "--end-date",
        type=str,
        default=None,
        help="Optional inclusive signal end date YYYY-MM-DD (default: latest completed day)",
    )
    parser.add_argument(
        "--gross-guard-schedule", choices=("execution_hour_only", "hourly"), default="execution_hour_only",
        help="Clock for discretionary exposure reductions. Stops and liquidations remain hourly.",
    )
    parser.add_argument(
        "--prospective-start",
        type=str,
        default=PROSPECTIVE_START_DEFAULT,
        help="Pre-declared prospective OOS gate start date (default: %(default)s)",
    )
    parser.add_argument(
        "--min-prospective-days",
        type=int,
        default=MIN_PROSPECTIVE_DAYS_DEFAULT,
        help="Minimum prospective days required by 2027 gate (default: %(default)s)",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help=f"Output directory for isolated shadow reports (default: {DEFAULT_OUTPUT_DIR})",
    )
    parser.add_argument(
        "--no-write",
        action="store_true",
        help="Evaluate in memory without writing CSV/JSON artifacts to disk.",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress human-readable console summary table.",
    )
    return parser


def _resolve_cli_path(root: Path, candidate: Path) -> Path:
    return candidate.expanduser().resolve() if candidate.is_absolute() else (root / candidate).resolve()


def run_from_args(argv: Sequence[str] | None = None) -> L107ShadowRunResult:
    """Parse CLI arguments, enforce ``PYTEST_CURRENT_TEST`` safety, and run ``L107-Shadow``."""
    parser = build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    configure_logging("WARNING" if args.quiet else "INFO")

    root = Path(args.project_root).expanduser().resolve()
    target_output_dir: Path | None
    if args.no_write:
        target_output_dir = None
    elif args.output_dir is not None:
        target_output_dir = _resolve_cli_path(root, Path(args.output_dir))
    elif "PYTEST_CURRENT_TEST" in os.environ:
        # Never default into workspace reports/ during pytest runs.
        target_output_dir = None
    else:
        target_output_dir = _resolve_cli_path(root, DEFAULT_OUTPUT_DIR)
    if (
        args.gross_guard_schedule == "hourly"
        and target_output_dir is not None
        and target_output_dir == _resolve_cli_path(root, DEFAULT_OUTPUT_DIR)
    ):
        target_output_dir /= "hourly"

    result = run_l107_dual_ohlc_shadow(
        project_root=root,
        config_path=_resolve_cli_path(root, Path(args.config)),
        raw_dir=_resolve_cli_path(root, Path(args.raw_dir)),
        warmup_raw_dir=_resolve_cli_path(root, Path(args.warmup_raw_dir)),
        market_raw_dir=_resolve_cli_path(root, Path(args.market_raw_dir)),
        warmup_market_raw_dir=_resolve_cli_path(root, Path(args.warmup_market_raw_dir)),
        top50_readiness_path=_resolve_cli_path(root, Path(args.top50_readiness)),
        end_date=args.end_date,
        output_dir=target_output_dir,
        prospective_start=str(args.prospective_start),
        min_prospective_days=int(args.min_prospective_days),
        gross_guard_schedule=args.gross_guard_schedule,
    )

    if not args.quiet:
        summary = result.summary
        arms = summary["arms"]
        gate = summary["promotion_gate_2027"]
        wick = summary["dual_ohlc_wick_forensics"]
        latest = summary["latest_book_state"]
        print(f"=== {L107_SHADOW_SPEC_ID} ({summary['candidate_name']}) ===")
        print(
            f"Live Freeze Pin : {summary['live_freeze_guard']['active_live_track_profile']} "
            f"(control={summary['live_freeze_guard']['frozen_live_control_spec_id']})"
        )
        print(
            f"Signal End Date : {summary['window']['evaluated_signal_end']} -> "
            f"{summary['window']['latest_execution_hint_utc']} "
            f"(all_arms_100pct_cash={latest['all_arms_100pct_cash']})"
        )
        for label, arm_key in (
            ("Control L106-Smooth ", ARM_L106_SMOOTH_CONTROL),
            ("Arm A CMC Daily OHLC", ARM_CMC_DAILY_OHLCV),
            ("Arm B Bitget-1H Perp", ARM_BITGET_1H_PERP_OHLC),
        ):
            f3 = arms[arm_key]["full_sample"]["3.5bp"]
            f20 = arms[arm_key]["full_sample"]["20bp"]
            o3 = arms[arm_key]["oos_500_2026"]["3.5bp"]
            o20 = arms[arm_key]["oos_500_2026"]["20bp"]
            print(
                f"  {label}: Full 3.5bp={f3['multiple']:.2f}x (SR {f3['sharpe']:.3f}, MDD {f3['max_drawdown']*100:.2f}%) | "
                f"20bp={f20['multiple']:.2f}x (SR {f20['sharpe']:.3f}, MDD {f20['max_drawdown']*100:.2f}%) | "
                f"$500 2026-OOS 3.5bp={o3['multiple']:.4f}x / 20bp={o20['multiple']:.4f}x"
            )
        print(
            f"Wick Forensics  : {wick['total_divergence_days_2022_plus']} diff days "
            f"({wick['oos_2026_divergence_days']} in 2026-OOS; "
            f"2026_oos_sign_flip={wick['historical_2026_oos_venue_wick_sign_flip_flagged']})"
        )
        print(
            f"2027 Gate Status: {gate['status']} "
            f"(prospective_days={gate['observed_prospective_days']}/{gate['min_prospective_days']} "
            f"since {gate['prospective_start']}; reasons={gate['blocking_reasons']})"
        )
        if result.persisted_files:
            print(f"Artifacts       : {result.persisted_files}")

    return result


def main() -> int:
    run_from_args()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
