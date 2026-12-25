"""Cross-check the live derivatives track against the venue, end to end.

Answers one question: *can every number in the daily report be reproduced
from an independent source?*  It re-reads the exchange, the frozen target
book and the local ledger, then checks

1. the account identity ``usdtEquity == USDT-equivalent collateral + isolated margin + unrealisedPnl``,
2. account-level ``positionValue`` is reconciled with open legs, using the
   isolated ``current-position`` rows when Bitget exposes zero there,
3. every trade in the ledger exists in the venue's order history with the
   same quantity, average price and fee,
4. the current book matches the frozen target book (within one contract lot),
5. the ledger's PnL chain adds up after excluding external capital flows,
6. nothing is held that the frozen book does not ask for,
7. the gross notional, venue leverage and isolated-margin utilization respect
   the selected frozen track profile.

Exit code 0 when every hard check passes, 1 otherwise.  Read-only: it never
places or cancels an order.
"""

# ruff: noqa: E402

from __future__ import annotations

import argparse
import hashlib
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from math import fsum, isfinite, ulp
import json
from pathlib import Path
import sys
from typing import Any

import pandas as pd
import requests

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_ROOT / "src"
for path in (PROJECT_ROOT, SRC_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from atlas20.derivatives.account import (
    MARK_PRICE_TRIGGER,
    BitgetCredentials,
    BitgetPrivateClient,
    account_fingerprint,
    account_state_binding_issue,
    isolated_margin_capability_error,
    parse_uta_order_fee,
)  # noqa: E402
from atlas20.derivatives.bitget import BitgetAPIError  # noqa: E402
from atlas20.derivatives.data_audit import audit_derivatives_data  # noqa: E402
from atlas20.derivatives.execution import ContractSpec, isolated_target_margin  # noqa: E402
from atlas20.derivatives.gross import execution_gross_ok, passive_mark_drift_ok
from atlas20.derivatives.live_chain import (  # noqa: E402
    L106_PURELONG_G125_M090_SPEC,
    LIVE_MAX_MARK_STALENESS_HOURS,
    LiveTrackProfile,
    active_event_run_issue,
    committed_report_issues,
    configured_live_profile,
    execution_state_track_issue,
    frozen_event_quantities,
    live_track_profile,
    manifest_spec_issues,
    manifest_staleness_hours,
    manifest_targets_hash_issue,
    utc_timestamp,
)
from atlas20.derivatives.live_executor import (  # noqa: E402
    known_order_identities,
    short_stop_symbol_issue,
)
from atlas20.derivatives.live_journal import (  # noqa: E402
    check_child_notional,
    DEFAULT_CAPITAL_FLOWS_FILE,
    effective_event_target_quantities,
    is_venue_quote_quantization,
    load_journal,
    net_capital_flow,
    protected_short_stops,
    protected_short_symbols,
)
from atlas20.derivatives.live_targets import float_mapping_close  # noqa: E402
from atlas20.derivatives.mapping import cached_contracts  # noqa: E402
from atlas20.logging_utils import atomic_write_text, ensure_dir  # noqa: E402

from scripts.plan_live_execution import (  # noqa: E402
    DEFAULT_SYMBOL_MAP,
    DEFAULT_TARGETS_FILE as DEFAULT_TARGETS_FILE,
    fetch_public_instruments,
    load_symbol_map,
    missing_asset_mappings,
    spec_symbol_universe,
    specs_from_instruments,
    symbol_to_asset_index,
    target_weights_from_book,
    target_gross_weight,
)
from scripts.send_derivatives_signal import load_latest_targets  # noqa: E402

DEFAULT_JOURNAL_FILE = Path("reports/ls45_live_g125_live/journal.csv")
DEFAULT_MANIFEST_FILE = Path("reports/ls45_live_g125/manifest.json")
DEFAULT_JSON_OUT = Path("reports/ls45_live_g125_live/audit.json")
DEFAULT_DRILL_REGISTRY = Path("reports/ls45_live_g125_live/venue_drill_order_registry.json")
DEFAULT_STATE_FILE = Path("data/ls45_g125_execution_state.json")
DEFAULT_RAW_DIR = Path("data/raw/bitget_derivatives/merged_oos_20261112")
DEFAULT_PANEL_FILE = Path("data/processed/panel_daily.csv")
SPEC_VENUE_LEVERAGE = 2.0
SPEC_MIN_MARGIN_RATIO = 0.45
EXECUTION_FLOOR_USDT = 20.0


def _execution_floor_issue(equity: float, *, floor_usdt: float) -> str | None:
    """Explain why the executor would refuse to add new risk."""

    if equity < float(floor_usdt):
        return f"权益 {equity:.2f} USDT 低于执行下限 {float(floor_usdt):.2f} USDT"
    return None


def _num(value: object) -> float:
    if value is None or value == "":
        return 0.0
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


def _unknown_position_symbols(
    positions: list[dict[str, Any]],
    symbols_by_asset: dict[str, str],
) -> list[str]:
    index = symbol_to_asset_index(symbols_by_asset)
    return sorted(
        {
            str(row.get("symbol") or "").upper()
            for row in positions
            if str(row.get("symbol") or "").upper() not in index
        }
    )


def _position_risk_issues(
    positions: list[dict[str, Any]],
    *,
    expected_leverage: float = SPEC_VENUE_LEVERAGE,
    min_margin_ratio: float = SPEC_MIN_MARGIN_RATIO,
) -> list[str]:
    """Check venue margin mode, leverage and the per-leg initial buffer."""

    issues: list[str] = []
    for row in positions:
        qty = _position_signed_qty(row)
        if abs(qty) <= 1e-12:
            continue
        symbol = str(row.get("symbol") or "").upper() or "<missing-symbol>"
        mode = str(row.get("marginMode") or "").strip().lower()
        if mode != "isolated":
            issues.append(f"{symbol}: marginMode={mode or 'missing'}，要求 isolated")

        pos_side = str(row.get("posSide") or "").lower()
        raw_leverage = row.get("leverage")
        if raw_leverage in (None, ""):
            raw_leverage = (
                row.get("shortLeverage")
                if pos_side == "short"
                else row.get("longLeverage")
            )
        leverage = _num(raw_leverage)
        if not isfinite(leverage) or leverage <= 0.0:
            issues.append(f"{symbol}: leverage 缺失或非法 ({raw_leverage!r})")
        elif abs(leverage - expected_leverage) > 1e-9:
            issues.append(
                f"{symbol}: leverage={leverage:g}，要求 {expected_leverage:g}x"
            )

        mark = _num(row.get("markPrice"))
        notional = abs(qty) * mark
        raw_margin = row.get("positionBalance")
        if raw_margin in (None, ""):
            raw_margin = row.get("marginSize")
        if raw_margin in (None, ""):
            raw_margin = row.get("isolatedMargin")
        margin = _num(raw_margin)
        if not isfinite(notional) or notional <= 0.0:
            issues.append(f"{symbol}: 无法计算名义价值 (qty={qty:g}, mark={mark:g})")
        elif not isfinite(margin) or margin <= 0.0:
            issues.append(f"{symbol}: positionBalance 缺失或为零")
        else:
            minimum = isolated_target_margin(
                qty=qty, mark_price=mark, entry_price=_num(row.get("avgPrice")),
                side="short" if qty < 0 else "long", margin_ratio=min_margin_ratio,
                current_locked=margin, leverage=expected_leverage,
            )
            if margin + 1e-9 < minimum:
                issues.append(
                    f"{symbol}: margin {margin:.6g} < {minimum:.6g} "
                    f"({min_margin_ratio:.0%} buffer including floating loss)"
                )
    return issues


def _finite_number_issue(value: object, field: str) -> str | None:
    if value is None or value == "":
        return f"{field} 缺失"
    if isinstance(value, bool):
        return f"{field} 非法 ({value!r})"
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return f"{field} 非法 ({value!r})"
    if not isfinite(number):
        return f"{field} 非有限值 ({value!r})"
    return None


def _available_usdt(assets: dict[str, Any]) -> float | None:
    rows = assets.get("assets")
    if not isinstance(rows, list):
        return None
    values = [
        row.get("available") for row in rows
        if isinstance(row, dict) and str(row.get("coin", "")).strip().upper() == "USDT"
    ]
    if len(values) != 1 or values[0] is None or _finite_number_issue(values[0], "USDT available"):
        return None
    return float(values[0])


def _account_data_issues(assets: dict[str, Any]) -> list[str]:
    issues: list[str] = []
    for key in ("usdtEquity", "usdtUnrealisedPnl", "positionValue"):
        issue = _finite_number_issue(assets.get(key), key)
        if issue:
            issues.append(issue)
    rows = assets.get("assets")
    if not isinstance(rows, list):
        issues.append("assets rows 缺失或不是数组")
        rows = []
    usdt_rows = [
        row for row in rows
        if isinstance(row, dict) and str(row.get("coin", "")).strip().upper() == "USDT"
    ]
    if not usdt_rows:
        issues.append("USDT asset row 缺失")
    elif len(usdt_rows) != 1:
        issues.append("USDT asset row 重复")
    else:
        usdt_row = usdt_rows[0]
        for key in ("balance", "available"):
            issue = _finite_number_issue(usdt_row.get(key), f"USDT {key}")
            if issue:
                issues.append(issue)
    for row in rows:
        if not isinstance(row, dict):
            issues.append("asset row is not an object")
            continue
        coin = str(row.get("coin") or "").strip().upper() or "<missing-coin>"
        if coin == "USDT":
            continue
        issue = _finite_number_issue(row.get("usdValue"), f"{coin} usdValue")
        if issue:
            issues.append(issue)
    return issues


def _usdt_equivalent_balance(assets: dict[str, Any]) -> float:
    """Collateral expressed in the account's USDT-equity convention.

    Unified multi-assets accounts can hold BGB or another coin alongside USDT.
    USDT rows contribute their ``equity`` one-for-one; other coins contribute
    their venue-provided ``usdValue``.  Treating only the USDT row as the whole
    balance produces a false identity failure on an otherwise valid account.
    """

    total = 0.0
    for row in assets.get("assets") or []:
        if not isinstance(row, dict):
            continue
        coin = str(row.get("coin") or "").upper()
        if coin == "USDT":
            total += _num(row.get("equity"))
            if row.get("equity") in (None, ""):
                total += _num(row.get("balance"))
        else:
            total += _num(row.get("usdValue"))
    return total


def _isolated_margin_balance(positions: list[dict[str, Any]]) -> float:
    """Sum the margin held inside open isolated position legs."""

    return sum(
        _num(row.get("positionBalance"))
        for row in positions
        if abs(_num(row.get("total"))) > 1e-12
    )


def _account_identity_components(
    assets: dict[str, Any],
    positions: list[dict[str, Any]],
) -> tuple[float, float, float, float]:
    """Return the four values used by the UTA account identity check."""

    return (
        _num(assets.get("usdtEquity")),
        _usdt_equivalent_balance(assets),
        _isolated_margin_balance(positions),
        _num(assets.get("usdtUnrealisedPnl")),
    )


def _position_value_reconciliation(
    reported_position_value: float,
    mark_notional: float,
    positions: list[dict[str, Any]],
) -> tuple[bool, str]:
    """Reconcile the account-level value with the independent position rows.

    Bitget's UTA ``assets.positionValue`` is zero for isolated futures while
    ``current-position`` still carries the open legs.  In that specific shape,
    use the position rows and require every open leg to be isolated with a
    positive ``positionBalance``; a zero account-level value without that
    evidence remains a hard failure.
    """

    tolerance = max(0.05, 0.003 * abs(mark_notional))
    if abs(reported_position_value - mark_notional) <= tolerance:
        return (
            True,
            f"交易所 {reported_position_value:.4f} vs 重算 {mark_notional:.4f}",
        )

    active = [
        row for row in positions if abs(_num(row.get("total"))) > 1e-12
    ]
    isolated_zero = (
        abs(reported_position_value) <= 1e-12
        and bool(active)
        and all(str(row.get("marginMode") or "").lower() == "isolated" for row in active)
        and all(_num(row.get("positionBalance")) > 0.0 for row in active)
    )
    if isolated_zero:
        return (
            True,
            "Bitget assets.positionValue=0 for isolated legs; "
            f"current-position 重算 {mark_notional:.4f}",
        )

    return (
        False,
        f"交易所 {reported_position_value:.4f} vs 重算 {mark_notional:.4f}；"
        "positionValue=0 回退需要所有持仓均为 isolated 且 positionBalance>0",
    )


def _position_data_issues(positions: list[dict[str, Any]]) -> list[str]:
    issues: list[str] = []
    for row in positions:
        symbol = str(row.get("symbol") or "").upper() or "<missing-symbol>"
        issue = _finite_number_issue(row.get("total"), f"{symbol} total")
        if issue:
            issues.append(issue)
            continue
        total = _num(row.get("total"))
        if abs(total) <= 1e-12:
            continue
        pos_side = str(row.get("posSide") or "").strip().lower()
        if pos_side not in {"", "long", "short", "net"}:
            issues.append(f"{symbol} posSide 非法 ({pos_side!r})")
        entry_value = row.get("avgPrice")
        issue = _finite_number_issue(entry_value, f"{symbol} avgPrice")
        if issue:
            issues.append(issue)
        elif _num(entry_value) <= 0.0:
            issues.append(f"{symbol} avgPrice must be positive ({entry_value!r})")
        mark_value = row.get("markPrice")
        issue = _finite_number_issue(mark_value, f"{symbol} markPrice")
        if issue:
            issues.append(issue)
        elif _num(mark_value) <= 0.0:
            issues.append(f"{symbol} markPrice must be positive ({mark_value!r})")
        for key in ("unrealisedPnl", "totalFunding"):
            issue = _finite_number_issue(row.get(key), f"{symbol} {key}")
            if issue:
                issues.append(issue)
    return issues


def _position_side_issues(positions: list[dict[str, Any]]) -> list[str]:
    """Reject duplicate or opposite hedge legs for one frozen-book asset."""

    sides_by_symbol: dict[str, list[str]] = {}
    for row in positions:
        symbol = str(row.get("symbol") or "").upper() or "<missing-symbol>"
        raw_total = row.get("total")
        if raw_total is None:
            continue
        try:
            total = float(raw_total)
        except (TypeError, ValueError):
            continue
        if not isfinite(total) or abs(total) <= 1e-12:
            continue
        pos_side = str(row.get("posSide") or "").strip().lower()
        if pos_side == "long":
            side = "long"
        elif pos_side == "short":
            side = "short"
        elif pos_side in {"", "net"}:
            side = "short" if total < 0.0 else "long"
        else:
            side = "unknown"
        sides_by_symbol.setdefault(symbol, []).append(side)

    issues: list[str] = []
    for symbol, sides in sorted(sides_by_symbol.items()):
        unique = set(sides)
        if len(sides) > 1:
            if unique == {"long", "short"}:
                issues.append(f"{symbol}:long+short")
            else:
                issues.append(f"{symbol}:duplicate-{sides[0]}")
    return issues


def _fees(row: dict[str, Any]) -> float:
    fee, _ = parse_uta_order_fee(row)
    return fee


def _journal_trade_rows(raw: object) -> list[dict[str, Any]]:
    """Decode one journal trades cell, preserving malformed data as an error."""

    if raw is None or raw == "":
        text: str | bytes | bytearray = "[]"
    elif isinstance(raw, (str, bytes, bytearray)):
        text = raw
    else:
        raise ValueError(f"invalid JSON: {raw!r}")
    try:
        rows = json.loads(text)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid JSON: {exc}") from exc
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("trades must be an array of objects")
    return [dict(row) for row in rows]


_OrderKey = tuple[str, str]


def _order_key(symbol: object, order_id: object) -> _OrderKey:
    return str(symbol or "").strip().upper(), str(order_id or "").strip()


def _order_index(
    rows: Iterable[dict[str, Any]], id_field: str = "orderId",
) -> dict[_OrderKey, dict[str, Any]]:
    return {
        _order_key(row.get("symbol"), row[id_field]): row
        for row in rows if row.get(id_field)
    }


def _indexed_order(
    index: Mapping[Any, dict[str, Any]], symbol: object, order_id: object,
) -> dict[str, Any] | None:
    """Match a scoped order, allowing an unambiguous legacy row without a symbol."""
    scope, oid = _order_key(symbol, order_id)
    if not oid:
        return None
    row = index.get((scope, oid)) or index.get(("", oid))
    if row is not None:
        return row
    # Older callers supplied a bare-key mapping. Never accept a different leg.
    legacy = index.get(oid)
    if legacy is not None:
        observed = str(legacy.get("symbol") or "").strip().upper()
        return legacy if not scope or not observed or scope == observed else None
    if not scope:
        matches = [row for key, row in index.items() if isinstance(key, tuple) and key[1] == oid]
        if len(matches) == 1:
            return matches[0]
    return None


def _position_signed_qty(row: dict[str, Any]) -> float:
    """Signed quantity from both hedge and one-way position payloads."""

    total = _num(row.get("total"))
    if abs(total) <= 1e-12:
        return 0.0
    pos_side = str(row.get("posSide") or "").lower()
    short = pos_side == "short" or (pos_side in {"", "net"} and total < 0.0)
    return -abs(total) if short else abs(total)


def _position_signed_notional(row: dict[str, Any]) -> float:
    """Signed mark notional, negative for each short leg."""

    mark = _num(row.get("markPrice"))
    return _position_signed_qty(row) * mark


def _position_short_stop_expectations(
    positions: list[dict[str, Any]],
    *,
    specs_by_symbol: Mapping[str, ContractSpec],
    short_stop_loss_pct: float | None,
) -> dict[str, float]:
    """Recompute each live short's 20% stop from venue entry and price grid."""

    if (
        short_stop_loss_pct is None
        or not isfinite(short_stop_loss_pct)
        or not 0.0 < short_stop_loss_pct < 1.0
    ):
        return {}
    expected: dict[str, float] = {}
    for row in positions:
        if _position_signed_qty(row) >= 0.0:
            continue
        symbol = str(row.get("symbol") or "").upper()
        spec = specs_by_symbol.get(symbol)
        avg_price = _num(row.get("avgPrice"))
        if not symbol or spec is None or not isfinite(avg_price) or avg_price <= 0.0:
            continue
        expected[symbol] = float(
            spec.round_up_price(avg_price * (1.0 + float(short_stop_loss_pct)))
        )
    return expected


def _short_stop_expectation_gaps(
    positions: list[dict[str, Any]],
    *,
    expected_stops: Mapping[str, float],
) -> list[str]:
    """Open shorts whose stop cannot be independently recomputed."""

    expected = {str(symbol).upper() for symbol in expected_stops}
    open_shorts = {
        str(row.get("symbol") or "").upper()
        for row in positions
        if _position_signed_qty(row) < 0.0
    }
    return sorted(symbol for symbol in open_shorts if symbol and symbol not in expected)


def _short_stop_liquidation_issues(
    positions: list[dict[str, Any]],
    *,
    expected_stops: Mapping[str, float],
) -> list[str]:
    """Open shorts whose stop is not strictly before venue liquidation."""

    issues: list[str] = []
    for row in positions:
        if _position_signed_qty(row) >= 0.0:
            continue
        symbol = str(row.get("symbol") or "").upper()
        stop = _num(expected_stops.get(symbol))
        liquidation = _num(row.get("liquidationPrice"))
        if not symbol or not (0.0 < stop < liquidation and isfinite(liquidation)):
            issues.append(symbol or "<missing-symbol>")
    return sorted(set(issues))


def _minimum_tradeable_qty(spec: ContractSpec, price: float) -> float | None:
    """Smallest exchange-step quantity that also clears the venue's USDT floor."""

    return spec.minimum_tradeable_qty(price)


def _minimum_trade_would_improve(
    actual_qty: float,
    target_qty: float,
    minimum_qty: float,
) -> bool:
    """Whether one venue-minimum order strictly reduces the target gap."""

    actual_gap = abs(actual_qty - target_qty)
    if target_qty > actual_qty:
        proposed = actual_qty + minimum_qty
    else:
        proposed = max(0.0, actual_qty - minimum_qty)
    return abs(proposed - target_qty) < actual_gap - 1e-12


def _active_event_state_issues(
    state: Mapping[str, object],
    *,
    signal_date: pd.Timestamp,
    journal: pd.DataFrame,
    expected_targets_sha256: str | None = None,
    expected_weights: Mapping[str, float] | None = None,
) -> list[str]:
    """Verify the persisted active event against the ledger and journal."""

    issues: list[str] = []
    last_status = str(state.get("last_status") or "")
    if last_status != "ok":
        issues.append(f"execution state last_status={last_status or '<missing>'}, expected ok")
    event = state.get("active_event")
    if not isinstance(event, dict):
        return [*issues, "execution state has no active target event"]
    expected_signal = str(pd.Timestamp(signal_date).date())
    event_signal = str(event.get("signal_date") or "")
    event_is_delayed = _active_event_is_delayed(event, signal_date)
    if expected_weights is not None:
        if not isinstance(event.get("target_quantities"), dict):
            issues.append("active event target_quantities is missing")
        weights = event.get("target_weights")
        if not isinstance(weights, dict):
            issues.append("active event target_weights is missing")
        elif not event_is_delayed and not float_mapping_close(weights, expected_weights):
            issues.append("active event target_weights differ from the frozen book")
    runs = state.get("runs")
    if isinstance(runs, list):
        run_issue = active_event_run_issue(event, runs)
        if run_issue:
            issues.append(run_issue)
    if event_signal != expected_signal and not event_is_delayed:
        issues.append(
            f"active event signal_date {event_signal or '<missing>'} != {expected_signal}"
        )
    if expected_targets_sha256 is not None and not event_is_delayed:
        stored_hash = str(event.get("targets_sha256") or "")
        if stored_hash != str(expected_targets_sha256):
            issues.append(
                "active event targets_sha256 does not match the current target book"
            )
    position_status = str(event.get("position_status") or "")
    if position_status != "ok":
        issues.append(
            "active target event position application is incomplete "
            f"(status={position_status or '<missing>'})"
        )
    if event.get("applied_at"):
        try:
            applied_at = pd.Timestamp(event["applied_at"])
            if pd.isna(applied_at):
                raise ValueError("invalid applied_at")
            if applied_at.tzinfo is None:
                applied_at = applied_at.tz_localize("UTC")
            else:
                applied_at = applied_at.tz_convert("UTC")
        except (TypeError, ValueError):
            issues.append("active event applied_at is invalid")
        else:
            raw_high_water = state.get("stop_reconciliation_through")
            try:
                high_water = pd.Timestamp(raw_high_water)
                if high_water.tzinfo is None:
                    high_water = high_water.tz_localize("UTC")
                else:
                    high_water = high_water.tz_convert("UTC")
            except (TypeError, ValueError):
                high_water = None
            if high_water is None or pd.isna(high_water) or high_water < applied_at:
                history = "order" if event.get("track_spec") == L106_PURELONG_G125_M090_SPEC else "stop"
                issues.append(
                    f"{history} history high-water mark does not cover the active event"
                )

    journal_trades: dict[_OrderKey, dict[str, Any]] = {}
    if not journal.empty:
        for value in journal["trades"]:
            try:
                rows = _journal_trade_rows(value)
            except ValueError:
                continue
            journal_trades.update(_order_index(rows, "order_id"))

    risk_overlay = event.get("risk_overlay")
    if risk_overlay is not None:
        if not isinstance(risk_overlay, dict):
            issues.append("active event risk_overlay is not an object")
        else:
            if str(risk_overlay.get("reason") or "") != "risk_cap_scaled":
                issues.append("active event risk_overlay reason is invalid")
            try:
                overlay_at = pd.Timestamp(risk_overlay.get("applied_at"))
                if pd.isna(overlay_at):
                    raise ValueError("missing overlay time")
                if overlay_at.tzinfo is None:
                    overlay_at = overlay_at.tz_localize("UTC")
                else:
                    overlay_at = overlay_at.tz_convert("UTC")
            except (TypeError, ValueError):
                issues.append("active event risk_overlay applied_at is invalid")
            overlay_quantities = risk_overlay.get("target_quantities")
            if not isinstance(overlay_quantities, dict) or not overlay_quantities:
                issues.append("active event risk_overlay target_quantities is invalid")
            else:
                for symbol, value in overlay_quantities.items():
                    try:
                        quantity = float(value)
                    except (TypeError, ValueError):
                        quantity = float("nan")
                    if not str(symbol).strip() or not isfinite(quantity) or quantity < 0.0:
                        issues.append("active event risk_overlay has an invalid quantity")
                        break

    if risk_overlay is not None or "dust_adjustments" in event:
        try:
            effective_event_target_quantities(event)
        except ValueError as exc:
            issues.append(str(exc))
    stopped_raw = event.get("stopped_symbols")
    if not isinstance(stopped_raw, dict):
        issues.append("active event stopped_symbols is not an object")
        stopped: dict[str, Any] = {}
    else:
        stopped = stopped_raw
    for raw_symbol, raw_record in stopped.items():
        symbol = str(raw_symbol).upper()
        if not isinstance(raw_record, dict):
            issues.append(f"{symbol}: stopped_symbols record is invalid")
            continue
        order_id = str(raw_record.get("order_id") or "")
        strategy_id = str(raw_record.get("strategy_order_id") or "")
        raw_expected_qty = raw_record.get("quantity")
        try:
            expected_qty = (
                float(raw_expected_qty)
                if raw_expected_qty is not None
                else float("nan")
            )
        except (TypeError, ValueError):
            expected_qty = float("nan")
        if not isfinite(expected_qty) or expected_qty <= 0.0:
            issues.append(f"{symbol}: stopped_symbols quantity is invalid")
            continue
        trade_row = _indexed_order(journal_trades, symbol, order_id)
        raw_journal_qty = trade_row.get("qty") if trade_row is not None else None
        try:
            journal_qty = (
                float(raw_journal_qty)
                if raw_journal_qty is not None
                else float("nan")
            )
        except (TypeError, ValueError):
            journal_qty = float("nan")
        if (
            trade_row is None
            or not strategy_id
            or str(trade_row.get("reason") or "") != "venue_strategy_stop"
            or str(trade_row.get("strategy_order_id") or "") != strategy_id
            or str(trade_row.get("symbol") or "").upper() != symbol
            or str(trade_row.get("action") or "").upper() != "CLOSE"
            or str(trade_row.get("side") or "").lower() != "buy"
            or str(trade_row.get("status") or "filled").lower() != "filled"
            or not isfinite(journal_qty)
            or abs(journal_qty - expected_qty)
            > max(1e-9, expected_qty * 1e-8)
        ):
            issues.append(
                f"{symbol}: stopped event is not backed by its journal stop trade"
            )
    return issues


def _active_event_is_delayed(
    active_event: Mapping[str, object] | None,
    signal_date: pd.Timestamp,
) -> bool:
    """Whether a valid active event predates the latest frozen target event.

    This is an actionable pending application, not corrupt state.  An invalid
    event date must never be mistaken for a delayed event merely because its
    text sorts before the target date.
    """

    if not isinstance(active_event, Mapping):
        return False
    raw_event_signal = active_event.get("signal_date")
    if raw_event_signal in (None, ""):
        return False
    try:
        event_day = pd.Timestamp(str(raw_event_signal)).date()
        target_day = pd.Timestamp(signal_date).date()
    except (TypeError, ValueError):
        return False
    return bool(event_day < target_day)


def _state_track_issue(state: Mapping[str, object], expected_spec: str) -> str | None:
    """Require the persisted execution key to belong to the audited track."""

    return execution_state_track_issue(
        state,
        expected_spec,
        empty_issue="执行状态不可用",
    )


def _load_acknowledged_restatements(payload: object) -> dict[str, set[tuple[str, str]]]:
    """Validate an acknowledged-restatement registry payload.

    The registry is the only way a historical restatement may stop failing the
    live audit, so it must bind an exact ``(superseded, authoritative)`` target
    hash pair for one signal date and carry a documented reason.  Anything
    malformed raises instead of silently acknowledging.
    """

    if not isinstance(payload, Mapping):
        raise ValueError("restatement registry must be a JSON object")
    entries = payload.get("restatements")
    if not isinstance(entries, list):
        raise ValueError("restatement registry must contain a restatements array")
    acknowledged: dict[str, set[tuple[str, str]]] = {}
    for entry in entries:
        if not isinstance(entry, Mapping):
            raise ValueError("each restatement entry must be an object")
        signal_day = str(entry.get("signal_date") or "").strip()
        superseded = str(entry.get("superseded_targets_sha256") or "").strip()
        authoritative = str(entry.get("authoritative_targets_sha256") or "").strip()
        reason = str(entry.get("reason") or "").strip()
        if not signal_day or not superseded or not authoritative:
            raise ValueError(
                "each restatement entry needs signal_date, "
                "superseded_targets_sha256 and authoritative_targets_sha256"
            )
        if superseded == authoritative:
            raise ValueError(
                f"restatement entry for {signal_day} names the same hash twice"
            )
        if not reason:
            raise ValueError(
                f"restatement entry for {signal_day} has no documented reason"
            )
        acknowledged.setdefault(signal_day, set()).add((superseded, authoritative))
    return acknowledged


def _restated_target_event_issues(
    state: Mapping[str, object],
    expected_spec: str,
    acknowledged_restatements: object | None = None,
) -> tuple[list[str], list[str]]:
    """Detect multiple target identities recorded for one signal date.

    An execution key contains ``spec|signal_date|targets_sha256|run_day``.
    Retrying the same frozen event is valid; applying a different hash for an
    already recorded signal date is a historical restatement and must fail the
    live audit even when the current files were rewritten into a self-consistent
    snapshot.

    Returns ``(hard_issues, acknowledged_notes)``.  A restatement is only
    downgraded to a note when the registry binds the exact observed hash pair
    for that date; an unknown pair, a third identity or a missing reason stays a
    hard failure.
    """

    successful: dict[str, set[str]] = {}
    attempted: dict[str, set[str]] = {}

    def add(mapping: dict[str, set[str]], key: object) -> None:
        if not isinstance(key, str):
            return
        parts = key.split("|")
        if len(parts) != 4:
            return
        spec, signal_day, target_identity, _run_day = parts
        if spec != expected_spec or not signal_day or not target_identity:
            return
        mapping.setdefault(signal_day, set()).add(target_identity)

    runs = state.get("runs")
    if not isinstance(runs, list):
        return ["执行状态 runs 不是数组，无法验证目标事件历史"], []
    for row in runs:
        if not isinstance(row, Mapping):
            continue
        status = str(row.get("status") or "").lower()
        if status in {"ok", "partial"}:
            add(successful, row.get("key"))

    active_event = state.get("active_event")
    if isinstance(active_event, Mapping):
        active_signal = str(active_event.get("signal_date") or "")
        active_identity = str(active_event.get("targets_sha256") or "")
        active_track = str(active_event.get("track_spec") or "")
        if (
            active_track == expected_spec
            and active_signal
            and active_identity
        ):
            successful.setdefault(active_signal, set()).add(active_identity)

    counts = state.get("attempt_counts")
    if isinstance(counts, Mapping):
        for key, raw_count in counts.items():
            try:
                count = int(raw_count)
            except (TypeError, ValueError):
                continue
            if count > 0:
                add(attempted, key)

    if acknowledged_restatements is None:
        registry: dict[str, set[tuple[str, str]]] = {}
    else:
        registry = _load_acknowledged_restatements(acknowledged_restatements)

    def acknowledged_pairs(signal_day: str, hashes: set[str]) -> bool:
        """Whether every observed identity is explained by one registry pair."""
        if len(hashes) != 2:
            return False
        low, high = sorted(hashes)
        for superseded, authoritative in registry.get(signal_day, set()):
            if {superseded, authoritative} == {low, high}:
                return True
        return False

    issues: list[str] = []
    notes: list[str] = []
    for signal_day in sorted(successful):
        hashes = successful[signal_day]
        if len(hashes) <= 1:
            continue
        if acknowledged_pairs(signal_day, hashes):
            notes.append(
                "已登记的历史重述: "
                f"{signal_day}: {', '.join(sorted(hashes))}"
            )
            continue
        issues.append(
            "同一 signal_date 存在多个成功目标哈希: "
            f"{signal_day}: {', '.join(sorted(hashes))}"
        )
    for signal_day in sorted(attempted):
        hashes = attempted[signal_day]
        if len(hashes) > 1 and len(successful.get(signal_day, set())) <= 1:
            if acknowledged_pairs(signal_day, hashes):
                notes.append(
                    "已登记的历史重述（仅尝试历史）: "
                    f"{signal_day}: {', '.join(sorted(hashes))}"
                )
                continue
            issues.append(
                "同一 signal_date 的尝试历史存在多个目标哈希: "
                f"{signal_day}: {', '.join(sorted(hashes))}"
            )
    return issues, notes


def _latest_report_state_issues(
    path: Path,
    *,
    state: Mapping[str, object],
    expected_spec: str,
    allow_reconcile_report: bool = True,
    max_gross: float | None = None,
) -> list[str]:
    """Check the operator report for the last committed execution or maintenance run."""

    report_path = Path(path)
    if not report_path.is_file():
        return [f"latest report is missing: {report_path}"]
    try:
        payload = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"latest report {report_path} is unreadable: {exc}"]
    if not isinstance(payload, dict):
        return [f"latest report {report_path} is not a JSON object"]
    payload_spec = str(payload.get("spec") or "")
    if payload_spec != expected_spec:
        return [f"latest report spec={payload_spec or '<missing>'}, expected {expected_spec}"]

    payload_status = str(payload.get("status") or "")
    state_status = str(state.get("last_status") or "")
    payload_mode = str(payload.get("mode") or "")
    state_mode = str(state.get("last_run_mode") or "")
    active_event = state.get("active_event")
    event_signal = active_event.get("signal_date") if isinstance(active_event, Mapping) else None
    # Fatal runs write an error report without committing state. Only a later
    # completed run can supersede an error, never a stale sibling report.
    if payload_status == "error":
        occurred_at = utc_timestamp(payload.get("occurred_at"))
        completed_at = utc_timestamp(state.get("last_run_at"))
        if completed_at and occurred_at and completed_at > occurred_at and state_mode != "reconcile_only":
            return []
    else:
        occurred_at = utc_timestamp(payload.get("run_at_utc"))

    if (max_gross is not None and payload_mode == "execution" and payload_status == "ok"
            and not execution_gross_ok(payload.get("report"), max_gross=max_gross)):
        return [f"post-execution gross is invalid or exceeds {max_gross:.4f}x"]

    # Explicit --reconcile-only writes reconcile.json. A duplicate daily run
    # writes its reconciliation into latest.json. Only use the sibling if
    # latest.json belongs to this track and predates the new reconciliation.
    checkpoint = utc_timestamp(state.get("stop_reconciliation_through"))
    if (
        allow_reconcile_report and report_path.name == "latest.json" and state_mode == "reconcile_only"
        and occurred_at and checkpoint and occurred_at < checkpoint
        and (
            payload_status == "error" or (
                payload_status in {"ok", "partial"} and payload.get("signal_date") == event_signal
                and payload_mode in {"execution", "protect_only", "reconcile_only"}
            )
        )
    ):
        sibling = report_path.with_name("reconcile.json")
        if sibling.is_symlink():
            return [f"reconciliation report must be in the track directory: {sibling}"]
        return _latest_report_state_issues(
            sibling, state=state, expected_spec=expected_spec,
            allow_reconcile_report=False, max_gross=max_gross,
        )

    issues: list[str] = []
    if state_status and payload_status != state_status:
        issues.append(f"latest report status={payload_status}, state last_status={state_status}")
    if state_mode and payload_mode != state_mode:
        issues.append(f"latest report mode={payload_mode}, state last_run_mode={state_mode}")
    if event_signal and payload.get("signal_date") != event_signal:
        issues.append(f"latest report signal_date={payload.get('signal_date')}, active event={event_signal}")
    # Historical daily reports and their matching runs both lacked a start time.
    runs = state.get("runs")
    timed_run = isinstance(runs, list) and runs and isinstance(runs[-1], Mapping) and "run_at_utc" in runs[-1]
    if state_mode in {"reconcile_only", "protect_only"} or (
        expected_spec == L106_PURELONG_G125_M090_SPEC and state_mode == "execution"
        and ("run_at_utc" in payload or timed_run)
    ):
        issues.extend(committed_report_issues(payload, state, expected_spec))
    return issues


