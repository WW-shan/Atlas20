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
from atlas20.logging_utils import atomic_write_text, ensure_dir  # noqa: E402

DEFAULT_RAW_DIR = Path("data/raw/bitget_derivatives/merged_oos_20261112")
DEFAULT_PANEL = Path("data/processed/panel_daily.csv")
DEFAULT_TARGETS = Path("reports/ls45_live_g125/oos_targets.csv")
DEFAULT_MANIFEST = Path("reports/ls45_live_g125/manifest.json")
DEFAULT_JSON_OUT = Path("reports/ls45_live_g125/data_audit.json")
DEFAULT_MARKDOWN_OUT = Path("reports/ls45_live_g125/data_audit.md")


def _required_short_assets(path: Path) -> set[str]:
    frame = _latest_target_rows(path)
    if frame is None:
        return set()
    weights = pd.to_numeric(frame["target_weight"], errors="coerce")
    return set(frame.loc[weights < -1e-15, "asset"].astype(str).str.strip().str.lower())


def _target_assets(path: Path) -> set[str]:
    frame = _latest_target_rows(path)
    if frame is None:
        return set()
    weights = pd.to_numeric(frame["target_weight"], errors="coerce")
    return set(
        frame.loc[weights.abs() > 1e-15, "asset"]
        .astype(str)
        .str.strip()
        .str.lower()
    )


def _latest_target_rows(path: Path) -> pd.DataFrame | None:
    if not path.is_file():
        return None
    frame = pd.read_csv(path)
    required = {"signal_date", "asset", "target_weight"}
    if not required.issubset(frame.columns) or frame.empty:
        return None
    frame["signal_date"] = pd.to_datetime(frame["signal_date"], utc=True, format="mixed", errors="coerce")
    latest = frame["signal_date"].max()
    if pd.isna(latest):
        return None
    return frame.loc[frame["signal_date"] == latest].copy()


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
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--targets-file", type=Path, default=DEFAULT_TARGETS)
    parser.add_argument("--json-out", type=Path, default=DEFAULT_JSON_OUT)
    parser.add_argument("--markdown-out", type=Path, default=DEFAULT_MARKDOWN_OUT)
    parser.add_argument("--now", default=None, help="ISO timestamp; defaults to current UTC")
    parser.add_argument("--min-panel-assets", type=int, default=20)
    parser.add_argument(
        "--required-leverage",
        type=float,
        default=2.0,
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

    now = datetime.fromisoformat(args.now.replace("Z", "+00:00")) if args.now else datetime.now(timezone.utc)
    required_through = _required_through_for_execution(now, args.execution_utc)
    report = audit_derivatives_data(
        args.raw_dir,
        args.panel,
        args.symbol_map,
        args.manifest,
        now=now,
        required_through=required_through,
        min_panel_assets=int(args.min_panel_assets),
        required_short_assets=_required_short_assets(args.targets_file),
        required_leverage_assets=_target_assets(args.targets_file),
        required_funding_assets=_target_assets(args.targets_file),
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
