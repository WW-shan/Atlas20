"""Read-only live health monitor: the check that runs *between* rebalances.

The daily executor already re-reads the real account every day at 09:05
Beijing; the signal ledger, live-parity research and live execution share that
T+1 01:05 UTC clock. This script adds the missing piece: a scheduled, read-only probe that
answers "is anything wrong right now?" without waiting for the next rebalance.

It never places orders and never touches the executor's idempotency state. It
runs the full audit (``scripts/audit_live_track.py``) plus two checks the audit
does not cover on its own, and pushes a Telegram alert **only when something
needs attention** - the daily rebalance report stays the only routine message.

Checks:

1. the full live audit (venue vs ledger, target alignment, gross cap, mark
   freshness, ...) - any hard failure is an alert;
2. position quantity drift vs the active event's frozen quantities beyond the
   venue lot tolerance; price-driven notional weight drift is not an alert;
3. gross notional / equity and isolated-margin utilization within the selected
   track profile caps;
4. execution freshness: the last successful run is too old, or today's run is
   already overdue when the monitor checks after the scheduled execution;
5. account equity above the executor's floor.

Exit code is 0 when healthy (and with ``--quiet`` nothing is printed/sent),
1 when an alert was sent.
"""

from __future__ import annotations

import argparse
import hashlib
from datetime import datetime, timedelta, timezone
import json
from math import isfinite
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

import pandas as pd
import requests