def _target_hash_audit(
    manifest: Mapping[str, object],
    targets_file: Path,
    *,
    content: bytes | None = None,
) -> tuple[bool, str, bool]:
    """Return the target-hash verdict; a missing hash is always a hard failure."""

    recorded = bool(manifest.get("targets_sha256"))
    issue = manifest_targets_hash_issue(manifest, targets_file, content=content)
    if issue is not None:
        return False, issue, True
    if not recorded:
        return False, "manifest 缺少 targets_sha256；请重建冻结账本", True
    return True, "targets_sha256 一致", True


def _event_quantity_history_issues(
    state: Mapping[str, object],
    expected_spec: str,
    acknowledged_restatements: object | None,
) -> tuple[list[str], list[str]]:
    """Reject a signal date whose frozen quantity anchor was rewritten.

    ``target_quantities`` defines what "this event is fully applied" means.  If
    it changes for a signal date that was already applied, the completion
    invariant silently changes meaning retroactively.  It must therefore be as
    immutable as ``targets_sha256``, with the same explicit registration escape
    hatch for a known historical restatement.

    Run rows that never recorded a quantity anchor are ignored: they predate the
    anchor and cannot prove a rewrite.
    """

    runs = state.get("runs")
    if not isinstance(runs, list):
        return [], []

    issues: list[str] = []
    by_day: dict[str, dict[str, dict[str, float]]] = {}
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
        if "target_quantities" not in row:
            continue
        try:
            quantities = frozen_event_quantities(row["target_quantities"])
        except ValueError as exc:
            issues.append(f"{signal_day}: {exc}")
            continue
        entries = by_day.setdefault(signal_day, {})
        # Keep the first anchor. Tolerance against a moving reference can
        # otherwise allow a sequence of small changes to add up to drift.
        original = entries.setdefault(identity, quantities)
        if not float_mapping_close(original, quantities):
            issues.append(f"同一 signal_date 的冻结目标数量锚点被改写: {signal_day}: {identity}")

    registry: dict[str, set[tuple[str, str]]] = {}
    if acknowledged_restatements is not None:
        registry = _load_acknowledged_restatements(acknowledged_restatements)

    notes: list[str] = []
    for signal_day in sorted(by_day):
        entries = by_day[signal_day]
        first = next(iter(entries.values()))
        if all(float_mapping_close(first, quantities) for quantities in entries.values()):
            continue
        identities = set(entries)
        matched = False
        if len(identities) == 2:
            for superseded, authoritative in registry.get(signal_day, set()):
                if {superseded, authoritative} == identities:
                    matched = True
                    break
        if matched:
            notes.append(
                "已登记的历史重述（目标数量锚点）: "
                f"{signal_day}: {', '.join(sorted(identities))}"
            )
            continue
        issues.append(
            "同一 signal_date 的冻结目标数量锚点被改写: "
            f"{signal_day}: {', '.join(sorted(identities))}"
        )
    return issues, notes


