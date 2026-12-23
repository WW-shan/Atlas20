"""Read-only proof that every mapped asset can be planned on Bitget.

This audit closes the gap between a symbol appearing in a CSV and the venue
actually being able to trade it.  For every mapped asset it verifies the live
v3 contract identity, profile leverage support, quote freshness and synthetic
plans permitted by the selected live track. It never places or cancels an
order and never reads private account credentials.
"""

# ruff: noqa: E402

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from math import isclose, isfinite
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

from atlas20.derivatives import live_chain
from atlas20.derivatives.execution import (  # noqa: E402
    AccountState,
    ContractSpec,
    ExecutionPlan,
    PositionState,
    build_execution_plan,
)
from atlas20.derivatives.mapping import LiveSymbolMap, is_rwa_contract  # noqa: E402
from atlas20.derivatives.quotes import ExecutionQuote, QuoteError, fetch_execution_quotes, require_fresh_quotes
from atlas20.logging_utils import atomic_write_text, ensure_dir  # noqa: E402

from scripts.plan_live_execution import (  # noqa: E402
    DEFAULT_SYMBOL_MAP,
    fetch_public_instruments,
    load_symbol_map,
    specs_from_instruments,
)


def _number(value: Any) -> float:
    if isinstance(value, bool):
        return float("nan")
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return float("nan")
    return parsed if isfinite(parsed) else float("nan")


def _first_number(*values: object) -> float:
    for value in values:
        parsed = _number(value)
        if isfinite(parsed):
            return parsed
    return float("nan")


def _json_number(value: float) -> float | None:
    return float(value) if isfinite(value) else None


def _contract_issues(
    contract: dict[str, Any],
    symbol: str,
    *,
    required_leverage: float,
) -> list[str]:
    issues: list[str] = []
    if is_rwa_contract(contract):
        issues.append(f"{symbol}: RWA contracts are not eligible for crypto trading")
    contract_symbol = str(contract.get("symbol") or "").strip().upper()
    base = str(contract.get("baseCoin") or "").strip().upper()
    quote = str(contract.get("quoteCoin") or "").strip().upper()
    if contract_symbol != symbol:
        issues.append(f"{symbol}: v3 symbol={contract_symbol or '<missing>'}")
    if not base or (quote and contract_symbol != f"{base}{quote}"):
        issues.append(
            f"{symbol}: baseCoin={base} quoteCoin={quote} do not compose the symbol"
        )
    if quote != "USDT":
        issues.append(f"{symbol}: quoteCoin={quote or '<missing>'}, require USDT")
    if str(contract.get("category") or "").strip().upper() != "USDT-FUTURES":
        issues.append(f"{symbol}: category is not USDT-FUTURES")
    if str(contract.get("status") or "").strip().lower() != "online":
        issues.append(f"{symbol}: status={contract.get('status')!r}")
    if str(contract.get("type") or "").strip().lower() != "perpetual":
        issues.append(f"{symbol}: type={contract.get('type')!r}")
    min_leverage = _first_number(contract.get("minLeverage"), contract.get("minLever"))
    max_leverage = _first_number(contract.get("maxLeverage"), contract.get("maxLever"))
    if not (isfinite(min_leverage) and isfinite(max_leverage) and 0 < min_leverage <= max_leverage):
        issues.append(f"{symbol}: leverage range is missing or invalid")
    elif not (min_leverage <= required_leverage <= max_leverage):
        issues.append(
            f"{symbol}: {required_leverage:g}x outside leverage range "
            f"{min_leverage:g}..{max_leverage:g}"
        )
    return issues


def _plan_issue(
    plan: Any,
    *,
    side: str,
    symbol: str,
    spec: ContractSpec,
) -> str | None:
    if len(plan.orders) != 1:
        return f"expected one {side} open order, got {len(plan.orders)}"
    order = plan.orders[0]
    if order.action != "OPEN" or order.pos_side != side or order.symbol != symbol:
        return (
            f"unexpected {side} order action={order.action} posSide={order.pos_side} "
            f"symbol={order.symbol}"
        )
    if order.size < spec.min_order_qty or order.notional + 1e-9 < spec.min_order_usdt:
        return f"{side} order is below the venue minimum"
    if side == "short":
        if order.side != "sell" or order.stop_loss is None:
            return "short order has no sell/mark-price stop"
        if order.stop_loss <= order.price:
            return "short stop is not above entry"
    elif order.side != "buy" or order.stop_loss is not None:
        return "long order has the wrong side or an attached stop"
    return None


