"""Prove the checked-in long/short target ledger is reproducible from its data.

This audit is deliberately specific to the current live track:
``PR2026-11-LS45-H5-LS23-PROFITLOCK-STRONGER21``. It rebuilds the ledger with
``run_ls45_live_signal.py`` at the manifest's frozen end date and compares every
signed target row (long, short and flat) with the checked-in
``reports/ls45_live_g125/oos_targets.csv``.

It never places orders. A changed short weight, missing event, changed action,
or a spec/manifest mismatch makes the audit fail.
"""

# ruff: noqa: E402

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any, Mapping

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_ROOT / "src"
for path in (PROJECT_ROOT, SRC_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from atlas20.derivatives.live_chain import live_track_profile  # noqa: E402
from atlas20.logging_utils import atomic_write_text, ensure_dir  # noqa: E402

from scripts.audit_live_track import (  # noqa: E402
    _load_acknowledged_restatements,
)
from scripts.run_ls45_live_signal import build_command  # noqa: E402

DEFAULT_TARGETS_FILE = Path("reports/ls45_live_g125/oos_targets.csv")
DEFAULT_MANIFEST_FILE = Path("reports/ls45_live_g125/manifest.json")
DEFAULT_JSON_OUT = Path("reports/ls45_live_g125_live/signal_equivalence.json")
_REQUIRED_COLUMNS = {
    "signal_date",
    "execution_hint",
    "asset",
    "side",
    "target_weight",
    "change_weight",
    "action",
}


def _manifest_readiness_pin(
    manifest: Mapping[str, object],
    *,
    end_date: str,
    project_root: Path | str,
) -> tuple[Path, str]:
    """Return the archived READY payload committed to by the signal manifest."""

    executable = manifest.get("executable_universe")
    if not isinstance(executable, dict):
        raise ValueError("manifest has no executable_universe readiness pin")
    fingerprint = str(executable.get("fingerprint") or "")
    if not fingerprint.startswith("sha256:"):
        raise ValueError("manifest executable_universe has no fingerprint")
    if str(executable.get("as_of") or "") != str(end_date):
        raise ValueError("manifest executable_universe as_of does not match end_date")

    root = Path(project_root)
    archived = (
        root
        / "reports"
        / "top50_data_readiness"
        / "ready"
        / f"{end_date}.json"
    )
    if archived.is_file():
        return archived, fingerprint
    source = Path(str(executable.get("source") or ""))
    if not source.is_file():
        source = root / source if not source.is_absolute() else source
    if not source.is_file():
        raise ValueError(f"pinned READY payload is missing: {source}")
    return source, fingerprint


def _normalize_ledger(frame: pd.DataFrame) -> pd.DataFrame:
    missing = sorted(_REQUIRED_COLUMNS.difference(frame.columns))
    if missing:
        raise ValueError(f"target ledger is missing columns: {missing}")
    normalized = frame.copy()
    for column in ("signal_date", "execution_hint"):
        normalized[column] = pd.to_datetime(
            normalized[column], utc=True, format="mixed", errors="raise"
        )
    for column in ("target_weight", "change_weight"):
        normalized[column] = pd.to_numeric(normalized[column], errors="raise")
        if not normalized[column].map(math.isfinite).all():
            raise ValueError(f"target ledger contains a non-finite {column}")
    normalized["asset"] = normalized["asset"].astype(str).str.lower()
    normalized["side"] = normalized["side"].astype(str).str.lower()
    normalized["action"] = normalized["action"].astype(str).str.upper()
    return normalized.sort_values(["signal_date", "asset"]).reset_index(drop=True)


def _compare_target_ledgers(
    frozen: pd.DataFrame,
    replay: pd.DataFrame,
) -> dict[str, object]:
    """Compare two signed target ledgers without dropping short or flat rows."""

    left = _normalize_ledger(frozen)
    right = _normalize_ledger(replay)
    keys = ["signal_date", "execution_hint", "asset"]
    joined = left.merge(right, on=keys, how="outer", suffixes=("_frozen", "_replay"), indicator=True)

    differences: list[dict[str, object]] = []
    for row in joined.to_dict("records"):
        if row["_merge"] == "left_only":
            differences.append(
                {
                    "kind": "missing_from_replay",
                    "signal_date": str(pd.Timestamp(row["signal_date"]).date()),
                    "asset": row["asset"],
                    "frozen_action": row.get("action_frozen"),
                    "replay_action": None,
                    "max_weight_delta": None,
                }
            )
            continue
        if row["_merge"] == "right_only":
            differences.append(
                {
                    "kind": "only_in_replay",
                    "signal_date": str(pd.Timestamp(row["signal_date"]).date()),
                    "asset": row["asset"],
                    "frozen_action": None,
                    "replay_action": row.get("action_replay"),
                    "max_weight_delta": None,
                }
            )
            continue
        target_delta = abs(float(row["target_weight_frozen"]) - float(row["target_weight_replay"]))
        change_delta = abs(float(row["change_weight_frozen"]) - float(row["change_weight_replay"]))
        same_metadata = (
            str(row["side_frozen"]) == str(row["side_replay"])
            and str(row["action_frozen"]) == str(row["action_replay"])
        )
        max_delta = max(target_delta, change_delta)
        if max_delta > 1e-12 or not same_metadata:
            differences.append(
                {
                    "kind": "changed",
                    "signal_date": str(pd.Timestamp(row["signal_date"]).date()),
                    "asset": row["asset"],
                    "frozen_side": row["side_frozen"],
                    "replay_side": row["side_replay"],
                    "frozen_action": row["action_frozen"],
                    "replay_action": row["action_replay"],
                    "frozen_target_weight": row["target_weight_frozen"],
                    "replay_target_weight": row["target_weight_replay"],
                    "frozen_change_weight": row["change_weight_frozen"],
                    "replay_change_weight": row["change_weight_replay"],
                    "max_weight_delta": max_delta,
                }
            )

    common = joined.loc[joined["_merge"] == "both"]
    missing = joined.loc[joined["_merge"] == "left_only"]
    extra = joined.loc[joined["_merge"] == "right_only"]
    return {
        "passed": not differences,
        "frozen_rows": int(len(left)),
        "replay_rows": int(len(right)),
        "overlapping_rows": int(len(common)),
        "overlapping_signal_days": int(common["signal_date"].nunique()) if not common.empty else 0,
        "differing_rows": len(differences),
        "differences": differences[:50],
        "events_only_in_replay": sorted(
            {
                f"{pd.Timestamp(row.signal_date).date()}|{row.asset}"
                for row in extra.itertuples(index=False)
            }
        ),
        "events_only_in_frozen": sorted(
            {
                f"{pd.Timestamp(row.signal_date).date()}|{row.asset}"
                for row in missing.itertuples(index=False)
            }
        ),
    }


def _execution_state_restatement_issues(
    state: Mapping[str, object] | None,
    expected_spec: str,
    acknowledged_restatements: object | None,
) -> tuple[list[str], list[str]]:
    """Reject a signal date that already carries two successful target hashes.

    Ledger equality alone cannot prove the checked-in book is the one that was
    executed: a restated event reproduces perfectly from today's inputs.  The
    live audit already treats two identities on one date as a hard failure, so
    the signal node must apply the same invariant instead of reporting green
    while the live audit is red.
    """

    if not isinstance(state, Mapping):
        return [], []
    runs = state.get("runs")
    if not isinstance(runs, list):
        return ["执行状态 runs 不是数组，无法验证目标事件历史"], []

    successful: dict[str, set[str]] = {}
    for row in runs:
        if not isinstance(row, Mapping):
            continue
        if str(row.get("status") or "").lower() not in {"ok", "partial"}:
            continue
        key = row.get("key")
        if not isinstance(key, str):
            continue
        parts = key.split("|")
        if len(parts) != 4:
            continue
        spec, signal_day, identity, _run_day = parts
        if spec != expected_spec or not signal_day or not identity:
            continue
        successful.setdefault(signal_day, set()).add(identity)

    registry: dict[str, set[tuple[str, str]]] = {}
    if acknowledged_restatements is not None:
        registry = _load_acknowledged_restatements(acknowledged_restatements)

    issues: list[str] = []
    notes: list[str] = []
    for signal_day in sorted(successful):
        hashes = successful[signal_day]
        if len(hashes) <= 1:
            continue
        matched = False
        if len(hashes) == 2:
            observed = set(hashes)
            for superseded, authoritative in registry.get(signal_day, set()):
                if {superseded, authoritative} == observed:
                    matched = True
                    break
        if matched:
            notes.append(
                "已登记的历史重述: "
                f"{signal_day}: {', '.join(sorted(hashes))}"
            )
            continue
        issues.append(
            "同一 signal_date 存在多个成功目标哈希: "
            f"{signal_day}: {', '.join(sorted(hashes))}"
        )
    return issues, notes


def _latest_action_execution_issues(
    frozen: pd.DataFrame,
    trades: pd.DataFrame,
    positions: pd.DataFrame,
    *,
    order_skips: pd.DataFrame | None = None,
    allow_provisional_final: bool = False,
) -> list[str]:
    """Require the latest target actions to exist in the replay artifacts.

    Target-ledger equality alone cannot catch an engine end time that excludes
    the final T+1 execution.  That failure leaves the target rows intact but
    produces no corresponding trade or open position, exactly the state that
    previously made the report say ``short_opens=0`` while the live executor
    opened four shorts.
    """

    ledger = _normalize_ledger(frozen)
    if ledger.empty:
        return []
    latest_signal = ledger["signal_date"].max()
    latest = ledger.loc[ledger["signal_date"] == latest_signal]

    trade_frame = trades.copy()
    if not trade_frame.empty:
        trade_frame["timestamp"] = pd.to_datetime(
            trade_frame["timestamp"], utc=True, format="mixed", errors="raise"
        )
        trade_frame["asset"] = trade_frame["asset"].astype(str).str.lower()
        trade_frame["side"] = trade_frame["side"].astype(str).str.lower()
        trade_frame["action"] = trade_frame["action"].astype(str).str.lower()

    position_frame = positions.copy()
    if not position_frame.empty:
        position_frame["timestamp"] = pd.to_datetime(
            position_frame["timestamp"], utc=True, format="mixed", errors="raise"
        )
        position_frame["asset"] = position_frame["asset"].astype(str).str.lower()
        position_frame["side"] = position_frame["side"].astype(str).str.lower()

    skip_frame = order_skips.copy() if order_skips is not None else pd.DataFrame()
    if not skip_frame.empty:
        skip_frame["timestamp"] = pd.to_datetime(
            skip_frame["timestamp"], utc=True, format="mixed", errors="raise"
        )
        skip_frame["asset"] = skip_frame["asset"].astype(str).str.lower()
        skip_frame["action"] = skip_frame["action"].astype(str).str.lower()

    issues: list[str] = []
    for row in latest.to_dict("records"):
        action = str(row["action"]).lower()
        if action == "hold":
            continue
        asset = str(row["asset"])
        execution_hint = pd.Timestamp(row["execution_hint"])
        # The engine's floor resolver accepts a mark bar from the preceding
        # hour through the exact execution time.  Trades after the execution
        # clock cannot have produced this action.
        earliest_match = (
            (execution_hint - pd.Timedelta(hours=1)).floor("h")
            if allow_provisional_final
            else execution_hint - pd.Timedelta(hours=1)
        )

        def matches_execution_time(frame: pd.DataFrame) -> pd.Series:
            return (frame["timestamp"] >= earliest_match) & (
                frame["timestamp"] <= execution_hint
            )

        matching_trades = trade_frame
        if not matching_trades.empty:
            matching_trades = matching_trades.loc[
                (matching_trades["asset"] == asset)
                & (matching_trades["action"] == action)
                & matches_execution_time(matching_trades)
            ]
        if matching_trades.empty:
            matching_skips = skip_frame
            if not matching_skips.empty:
                matching_skips = matching_skips.loc[
                    (matching_skips["asset"] == asset)
                    & (matching_skips["action"] == action)
                    & matches_execution_time(matching_skips)
                ]
            if matching_skips.empty:
                issues.append(
                    f"{asset}: latest {row['action']} at {execution_hint} has no replay "
                    "trade or explicit venue skip"
                )
            continue

        target_side = str(row["side"]).lower()
        # A CLOSE target is flat, but the replay trade records the position
        # side that was liquidated (long or short).  The action and timestamp
        # already bind the exit; requiring the trade side to literally equal
        # "flat" makes every successful close fail.
        if action == "close":
            if not matching_trades["side"].isin({"long", "short"}).all():
                issues.append(
                    f"{asset}: latest CLOSE replay side is not a position side"
                )
                continue
        elif not (matching_trades["side"] == target_side).any():
            issues.append(
                f"{asset}: latest {row['action']} replay side does not match target {target_side}"
            )
            continue

        if action in {"open", "increase"} or (action == "reduce" and float(row["target_weight"]) != 0.0):
            matching_positions = position_frame
            if not matching_positions.empty:
                matching_positions = matching_positions.loc[
                    (matching_positions["asset"] == asset)
                    & (matching_positions["side"] == target_side)
                    & matches_execution_time(matching_positions)
                ]
            if matching_positions.empty:
                issues.append(
                    f"{asset}: latest {row['action']} has no matching replay position"
                )
    return issues


def _rebuild_replay(
    end_date: str,
    *,
    track: str = "ls45-g125",
    top50_readiness: Path | None = None,
    top50_fingerprint: str | None = None,
) -> dict[str, pd.DataFrame]:
    with tempfile.TemporaryDirectory(prefix="atlas20-ls45-audit-") as tmp:
        output_dir = Path(tmp) / "ledger"
        command = build_command(
            end_date=end_date,
            output_dir=str(output_dir),
            track=track,
            allow_final_provisional_fill=(
                track in {"ls104-g175-m090", "l106-purelong-g125-m090"}
            ),
            top50_readiness=str(top50_readiness) if top50_readiness is not None else None,
            top50_fingerprint=top50_fingerprint,
            require_top50_current_inputs=False,
        )
        subprocess.run(command, cwd=PROJECT_ROOT, check=True)
        path = output_dir / "oos_targets.csv"
        if not path.is_file():
            raise FileNotFoundError(f"replay did not write {path}")
        return {
            "targets": pd.read_csv(path),
            "trades": pd.read_csv(output_dir / "oos_trades.csv"),
            "positions": pd.read_csv(output_dir / "oos_positions.csv"),
            "order_skips": pd.read_csv(output_dir / "oos_order_skips.csv"),
        }


def _manifest_execution_model_issues(manifest: Mapping[str, object]) -> list[str]:
    """Require the promoted ledger to use the same taker fill model as live."""

    issues: list[str] = []
    if manifest.get("live_parity") is not True:
        issues.append("manifest live_parity is not true")
    if str(manifest.get("fill_price_source") or "") != "bitget_market_1h_open":
        issues.append(
            "manifest fill_price_source is not bitget_market_1h_open: "
            f"{manifest.get('fill_price_source')!r}"
        )
    if not str(manifest.get("execution_price_model") or "").startswith(
        "market_1h_open_"
    ):
        issues.append(
            "manifest execution_price_model is not market_1h_open_*: "
            f"{manifest.get('execution_price_model')!r}"
        )
    try:
        downgrade_count = int(str(manifest.get("fill_downgrade_count") or 0))
    except (TypeError, ValueError):
        downgrade_count = -1
    if downgrade_count != 0:
        issues.append(
            "manifest has unusable market fill downgrades: "
            f"{manifest.get('fill_downgrade_count')!r}"
        )
    if not str(manifest.get("market_fill_fingerprint") or "").startswith("sha256:"):
        issues.append("manifest has no market_fill_fingerprint")
    try:
        stop_count = int(str(manifest.get("stop_event_count") or 0))
    except (TypeError, ValueError):
        stop_count = -1
    if stop_count < 0:
        issues.append("manifest stop_event_count is invalid")
    elif stop_count > 0 and str(manifest.get("stop_fill_model") or "") != (
        "mark_trigger_market_open_on_gap_else_trigger_plus_slippage"
    ):
        issues.append(
            "manifest has stop events without the market-aware stop fill model"
        )
    return issues


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--targets-file", type=Path, default=DEFAULT_TARGETS_FILE)
    parser.add_argument("--manifest-file", type=Path, default=DEFAULT_MANIFEST_FILE)
    parser.add_argument("--replay-targets-file", type=Path, default=None)
    parser.add_argument("--json-out", type=Path, default=DEFAULT_JSON_OUT)
    parser.add_argument(
        "--track",
        choices=("ls45-g125", "ls104-g175-m090", "l106-purelong-g125-m090"),
        default="ls45-g125",
    )
    parser.add_argument(
        "--execution-state-file",
        type=Path,
        default=None,
        help="execution state whose successful run history proves event identity",
    )
    parser.add_argument(
        "--acknowledged-restatements",
        type=Path,
        default=None,
        help="registry of exact, reasoned historical target restatements",
    )
    args = parser.parse_args(argv)

    checked_at = datetime.now(timezone.utc)
    profile = live_track_profile(args.track)
    if not args.manifest_file.is_file():
        raise SystemExit(f"manifest not found: {args.manifest_file}")
    if not args.targets_file.is_file():
        raise SystemExit(f"target ledger not found: {args.targets_file}")
    manifest = json.loads(args.manifest_file.read_text(encoding="utf-8"))
    spec = str(manifest.get("tracked_spec") or "")
    execution_model_issues = _manifest_execution_model_issues(manifest)
    expected_spec = profile.spec
    end_date = str(manifest.get("end_date") or "")
    if not end_date:
        raise SystemExit("manifest is missing end_date")
    end_date = str(pd.Timestamp(end_date).date())

    readiness_path: Path | None = None
    readiness_fingerprint: str | None = None
    if args.track in {"ls104-g175-m090", "l106-purelong-g125-m090"}:
        try:
            readiness_path, readiness_fingerprint = _manifest_readiness_pin(
                manifest,
                end_date=end_date,
                project_root=PROJECT_ROOT,
            )
        except ValueError as exc:
            raise SystemExit(f"manifest readiness pin is invalid: {exc}") from exc

    frozen = pd.read_csv(args.targets_file)
    execution_issues: list[str] | None = None
    if args.replay_targets_file is not None:
        replay = pd.read_csv(args.replay_targets_file)
    else:
        try:
            replay_bundle = _rebuild_replay(
                end_date,
                track=args.track,
                top50_readiness=readiness_path,
                top50_fingerprint=readiness_fingerprint,
            )
        except (subprocess.CalledProcessError, FileNotFoundError, ValueError) as exc:
            raise SystemExit(f"frozen signal replay failed: {exc}") from exc
        replay = replay_bundle["targets"]
        execution_issues = _latest_action_execution_issues(
            frozen,
            replay_bundle["trades"],
            replay_bundle["positions"],
            order_skips=replay_bundle["order_skips"],
            allow_provisional_final=bool(
                manifest.get("final_execution_provisional")
            ),
        )

    comparison = _compare_target_ledgers(frozen, replay)
    execution_passed = execution_issues is not None and not execution_issues

    state_payload: Any = None
    state_read_issue: str | None = None
    if args.execution_state_file is not None:
        try:
            state_payload = json.loads(
                args.execution_state_file.read_text(encoding="utf-8")
            )
        except (OSError, json.JSONDecodeError) as exc:
            state_read_issue = f"执行状态不可读：{exc}"
    acknowledged_payload: Any = None
    if args.acknowledged_restatements is not None:
        try:
            acknowledged_payload = json.loads(
                args.acknowledged_restatements.read_text(encoding="utf-8")
            )
        except (OSError, json.JSONDecodeError) as exc:
            state_read_issue = f"历史重述登记表不可读：{exc}"

    restatement_issues: list[str] = []
    restatement_notes: list[str] = []
    if state_read_issue is not None:
        restatement_issues = [state_read_issue]
    elif args.execution_state_file is not None:
        try:
            restatement_issues, restatement_notes = (
                _execution_state_restatement_issues(
                    state_payload,
                    expected_spec,
                    acknowledged_payload,
                )
            )
        except ValueError as exc:
            restatement_issues = [f"历史重述登记表无效：{exc}"]

    passed = (
        bool(comparison["passed"])
        and spec == expected_spec
        and execution_passed
        and not execution_model_issues
        and not restatement_issues
    )
    payload: dict[str, Any] = {
        "spec": spec,
        "expected_spec": expected_spec,
        "end_date": end_date,
        "checked_at": checked_at.isoformat(),
        **comparison,
        "latest_action_execution_passed": execution_passed,
        "provisional_latest_execution_allowed": bool(
            manifest.get("final_execution_provisional")
        ),
        "latest_action_execution_issues": (
            ["execution artifacts were not rebuilt"] if execution_issues is None else execution_issues
        ),
        "execution_model_issues": execution_model_issues,
        "restatement_issues": restatement_issues,
        "restatement_notes": restatement_notes,
        "passed": passed,
    }
    output = ensure_dir(args.json_out.parent)
    atomic_write_text(
        output / args.json_out.name,
        json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    print(f"衍生品信号等价性核对 · {spec or '?'} · end {end_date}")
    print(
        f"  冻结账本 {comparison['frozen_rows']} 行 / 重建账本 {comparison['replay_rows']} 行；"
        f"重叠信号日 {comparison['overlapping_signal_days']}，差异 {comparison['differing_rows']}"
    )
    if payload["differences"]:
        for item in payload["differences"][:10]:
            print(f"  ❌ {item}")
    if execution_issues:
        for item in execution_issues[:10]:
            print(f"  ❌ execution: {item}")
    elif execution_issues is None:
        print("  ❌ execution: replay artifacts were not rebuilt")
    if spec != expected_spec:
        print(f"  ❌ manifest spec {spec!r} != {expected_spec!r}")
    for issue in execution_model_issues:
        print(f"  ❌ execution model: {issue}")
    for issue in restatement_issues:
        print(f"  ❌ restatement: {issue}")
    for note in restatement_notes:
        print(f"  ⚠️ {note}")
    print(f"  结论: {'一致（同一套冻结信号计算）' if passed else '不一致，必须停下排查'}")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