def _event_quantity_issues(
    *,
    target_quantities: Mapping[str, float],
    target_weights: Mapping[str, float],
    symbol_assets: Mapping[str, str],
    positions: list[dict[str, Any]],
    specs_by_symbol: Mapping[str, ContractSpec],
    event_prices: Mapping[str, float],
    stopped_symbols: Mapping[str, object],
    risk_cap_scaled: bool = False,
) -> list[str]:
    """Compare event quantities after verifying direction and complete exits."""

    if target_weights and not target_quantities:
        return ["事件缺少冻结目标数量"]
    issues = _position_side_issues(positions)
    actual: dict[str, float] = {}
    for row in positions:
        symbol = str(row.get("symbol") or "").strip().upper()
        issue = _finite_number_issue(row.get("total"), f"{symbol} total")
        if issue:
            issues.append(issue)
            continue
        if abs(float(row["total"])) <= 1e-12:
            continue
        if not symbol or str(row.get("posSide") or "").lower() not in {"", "long", "short", "net"}:
            issues.append(f"{symbol} 持仓合约或方向非法")
            continue
        actual[symbol] = _position_signed_qty(row)

    stopped = {str(symbol).upper() for symbol in stopped_symbols}
    covered: set[str] = set()
    expected_symbols: set[str] = set()
    for symbol, raw_target_qty in target_quantities.items():
        upper = str(symbol).upper()
        if upper not in symbol_assets:
            issues.append(f"{upper} 缺少事件资产映射")
            continue
        asset = str(symbol_assets[upper]).lower()
        if asset in covered:
            issues.append(f"{upper} 重复的事件目标数量")
            continue
        covered.add(asset)
        expected_symbols.add(upper)
        if _finite_number_issue(raw_target_qty, "qty") or float(raw_target_qty) < 0:
            issues.append(f"{upper} 目标数量非法")
            continue
        target_qty = float(raw_target_qty)
        raw_tw = target_weights.get(asset)
        if raw_tw is None or _finite_number_issue(raw_tw, "weight") or float(raw_tw) == 0:
            issues.append(f"{upper} 缺少事件目标方向")
            continue
        target_weight = float(raw_tw)
        got = actual.get(upper, 0.0)
        if upper in stopped and target_weight < 0.0:
            if got != 0.0:
                issues.append(f"{upper} 已在旧事件中止损，下一目标事件前不得重开")
            continue
        if target_qty == 0:
            if not risk_cap_scaled:
                reason = "止损授权" if target_weight < 0 else "已记录的减仓依据"
                issues.append(f"{upper} 目标数量为零但没有{reason}")
            elif got != 0.0:
                issues.append(f"{upper} 风控平仓后仍有残余持仓 {got:.8g}")
            continue
        raw_ep = event_prices.get(asset)
        if raw_ep is None or _finite_number_issue(raw_ep, "price") or float(raw_ep) <= 0:
            issues.append(f"{upper} 事件价格非法")
            continue
        price = float(raw_ep)
        spec = specs_by_symbol.get(upper)
        if spec is None:
            issues.append(f"{upper} 缺少事件合约规格")
            continue
        minimum_qty = _minimum_tradeable_qty(spec, price)
        # The order minimum can span many quantity increments. It is not a
        # rounding allowance, and a reduce-only exit must leave no open leg.
        step = max(
            spec.quantity_multiplier,
            10.0 ** -spec.quantity_precision if spec.quantity_precision is not None else 0.0,
        )
        tolerance = max(1.0 / price, 0.01 * target_qty, 1.5 * step)
        same_side = got * target_weight > 0.0
        if same_side and abs(abs(got) - target_qty) <= tolerance:
            continue
        if (
            (same_side or got == 0.0)
            and minimum_qty is not None
            and not _minimum_trade_would_improve(abs(got), target_qty, minimum_qty)
        ):
            continue
        issues.append(f"{upper} 目标数量 {target_qty:.8g} vs 实际 {got:.8g}")

    for asset in sorted(set(target_weights) - covered):
        issues.append(f"{asset} 事件缺少冻结目标数量")
    for symbol, got in sorted(actual.items()):
        if symbol not in expected_symbols:
            issues.append(f"{symbol} 非目标事件残余持仓 {got:.8g}")
    return issues


def _position_target_issues(
    *,
    targets: Mapping[str, float],
    signed_notional_by_asset: Mapping[str, float],
    equity: float,
    lot_notional_by_asset: Mapping[str, float],
    prices_by_asset: Mapping[str, float],
    contract_specs_by_asset: Mapping[str, ContractSpec],
) -> list[str]:
    """Report target drift that is material and operationally correctable.

    The declared 1 USDT / 1% / 1.5-lot tolerance remains the first gate.  A
    slightly larger residual is accepted only when both sides have the same
    sign and the smallest order the venue accepts would move the position
    farther from target.  Without that feasibility exception a $5 venue
    minimum can make every possible order worsen a small residual, leaving the
    live audit permanently red even though the planner correctly skips it.
    """

    issues: list[str] = []
    for asset, weight in targets.items():
        want = float(weight) * equity
        got = float(signed_notional_by_asset.get(asset, 0.0))
        tolerance = max(
            1.0,
            0.01 * abs(want),
            1.5 * float(lot_notional_by_asset.get(asset, 0.0)),
        )
        if abs(got - want) <= tolerance:
            continue

        price = float(prices_by_asset.get(asset, 0.0))
        spec = contract_specs_by_asset.get(asset)
        minimum_qty = _minimum_tradeable_qty(spec, price) if spec is not None else None
        same_side = got != 0.0 and want != 0.0 and (got > 0.0) == (want > 0.0)
        untradeable = (
            same_side
            and minimum_qty is not None
            and not _minimum_trade_would_improve(
                abs(got) / price,
                abs(want) / price,
                minimum_qty,
            )
        )
        if not untradeable:
            issues.append(f"{asset.upper()} 目标 {want:.2f} vs 实际 {got:.2f}")
    return issues