def _grid_issues(contract: dict[str, Any], spec: ContractSpec) -> list[str]:
    issues = []
    for field, precision, step in (
        ("quantityPrecision", spec.quantity_precision, spec.quantity_multiplier),
        (
            "pricePlace" if contract.get("pricePlace") not in (None, "") else "pricePrecision",
            spec.price_precision,
            spec.price_multiplier,
        ),
    ):
        if precision is None or _number(contract.get(field)) != precision or round(step, precision) != step:
            issues.append(f"{spec.symbol}: {field} inconsistent with step {step:g}")
    for key in ("minOrderQty", "minOrderAmount", "quantityMultiplier", "priceMultiplier", "priceEndStep"):
        if isinstance(contract.get(key), bool):
            issues.append(f"{spec.symbol}: {key} cannot be a boolean")
    return issues


def _long_only_plans(
    asset: str,
    spec: ContractSpec,
    quote: ExecutionQuote,
    *,
    equity: float,
    leverage: float,
) -> tuple[dict[str, Any], list[str]]:
    """Use the executable long quantity as the position for both exit probes."""
    profile = live_chain.live_track_profile(live_chain.L106_PURELONG_G125_M090_SPEC)
    price = quote.last_price
    floor = live_chain.LIVE_MIN_REBALANCE_USDT
    issues: list[str] = []
    row: dict[str, Any] = {}

    def plan(account: AccountState, targets: dict[str, float]) -> ExecutionPlan:
        return build_execution_plan(
            account,
            targets,
            {asset: spec},
            {asset: price},
            leverage=leverage,
            long_buffer=float(profile.frozen_config["long_buffer"]),
            short_stop_loss_pct=None,
            max_gross_exposure=equity * float(profile.frozen_config["max_total_gross"]),
            max_gross_multiple=float(profile.frozen_config["max_total_gross"]),
            max_margin_utilization=profile.max_margin_utilization,
            min_rebalance_usdt=floor,
            mark_prices={asset: quote.mark_price},
            long_ask_prices={asset: quote.ask_price},
            ioc_collar_bps=15.0,
            taker_fee_rate=float(profile.manifest_top_level["cost_bps"]) / 10_000,
        )

    def check(probe: ExecutionPlan, action: str, held: float = 0.0) -> bool:
        opening = action == "OPEN"
        label = "long" if opening else action.lower()
        row[f"{label}_orders"] = [order.as_dict() for order in probe.orders]
        order = probe.orders[0] if len(probe.orders) == 1 else None
        valid = bool(
            order
            and order.action == action
            and order.asset == asset
            and order.symbol == spec.symbol
            and order.pos_side == "long"
            and order.side == ("buy" if opening else "sell")
            and order.reduce_only is (not opening)
            and order.stop_loss is None
            and order.price == price
            and isclose(order.notional, order.size * price)
            and spec.is_tradeable(order.size, price, floor_usdt=floor)
            and spec.round_down_qty(order.size) == order.size
            and (opening or (order.size < held if action == "REDUCE" else order.size == held))
            and (action != "CLOSE" or probe.expected_gross_notional == 0)
        )
        if valid and order is not None:
            try:
                row[f"{label}_child_quantities"] = list(
                    spec.order_slices(order.size, quote.ask_price if opening else quote.bid_price,
                                      closing=action == "CLOSE")
                )
            except ValueError as exc:
                issues.append(f"{asset}: {exc}")
                valid = False
        row[f"{label}_ok"] = valid
        if not valid:
            issues.append(f"{asset}: invalid long {action} plan for {spec.symbol}")
        return valid

    opened = plan(AccountState(equity=equity, available_margin=equity), {asset: 1.0})
    if not check(opened, "OPEN"):
        return row, issues
    order = opened.orders[0]
    row["max_market_order_qty"] = spec.max_market_order_qty
    row["max_order_qty"] = spec.max_order_qty
    row["long_under_market_qty_cap"] = (
        spec.max_market_order_qty is None or order.size <= spec.max_market_order_qty
    )
    row["long_visible_depth_covers_plan"] = quote.ask_size * quote.ask_price >= order.notional
    position = PositionState(
        asset=asset,
        symbol=spec.symbol,
        side="long",
        size=order.size,
        entry_price=price,
        mark_price=quote.mark_price,
        margin=opened.expected_margin,
    )
    held = AccountState(
        equity=equity, available_margin=max(0.0, equity - position.margin), positions={asset: position}
    )
    minimum = spec.minimum_tradeable_qty(min(price, quote.bid_price), floor_usdt=floor)
    reduction = max(minimum or 0.0, spec.round_down_qty(position.size / 2))
    keep = spec.round_down_qty(position.size - reduction)
    row["reduce_feasible"] = minimum is not None and keep > 0.0
    if row["reduce_feasible"]:
        check(plan(held, {asset: keep * price / equity}), "REDUCE", position.size)
    else:
        row.update(reduce_ok=None, reduce_orders=[])
    check(plan(held, {}), "CLOSE", position.size)
    return row, issues


