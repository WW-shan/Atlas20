#!/usr/bin/env python3
"""Audit the Bitget/CMC derivatives inputs used by the selected live chain."""

from __future__ import annotations

import argparse
from datetime import datetime, time, timezone
import json
from pathlib import Path
import sys
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_ROOT / "src"
for path in (PROJECT_ROOT, SRC_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import pandas as pd  # noqa: E402

from atlas20.derivatives.data_audit import audit_derivatives_data  # noqa: E402
from atlas20.derivatives.live_chain import configured_live_profile  # noqa: E402
from atlas20.derivatives.live_targets import read_target_ledger  # noqa: E402
from atlas20.logging_utils import atomic_write_text, ensure_dir  # noqa: E402

DEFAULT_RAW_DIR = Path("data/raw/bitget_derivatives/merged_oos_20261112")
DEFAULT_PANEL = Path("data/processed/panel_daily.csv")
DEFAULT_TARGETS = Path("reports/ls45_live_g125/oos_targets.csv")
DEFAULT_MANIFEST = Path("reports/ls45_live_g125/manifest.json")
DEFAULT_JSON_OUT = Path("reports/ls45_live_g125/data_audit.json")
DEFAULT_MARKDOWN_OUT = Path("reports/ls45_live_g125/data_audit.md")


def _latest_target_rows(path: Path, *, require_execution: bool = False) -> pd.DataFrame:
    frame = read_target_ledger(path, require_execution=require_execution)
    if frame.empty:
        return frame
    return frame.loc[frame["signal_date"] == frame["signal_date"].max()]


def _assets_from_rows(frame: pd.DataFrame, *, short_only: bool = False) -> set[str]:
    if frame.empty:
        return set()
    weights = frame["target_weight"]
    mask = weights < -1e-15 if short_only else weights.abs() > 1e-15
    return set(frame.loc[mask, "asset"])


def _required_short_assets(path: Path) -> set[str]:
    return _assets_from_rows(_latest_target_rows(path), short_only=True)


def _target_assets(path: Path) -> set[str]:
    return _assets_from_rows(_latest_target_rows(path))


def _markdown(report: dict[str, Any]) -> str:
    lines = [
        "# Atlas20 derivatives data audit",
        "",
        f"- passed: **{report['passed']}**",
        f"- fingerprint: `{report['provenance'].get('fingerprint')}`",
        f"- hard failures: {len(report['hard_failures'])}",
        f"- warnings: {len(report['warnings'])}",
        "",
        "## Hard failures",
        "",
    ]
    failures = report["hard_failures"]
    lines.extend([f"- {item}" for item in failures] or ["- none"])
    lines += ["", "## Warnings", ""]
    warnings = report["warnings"]
    lines.extend([f"- {item}" for item in warnings] or ["- none"])
    lines += ["", "## Summary", "", "```json", json.dumps(report["summary"], indent=2, sort_keys=True, default=str), "```", ""]
    return "\n".join(lines)


def _parse_clock(value: str) -> time:
    try:
        hour_str, minute_str = str(value).strip().split(":", 1)
        return time(int(hour_str), int(minute_str))
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError(
            f"invalid UTC clock {value!r}; expected HH:MM"
        ) from exc


def _required_through_for_execution(
    now: datetime,
    execution_utc: time | None,
) -> datetime | None:
    """Align pre-fill funding coverage forward to today's scheduled execution clock."""

    if execution_utc is None:
        return None
    moment = now.astimezone(timezone.utc) if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
    scheduled = datetime.combine(moment.date(), execution_utc, tzinfo=timezone.utc)
    return max(moment, scheduled)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw-dir", type=Path, default=DEFAULT_RAW_DIR)
    parser.add_argument("--panel", type=Path, default=DEFAULT_PANEL)
    parser.add_argument("--symbol-map", type=Path, default=None)
    parser.add_argument("--manifest", type=Path, default=None)
    parser.add_argument("--targets-file", type=Path, default=None)
    parser.add_argument("--json-out", type=Path, default=None)
    parser.add_argument("--markdown-out", type=Path, default=None)
    parser.add_argument("--now", default=None, help="ISO timestamp; defaults to current UTC")
    parser.add_argument("--min-panel-assets", type=int, default=20)
    parser.add_argument(
        "--required-leverage",
        type=float,
        default=None,
        help="venue leverage that every asset in the latest target book must support",
    )
    parser.add_argument(
        "--require-all-funding-fresh",
        action="store_true",
        help=(
            "require complete settlement coverage for every normal contract, "
            "not only selected/held legs"
        ),
    )
    parser.add_argument(
        "--execution-utc",
        type=_parse_clock,
        default=None,
        help=(
            "optional HH:MM UTC fill clock; when auditing before that clock on the "
            "same UTC day, require funding settlements through the fill clock so "
            "pre-fill preparation and live execution enforce the same cutoff"
        ),
    )
    args = parser.parse_args(argv)
    if any(value is None for value in (
        args.manifest, args.targets_file, args.json_out, args.markdown_out, args.required_leverage,
    )):
        profile = configured_live_profile()
        args.manifest = args.manifest or profile.signal_dir / "manifest.json"
        args.targets_file = args.targets_file or profile.signal_dir / "oos_targets.csv"
        args.json_out = args.json_out or profile.signal_dir / "data_audit.json"
        args.markdown_out = args.markdown_out or profile.signal_dir / "data_audit.md"
        if args.required_leverage is None:
            args.required_leverage = profile.venue_leverage

    now = datetime.fromisoformat(args.now.replace("Z", "+00:00")) if args.now else datetime.now(timezone.utc)
    required_through = _required_through_for_execution(now, args.execution_utc)
    latest = _latest_target_rows(args.targets_file, require_execution=True)
    target_assets = _assets_from_rows(latest)
    report = audit_derivatives_data(
        args.raw_dir,
        args.panel,
        args.symbol_map,
        args.manifest,
        now=now,
        required_through=required_through,
        min_panel_assets=int(args.min_panel_assets),
        required_short_assets=_assets_from_rows(latest, short_only=True),
        required_leverage_assets=target_assets,
        required_funding_assets=target_assets,
        required_leverage=float(args.required_leverage),
        require_all_funding_fresh=bool(args.require_all_funding_fresh),
    )
    payload = report.as_dict()
    ensure_dir(args.json_out.parent)
    atomic_write_text(args.json_out, json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n")
    ensure_dir(args.markdown_out.parent)
    atomic_write_text(args.markdown_out, _markdown(payload))
    print(
        f"derivatives data audit: {'PASS' if report.passed else 'FAIL'} "
        f"({len(report.hard_failures)} hard failure(s), {len(report.warnings)} warning(s))"
    )
    for item in report.hard_failures[:20]:
        print(f"  ❌ {item}")
    for item in report.warnings[:10]:
        print(f"  ⚠️ {item}")
    print(f"  fingerprint: {report.provenance.get('fingerprint')}")
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