def _trade_mismatch(
    trade: dict[str, Any],
    venue: dict[str, Any],
    *,
    price_multiplier: float | None = None,
) -> str | None:
    """Return the first reproducibility mismatch for one journaled fill."""

    for field, venue_field in (
        ("order_id", "orderId"), ("client_oid", "clientOid"),
        ("symbol", "symbol"), ("side", "side"), ("position_side", "posSide"),
    ):
        recorded = str(trade.get(field) or "").strip()
        observed = str(venue.get(venue_field) or "").strip()
        if not recorded or not observed:
            continue
        if field in {"symbol", "side", "position_side"}:
            recorded, observed = recorded.lower(), observed.lower()
        if field == "position_side" and "net" in (recorded, observed):
            continue
        if recorded != observed:
            return f"{venue_field} 台账 {recorded} 与交易所 {observed} 不一致"

    def required_number(
        value: object,
        field: str,
        *,
        positive: bool = False,
    ) -> tuple[float | None, str | None]:
        issue = _finite_number_issue(value, field)
        if issue is not None:
            return None, issue
        number = float(value)  # type: ignore[arg-type]
        if positive and number <= 0.0:
            return None, f"{field} must be positive"
        return number, None

    trade_qty, issue = required_number(
        trade.get("qty"), "journal trade qty", positive=True
    )
    if issue is not None:
        return f"台账成交字段非法: {issue}"
    trade_price, issue = required_number(
        trade.get("avg_price"), "journal trade avg_price", positive=True
    )
    if issue is not None:
        return f"台账成交字段非法: {issue}"
    trade_fee, issue = required_number(trade.get("fee"), "journal trade fee")
    if issue is not None:
        return f"台账成交字段非法: {issue}"

    venue_qty, issue = required_number(
        venue.get("cumExecQty"), "exchange cumExecQty", positive=True
    )
    if issue is not None:
        return f"交易所成交字段非法: {issue}"
    venue_price, issue = required_number(
        venue.get("avgPrice"), "exchange avgPrice", positive=True
    )
    if issue is not None:
        return f"交易所成交字段非法: {issue}"
    assert trade_qty is not None
    assert trade_price is not None
    assert trade_fee is not None
    assert venue_qty is not None
    assert venue_price is not None

    same_qty = abs(venue_qty - trade_qty) <= 1e-9
    # Order-info truncates the average to the symbol's price grid while history
    # exposes the exact fill average.  For AVAX order 1513308886042525696 the
    # representations were 5.477 and 5.4777373737373739: the same qty, notional
    # and fee, with a 0.737-tick difference.  Truncation is bounded by one full
    # tick, not half a tick (which would be the bound for nearest rounding).
    # Keep a strict one-tick ceiling so a different fill is not hidden by a
    # fixed absolute epsilon.
    price_tolerance = (
        max(1e-9, abs(float(price_multiplier)) + 1e-12)
        if price_multiplier is not None and float(price_multiplier) > 0.0
        else max(1e-9, abs(venue_price) * 1e-6)
    )
    same_price = abs(venue_price - trade_price) <= price_tolerance
    try:
        venue_fee = _fees(venue)
    except ValueError as exc:
        return f"交易所 feeDetail 非法: {exc}"
    same_fee = abs(venue_fee - trade_fee) <= 1e-6
    if not (same_qty and same_price and same_fee):
        return (
            f"台账 {trade.get('qty')}/{trade.get('avg_price')}/{trade.get('fee')} "
            f"vs 交易所 {venue.get('cumExecQty')}/{venue.get('avgPrice')}/{venue_fee:.8f}"
        )
    recorded_stop = trade.get("stop_loss")
    if (
        recorded_stop is not None
        and str(trade.get("reason") or "") != "venue_strategy_stop"
    ):
        venue_stop = _num(venue.get("stopLoss"))
        trigger = str(venue.get("slTriggerBy") or "").lower()
        order_type = str(venue.get("slOrderType") or "").lower()
        if (
            abs(venue_stop - _num(recorded_stop)) > 1e-6
            or trigger != MARK_PRICE_TRIGGER
            or order_type != "market"
        ):
            return (
                f"止损台账 {_num(recorded_stop):.8g}/mark/market vs 交易所 "
                f"{venue_stop:.8g}/{trigger or 'missing'}/{order_type or 'missing'}"
            )
    return None


def _short_stop_gaps(journal: pd.DataFrame, positions: list[dict[str, Any]]) -> list[str]:
    """Open short symbols with no journaled entry that carried a stop."""

    protected = protected_short_symbols(journal)
    gaps: list[str] = []
    for row in positions:
        if _position_signed_qty(row) >= 0.0:
            continue
        symbol = str(row.get("symbol") or "").upper()
        if symbol and symbol not in protected:
            gaps.append(symbol)
    return sorted(set(gaps))


def _terminal_strategy_order(row: dict[str, Any]) -> bool:
    status = str(row.get("orderStatus") or row.get("status") or "").lower()
    return status in {"cancelled", "canceled", "filled", "triggered", "failed"}


def _venue_short_stop_gaps(
    positions: list[dict[str, Any]],
    strategy_orders: list[dict[str, Any]],
    *,
    expected_stops: dict[str, float] | None = None,
    allow_missing_order_ids: bool = True,
) -> list[str]:
    """Check mark-market stop coverage, including legacy snapshots without order IDs."""

    wanted = {
        str(symbol).upper(): float(stop)
        for symbol, stop in (expected_stops or {}).items()
    }
    gaps: list[str] = []
    for position in positions:
        if _position_signed_qty(position) >= 0.0:
            continue
        symbol = str(position.get("symbol") or "").upper()
        if not symbol:
            continue
        issue = short_stop_symbol_issue(
            position,
            strategy_orders,
            expected_stop=wanted.get(symbol),
            allow_missing_order_ids=allow_missing_order_ids,
        )
        if issue is not None:
            gaps.append(symbol)
    return sorted(set(gaps))


def _short_stop_duplicate_issues(
    positions: list[dict[str, Any]],
    strategy_orders: list[dict[str, Any]],
) -> list[str]:
    """Open shorts with more than one active strategy stop."""

    open_shorts = {
        str(row.get("symbol") or "").upper()
        for row in positions
        if _position_signed_qty(row) < 0.0
    }
    counts: dict[str, int] = {}
    for row in strategy_orders:
        if _terminal_strategy_order(row):
            continue
        symbol = str(row.get("symbol") or "").upper()
        if symbol in open_shorts:
            counts[symbol] = counts.get(symbol, 0) + 1
    return sorted(symbol for symbol, count in counts.items() if count > 1)


def _strategy_stop_history_issues(
    stopped_symbols: Mapping[str, object],
    strategy_history: list[dict[str, Any]],
) -> list[str]:
    """Verify every imported stop in the venue's closed strategy history."""

    by_id = _order_index(strategy_history)
    issues: list[str] = []
    for raw_symbol, raw_record in stopped_symbols.items():
        symbol = str(raw_symbol).upper()
        if not isinstance(raw_record, dict):
            issues.append(f"{symbol}: stopped record is invalid")
            continue
        strategy_id = str(raw_record.get("strategy_order_id") or "")
        row = _indexed_order(by_id, symbol, strategy_id)
        if row is None:
            issues.append(f"{symbol}: strategy stop {strategy_id or '<missing>'} not found")
            continue
        def positive_number(value: object, field: str) -> float | None:
            issue = _finite_number_issue(value, field)
            if issue is not None:
                return None
            number = float(value)  # type: ignore[arg-type]
            return number if number > 0.0 else None

        qty = positive_number(raw_record.get("quantity"), "recorded quantity")
        requested_raw = raw_record.get("requested_quantity")
        requested_qty = positive_number(
            qty if requested_raw in (None, "") else requested_raw,
            "requested quantity",
        )
        stop = positive_number(raw_record.get("stop_loss"), "recorded stop_loss")
        venue_qty = positive_number(row.get("qty"), "venue qty")
        venue_stop = positive_number(row.get("stopLoss"), "venue stopLoss")
        if any(
            value is None
            for value in (qty, requested_qty, stop, venue_qty, venue_stop)
        ):
            issues.append(f"{symbol}: stop history values are invalid")
            continue
        assert qty is not None
        assert requested_qty is not None
        assert stop is not None
        assert venue_qty is not None
        assert venue_stop is not None
        tolerance = max(1e-9, abs(stop) * 1e-8)
        if (
            str(row.get("symbol") or "").upper() != symbol
            or str(row.get("status") or "").lower() != "success"
            or str(row.get("posSide") or "").lower() not in {"", "short", "net"}
            or str(row.get("side") or "").lower() != "buy"
            or abs(venue_qty - requested_qty)
            > max(1e-9, abs(requested_qty) * 1e-8)
            or abs(venue_stop - stop) > tolerance
            or str(row.get("slTriggerBy") or "").lower() != MARK_PRICE_TRIGGER
            or str(row.get("slOrderType") or "").lower() != "market"
        ):
            issues.append(f"{symbol}: strategy stop history does not match the journal")
            continue
        try:
            raw_updated = row.get("updatedTime")
            if raw_updated is None:
                raise ValueError("missing updatedTime")
            venue_time = pd.to_datetime(
                int(raw_updated), unit="ms", utc=True, errors="raise"
            )
            stored_time = pd.Timestamp(raw_record.get("triggered_at"))
            if stored_time.tzinfo is None:
                stored_time = stored_time.tz_localize("UTC")
            else:
                stored_time = stored_time.tz_convert("UTC")
        except (TypeError, ValueError, OverflowError):
            issues.append(f"{symbol}: strategy stop trigger timestamp is invalid")
            continue
        if abs((stored_time - venue_time).total_seconds()) > 1.0:
            issues.append(f"{symbol}: strategy stop trigger timestamp differs from venue")
    return issues


def _orphan_strategy_order_issues(
    positions: list[dict[str, Any]],
    strategy_orders: list[dict[str, Any]],
) -> list[str]:
    """Pending strategy orders that are not the expected stop for an open short."""

    open_shorts = {
        str(row.get("symbol") or "").upper()
        for row in positions
        if _position_signed_qty(row) < 0.0 and str(row.get("symbol") or "")
    }
    issues: list[str] = []
    for row in strategy_orders:
        if _terminal_strategy_order(row):
            continue
        symbol = str(row.get("symbol") or "").upper()
        if symbol in open_shorts:
            continue
        order_id = str(row.get("orderId") or row.get("clientOid") or "<unknown>")
        issues.append(f"{symbol or '<missing>'}:{order_id}")
    return sorted(issues)


def _unfilled_order_issues(rows: list[dict[str, Any]]) -> list[str]:
    """Every currently pending regular order, including manual orders."""

    issues: list[str] = []
    for row in rows:
        symbol = str(row.get("symbol") or "<missing>").upper()
        order_id = str(row.get("orderId") or "<missing>")
        client_oid = str(row.get("clientOid") or "<missing>")
        side = str(row.get("side") or "<missing>")
        filled = row.get("cumExecQty", "<missing>")
        quantity = row.get("qty", "<missing>")
        issues.append(
            f"{symbol}:{order_id}:{client_oid}:{side}:{filled}/{quantity}"
        )
    return issues


def _load_drill_order_ids(path: Path) -> set[str | _OrderKey]:
    """Exact venue-drill order ids that are intentionally outside the live journal."""

    path = Path(path)
    if not path.exists():
        return set()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"could not read drill registry {path}: {exc}") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("orders"), list):
        raise ValueError(f"drill registry {path} must contain an orders array")
    ids: set[str | _OrderKey] = set()
    for index, row in enumerate(payload["orders"]):
        if not isinstance(row, dict):
            raise ValueError(f"drill registry row {index} is not an object")
        order_id = str(row.get("order_id") or "").strip()
        purpose = str(row.get("purpose") or "").strip()
        if not order_id or not purpose:
            raise ValueError(f"drill registry row {index} needs order_id and purpose")
        symbol, order_id = _order_key(row.get("symbol"), order_id)
        ids.add((symbol, order_id) if symbol else order_id)
    return ids


def _load_prior_track_order_ids(path: Path) -> set[str | _OrderKey]:
    """Exact production order ids carried in from the pre-migration track."""

    path = Path(path)
    if not path.is_file():
        raise ValueError(f"prior-track order registry is missing: {path}")
    return _load_drill_order_ids(path)


def _unjournaled_order_ids(
    history: list[dict[str, Any]],
    journal: pd.DataFrame,
    *,
    ignored_order_ids: set[str | _OrderKey] | None = None,
    tracked_symbols: set[str] | None = None,
) -> list[str]:
    """Filled/partially filled venue orders missing from the local ledger.

    The clientOid prefix is not an authorization boundary: a manual close or
    an exchange-generated order can change the strategy book without carrying
    an Atlas20 prefix.  Audit every tracked symbol, and require an exact
    registry exception for known drill / pre-migration orders.
    """

    journaled: dict[_OrderKey, dict[str, Any]] = {}
    for cell in journal.get("trades", []):
        for trade in _journal_trade_rows(cell):
            # Child fills inherit their parent instrument. Preserve the
            # executor's exclusion of zero fills and aggregate parent IDs.
            filled_ids, _ = known_order_identities(trade, filled_only=True)
            for oid in filled_ids:
                journaled[_order_key(trade.get("symbol"), oid)] = trade
    ignored = ignored_order_ids or set()
    # An old symbol-less receipt cannot identify either of two instruments
    # which share the same venue ID. Require explicit scopes in that case.
    scopes: dict[str, set[str]] = {}
    for row in history:
        symbol, oid = _order_key(row.get("symbol"), row.get("orderId"))
        if symbol:
            scopes.setdefault(oid, set()).add(symbol)
    tracked = (
        {str(value).upper() for value in tracked_symbols}
        if tracked_symbols is not None
        else None
    )
    missing: set[_OrderKey] = set()
    for row in history:
        symbol, order_id = _order_key(row.get("symbol"), row.get("orderId"))
        if tracked is not None and symbol not in tracked:
            continue
        ambiguous = len(scopes.get(order_id, ())) > 1
        if (symbol, order_id) in ignored or (not ambiguous and order_id in ignored):
            continue
        issue = _finite_number_issue(row.get("cumExecQty"), "cumExecQty")
        if issue or float(row["cumExecQty"]) < 0:
            missing.add((symbol, f"{order_id or symbol}: {issue or 'cumExecQty < 0'}"))
        elif float(row["cumExecQty"]) > 0:
            matched = ((symbol, order_id) in journaled if ambiguous else
                       _indexed_order(journaled, symbol, order_id) is not None)
            if not matched:
                missing.add((symbol, order_id or f"{symbol}: orderId 缺失"))
    return sorted(message for _, message in missing)