def build_venue_symbol_audit(
    *,
    symbol_map: LiveSymbolMap,
    instruments: list[dict[str, Any]],
    quotes: dict[str, ExecutionQuote],
    now: datetime | None = None,
    equity_reference: float = 500.0,
    max_quote_age_seconds: float = 120.0,
    required_leverage: float | None = None,
    panel_assets: list[str] | None = None,
    long_only: bool | None = None,
) -> dict[str, Any]:
    """Build a deterministic, read-only venue-symbol capability report."""

    if required_leverage is None or long_only is None:
        profile = live_chain.configured_live_profile()
        if required_leverage is None:
            required_leverage = profile.venue_leverage
        if long_only is None:
            long_only = profile.long_only
    if not isfinite(required_leverage) or required_leverage <= 0.0:
        raise ValueError("required_leverage must be positive and finite")
    if not isfinite(equity_reference) or equity_reference <= 0.0:
        raise ValueError("equity_reference must be positive and finite")
    if not isfinite(max_quote_age_seconds) or max_quote_age_seconds <= 0.0:
        raise ValueError("max_quote_age_seconds must be positive and finite")

    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    else:
        moment = moment.astimezone(timezone.utc)
    by_symbol: dict[str, dict[str, Any]] = {}
    duplicates: set[str] = set()
    for instrument in instruments:
        if not isinstance(instrument, dict) or not instrument.get("symbol"):
            continue
        key = str(instrument["symbol"]).strip().upper()
        if key in by_symbol:
            duplicates.add(key)
        by_symbol[key] = instrument
    unique_symbols = sorted({str(symbol).strip().upper() for symbol in symbol_map.values()})
    issues: list[str] = []
    missing_instruments: list[str] = []
    missing_prices: list[str] = []
    long_depth_warnings: list[str] = []
    short_depth_warnings: list[str] = []
    assets: list[dict[str, Any]] = []
    if not symbol_map:
        issues.append("no mapped venue symbols")

    for asset, raw_symbol in sorted(symbol_map.items()):
        symbol = str(raw_symbol).strip().upper()
        contract = by_symbol.get(symbol)
        quote = quotes.get(symbol)
        row: dict[str, Any] = {"asset": asset, "symbol": symbol}
        if symbol in duplicates:
            issues.append(f"{asset}: duplicate v3 instrument for {symbol}")
            assets.append(row)
            continue
        if contract is None:
            missing_instruments.append(symbol)
            issues.append(f"{asset}: no live v3 instrument for {symbol}")
            assets.append(row)
            continue
        asset_issues = _contract_issues(
            contract,
            symbol,
            required_leverage=float(required_leverage),
        )
        spec = specs_from_instruments([contract], {asset: symbol}).get(asset)
        if spec is not None:
            asset_issues.extend(_grid_issues(contract, spec))
        issues.extend(f"{asset}: {item}" for item in asset_issues)
        if spec is None:
            issues.append(f"{asset}: v3 contract has no complete perpetual spec")
            assets.append(row)
            continue
        row.update(
            {
                "contract_status": contract.get("status"),
                "contract_type": contract.get("type"),
                "category": contract.get("category"),
                "base_coin": contract.get("baseCoin"),
                "quote_coin": contract.get("quoteCoin"),
                "min_leverage": _json_number(
                    _first_number(contract.get("minLeverage"), contract.get("minLever"))
                ),
                "max_leverage": _json_number(
                    _first_number(contract.get("maxLeverage"), contract.get("maxLever"))
                ),
                "min_order_qty": spec.min_order_qty,
                "quantity_multiplier": spec.quantity_multiplier,
                "min_order_usdt": spec.min_order_usdt,
            }
        )
        if asset_issues:
            assets.append(row)
            continue
        if (
            quote is None
            or quote.symbol != symbol
            or not all(
                isfinite(v) and v > 0
                for v in (quote.last_price, quote.mark_price, quote.ask_price, quote.bid_price)
            )
        ):
            missing_prices.append(symbol)
            issues.append(f"{asset}: no valid live ticker quote for {symbol}")
            assets.append(row)
            continue
        price = quote.last_price if long_only else quote.mark_price
        row["price"] = price
        row["quote"] = quote.as_dict()
        if long_only:
            probes, errors = _long_only_plans(
                asset,
                spec,
                quote,
                equity=equity_reference,
                leverage=required_leverage,
            )
            row.update(probes)
            issues.extend(errors)
            if not row.get("long_visible_depth_covers_plan"):
                long_depth_warnings.append(symbol)
            assets.append(row)
            continue
        account = AccountState(equity=float(equity_reference), available_margin=float(equity_reference))
        specs = {asset: spec}
        prices = {asset: price}
        long_plan = build_execution_plan(
            account,
            {asset: 1.0},
            specs,
            prices,
            leverage=float(required_leverage),
            long_buffer=0.50,
            short_buffer=0.50,
            short_stop_loss_pct=0.20,
            max_gross_exposure=float(equity_reference),
            min_rebalance_usdt=0.0,
        )
        short_plan = build_execution_plan(
            account,
            {asset: -1.0},
            specs,
            prices,
            leverage=float(required_leverage),
            long_buffer=0.50,
            short_buffer=0.50,
            short_stop_loss_pct=0.20,
            max_gross_exposure=float(equity_reference),
            min_rebalance_usdt=0.0,
        )
        long_issue = _plan_issue(long_plan, side="long", symbol=symbol, spec=spec)
        short_issue = _plan_issue(short_plan, side="short", symbol=symbol, spec=spec)

        leg_notional = 100.0
        flip_size = max(spec.round_down_qty(leg_notional / price), spec.min_order_qty)
        flip_margin = flip_size * price * 0.515
        flip_account = AccountState(
            equity=float(equity_reference),
            available_margin=max(0.0, float(equity_reference) - flip_margin),
            positions={
                asset: PositionState(
                    asset=asset,
                    symbol=symbol,
                    side="long",
                    size=flip_size,
                    entry_price=price,
                    mark_price=price,
                    margin=flip_margin,
                )
            },
        )
        flip_plan = build_execution_plan(
            flip_account,
            {asset: -1.0},
            specs,
            prices,
            leverage=float(required_leverage),
            long_buffer=0.50,
            short_buffer=0.50,
            short_stop_loss_pct=0.20,
            max_gross_exposure=float(equity_reference) * 1.25,
            min_rebalance_usdt=0.0,
        )
        flip_actions = [order.action for order in flip_plan.orders]
        flip_ok = (
            "CLOSE" in flip_actions
            and "OPEN" in flip_actions
            and any(
                order.action == "OPEN"
                and order.pos_side == "short"
                and order.stop_loss is not None
                for order in flip_plan.orders
            )
        )
        if not flip_ok:
            issues.append(f"{asset}: long-to-short flip plan failed: {flip_actions}")
        if long_issue:
            issues.append(f"{asset}: {long_issue}")
        if short_issue:
            issues.append(f"{asset}: {short_issue}")

        long_order = long_plan.orders[0] if long_plan.orders else None
        short_order = short_plan.orders[0] if short_plan.orders else None
        max_market_qty = spec.max_market_order_qty if spec.max_market_order_qty is not None else float("nan")
        long_qty_ok = bool(long_order is not None and (not isfinite(max_market_qty) or long_order.size <= max_market_qty))
        short_qty_ok = bool(short_order is not None and (not isfinite(max_market_qty) or short_order.size <= max_market_qty))
        long_depth_ok = bool(long_order is not None and quote.ask_size * quote.ask_price >= long_order.notional)
        short_depth_ok = bool(short_order is not None and quote.bid_size * quote.bid_price >= short_order.notional)
        if not long_depth_ok:
            long_depth_warnings.append(symbol)
        if not short_depth_ok:
            short_depth_warnings.append(symbol)
        row.update(
            {
                "long_ok": long_issue is None,
                "short_ok": short_issue is None,
                "flip_ok": flip_ok,
                "long_orders": [order.as_dict() for order in long_plan.orders],
                "short_orders": [order.as_dict() for order in short_plan.orders],
                "flip_actions": flip_actions,
                "long_under_market_qty_cap": long_qty_ok,
                "short_under_market_qty_cap": short_qty_ok,
                "long_visible_depth_covers_plan": long_depth_ok,
                "short_visible_depth_covers_plan": short_depth_ok,
            }
        )
        assets.append(row)

    fresh_quotes = bool(unique_symbols)
    try:
        require_fresh_quotes(quotes, unique_symbols, max_age_seconds=max_quote_age_seconds, now=moment)
    except QuoteError as exc:
        fresh_quotes = False
        issues.append(str(exc))
    # Include whole-response lag. A cached snapshot can still have a tiny
    # difference between its two exchange timestamps.
    ages: list[float] = []
    for symbol in unique_symbols:
        quote = quotes.get(symbol)
        if quote is None:
            continue
        try:
            age = max(
                quote.age_seconds,
                abs((moment - quote.received_at).total_seconds()),
                (moment - quote.observed_at).total_seconds(),
            )
        except (TypeError, ValueError, OverflowError):
            continue  # Already reported by require_fresh_quotes.
        if isfinite(age):
            ages.append(age)
    max_age = max(ages, default=None)
    latest_panel_assets = (
        sorted({str(asset).strip().lower() for asset in panel_assets if str(asset).strip()})
        if panel_assets is not None
        else None
    )
    mapped_asset_ids = {str(asset).strip().lower() for asset in symbol_map}
    panel_unmapped_assets = (
        sorted(set(latest_panel_assets).difference(mapped_asset_ids))
        if latest_panel_assets is not None
        else None
    )
    panel_executable_assets = (
        len(latest_panel_assets) - len(panel_unmapped_assets or [])
        if latest_panel_assets is not None
        else None
    )
    report = {
        "generated_at": moment.isoformat(),
        "equity_reference": float(equity_reference),
        "max_quote_age_seconds": float(max_quote_age_seconds),
        "required_leverage": float(required_leverage),
        "panel_assets": len(latest_panel_assets) if latest_panel_assets is not None else None,
        "panel_executable_assets": panel_executable_assets,
        "panel_unmapped_assets": panel_unmapped_assets,
        "panel_executable_coverage": (
            panel_executable_assets / len(latest_panel_assets)
            if latest_panel_assets and panel_executable_assets is not None
            else None
        ),
        "mapped_assets": len(symbol_map),
        "unique_symbols": len(unique_symbols),
        "v3_instruments": len(instruments),
        "mapped_specs": sum(bool(row.get("long_orders")) for row in assets),
        "mapped_online": len([row for row in assets if row.get("contract_status") == "online"]),
        "long_ok": sum(bool(row.get("long_ok")) for row in assets),
        "long_only": long_only,
        "required_leverage_supported": sum(
            bool(
                isfinite(_number(row.get("min_leverage")))
                and isfinite(_number(row.get("max_leverage")))
                and _number(row.get("min_leverage"))
                <= float(required_leverage)
                <= _number(row.get("max_leverage"))
            )
            for row in assets
        ),
        "all_quotes_fresh": fresh_quotes,
        "max_observed_quote_age_seconds": max_age,
        "missing_instruments": sorted(set(missing_instruments)),
        "missing_prices": sorted(set(missing_prices)),
        "long_visible_depth_warnings": long_depth_warnings,
        "issues": issues,
        "passed": not issues,
        "assets": assets,
    }
    if long_only:
        for field in ("reduce_feasible", "reduce_ok", "close_ok"):
            report[field] = sum(bool(row.get(field)) for row in assets)
    else:
        report["short_ok"] = sum(bool(row.get("short_ok")) for row in assets)
        report["flip_ok"] = sum(bool(row.get("flip_ok")) for row in assets)
        report["short_visible_depth_warnings"] = short_depth_warnings
    return report