# ruff: noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parents[1]
for path in (PROJECT_ROOT, PROJECT_ROOT / "src"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from atlas20.derivatives.account import BitgetCredentials, BitgetPrivateClient  # noqa: E402
from atlas20.derivatives.execution import ContractSpec  # noqa: E402
from atlas20.derivatives.gross import passive_mark_drift_ok  # noqa: E402
from atlas20.derivatives.live_chain import configured_live_profile, live_track_profile, utc_timestamp  # noqa: E402
from atlas20.derivatives.live_journal import (  # noqa: E402
    DEFAULT_CAPITAL_FLOWS_FILE,
    effective_event_target_quantities,
    latest_row,
    load_journal,
    net_capital_flow,
)
from atlas20.logging_utils import atomic_write_text, ensure_dir  # noqa: E402

from scripts.audit_live_track import (  # noqa: E402
    DEFAULT_JOURNAL_FILE,
    DEFAULT_MANIFEST_FILE,
    DEFAULT_TARGETS_FILE,
    _event_quantity_issues,
    _position_signed_notional,
    _unknown_position_symbols,
)
from scripts.plan_live_execution import (  # noqa: E402
    DEFAULT_SYMBOL_MAP,
    fetch_public_instruments,
    load_symbol_map,
    missing_asset_mappings,
    missing_contract_specs,
    spec_symbol_universe,
    specs_from_instruments,
    symbol_to_asset_index,
    target_weights_from_book,
    target_gross_weight,
)
from scripts.send_derivatives_signal import load_latest_targets  # noqa: E402
from scripts.send_telegram_signal import _chat_ids, send_telegram_message  # noqa: E402

DEFAULT_STATE_FILE = Path("data/ls45_g125_execution_state.json")
DEFAULT_OUT = Path("reports/ls45_live_g125_live/health.json")
DEFAULT_AUDIT_OUT = Path("reports/ls45_live_g125_live/audit.json")
DEFAULT_SPEC = "PR2026-11-LS45-H5-LS23-PROFITLOCK-STRONGER21"
AUDIT_SCRIPT = PROJECT_ROOT / "scripts" / "audit_live_track.py"
EXECUTION_FLOOR_USDT = 20.0
EXECUTION_OVERDUE_UTC_HOUR = 8  # alert threshold only, independent of authorized late execution
MAX_EXECUTION_AGE_HOURS = 36.0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spec", default=None)
    parser.add_argument("--state-file", type=Path, default=None)
    parser.add_argument("--journal-file", type=Path, default=None)
    parser.add_argument("--capital-flows-file", type=Path, default=DEFAULT_CAPITAL_FLOWS_FILE)
    parser.add_argument("--targets-file", type=Path, default=None)
    parser.add_argument("--symbol-map", type=Path, default=DEFAULT_SYMBOL_MAP)
    parser.add_argument("--manifest-file", type=Path, default=None)
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--audit-out", type=Path, default=None)
    parser.add_argument("--prior-track-registry", type=Path, default=None)
    parser.add_argument(
        "--acknowledged-restatements",
        type=Path,
        default=None,
        help="registry of exact, reasoned historical target restatements",
    )
    parser.add_argument("--notify", action="store_true", help="send the alert to Telegram")
    parser.add_argument(
        "--always-report",
        action="store_true",
        help="send a message even when healthy (default: silence = healthy)",
    )
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.spec is None:
            args.spec = configured_live_profile().spec
        profile = live_track_profile(args.spec)
    except ValueError as exc:
        parser.error(str(exc))
    args.targets_file = args.targets_file or profile.signal_dir / "oos_targets.csv"
    args.state_file = args.state_file or profile.state_path("execution_state.json")
    args.journal_file = args.journal_file or profile.live_dir / "journal.csv"
    if profile.canonical_receipts(args.state_file, args.journal_file):
        args.prior_track_registry = args.prior_track_registry or profile.live_dir / "prior_track_order_registry.json"
        args.acknowledged_restatements = (
            args.acknowledged_restatements or profile.live_dir / "acknowledged_restatements.json"
        )
    args.manifest_file = args.manifest_file or profile.signal_dir / "manifest.json"
    args.out = args.out or profile.live_dir / "health.json"
    args.audit_out = args.audit_out or profile.live_dir / "audit.json"
    return args


def _audit_command(
    json_out: Path,
    capital_flows_file: Path,
    *,
    spec: str = DEFAULT_SPEC,
    targets_file: Path = DEFAULT_TARGETS_FILE,
    manifest_file: Path = DEFAULT_MANIFEST_FILE,
    symbol_map: Path = DEFAULT_SYMBOL_MAP,
    state_file: Path = DEFAULT_STATE_FILE,
    journal_file: Path = DEFAULT_JOURNAL_FILE,
    prior_track_registry: Path | None = None,
    acknowledged_restatements: Path | None = None,
) -> list[str]:
    command = [
        sys.executable,
        str(AUDIT_SCRIPT),
        "--spec",
        str(spec),
        "--json-out",
        str(json_out),
        "--capital-flows-file",
        str(capital_flows_file),
        "--targets-file",
        str(targets_file),
        "--manifest-file",
        str(manifest_file),
        "--symbol-map",
        str(symbol_map),
        "--state-file",
        str(state_file),
        "--journal-file",
        str(journal_file),
    ]
    if prior_track_registry is not None:
        command.extend(
            ["--prior-track-registry", str(prior_track_registry)]
        )
    if acknowledged_restatements is not None:
        command.extend(
            ["--acknowledged-restatements", str(acknowledged_restatements)]
        )
    return command


def _audit_metrics(audit: dict[str, Any]) -> tuple[float | None, float | None]:
    def metric(key: str) -> float | None:
        value = audit.get(key)
        if value is None or value == "" or isinstance(value, bool):
            return None
        try:
            number = float(value)
            return number if isfinite(number) else None
        except (TypeError, ValueError):
            return None

    return metric("equity"), metric("position_value")


def _gross_ratio(*, gross: float, equity: float) -> float | None:
    return gross / equity if equity > 0 else None


def _passive_gross_ok(
    audit: dict[str, Any], state: dict[str, Any], positions: list[dict[str, Any]], *, max_gross: float,
) -> bool:
    """Pair audit marks with audit equity, then verify the second read's quantities and entries."""
    equity, gross = _audit_metrics(audit)
    checked = utc_timestamp(audit.get("checked_at"))
    committed = utc_timestamp(state.get("last_run_at"))
    return (
        type(audit.get("hard_failures")) is int and audit["hard_failures"] == 0
        and state.get("last_status") == "ok"
        and checked is not None and committed is not None and checked > committed
        and equity is not None and gross is not None
        and passive_mark_drift_ok(
            audit.get("positions"), state.get("active_event"), gross=gross,
            equity=equity, max_gross=max_gross, reference_positions=positions,
        )
    )


def _audit_failure_details(
    audit: dict[str, Any],
    *,
    exit_code: int = 0,
    stderr: str = "",
) -> str:
    failures = [
        row
        for row in audit.get("checks") or []
        if isinstance(row, dict) and row.get("hard") and not row.get("ok")
    ]
    if not failures:
        if exit_code != 0:
            diagnostic = stderr.strip()[-1_200:] or "未返回 stderr"
            return f"全链路核对进程失败（退出码 {exit_code}）：{diagnostic}"
        return "全链路核对失败（未返回明细；手动运行 make audit-live）"
    def failed_label(row: dict[str, Any]) -> str:
        label = str(row.get("check") or "未命名检查").strip()
        # Older audit payloads named the check "…通过".  That reads as a
        # contradiction when the same row is being reported as a failure.
        return label.removesuffix("通过").rstrip() or "未命名检查"

    details = "；".join(
        f"{failed_label(row)} — {row.get('detail') or '无详情'}"
        for row in failures
    )
    return f"全链路核对失败：{details}"


def _run_audit(
    capital_flows_file: Path,
    *,
    audit_out: Path | None = None,
    spec: str = DEFAULT_SPEC,
    targets_file: Path = DEFAULT_TARGETS_FILE,
    manifest_file: Path = DEFAULT_MANIFEST_FILE,
    symbol_map: Path = DEFAULT_SYMBOL_MAP,
    state_file: Path = DEFAULT_STATE_FILE,
    journal_file: Path = DEFAULT_JOURNAL_FILE,
    prior_track_registry: Path | None = None,
    acknowledged_restatements: Path | None = None,
) -> tuple[int, dict[str, Any], str]:
    """Run the read-only audit in a subprocess and preserve failure diagnostics."""

    import tempfile

    temporary: tempfile.TemporaryDirectory[str] | None = None
    if audit_out is None:
        temporary = tempfile.TemporaryDirectory(prefix="atlas20-monitor-")
        json_out = Path(temporary.name) / "audit.json"
    else:
        # The auditor resolves latest.json beside its output. Use a unique file
        # in that directory so a failed run cannot read yesterday's report.
        ensure_dir(audit_out.parent)
        with tempfile.NamedTemporaryFile(dir=audit_out.parent, prefix=".audit-", suffix=".json", delete=False) as handle:
            json_out = Path(handle.name)
    try:
        try:
            proc = subprocess.run(
                _audit_command(
                    json_out,
                    capital_flows_file,
                    spec=spec,
                    targets_file=targets_file,
                    manifest_file=manifest_file,
                    symbol_map=symbol_map,
                    state_file=state_file,
                    journal_file=journal_file,
                    prior_track_registry=prior_track_registry,
                    acknowledged_restatements=acknowledged_restatements,
                ),
                cwd=str(PROJECT_ROOT),
                capture_output=True,
                text=True,
                timeout=180,
            )
        except subprocess.TimeoutExpired as exc:
            return 124, {}, f"audit timed out after {exc.timeout:g}s"
        stderr = proc.stderr.strip()
        try:
            payload = json.loads(json_out.read_bytes())
            if not isinstance(payload, dict) or payload.get("spec") != spec:
                raise ValueError("unexpected audit spec or document")
            count = payload.get("hard_failures")
            if type(count) is not int or count < 0 or proc.returncode != int(count > 0):
                raise ValueError("audit result and exit code disagree")
        except (OSError, ValueError) as exc:
            return proc.returncode or 1, {}, f"{stderr}\naudit JSON unavailable or invalid: {exc}".strip()
        if audit_out is not None:
            json_out.replace(audit_out)
        return proc.returncode, payload, stderr
    finally:
        if temporary is not None:
            temporary.cleanup()
        else:
            json_out.unlink(missing_ok=True)


def _position_notional(
    positions: list[dict[str, Any]], symbol_map: dict[str, str]
) -> dict[str, float]:
    by_symbol = symbol_to_asset_index(symbol_map)
    out: dict[str, float] = {}
    for row in positions:
        symbol = str(row.get("symbol") or "").upper()
        asset = by_symbol.get(symbol)
        if asset is None:
            continue
        out[asset] = out.get(asset, 0.0) + _position_signed_notional(row)
    return out


def _event_position_issues(
    state: dict[str, Any],
    positions: list[dict[str, Any]],
    symbol_map: dict[str, str],
    specs: dict[str, ContractSpec],
) -> list[str]:
    """Compare the live book to the quantities frozen by the active event.

    The target ledger is event-driven: after an event is applied, price moves
    change the *notional weight* while the correct quantity stays frozen.  A
    monitor that re-multiplies the old weight by today's equity creates false
    drift alerts.  Use the same quantity invariant as ``audit-live``.
    """

    active_event = state.get("active_event")
    if not isinstance(active_event, dict):
        return ["执行状态没有 active target event"]
    try:
        quantities = effective_event_target_quantities(active_event)
    except ValueError as exc:
        return [str(exc)]
    weights = active_event.get("target_weights")
    if not isinstance(weights, dict):
        return ["执行状态 active target event 缺少冻结目标权重"]
    has_quantity_anchor = isinstance(active_event.get("target_quantities"), dict)
    if not quantities and (not has_quantity_anchor or bool(weights)):
        return ["执行状态 active target event 缺少冻结目标数量"]
    prices = active_event.get("prices")
    stopped = active_event.get("stopped_symbols")
    specs_by_symbol = {
        str(getattr(spec, "symbol", "")).upper(): spec
        for spec in specs.values()
        if str(getattr(spec, "symbol", "")).strip()
    }
    issues = _event_quantity_issues(
        target_quantities=quantities,
        target_weights=weights,
        symbol_assets=symbol_to_asset_index(symbol_map),
        positions=positions,
        specs_by_symbol=specs_by_symbol,
        event_prices=prices if isinstance(prices, dict) else {},
        stopped_symbols=stopped if isinstance(stopped, dict) else {},
        risk_cap_scaled=active_event.get("risk_overlay") is not None,
    )
    target_symbols = {str(symbol).upper() for symbol in quantities}
    actual_symbols = {
        str(row.get("symbol") or "").upper()
        for row in positions
        if abs(_position_signed_notional(row)) > 1e-12
    }
    extra = sorted(actual_symbols - target_symbols)
    if extra:
        issues.append("计划外持仓: " + ", ".join(extra))
    return issues


def _execution_freshness(
    state_file: Path, now: datetime, *, spec: str | None = None,
) -> tuple[bool, str]:
    """Fail unless the latest daily run is both successful and recent."""

    if not state_file.exists():
        return False, "无执行记录"
    now = now.astimezone(timezone.utc)
    state = json.loads(state_file.read_text(encoding="utf-8"))
    if not isinstance(state, dict):
        return False, "执行状态格式错误"
    last_at = state.get("last_run_at") or ""
    if not last_at:
        return False, "执行记录缺少时间"
    status = str(state.get("last_status") or "missing")
    mode = str(state.get("last_run_mode") or "execution")
    if status != "ok":
        return False, f"最近一次执行未完成（{status}）"
    try:
        last = datetime.fromisoformat(str(last_at))
    except ValueError:
        return False, "执行记录时间无效"
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    age_hours = (now - last).total_seconds() / 3600.0
    if age_hours < 0:
        return False, "执行记录时间晚于巡检时间"
    today = now.date().isoformat()
    last_key = str(state.get("last_key") or "")
    parts = last_key.split("|")
    if len(parts) not in {3, 4} or not all(parts) or (spec and parts[0] != spec):
        return False, "执行记录与当前策略不匹配"
    execution_today = parts[-1] == today and last.astimezone(timezone.utc).date() == now.date()
    runs = state.get("runs")
    if isinstance(runs, list):
        execution = next((row for row in reversed(runs) if isinstance(row, dict)
                          and row.get("mode") == "execution"), None)
        if execution is None or execution.get("status") != "ok" or execution.get("key") != last_key:
            execution_today = False
        elif "ran_at" in execution:
            try:
                ran_at = datetime.fromisoformat(str(execution["ran_at"]))
                if (ran_at.tzinfo is None or ran_at > last or ran_at > now
                        or ran_at.astimezone(timezone.utc).date() != now.date()):
                    execution_today = False
            except ValueError:
                execution_today = False
    else:
        # Legacy state files without a run list only prove a direct execution.
        execution_today = execution_today and runs is None and mode == "execution"
    if now.hour >= EXECUTION_OVERDUE_UTC_HOUR and not execution_today:
        return False, "今日执行未成功"
    if age_hours > MAX_EXECUTION_AGE_HOURS:
        return False, f"超过 {MAX_EXECUTION_AGE_HOURS:.0f} 小时未成功执行"
    beijing = last.astimezone(timezone(timedelta(hours=8)))
    return True, (
        f"{mode} · {beijing.strftime('%Y-%m-%d %H:%M')} 北京"
        f"（{age_hours:.1f} 小时前）"
    )


def _format_monitor_issue(issue: str) -> str:
    """Collapse raw audit wording into one short operator-facing issue."""

    text = " ".join(str(issue or "").split()).removeprefix("全链路核对失败：")
    if text.startswith("无计划外持仓") and "—" in text:
        raw_assets = text.split("—", 1)[1].strip()
        assets = [
            item.strip().split()[0]
            for item in raw_assets.split(",")
            if item.strip()
        ]
        return "计划外持仓：" + "、".join(assets)
    if text.startswith(("今天没有成功的 execution 运行", "最近一次执行未完成")):
        return "今日执行未成功"
    if text.startswith("最新执行报告与执行状态一致"):
        return "执行报告与状态不一致"
    if "funding." in text or "settlement_coverage" in text:
        return "资金费数据不完整"
    if "panel." in text:
        return "日线面板不完整"
    if "marks." in text or "required mark bar" in text:
        return "行情 mark 数据不完整"
    return text if len(text) <= 120 else text[:117].rstrip() + "..."


def _format_monitor_message(
    *,
    now: datetime,
    equity: float | None,
    gross: float | None,
    ratio: float | None,
    day_pnl: float | None,
    signal_date: str,
    execution_detail: str,
    issues: list[str],
) -> str:
    beijing = now.astimezone(timezone(timedelta(hours=8)))
    lines = [f"🩺 Atlas20 巡检 · {beijing.strftime('%Y-%m-%d %H:%M')} 北京", ""]
    lines.append(f"权益：{equity:.2f} USDT" if equity is not None else "权益：未知")
    if gross is None:
        lines.append("仓位：未知")
    elif ratio is None:
        lines.append(f"仓位：{gross:.2f} USDT")
    else:
        lines.append(f"仓位：{gross:.2f} USDT（{ratio:.2f}x）")
    if day_pnl is not None:
        lines.append(f"较上次记账：{day_pnl:+.2f} USDT")
    signal_label = str(signal_date)
    try:
        signal_label = str(pd.Timestamp(signal_date).date())
    except (TypeError, ValueError):
        pass
    lines.append(f"信号日：{signal_label}")
    lines.append(f"最近执行：{execution_detail}")
    compact_issues = list(dict.fromkeys(_format_monitor_issue(item) for item in issues))
    lines.append("")
    if compact_issues:
        lines.append("⚠️ 需要处理：")
        lines.extend(f"• {item}" for item in compact_issues)
    else:
        lines.append("✅ 正常")
    return "\n".join(lines)


def _ledger_change(
    journal: pd.DataFrame,
    capital_flows_file: Path,
    *,
    equity: float,
    now: datetime,
) -> float | None:
    """Account change since the latest ledger row, excluding outside cash."""

    latest = latest_row(journal)
    if latest is None or latest.get("equity") is None:
        return None
    flow = net_capital_flow(
        capital_flows_file,
        after=latest.get("run_at_utc"),
        through=now,
    )
    return equity - float(latest["equity"]) - flow


def _send_monitor_telegram(message: str) -> bool:
    """Deliver ``message`` to all configured Telegram chats with per-chat isolation."""

    token = os.environ.get("ATLAS20_TELEGRAM_BOT_TOKEN", "")
    chat_ids = _chat_ids(os.environ.get("ATLAS20_TELEGRAM_CHAT_ID"))
    if not token or not chat_ids:
        print(
            "monitor: no telegram credentials in environment; alert not sent",
            file=sys.stderr,
        )
        return False
    api_base = os.environ.get(
        "ATLAS20_TELEGRAM_API_BASE", "https://api.telegram.org"
    )
    ok = True
    for chat_id in chat_ids:
        try:
            try:
                send_telegram_message(
                    message,
                    token=token,
                    chat_id=chat_id,
                    api_base=api_base,
                )
            except TypeError:
                send_telegram_message(message, token=token, chat_id=chat_id)
        except Exception as exc:  # noqa: BLE001
            ok = False
            print(
                f"monitor: failed to send Telegram alert to {chat_id}: {exc}",
                file=sys.stderr,
            )
    return ok


def _main(args: argparse.Namespace) -> int:
    now = datetime.now(timezone.utc)

    audit_exit, audit, audit_stderr = _run_audit(
        args.capital_flows_file,
        audit_out=args.audit_out,
        spec=args.spec,
        targets_file=args.targets_file,
        manifest_file=args.manifest_file,
        symbol_map=args.symbol_map,
        state_file=args.state_file,
        journal_file=args.journal_file,
        prior_track_registry=args.prior_track_registry,
        acknowledged_restatements=args.acknowledged_restatements,
    )
    profile = live_track_profile(args.spec)
    spec_max_gross = float(profile.manifest_top_level["max_total_gross"])
    audit_failures = int(audit.get("hard_failures") or 0)
    equity, gross = _audit_metrics(audit)

    client = BitgetPrivateClient(BitgetCredentials.from_env())
    positions = client.current_positions()
    symbol_map = load_symbol_map(args.symbol_map)
    manifest_content = args.manifest_file.read_bytes()
    targets_content = args.targets_file.read_bytes()
    manifest = json.loads(manifest_content)
    signal, _hint, book = load_latest_targets(
        args.targets_file, content=targets_content, fallback_signal_date=manifest.get("signal_end_date")
    )
    signal_date = str(signal.date())
    targets = target_weights_from_book(book, symbol_map, spec=args.spec)

    session = requests.Session()
    specs = specs_from_instruments(
        fetch_public_instruments(session),
        spec_symbol_universe(symbol_map, targets),
    )

    issues: list[str] = []
    if audit and (
        audit.get("spec") != args.spec
        or audit.get("manifest_sha256") != hashlib.sha256(manifest_content).hexdigest()
        or audit.get("targets_sha256") != hashlib.sha256(targets_content).hexdigest()
        or audit.get("signal_date") != signal_date
    ):
        issues.append("审计与当前策略、信号日或冻结文件不一致")
    missing_mappings = missing_asset_mappings(symbol_map, targets)
    if missing_mappings:
        issues.append(
            "冻结目标缺少 Bitget 合约映射: " + ", ".join(missing_mappings)
        )
    target_gross = target_gross_weight(targets)
    if target_gross > spec_max_gross + 1e-9:
        issues.append(
            f"冻结目标 gross {target_gross:.2f}x 超过规格上限 {spec_max_gross:.2f}x"
        )
    missing_specs = missing_contract_specs(specs, set(targets))
    if missing_specs:
        issues.append(
            "冻结目标缺少 Bitget 合约规格: " + ", ".join(missing_specs)
        )
    unknown_symbols = _unknown_position_symbols(positions, symbol_map)
    if unknown_symbols:
        issues.append(
            "存在无法唯一映射到冻结资产的持仓: " + ", ".join(unknown_symbols)
        )
    if audit_exit != 0 or audit_failures or equity is None or gross is None:
        issues.append(
            _audit_failure_details(
                audit,
                exit_code=audit_exit,
                stderr=audit_stderr,
            )
        )

    try:
        state_payload = json.loads(args.state_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        state_payload = {}
        issues.append(f"执行状态不可读：{exc}")
    if not isinstance(state_payload, dict):
        state_payload = {}
        issues.append("执行状态不是 JSON 对象")
    issues.extend(_event_position_issues(state_payload, positions, symbol_map, specs))

    ratio = (
        _gross_ratio(gross=gross, equity=equity)
        if gross is not None and equity is not None
        else None
    )
    if ratio is not None and ratio > spec_max_gross + 1e-9:
        if not (profile.long_only and _passive_gross_ok(audit, state_payload, positions, max_gross=spec_max_gross)):
            issues.append(f"总名义 {ratio:.6f}x 权益，超过规格上限 {spec_max_gross:.2f}x")
    elif equity is not None and equity <= 0 and gross is not None and gross > 1.0:
        issues.append(
            f"权益 {equity:.2f} USDT 但仓位价值 {gross:.2f} USDT，无法计算名义倍数，请立即核对"
        )

    if equity is not None and equity < EXECUTION_FLOOR_USDT:
        issues.append(f"权益 {equity:.2f} USDT 低于执行下限 {EXECUTION_FLOOR_USDT:.0f}")

    fresh_ok, fresh_detail = _execution_freshness(args.state_file, now, spec=args.spec)
    if not fresh_ok:
        issues.append(fresh_detail)

    journal = load_journal(args.journal_file)
    day_pnl = (
        _ledger_change(
            journal,
            args.capital_flows_file,
            equity=equity,
            now=now,
        )
        if equity is not None
        else None
    )

    flags = {
        "spec": args.spec,
        "audit_exit": audit_exit,
        "audit_stderr": audit_stderr or None,
        "equity": equity,
        "position_value": gross,
        "issues": issues,
        "handoff_publication_warning": state_payload.get("handoff_publication_warning"),
        "checked_at": now.isoformat(),
    }
    ensure_dir(args.out.parent)
    atomic_write_text(args.out, json.dumps(flags, indent=2, ensure_ascii=False))

    message = _format_monitor_message(
        now=now,
        equity=equity,
        gross=gross,
        ratio=ratio,
        day_pnl=day_pnl,
        signal_date=signal_date,
        execution_detail=fresh_detail,
        issues=issues,
    )
    if not args.quiet:
        print(message)

    if issues or args.always_report:
        if args.notify:
            if not _send_monitor_telegram(message) and not issues:
                return 1

    return 1 if issues else 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        return _main(args)
    except (Exception, SystemExit) as exc:
        if isinstance(exc, SystemExit) and exc.code in (None, 0):
            return 0
        now = datetime.now(timezone.utc)
        issue = f"巡检进程异常：{type(exc).__name__}: {exc}"
        flags = {
            "spec": args.spec,
            "audit_exit": None,
            "audit_stderr": None,
            "equity": None,
            "position_value": None,
            "issues": [issue],
            "checked_at": now.isoformat(),
        }
        ensure_dir(args.out.parent)
        atomic_write_text(args.out, json.dumps(flags, indent=2, ensure_ascii=False))
        message = _format_monitor_message(
            now=now,
            equity=None,
            gross=None,
            ratio=None,
            day_pnl=None,
            signal_date="未知",
            execution_detail="未知",
            issues=[issue],
        )
        if not args.quiet:
            print(message)
        if args.notify:
            _send_monitor_telegram(message)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