def _child_notional_matches_venue(
    child: Mapping[str, Any],
    venue: Mapping[str, Any],
    *,
    price_tick: float | None = None,
) -> bool:
    history_raw = venue.get("cumExecValue")
    recorded_raw = child.get("notional")
    if not is_venue_quote_quantization(recorded_raw, history_raw):
        return False
    history = float(history_raw)
    recorded = float(recorded_raw)
    if abs(history - recorded) <= 1e-6:
        return True
    if (
        _finite_number_issue(venue.get("cumExecQty"), "cumExecQty") is not None
        or _finite_number_issue(venue.get("avgPrice"), "avgPrice") is not None
    ):
        return False
    if float(venue["cumExecQty"]) <= 0 or float(venue["avgPrice"]) <= 0:
        return False
    try:
        venue_qty = Decimal(str(venue["cumExecQty"]))
        venue_price = Decimal(str(venue["avgPrice"]))
        history_value = Decimal(str(history_raw))
        recorded_value = Decimal(str(recorded_raw))
        exact_venue = venue_qty * venue_price
    except (InvalidOperation, TypeError, ValueError):
        return False
    if not exact_venue.is_finite() or exact_venue <= 0:
        return False

    tick_tolerance: Decimal | None = None
    if price_tick is not None:
        if _finite_number_issue(price_tick, "price tick") is not None or price_tick < 0:
            return False
        try:
            tick_tolerance = venue_qty * Decimal(str(price_tick)) + Decimal("1e-9")
        except (InvalidOperation, TypeError, ValueError):
            return False

    recorded_matches = is_venue_quote_quantization(recorded_raw, str(exact_venue))
    history_matches = is_venue_quote_quantization(history_raw, str(exact_venue))
    if tick_tolerance is not None:
        recorded_matches = recorded_matches or abs(recorded_value - exact_venue) <= tick_tolerance
        history_matches = history_matches or abs(history_value - exact_venue) <= tick_tolerance
    return recorded_matches and history_matches


def _aggregate_order_trades(
    rows: list[tuple[dict[str, Any], bool]],
) -> list[tuple[dict[str, Any], bool]]:
    """Compare daily execution deltas to one cumulative order-history receipt."""
    result: list[tuple[dict[str, Any], bool]] = []
    groups: dict[_OrderKey, list[tuple[dict[str, Any], bool]]] = {}
    for trade, recent in rows:
        key = _order_key(trade.get("symbol"), trade.get("order_id"))
        if not all(key) or trade.get("child_fills") or trade.get("child_order_ids"):
            result.append((trade, recent))
        else:
            groups.setdefault(key, []).append((trade, recent))
    for group in groups.values():
        lots = [trade for trade, _ in group]
        if len(lots) == 1 or any(
            _finite_number_issue(t.get(k), k) is not None
            for t in lots for k in ("qty", "avg_price", "fee")
        ):
            result.extend(group)
            continue
        qty = fsum(float(t["qty"]) for t in lots)
        if qty <= 0:
            result.extend(group)
            continue
        value = fsum(float(t["qty"]) * float(t["avg_price"]) for t in lots)
        combined = dict(lots[-1], qty=qty, avg_price=value / qty, notional=value,
                        fee=fsum(float(t["fee"]) for t in lots))
        result.append((combined, any(recent for _, recent in group)))
    return result


def _venue_order_reconciliation(
    trade: dict[str, Any],
    by_id: Mapping[Any, dict[str, Any]],
    *,
    specs_by_symbol: Mapping[str, ContractSpec],
    flag_missing_recent: bool,
) -> tuple[list[str], list[str], list[str]]:
    """Return all issues, venue mismatches, and parent/child conservation issues."""

    missing_ids: list[str] = []
    mismatches: list[str] = []
    conservation_issues: list[str] = []

    def result() -> tuple[list[str], list[str], list[str]]:
        return missing_ids + mismatches + conservation_issues, mismatches, conservation_issues

    parent_id = str(trade.get("order_id") or "")
    raw_children = trade.get("child_fills")
    raw_child_ids = trade.get("child_order_ids")

    has_multi_children = (
        isinstance(raw_children, list) and len(raw_children) > 0
    ) or (isinstance(raw_child_ids, list) and len(raw_child_ids) > 1)

    if has_multi_children:
        if not isinstance(raw_children, list) or not raw_children:
            conservation_issues.append(
                f"{parent_id or '<missing>'}: child_order_ids 存在但缺少 child_fills 明细"
            )
            return result()
        child_qtys: list[float] = []
        child_prices: list[float] = []
        child_fees: list[float] = []
        seen_child_ids: set[str] = set()
        for idx, child in enumerate(raw_children):
            if not isinstance(child, dict):
                conservation_issues.append(
                    f"{parent_id}: child_fills[{idx}] 不是对象"
                )
                return result()
            c_id = str(child.get("order_id") or "").strip()
            if not c_id or c_id in seen_child_ids:
                conservation_issues.append(
                    f"{parent_id}: child_fills[{idx}] order_id 缺失或重复 ({c_id!r})"
                )
                return result()
            seen_child_ids.add(c_id)
            if (
                _finite_number_issue(child.get("qty"), "child qty") is not None
                or float(child["qty"]) <= 0.0
                or _finite_number_issue(child.get("avg_price"), "child avg_price")
                is not None
                or float(child["avg_price"]) <= 0.0
                or _finite_number_issue(child.get("fee"), "child fee") is not None
            ):
                conservation_issues.append(
                    f"{parent_id}[child {c_id}]: 子单 qty/avg_price/fee 非法"
                )
                return result()
            child_qtys.append(float(child["qty"]))
            child_prices.append(float(child["avg_price"]))
            child_fees.append(float(child["fee"]))

        if isinstance(raw_child_ids, list) and raw_child_ids:
            declared_ids = [str(item or "").strip() for item in raw_child_ids]
            if set(declared_ids) != seen_child_ids or len(declared_ids) != len(
                seen_child_ids
            ):
                conservation_issues.append(
                    f"{parent_id}: child_order_ids 与 child_fills order_id 不一致"
                )

        if (
            _finite_number_issue(trade.get("qty"), "trade qty") is not None
            or float(trade["qty"]) <= 0.0
            or _finite_number_issue(trade.get("avg_price"), "trade avg_price")
            is not None
            or float(trade["avg_price"]) <= 0.0
            or _finite_number_issue(trade.get("fee"), "trade fee") is not None
        ):
            conservation_issues.append(f"{parent_id}: 母单 qty/avg_price/fee 非法")
            return result()

        parent_qty = float(trade["qty"])
        parent_price = float(trade["avg_price"])
        parent_fee = float(trade["fee"])
        sum_qty = fsum(child_qtys)
        weighted_price = (
            fsum(q * p for q, p in zip(child_qtys, child_prices)) / sum_qty
        )
        sum_fee = fsum(child_fees)
        symbol = str(trade.get("symbol") or "").upper()
        spec = specs_by_symbol.get(symbol)
        price_tol = (
            max(1e-9, abs(float(spec.price_multiplier)) + 1e-12)
            if spec is not None and float(spec.price_multiplier) > 0.0
            else max(1e-9, abs(parent_price) * 1e-6)
        )
        if abs(sum_qty - parent_qty) > max(1e-12, 4 * ulp(parent_qty)):
            conservation_issues.append(
                f"{parent_id}: 子单数量和 {sum_qty:.8g} != 母单 {parent_qty:.8g}"
            )
        if abs(weighted_price - parent_price) > price_tol:
            conservation_issues.append(
                f"{parent_id}: 子单加权均价 {weighted_price:.8g} != 母单 {parent_price:.8g}"
            )
        if abs(sum_fee - parent_fee) > 1e-6:
            conservation_issues.append(
                f"{parent_id}: 子单手续费和 {sum_fee:.8f} != 母单 {parent_fee:.8f}"
            )

        try:
            total_value = fsum(check_child_notional(child, price_tick=spec.price_multiplier if spec else None)
                               for child in raw_children)
            if (_finite_number_issue(trade.get("notional"), "notional") is not None
                    or abs(float(trade["notional"]) - total_value) > max(1e-6, total_value * 1e-10)):
                raise ValueError("parent notional differs from child sum")
        except ValueError as exc:
            conservation_issues.append(f"{parent_id}: child notional: {exc}")

        for child in raw_children:
            c_id = str(child["order_id"]).strip()
            venue_child = _indexed_order(by_id, symbol, c_id)
            if venue_child is None:
                if flag_missing_recent:
                    missing_ids.append(c_id)
                continue
            c_sym = str(venue_child.get("symbol") or symbol).upper()
            c_spec = specs_by_symbol.get(c_sym)
            if not _child_notional_matches_venue(
                child,
                venue_child,
                price_tick=(c_spec.price_multiplier if c_spec is not None else None),
            ):
                mismatches.append(f"{parent_id}[child {c_id}]: notional differs from venue cumExecValue")
            c_mismatch = _trade_mismatch(
                {**child, **{k: trade[k] for k in ("symbol", "side", "position_side") if k in trade}},
                venue_child,
                price_multiplier=(
                    c_spec.price_multiplier if c_spec is not None else None
                ),
            )
            if c_mismatch is not None:
                mismatches.append(f"{parent_id}[child {c_id}]: {c_mismatch}")
        return result()

    venue = _indexed_order(by_id, trade.get("symbol"), parent_id)
    if venue is None:
        if flag_missing_recent:
            missing_ids.append(parent_id)
        return result()
    symbol = str(venue.get("symbol") or trade.get("symbol") or "").upper()
    spec = specs_by_symbol.get(symbol)
    mismatch = _trade_mismatch(
        trade,
        venue,
        price_multiplier=spec.price_multiplier if spec is not None else None,
    )
    if mismatch is not None:
        mismatches.append(f"{parent_id}: {mismatch}")
    return result()


def _ledger_expected_equity(
    last: dict[str, Any],
    *,
    current_positions: list[dict[str, Any]],
    capital_flow: float,
) -> tuple[float, list[str]]:
    """Roll the latest ledger snapshot forward to the live venue state.

    Mark-to-market changes belong in strategy PnL. Deposits and withdrawals do
    not, so the latter are added separately from the capital-flow ledger.
    """

    expected_equity = _num(last.get("equity")) + float(capital_flow)
    mismatches: list[str] = []
    try:
        ledger_positions = json.loads(last.get("positions") or "[]")
    except (TypeError, json.JSONDecodeError) as exc:
        return expected_equity, [f"台账 positions JSON 无效: {exc}"]
    if not isinstance(ledger_positions, list):
        return expected_equity, ["台账 positions 不是数组"]

    ledger_by_symbol: dict[str, dict[str, Any]] = {}
    for item in ledger_positions:
        if not isinstance(item, dict):
            return expected_equity, ["台账 positions 含有非对象记录"]
        symbol = str(item.get("symbol") or "")
        if not symbol:
            return expected_equity, ["台账 positions 含有空 symbol"]
        ledger_by_symbol[symbol] = item

    for row in current_positions:
        symbol = str(row.get("symbol") or "")
        ledger_row = ledger_by_symbol.pop(symbol, None)
        if ledger_row is None:
            mismatches.append(f"{symbol} 不在台账里")
            continue
        ledger_side = str(ledger_row.get("side") or "").lower()
        try:
            current_signed = _position_signed_qty(row)
        except (TypeError, ValueError) as exc:
            mismatches.append(f"{symbol} 当前仓位无效: {exc}")
            continue
        current_side = "short" if current_signed < 0.0 else "long"
        if ledger_side in {"long", "short"} and ledger_side != current_side:
            mismatches.append(
                f"{symbol} 方向变了：台账 {ledger_side} vs 当前 {current_side}"
            )
        ledger_qty_raw = ledger_row.get("qty", ledger_row.get("size"))
        if ledger_qty_raw not in (None, ""):
            try:
                ledger_qty = abs(float(ledger_qty_raw))
            except (TypeError, ValueError):
                mismatches.append(f"{symbol} 台账 qty 无效")
                continue
            if not isfinite(ledger_qty):
                mismatches.append(f"{symbol} 台账 qty 无效")
                continue
            tolerance = max(1e-9, abs(ledger_qty) * 1e-8)
            if abs(abs(current_signed) - ledger_qty) > tolerance:
                mismatches.append(
                    f"{symbol} 数量变了：台账 {ledger_qty:.8g} vs 当前 {abs(current_signed):.8g}"
                )
        ledger_entry = _num(ledger_row.get("avg_price"))
        current_entry = _num(row.get("avgPrice"))
        if ledger_entry > 0.0 and current_entry > 0.0:
            entry_tolerance = max(1e-9, abs(ledger_entry) * 1e-8)
            if abs(ledger_entry - current_entry) > entry_tolerance:
                mismatches.append(
                    f"{symbol} 加权入场价变了：台账 {ledger_entry:.8g} vs 当前 {current_entry:.8g}"
                )
        ledger_mark = _num(ledger_row.get("mark_price"))
        if ledger_mark <= 0.0:
            mismatches.append(f"{symbol} 台账 mark_price 无效")
            continue
        expected_equity += current_signed * (_num(row.get("markPrice")) - ledger_mark)
        # Funding is credited/debited to the isolated position margin and is
        # already part of ``usdtEquity``.  Rolling the snapshot forward with
        # marks alone silently treats every settlement since the last run as
        # zero.  The venue exposes the current cycle's cumulative funding on
        # both the ledger snapshot and the current position, so the difference
        # is directly auditable.
        ledger_funding_raw = ledger_row.get("funding_cumulative")
        current_funding_raw = row.get("totalFunding")
        try:
            ledger_funding = float(ledger_funding_raw) if ledger_funding_raw not in (None, "") else None
            current_funding = float(current_funding_raw) if current_funding_raw not in (None, "") else None
        except (TypeError, ValueError):
            mismatches.append(f"{symbol} 资金费累计值无效")
            continue
        if ledger_funding is None or current_funding is None:
            mismatches.append(f"{symbol} 资金费累计基线缺失")
            continue
        if not isfinite(ledger_funding) or not isfinite(current_funding):
            mismatches.append(f"{symbol} 资金费累计值非有限")
            continue
        expected_equity += current_funding - ledger_funding
    if ledger_by_symbol:
        mismatches.append(f"台账多了 {', '.join(sorted(ledger_by_symbol))}")
    return expected_equity, mismatches



def _ledger_equity_tolerance(equity: float) -> float:
    """Allow for cross-request marks without hiding a material ledger break.

    ``account_assets`` and ``current_positions`` are separate venue requests.
    Four volatile short legs can move the two snapshots by a few cents before
    either request returns.  A 0.10 USDT floor produced a live false positive
    at 0.11 USDT (0.02% of equity); 0.25 USDT remains a tight materiality floor
    while covering that observed cross-request noise.
    """

    return max(0.25, 0.0002 * abs(float(equity)))