def latest_panel_asset_ids(path: Path) -> list[str]:
    """Return the asset ids on the newest date in a processed panel."""

    frame = pd.read_csv(path, usecols=["date", "coin_id"])
    dates = pd.to_datetime(frame["date"], utc=True, format="mixed", errors="coerce")
    if dates.isna().all():
        raise ValueError(f"panel {path} has no valid dates")
    latest = dates.max()
    assets = frame.loc[dates == latest, "coin_id"].dropna().astype(str)
    return sorted({asset.strip().lower() for asset in assets if asset.strip()})


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--spec", help="Live profile name or frozen spec, defaulting to the configured track")
    parser.add_argument("--symbol-map", type=Path, default=DEFAULT_SYMBOL_MAP)
    parser.add_argument("--panel", type=Path, default=Path("data/processed/panel_daily.csv"))
    parser.add_argument("--out", type=Path)
    parser.add_argument("--equity", type=float, default=500.0)
    parser.add_argument("--max-quote-age-seconds", type=float, default=120.0)
    parser.add_argument("--required-leverage", type=float)
    args = parser.parse_args(argv)
    try:
        profile = (
            live_chain.live_track_profile(args.spec)
            if args.spec is not None
            else live_chain.configured_live_profile()
        )
    except ValueError as exc:
        parser.error(str(exc))
    args.spec = profile.spec
    args.long_only = profile.long_only
    if args.required_leverage is None:
        args.required_leverage = profile.venue_leverage
    args.out = args.out or profile.live_dir / "venue_symbol_audit.json"
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if not all(
        isfinite(x) and x > 0 for x in (args.equity, args.max_quote_age_seconds, args.required_leverage)
    ):
        raise SystemExit("equity, quote age and required leverage must be positive")
    symbol_map = load_symbol_map(args.symbol_map)
    panel_assets = latest_panel_asset_ids(args.panel)
    session = requests.Session()
    instruments = fetch_public_instruments(session)
    symbols = sorted({str(symbol).upper() for symbol in symbol_map.values()})
    quotes = fetch_execution_quotes(session, symbols)
    report = build_venue_symbol_audit(
        symbol_map=symbol_map,
        instruments=instruments,
        quotes=quotes,
        equity_reference=float(args.equity),
        max_quote_age_seconds=float(args.max_quote_age_seconds),
        required_leverage=float(args.required_leverage),
        panel_assets=panel_assets,
        long_only=args.long_only,
    )
    report["spec"] = args.spec
    ensure_dir(args.out.parent)
    atomic_write_text(args.out, json.dumps(report, indent=2, sort_keys=True, default=str))
    summary = {
        key: report[key]
        for key in (
            "spec",
            "long_only",
            "passed",
            "panel_assets",
            "panel_executable_assets",
            "panel_executable_coverage",
            "panel_unmapped_assets",
            "mapped_assets",
            "unique_symbols",
            "mapped_specs",
            "mapped_online",
            "required_leverage",
            "required_leverage_supported",
            "long_ok",
            "reduce_feasible",
            "reduce_ok",
            "close_ok",
            "short_ok",
            "flip_ok",
            "all_quotes_fresh",
            "missing_instruments",
            "missing_prices",
            "issues",
        )
        if key in report
    }
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    print(f"wrote {args.out}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