def _pnl_chain_errors(journal: pd.DataFrame) -> list[str]:
    """Return every adjacent-row break in the capital-adjusted PnL chain."""

    if len(journal) < 2:
        return []
    frame = journal.sort_values("date").reset_index(drop=True)
    errors: list[str] = []
    for index in range(1, len(frame)):
        capital_flow = _num(frame.loc[index, "capital_flow"])
        expected = (
            _num(frame.loc[index, "equity"])
            - _num(frame.loc[index - 1, "equity"])
            - capital_flow
        )
        recorded = frame.loc[index, "day_pnl"]
        if pd.isna(recorded) or abs(_num(recorded) - expected) > 0.01:
            errors.append(
                f"{frame.loc[index, 'date']}: 记录 {_num(recorded):.4f} vs 重算 {expected:.4f}"
                f"（外部资金流 {capital_flow:+.4f}）"
            )
    return errors


def _funding_delta_errors(journal: pd.DataFrame) -> list[str]:
    """Validate funding attribution on unchanged open-position cycles."""

    if len(journal) < 2:
        return []
    frame = journal.sort_values("date").reset_index(drop=True)
    errors: list[str] = []

    def positions(value: object) -> dict[str, dict[str, Any]] | None:
        if value is None or (isinstance(value, float) and pd.isna(value)):
            return None
        if value == "":
            text: str | bytes | bytearray = "[]"
        elif isinstance(value, (str, bytes, bytearray)):
            text = value
        else:
            return None
        try:
            parsed = json.loads(text)
        except (TypeError, json.JSONDecodeError):
            return None
        if not isinstance(parsed, list):
            return None
        rows: dict[str, dict[str, Any]] = {}
        for item in parsed:
            if not isinstance(item, dict):
                continue
            symbol = str(item.get("symbol") or "").upper()
            if not symbol:
                continue
            try:
                qty = abs(float(item.get("qty") or item.get("size") or 0.0))
            except (TypeError, ValueError):
                return None
            if qty > 1e-12:
                rows[symbol] = item
        return rows

    for index in range(1, len(frame)):
        previous = positions(frame.loc[index - 1, "positions"])
        current = positions(frame.loc[index, "positions"])
        if previous is None or current is None or set(previous) != set(current):
            continue
        expected = 0.0
        complete = True
        for symbol in current:
            if str(previous[symbol].get("side") or "").lower() != str(
                current[symbol].get("side") or ""
            ).lower():
                complete = False
                break
            # A quantity or entry-price change means the day may contain a
            # close and/or reopen.  Its funding_total is then a mix of a closed
            # cycle's final cumulative amount and the new cycle's cumulative
            # value, so a simple cumulative difference is not the right
            # invariant.  Leave that day to the closed-position funding audit
            # instead of raising a false break here.
            try:
                previous_qty = abs(
                    float(previous[symbol].get("qty") or previous[symbol].get("size") or 0.0)
                )
                current_qty = abs(
                    float(current[symbol].get("qty") or current[symbol].get("size") or 0.0)
                )
                previous_entry = float(previous[symbol].get("avg_price") or 0.0)
                current_entry = float(current[symbol].get("avg_price") or 0.0)
            except (TypeError, ValueError):
                complete = False
                break
            if abs(previous_qty - current_qty) > max(1e-9, previous_qty * 1e-8):
                complete = False
                break
            if (
                previous_entry > 0.0
                and current_entry > 0.0
                and abs(previous_entry - current_entry)
                > max(1e-9, previous_entry * 1e-8)
            ):
                complete = False
                break
            previous_raw = previous[symbol].get("funding_cumulative")
            current_raw = current[symbol].get("funding_cumulative")
            if previous_raw is None or current_raw is None:
                complete = False
                break
            try:
                previous_funding = float(previous_raw)
                current_funding = float(current_raw)
            except (TypeError, ValueError):
                complete = False
                break
            if not isfinite(previous_funding) or not isfinite(current_funding):
                complete = False
                break
            expected += current_funding - previous_funding
        if not complete:
            continue
        recorded = _num(frame.loc[index, "funding_total"])
        if abs(recorded - expected) > 1e-6:
            errors.append(
                f"{frame.loc[index, 'date']}: 资金费 funding_total {recorded:+.8f} "
                f"vs 累计差重算 {expected:+.8f}"
            )
    return errors


def _data_audit_required_through(manifest: dict[str, object]) -> pd.Timestamp:
    """Return the frozen mark boundary represented by the manifest.

    The 19:00 read-only monitor runs many hours after the 00:30 data snapshot.
    Funding settlements that became due after this boundary were never inputs
    to the frozen signal/execution attempt and must not be reported as missing
    by a retrospective audit.
    """

    raw = str(manifest.get("last_mark") or "").strip()
    if not raw:
        raise ValueError("manifest last_mark is missing")
    try:
        stamp = pd.Timestamp(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"manifest last_mark is invalid: {raw!r}") from exc
    if pd.isna(stamp):
        raise ValueError(f"manifest last_mark is invalid: {raw!r}")
    if stamp.tzinfo is None:
        stamp = stamp.tz_localize("UTC")
    else:
        stamp = stamp.tz_convert("UTC")
    # The mark timestamp names the bar that *opens* at that instant.  A
    # settlement printed at the same instant belongs to the next, incomplete
    # bar and may still be in flight while the data snapshot is fetched.
    return stamp - pd.Timedelta(microseconds=1)


def _offline_receipt_audit(args: argparse.Namespace, profile: LiveTrackProfile) -> int:
    """Verify archived execution evidence without constructing any venue client.

    An offline verdict is strictly historical. Keep it separate from the
    operational audit consumed by health, preparation and capital handoff.
    """
    latest_path = args.latest_report or args.journal_file.with_name("latest.json")
    checks: list[dict[str, Any]] = []

    def record(name: str, issues: list[str], notes: list[str] | None = None) -> None:
        checks.append({"check": name, "ok": not issues, "hard": True, "issues": issues, "notes": notes or []})

    def document(path: Path) -> dict[str, Any]:
        value = json.loads(path.read_bytes())
        if not isinstance(value, dict):
            raise ValueError(f"expected a JSON object in {path}")
        return value

    try:
        journal = load_journal(args.journal_file)
        if journal.empty:
            raise ValueError("empty execution journal")
        state = document(args.state_file)
        latest = document(latest_path)
        manifest = document(args.manifest_file)
        ledger = args.targets_file.read_bytes()
        issue = _state_track_issue(state, profile.spec)
        if issue:
            raise ValueError(issue)
        record("track and manifest", manifest_spec_issues(
            manifest, expected_spec=profile.spec, expected_frozen_config=profile.frozen_config,
            expected_top_level=profile.manifest_top_level,
        ))
        ok, detail, _ = _target_hash_audit(manifest, args.targets_file, content=ledger)
        record("frozen ledger SHA-256", [] if ok else [detail])
        record("committed report", _latest_report_state_issues(
            latest_path, state=state, expected_spec=profile.spec, allow_reconcile_report=False,
            max_gross=float(profile.manifest_top_level["max_total_gross"]),
        ))
        prior = _load_prior_track_order_ids(args.prior_track_registry) if args.prior_track_registry else set()
        drills = _load_drill_order_ids(args.drill_registry)
        record("order registries", [], [f"{len(prior)} prior orders, {len(drills)} drill orders"])
        ack = document(args.acknowledged_restatements) if args.acknowledged_restatements else None
        record("target restatements", *_restated_target_event_issues(state, profile.spec, ack))
        record("frozen quantities", *_event_quantity_history_issues(state, profile.spec, ack))
        signal, _, book = load_latest_targets(
            args.targets_file, content=ledger, fallback_signal_date=manifest.get("signal_end_date"),
        )
        symbols = load_symbol_map(args.symbol_map)
        targets = target_weights_from_book(book, symbols, spec=profile.spec)
        record("active target", _active_event_state_issues(
            state, signal_date=signal, journal=journal, expected_weights=targets,
            expected_targets_sha256=manifest["targets_sha256"],
        ))
        event = state["active_event"]
        report = latest["report"]
        positions = report["positions_after"]
        last = journal.sort_values("date").iloc[-1].to_dict()
        committed_run = state["runs"][-1]
        stamp = utc_timestamp(last["run_at_utc"])
        committed = utc_timestamp(state.get("last_run_at"))
        if (not stamp or not committed or stamp > committed
                or stamp != utc_timestamp(state.get("stop_reconciliation_through"))
                or last["signal_date"] != report["signal_date"] or latest["signal_date"] != report["signal_date"]
                or report["failures"] or committed_run["failures"] or latest["status"] != "ok"):
            raise ValueError("journal, report and successful run identity disagree")
        record("journal PnL and funding", _pnl_chain_errors(journal) + _funding_delta_errors(journal))
        contracts = cached_contracts(args.raw_dir / "contracts.json")
        quantities = effective_event_target_quantities(event)
        specs = {symbol: ContractSpec.from_bitget_instrument(contracts[symbol]) for symbol in quantities}
        record("effective quantities", _event_quantity_issues(
            target_quantities=quantities, target_weights=event["target_weights"], positions=positions,
            symbol_assets=symbol_to_asset_index(symbols), specs_by_symbol=specs,
            event_prices=event["prices"], stopped_symbols=event["stopped_symbols"],
            risk_cap_scaled=event.get("risk_overlay") is not None,
        ))
        risks = _position_data_issues(positions) + _position_risk_issues(
            positions, expected_leverage=profile.venue_leverage,
        )
        risks += _short_stop_gaps(journal, positions)
        equity = float(report["equity_after"])
        expected, mismatches = _ledger_expected_equity(last, current_positions=positions, capital_flow=0.0)
        gross = fsum(abs(_position_signed_notional(row)) for row in positions)
        locked = fsum(float(row["positionBalance"]) for row in positions)
        if not (isfinite(equity) and equity > 0 and abs(expected - equity) <= 1e-5
                and abs(gross - float(report["position_value"])) <= 1e-5
                and abs(gross - float(last["position_value"])) <= 1e-5):
            mismatches.append("account equity or gross differs from the committed journal")
        if (gross > equity * (float(profile.manifest_top_level["max_total_gross"]) + 1e-9)
                or locked > equity * profile.max_margin_utilization + 1e-6):
            risks.append("gross exposure or isolated margin exceeds track limits")
        record("account snapshot", mismatches)
        record("positions and risk", risks)
        fills = report["fills"]
        if not isinstance(fills, list) or fills != committed_run["fills"]:
            raise ValueError("report fills differ from committed state")
        trades = _order_index(_journal_trade_rows(last["trades"]), "order_id")
        errors = []
        for fill in fills:
            if float(fill["filled_size"]) <= 0:
                continue
            for child in fill.get("child_fills", []):
                spec = ContractSpec.from_bitget_instrument(contracts[fill["symbol"]])
                check_child_notional(child, price_tick=spec.price_multiplier)
            trade = _indexed_order(trades, fill.get("symbol"), fill["order_id"])
            if (not trade or trade["qty"] != fill["filled_size"] or fill.get("unvalued_fees")
                    or any(fill.get(k) != trade.get(k) for k in (
                        "symbol", "action", "side", "avg_price", "notional", "fee", "child_fills",
                    ))):
                errors.append(f"{fill['order_id']}: fill differs from journal or fee is unvalued")
        record("journal and committed fills", errors, [f"{len(fills)} fills, {len(journal)} journal rows"])
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, SystemExit) as exc:
        record("receipt validation", [str(exc) or type(exc).__name__])
    failures = sum(not item["ok"] for item in checks)
    result = {
        "mode": "offline", "venue_checked": False, "spec": profile.spec,
        "prior_track_registry": str(args.prior_track_registry) if args.prior_track_registry else None,
        "acknowledged_restatements": str(args.acknowledged_restatements) if args.acknowledged_restatements else None,
        "hard_failures": failures, "checks": checks,
    }
    atomic_write_text(args.json_out, json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(f"Offline receipts for {profile.name}: {len(checks)} checks, {failures} hard failures")
    return int(failures > 0)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--spec", default=None)
    parser.add_argument("--offline", action="store_true", help="Audit only committed local receipts, without venue I/O")
    parser.add_argument("--journal-file", type=Path, default=None)
    parser.add_argument("--capital-flows-file", type=Path, default=DEFAULT_CAPITAL_FLOWS_FILE)
    parser.add_argument("--targets-file", type=Path, default=None)
    parser.add_argument("--symbol-map", type=Path, default=DEFAULT_SYMBOL_MAP)
    parser.add_argument("--history-days", type=int, default=7)
    parser.add_argument("--equity-floor", type=float, default=EXECUTION_FLOOR_USDT)
    parser.add_argument("--manifest-file", type=Path, default=None)
    parser.add_argument("--raw-dir", type=Path, default=DEFAULT_RAW_DIR)
    parser.add_argument("--panel", type=Path, default=DEFAULT_PANEL_FILE)
    parser.add_argument("--json-out", type=Path, default=None)
    parser.add_argument(
        "--latest-report",
        type=Path,
        default=None,
        help="operator latest report; defaults to latest.json beside --json-out",
    )
    parser.add_argument("--drill-registry", type=Path, default=DEFAULT_DRILL_REGISTRY)
    parser.add_argument("--prior-track-registry", type=Path, default=None)
    parser.add_argument(
        "--acknowledged-restatements",
        type=Path,
        default=None,
        help=(
            "registry of exact, reasoned historical target restatements; only "
            "the bound signal_date/hash pairs are downgraded from hard failures"
        ),
    )
    parser.add_argument("--state-file", type=Path, default=None)
    args = parser.parse_args(argv)
    checked_at = datetime.now(timezone.utc)
    try:
        if args.spec is None:
            args.spec = configured_live_profile().spec
        profile = live_track_profile(args.spec)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    args.targets_file = args.targets_file or profile.signal_dir / "oos_targets.csv"
    args.state_file = args.state_file or profile.state_path("execution_state.json")
    args.journal_file = args.journal_file or profile.live_dir / "journal.csv"
    if profile.canonical_receipts(args.state_file, args.journal_file):
        args.prior_track_registry = args.prior_track_registry or profile.live_dir / "prior_track_order_registry.json"
        args.acknowledged_restatements = (
            args.acknowledged_restatements or profile.live_dir / "acknowledged_restatements.json"
        )
    args.manifest_file = args.manifest_file or profile.signal_dir / "manifest.json"
    if args.offline:
        if args.json_out is None or any(
            args.json_out.resolve().is_relative_to((PROJECT_ROOT / name).resolve()) for name in ("data", "reports")
        ):
            raise SystemExit("offline audit requires a separate --json-out outside data/ and reports/")
        return _offline_receipt_audit(args, profile)
    args.json_out = args.json_out or profile.live_dir / "audit.json"
    spec_max_gross = float(profile.manifest_top_level["max_total_gross"])

    client = BitgetPrivateClient(BitgetCredentials.from_env())
    assets = client.account_assets()
    positions = client.current_positions()
    symbol_map = load_symbol_map(args.symbol_map)
    manifest_state: dict[str, Any] = {}
    manifest_sha256: str | None = None
    if args.manifest_file.is_file():
        manifest_bytes = args.manifest_file.read_bytes()
        parsed_manifest = json.loads(manifest_bytes)
        if not isinstance(parsed_manifest, dict):
            raise SystemExit(f"manifest {args.manifest_file} is not a JSON object")
        manifest_state = parsed_manifest
        manifest_sha256 = hashlib.sha256(manifest_bytes).hexdigest()
    targets_content: bytes | None = None
    if args.targets_file.is_file():
        try:
            targets_content = args.targets_file.read_bytes()
        except OSError as exc:
            raise SystemExit(
                f"targets file {args.targets_file} could not be read: {exc}"
            ) from exc
    signal_date, execution_hint, book = load_latest_targets(
        args.targets_file,
        content=targets_content,
        fallback_signal_date=manifest_state.get("signal_end_date"),
    )
    targets = target_weights_from_book(book, symbol_map, spec=args.spec)
    missing_mappings = missing_asset_mappings(symbol_map, targets)
    target_gross = target_gross_weight(targets)
    relevant = spec_symbol_universe(symbol_map, targets)
    session = requests.Session()
    specs = specs_from_instruments(fetch_public_instruments(session), relevant)

    equity, balance, isolated_margin, unrealised = _account_identity_components(
        assets, positions
    )
    mark_notional = sum(
        abs(_num(row.get("total"))) * _num(row.get("markPrice"))
        for row in positions
    )

    checks: list[dict[str, object]] = []

    def check(name: str, ok: bool, detail: str, *, hard: bool = True) -> None:
        checks.append({"check": name, "ok": bool(ok), "hard": hard, "detail": detail})

    check(
        "冻结目标都有唯一 Bitget 合约映射",
        not missing_mappings,
        ", ".join(missing_mappings) or "全部有唯一映射",
    )

    try:
        drill_order_ids = _load_drill_order_ids(args.drill_registry)
    except ValueError as exc:
        drill_order_ids = set()
        check("venue drill 订单登记表可读", False, str(exc))
    else:
        check(
            "venue drill 订单登记表可读",
            True,
            f"{len(drill_order_ids)} 笔已登记；仅这些精确 orderId 不进入生产台账核对",
        )
    prior_track_order_ids: set[str | _OrderKey] = set()
    if args.prior_track_registry is None:
        check("prior-track 订单登记表可读", True, "未配置")
    else:
        try:
            prior_track_order_ids = _load_prior_track_order_ids(
                args.prior_track_registry
            )
        except ValueError as exc:
            check("prior-track 订单登记表可读", False, str(exc))
        else:
            check(
                "prior-track 订单登记表可读",
                True,
                (
                    f"{len(prior_track_order_ids)} 笔迁移前生产订单已精确登记；"
                    "仅这些 orderId 不计入新 track journal"
                ),
            )

    account_issues = _account_data_issues(assets)
    check(
        "账户 API 必需字段完整且有限",
        not account_issues,
        "；".join(account_issues) or "全部有效",
    )
    floor_issue = _execution_floor_issue(equity, floor_usdt=float(args.equity_floor))
    check(
        f"账户权益 >= 执行下限 {float(args.equity_floor):.2f} USDT",
        floor_issue is None,
        floor_issue or f"权益 {equity:.2f} USDT",
    )
    position_issues = _position_data_issues(positions)
    check(
        "持仓 API 必需字段完整且有限",
        not position_issues,
        "；".join(position_issues) or "全部有效",
    )
    position_side_issues = _position_side_issues(positions)
    check(
        "同一合约没有重复或反向对冲腿",
        not position_side_issues,
        ", ".join(position_side_issues) or "无重复或反向腿",
    )
    try:
        open_orders = client.unfilled_orders()
    except (BitgetAPIError, ValueError) as exc:
        open_orders = []
        check("交易所未成交订单可查询", False, f"查询失败：{exc}")
    else:
        pending_issues = _unfilled_order_issues(open_orders)
        check(
            "当前无未成交普通订单",
            not pending_issues,
            ", ".join(pending_issues) or "0 笔",
        )
    check(
        "账户恒等式 equity = USDT 等值抵押品 + isolated margin + uPnL",
        abs(equity - (balance + isolated_margin + unrealised)) <= 0.02,
        f"{equity:.4f} vs {balance:.4f} + {isolated_margin:.4f} + "
        f"{unrealised:.4f} = {balance + isolated_margin + unrealised:.4f}",
    )
    # ``assets`` and ``current-position`` are two round trips, so their marks
    # can differ by a few bps on a moving book; the tolerance says so.
    position_value_ok, position_value_detail = _position_value_reconciliation(
        _num(assets.get("positionValue")), mark_notional, positions
    )
    check(
        "仓位市值 = Σ 数量 × 标记价",
        position_value_ok,
        position_value_detail,
    )

    known_symbols = symbol_to_asset_index(symbol_map)
    unknown_symbols = _unknown_position_symbols(positions, symbol_map)
    check(
        "所有持仓合约都在冻结映射中",
        not unknown_symbols,
        ", ".join(unknown_symbols) or "全部有唯一映射",
    )
    risk_issues = _position_risk_issues(
        positions,
        expected_leverage=profile.venue_leverage,
        min_margin_ratio=SPEC_MIN_MARGIN_RATIO,
    )
    risk_legs = sum(1 for row in positions if abs(_position_signed_qty(row)) > 1e-12)
    check(
        f"每腿逐仓、{profile.venue_leverage:g}x 杠杆与保证金缓冲符合规格",
        not risk_issues,
        "；".join(risk_issues) or f"{risk_legs} 腿全部符合" if risk_legs else "无持仓",
    )
    capability_error: str | None
    try:
        account_info = client.account_info()
        current_account_fingerprint = account_fingerprint(account_info)
    except (BitgetAPIError, ValueError) as exc:
        capability_error = f"查询 API key/账户分类失败：{exc}"
        current_account_fingerprint = None
    else:
        capability_error = isolated_margin_capability_error(account_info)
    check(
        "API key 具备逐仓合约交易能力（或未见已知限制）",
        capability_error is None,
        capability_error or "未发现 copy-trading/elite 或只读限制",
    )
    state: dict[str, Any] = {}
    binding_issue: str | None
    if current_account_fingerprint is None:
        binding_issue = "无法从账户信息计算指纹"
    elif not args.state_file.exists():
        binding_issue = f"执行状态文件不存在：{args.state_file}"
    else:
        try:
            raw_state = json.loads(args.state_file.read_text(encoding="utf-8"))
            if not isinstance(raw_state, dict):
                raise ValueError("state is not an object")
            state = raw_state
            binding_issue = account_state_binding_issue(state, current_account_fingerprint)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            binding_issue = f"执行状态文件不可读：{exc}"
    check(
        "执行状态绑定当前 Bitget 账户",
        binding_issue is None,
        binding_issue or "账户指纹一致",
    )
    state_track_issue = _state_track_issue(state, profile.spec)
    check(
        "执行状态属于当前冻结 track",
        state_track_issue is None,
        state_track_issue or f"last_key track={profile.spec}",
    )
    acknowledged_payload: object | None = None
    if args.acknowledged_restatements is not None:
        try:
            acknowledged_payload = json.loads(
                args.acknowledged_restatements.read_text(encoding="utf-8")
            )
        except (OSError, json.JSONDecodeError) as exc:
            check(
                "历史重述登记表可读",
                False,
                f"无法读取 {args.acknowledged_restatements}: {exc}",
            )
    try:
        restatement_issues, restatement_notes = _restated_target_event_issues(
            state,
            profile.spec,
            acknowledged_restatements=acknowledged_payload,
        )
        quantity_history_issues, quantity_history_notes = (
            _event_quantity_history_issues(
                state,
                profile.spec,
                acknowledged_restatements=acknowledged_payload,
            )
        )
    except ValueError as exc:
        restatement_issues = [f"历史重述登记表无效：{exc}"]
        restatement_notes = []
        quantity_history_issues = []
        quantity_history_notes = []
    check(
        "目标事件历史不可重述",
        not restatement_issues,
        "; ".join(restatement_issues)
        or (
            "同一 signal_date 只有一个成功目标身份"
            if not restatement_notes
            else "；".join(restatement_notes)
        ),
    )
    check(
        "冻结目标数量锚点不可改写",
        not quantity_history_issues,
        "; ".join(quantity_history_issues)
        or (
            "同一 signal_date 的目标数量锚点未变"
            if not quantity_history_notes
            else "；".join(quantity_history_notes)
        ),
    )
    latest_path = (
        args.latest_report
        if args.latest_report is not None
        else args.json_out.with_name("latest.json")
    )
    latest_issues = _latest_report_state_issues(
        latest_path,
        state=state,
        expected_spec=profile.spec,
        allow_reconcile_report=args.latest_report is None,
        max_gross=spec_max_gross,
    )
    check(
        "最新执行报告与执行状态一致",
        not latest_issues,
        "; ".join(latest_issues) or f"{state.get('last_run_mode')} 报告与 state 一致",
    )

    # -- ledger vs venue -------------------------------------------------
    journal = load_journal(args.journal_file)
    if journal.empty:
        check("台账存在", False, f"{args.journal_file} 不存在或为空")
        last = None
    else:
        last = journal.sort_values("date").iloc[-1].to_dict()
        # The row is a snapshot from minutes ago; roll it forward with live
        # marks and external cash flows so the comparison tests the ledger,
        # not the clock or a deposit/withdrawal.
        capital_flow = net_capital_flow(
            args.capital_flows_file,
            after=last.get("run_at_utc"),
            through=checked_at,
        )
        expected_equity, mismatches = _ledger_expected_equity(
            last,
            current_positions=positions,
            capital_flow=capital_flow,
        )
        detail = f"台账 {last['date']} equity={_num(last['equity']):.4f}"
        if abs(capital_flow) > 0.005:
            detail += f"；外部资金流 {capital_flow:+.4f}"
        if mismatches:
            detail += f"；{'；'.join(mismatches)}"
        consistent = (
            not mismatches
            and abs(expected_equity - equity) <= _ledger_equity_tolerance(equity)
        )
        check(
            "台账最新一行 = 当前账户（按实时标记价折算）",
            consistent,
            detail + f"；折算后应为 {expected_equity:.4f}，交易所 {equity:.4f}",
        )
        chain_errors = _pnl_chain_errors(journal)
        chain_ok = not chain_errors
        detail = "；".join(chain_errors) or f"{max(len(journal) - 1, 0)} 个相邻日全部一致"
        check("台账 PnL 链一致", chain_ok, detail)
        funding_errors = _funding_delta_errors(journal)
        check(
            "资金费按累计差记账",
            not funding_errors,
            "；".join(funding_errors) or "持仓未变化区间全部一致",
        )

    active_event_issues = _active_event_state_issues(
        state,
        signal_date=signal_date,
        journal=journal,
        expected_weights=targets,
        expected_targets_sha256=(
            str(manifest_state.get("targets_sha256") or "")
            if manifest_state.get("targets_sha256")
            else None
        ),
    )
    check(
        "执行状态中的目标事件和成交记录完整",
        not active_event_issues,
        "; ".join(active_event_issues) or "active event 与 journal 一致",
    )
    active_event = state.get("active_event")
    active_event_signal = (
        str(active_event.get("signal_date") or "")
        if isinstance(active_event, Mapping)
        else ""
    )
    delayed_active_event = _active_event_is_delayed(
        active_event if isinstance(active_event, Mapping) else None,
        signal_date,
    )
    check(
        "冻结账本最新事件已应用",
        not delayed_active_event,
        (
            f"active={active_event_signal} < target={pd.Timestamp(signal_date).date()}；"
            "下一执行窗口将按冻结权重应用，当前账户仍按旧 active event 审计"
            if delayed_active_event
            else "active event 已是冻结账本最新事件"
        ),
        hard=False,
    )
    try:
        active_event_quantities = (
            effective_event_target_quantities(active_event)
            if isinstance(active_event, dict)
            else {}
        )
    except ValueError:
        # Report the malformed overlay via _active_event_state_issues above.
        active_event_quantities = {}
    active_event_weights: dict[str, float] = (
        active_event["target_weights"]
        if isinstance(active_event, dict)
        and isinstance(active_event.get("target_weights"), dict)
        else {}
    )
    active_event_prices: dict[str, float] = (
        active_event["prices"]
        if isinstance(active_event, dict)
        and isinstance(active_event.get("prices"), dict)
        else {}
    )

    # -- trades vs venue order history -----------------------------------
    now_ms = int(checked_at.timestamp() * 1000)
    history_start_ms = now_ms - int(args.history_days) * 86_400_000
    if not journal.empty:
        journal_start = pd.to_datetime(journal["date"].min(), utc=True, errors="coerce")
        if not pd.isna(journal_start):
            history_start_ms = max(history_start_ms, int(journal_start.timestamp() * 1000))
    history = client.order_history_all(
        start_time_ms=history_start_ms,
        end_time_ms=now_ms,
        limit=100,
    )
    by_id = _order_index(history)
    reconciliation_issues: list[str] = []
    conservation_issues: list[str] = []
    multi_child_count = 0
    journal_orders: list[tuple[dict[str, Any], bool]] = []
    specs_by_symbol_map = {spec.symbol.upper(): spec for spec in specs.values()}
    recent_cutoff = (checked_at - timedelta(days=args.history_days - 1)).strftime(
        "%Y-%m-%d"
    )
    if not journal.empty:
        for _, row in journal.iterrows():
            try:
                trades = _journal_trade_rows(row["trades"])
            except ValueError as exc:
                reconciliation_issues.append(f"{row['date']}: 台账 trades JSON 无效（{exc}）")
                continue
            is_recent_row = str(row["date"]) >= recent_cutoff
            for trade in trades:
                status = str(trade.get("status") or "filled").lower()
                if status != "filled" and _num(trade.get("qty")) <= 1e-12:
                    continue
                journal_orders.append((trade, is_recent_row))
    for trade, is_recent_row in _aggregate_order_trades(journal_orders):
        if isinstance(trade.get("child_fills"), list) and trade.get("child_fills"):
            multi_child_count += 1
        row_issues, _, row_conservation = _venue_order_reconciliation(
            trade, by_id, specs_by_symbol=specs_by_symbol_map, flag_missing_recent=is_recent_row,
        )
        reconciliation_issues.extend(row_issues)
        conservation_issues.extend(row_conservation)
    check(
        "台账成交都能在交易所订单历史里对上",
        not reconciliation_issues,
        "; ".join(reconciliation_issues)
        or f"核对 {len(by_id)} 笔订单",
    )
    check(
        "多子单成交守恒与子腿对账",
        not conservation_issues,
        "; ".join(conservation_issues)
        or (
            f"{multi_child_count} 笔 Maker/IOC 复合单数量、加权均价与手续费严格守恒"
            if multi_child_count
            else "0 笔多子单（全部单腿订单一致）"
        ),
    )
    unjournaled = _unjournaled_order_ids(
        history,
        journal,
        ignored_order_ids=drill_order_ids | prior_track_order_ids,
        tracked_symbols=set(known_symbols),
    )
    check(
        "交易所已成交的 Atlas20 订单都已记账",
        not unjournaled,
        ", ".join(unjournaled) or "无漏记成交",
    )

    stopped_symbols: dict[str, Any] = (
        active_event["stopped_symbols"]
        if isinstance(active_event, dict)
        and isinstance(active_event.get("stopped_symbols"), dict)
        else {}
    )
    if profile.long_only:
        unexpected = [str(row.get("symbol")) for row in positions if _position_signed_qty(row) < 0]
        check("纯多账户仅持有多头或现金", not unexpected, ", ".join(unexpected) or "方向一致")
        try:
            pending = [row for row in client.unfilled_strategy_orders() if not _terminal_strategy_order(row)]
        except (BitgetAPIError, ValueError, requests.RequestException) as exc:
            check("纯多账户无未结条件单", False, f"未能读取当前挂单 {exc}")
        else:
            check("纯多账户无未结条件单", not pending, ", ".join(_unfilled_order_issues(pending)) or "无")
    else:
        raw_short_stop_pct = profile.frozen_config.get("short_stop_loss_pct")
        position_expected_stops = _position_short_stop_expectations(
            positions,
            specs_by_symbol={spec.symbol.upper(): spec for spec in specs.values()},
            short_stop_loss_pct=(
                float(raw_short_stop_pct) if raw_short_stop_pct is not None else None
            ),
        )
        stop_expectation_gaps = _short_stop_expectation_gaps(
            positions,
            expected_stops=position_expected_stops,
        )
        check(
            "当前空头止损可由交易所均价与价格步长独立重算",
            not stop_expectation_gaps,
            ", ".join(stop_expectation_gaps)
            or (
                f"{len(position_expected_stops)} 条空头全部可按 avgPrice × 1.20 重算"
                if position_expected_stops
                else "无空头仓"
            ),
        )
        stop_liquidation_issues = _short_stop_liquidation_issues(
            positions,
            expected_stops=position_expected_stops,
        )
        check(
            "空头止损价格早于逐仓强平价",
            not stop_liquidation_issues,
            ", ".join(stop_liquidation_issues)
            or (
                f"{len(position_expected_stops)} 条空头全部 stop < liquidationPrice"
                if position_expected_stops
                else "无空头仓"
            ),
        )
        expected_stops = protected_short_stops(journal)
        expected_stops.update(position_expected_stops)
        stop_gaps = _short_stop_gaps(journal, positions)
        check(
            "空头入场成交记录包含已确认止损",
            not stop_gaps,
            ", ".join(stop_gaps)
            or (
                f"{len(position_expected_stops)} 条空头入场记录均带已确认止损"
                if position_expected_stops
                else "无空头仓"
            ),
        )
        try:
            strategy_orders = client.unfilled_strategy_orders()
        except (BitgetAPIError, ValueError) as exc:
            check("交易所空头止损策略单可查询", False, f"查询失败：{exc}")
        else:
            venue_stop_gaps = _venue_short_stop_gaps(
                positions,
                strategy_orders,
                expected_stops=expected_stops,
                allow_missing_order_ids=False,
            )
            check(
                "当前空头仓位都有交易所可见的止损保护",
                not venue_stop_gaps,
                ", ".join(venue_stop_gaps)
                or f"无缺口（当前未触发策略单 {len(strategy_orders)} 笔）",
            )
            duplicate_stop_orders = _short_stop_duplicate_issues(
                positions,
                strategy_orders,
            )
            check(
                "每个空头只有一张止损策略单",
                not duplicate_stop_orders,
                ", ".join(duplicate_stop_orders) or "每条空头最多一张",
            )
            orphan_strategy_orders = _orphan_strategy_order_issues(
                positions,
                strategy_orders,
            )
            check(
                "策略单都对应预期的当前空头止损",
                not orphan_strategy_orders,
                ", ".join(orphan_strategy_orders) or "无孤立策略单",
            )

        try:
            strategy_history = client.strategy_order_history(
                start_time_ms=history_start_ms,
                end_time_ms=now_ms,
                limit=100,
            )
        except (BitgetAPIError, ValueError) as exc:
            check(
                "交易所已触发策略止损可查询",
                False,
                f"查询失败：{exc}",
            )
        else:
            stop_history_issues = _strategy_stop_history_issues(
                stopped_symbols, strategy_history
            )
            recorded_strategy_ids = {
                _order_key(symbol, record.get("strategy_order_id"))
                for symbol, record in stopped_symbols.items()
                if isinstance(record, dict)
            }
            applied_at = None
            if isinstance(active_event, dict) and active_event.get("applied_at"):
                try:
                    applied_at = pd.Timestamp(active_event["applied_at"])
                    if applied_at.tzinfo is None:
                        applied_at = applied_at.tz_localize("UTC")
                    else:
                        applied_at = applied_at.tz_convert("UTC")
                except (TypeError, ValueError):
                    applied_at = None
            unrecorded_strategy_ids: list[str] = []
            for row in strategy_history:
                if (
                    str(row.get("status") or "").lower() != "success"
                    or str(row.get("posSide") or "").lower() not in {"", "short", "net"}
                    or str(row.get("side") or "").lower() != "buy"
                ):
                    continue
                if applied_at is not None:
                    try:
                        raw_updated_ms = row.get("updatedTime")
                        if raw_updated_ms is None:
                            raise ValueError("missing updatedTime")
                        updated = pd.to_datetime(
                            int(raw_updated_ms),
                            unit="ms",
                            utc=True,
                            errors="raise",
                        )
                    except (TypeError, ValueError, OverflowError):
                        unrecorded_strategy_ids.append(
                            str(row.get("orderId") or "<missing>") + ":invalid-time"
                        )
                        continue
                    if updated < applied_at:
                        continue
                symbol, strategy_id = _order_key(row.get("symbol"), row.get("orderId"))
                if strategy_id and (symbol, strategy_id) not in recorded_strategy_ids:
                    unrecorded_strategy_ids.append(strategy_id)
            check(
                "所有已触发空头止损均进入 journal",
                not stop_history_issues and not unrecorded_strategy_ids,
                ", ".join(stop_history_issues + unrecorded_strategy_ids)
                or f"已触发止损 {len(recorded_strategy_ids)} 笔全部对账",
            )

    # -- signal vs book --------------------------------------------------
    def asset_of(symbol: str) -> str:
        upper = symbol.upper()
        return known_symbols.get(upper, upper.replace("USDT", "").lower())

    notional_by_asset: dict[str, float] = {}
    for row in positions:
        asset = asset_of(str(row.get("symbol") or ""))
        notional_by_asset[asset] = notional_by_asset.get(asset, 0.0) + abs(
            _position_signed_notional(row)
        )
    if isinstance(active_event, dict):
        quantity_issues = _event_quantity_issues(
            target_quantities=active_event_quantities,
            target_weights=active_event_weights,
            symbol_assets=known_symbols,
            positions=positions,
            specs_by_symbol={spec.symbol.upper(): spec for spec in specs.values()},
            event_prices=active_event_prices,
            stopped_symbols=stopped_symbols,
            risk_cap_scaled=active_event.get("risk_overlay") is not None,
        )
    else:
        quantity_issues = ["execution state has no active target event"]
    check(
        "持仓数量与最近目标事件一致（价格漂移不算偏差）",
        not quantity_issues,
        "; ".join(quantity_issues) or "持仓数量与生效目标一致",
    )

    orphans = sorted(set(notional_by_asset) - set(targets))
    orphan_notional = sum(notional_by_asset[asset] for asset in orphans)
    check(
        "无计划外持仓",
        orphan_notional <= 1.0,
        ", ".join(f"{asset.upper()} {notional_by_asset[asset]:.2f}" for asset in orphans) or "无",
    )

    check(
        f"冻结目标 gross <= {spec_max_gross:.2f}x（规格上限）",
        target_gross <= spec_max_gross + 1e-9,
        f"目标 gross {target_gross:.4f}x",
    )

    gross = fsum(notional_by_asset.values())
    within_limit = gross <= (
        (spec_max_gross + 1e-9) * equity if profile.long_only else spec_max_gross * equity + 1.0
    )
    committed = utc_timestamp(state.get("last_run_at"))
    passive = (
        not within_limit and profile.long_only and committed is not None and checked_at > committed
        and not latest_issues and not quantity_issues and state.get("last_status") == "ok"
        and passive_mark_drift_ok(positions, active_event, gross=gross, equity=equity, max_gross=spec_max_gross)
    )
    detail = f"gross {gross:.2f} / equity {equity:.2f} = {gross / equity:.6f}x" if equity else "equity 0"
    check(
        f"总名义符合 {spec_max_gross:.2f}x 规格上限或持仓不变的被动漂移限制",
        within_limit or passive,
        detail + ("（持仓数量不变，浮亏引起的被动漂移）" if passive else ""),
    )
    # The cap is on actual collateral locked by the venue. Floating losses
    # are already reflected in account equity and must not reduce the numerator.
    margin_utilization = isolated_margin / equity if equity > 0.0 else float("inf")
    check(
        f"组合保证金占用 <= {profile.max_margin_utilization:.0%}",
        margin_utilization <= profile.max_margin_utilization + 1e-9,
        f"isolated margin {isolated_margin:.2f} / equity {equity:.2f} = "
        f"{margin_utilization:.3f}x",
    )

    # The book is an *event* series: a row dated several days ago is normal.
    # What must be current is the data the book was built from, so the hard
    # checks are about the pipeline, not about the last event's age.
    event_age_days = (
        pd.Timestamp.now(tz="UTC").normalize() - pd.Timestamp(signal_date).normalize()
    ).days
    if manifest_sha256 is not None:
        manifest = manifest_state
        staleness = manifest_staleness_hours(manifest, checked_at)
        index_end = str(manifest.get("index_end_date") or "")
        signal_end = str(manifest.get("signal_end_date") or "")
        check(
            f"mark 数据新鲜（<= {LIVE_MAX_MARK_STALENESS_HOURS:g}h）",
            staleness <= LIVE_MAX_MARK_STALENESS_HOURS,
            f"最新 mark {manifest.get('last_mark')}（{staleness:.1f}h 前）",
        )
        check(
            "账本已评估到最新可判定日（无跳过）",
            bool(index_end) and index_end == signal_end,
            f"账本评估到 {index_end or '?'} / 数据到 {signal_end or '?'}",
        )
        manifest_issues = manifest_spec_issues(
            manifest,
            expected_spec=profile.spec,
            expected_frozen_config=profile.frozen_config,
            expected_top_level=profile.manifest_top_level,
        )
        if str(args.spec) != profile.spec:
            manifest_issues.append(
                f"audit --spec={args.spec!r}, expected {profile.spec!r}"
            )
        check(
            f"manifest 与当前 {profile.spec} 冻结规格一致",
            not manifest_issues,
            "; ".join(manifest_issues) or "规格、参数与成本口径一致",
        )
        targets_hash_ok, targets_hash_detail, targets_hash_hard = _target_hash_audit(
            manifest,
            args.targets_file,
            content=targets_content,
        )
        check(
            "目标账本与 manifest 内容哈希一致",
            targets_hash_ok,
            targets_hash_detail,
            hard=targets_hash_hard,
        )
        required_short_assets = {
            asset for asset, weight in targets.items() if weight < 0.0
        }
        symbol_assets = symbol_to_asset_index(symbol_map)
        position_assets = {
            symbol_assets[symbol]
            for row in positions
            if (symbol := str(row.get("symbol") or "").upper()) in symbol_assets
            and abs(_num(row.get("total"))) > 1e-12
        }
        required_through: pd.Timestamp | None = None
        try:
            required_through = _data_audit_required_through(manifest)
        except ValueError as exc:
            check("manifest data boundary 可证明", False, str(exc))
        data_audit = audit_derivatives_data(
            args.raw_dir,
            args.panel,
            args.symbol_map,
            args.manifest_file,
            now=checked_at,
            required_through=required_through,
            required_short_assets=required_short_assets,
            required_leverage_assets=set(targets),
            required_funding_assets=set(targets) | position_assets,
            required_leverage=profile.venue_leverage,
            require_all_funding_fresh=False,
        )
        if "manifest_sha256" in data_audit.provenance:
            check(
                "数据审计使用同一份 manifest",
                data_audit.provenance["manifest_sha256"] == manifest_sha256,
                str(data_audit.provenance["manifest_sha256"]),
            )
        check(
            "数据可靠性审计",
            data_audit.passed,
            "; ".join(data_audit.hard_failures[:5]) or f"{len(data_audit.warnings)} warning(s)",
        )
        check(
            "manifest data_fingerprint = 当前输入指纹",
            bool(manifest.get("data_fingerprint"))
            and manifest.get("data_fingerprint") == data_audit.provenance.get("fingerprint"),
            f"manifest={manifest.get('data_fingerprint')} current={data_audit.provenance.get('fingerprint')}",
        )
    else:
        check("样本外 manifest 存在", False, f"{args.manifest_file} 不存在")
    check(
        "信号事件距今（事件驱动，非每日变化）",
        True,
        f"最近一次仓位变化 {pd.Timestamp(signal_date).date()}（{event_age_days} 天前；无变化＝继续持有）",
        hard=False,
    )
    if last is not None and active_event_signal:
        check(
            "台账信号日 = 已应用的 active target event",
            str(last["signal_date"]) == active_event_signal,
            f"台账 {last['signal_date']} vs active {active_event_signal}",
        )

    # -- output ----------------------------------------------------------
    hard_failures = [row for row in checks if not row["ok"] and row["hard"]]
    print(f"Atlas20 实盘全链路核对 · {args.spec} · {checked_at.strftime('%Y-%m-%d %H:%M UTC')}")
    print(f"交易所: 权益 {equity:.4f} USDT · 仓位 {gross:.4f} · 持仓 {len(positions)} 腿 · 未实现 {unrealised:+.4f}")
    print("")
    for row in checks:
        mark = "✅" if row["ok"] else ("❌" if row["hard"] else "⚠️")
        print(f"  {mark} {row['check']} — {row['detail']}")
    print("")
    print(f"结论: {'全部通过' if not hard_failures else f'{len(hard_failures)} 项硬校验失败'}")

    ensure_dir(args.json_out.parent)
    atomic_write_text(
        args.json_out,
        json.dumps(
            {
                "spec": args.spec,
                "checked_at": checked_at.isoformat(),
                "manifest_sha256": manifest_sha256,
                "targets_sha256": hashlib.sha256(targets_content).hexdigest() if targets_content is not None else None,
                "equity": equity,
                "available": _available_usdt(assets),
                "isolated_margin": isolated_margin,
                "margin_utilization": margin_utilization if isfinite(margin_utilization) else None,
                "positions": [
                    {key: row.get(key) for key in (
                        "symbol", "total", "posSide", "avgPrice", "markPrice",
                        "positionBalance", "marginMode", "leverage", "liquidationPrice",
                        "unrealisedPnl",
                    )} for row in positions if abs(_position_signed_qty(row)) > 1e-12
                ],
                "position_value": gross,
                "signal_date": str(pd.Timestamp(signal_date).date()),
                "checks": checks,
                "hard_failures": len(hard_failures),
            },
            indent=2,
            sort_keys=True,
            ensure_ascii=False,
        ),
    )
    return 1 if hard_failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
