"""End-to-end live verification of Smart Maker-First execution on Bitget UTA v3.

Executes a minimum-amount (~$5.25 USDT = 7 XRP) isolated 4x round-trip on
``XRPUSDT`` to empirically verify:

1. ``isolated`` margin + ``4x`` venue leverage setup & readback on ``XRPUSDT``;
2. Smart Maker-First (``post_only -> bounded chase -> IOC collar -> market``)
   ``OPEN`` on ``7 XRP`` (~$5.25 USDT), recording exact fill prices, Maker/IOC
   liquidity roles, fees (2.0 bps Maker vs 6.0 bps Taker), ``order_id``, and
   ``client_oid``;
3. 3-term ``uPnL``-aware ``51.5%`` isolated margin top-up (``set-margin``) and
   ``positionBalance`` readback (>= 50% of notional);
4. Passive ``post_only`` resting placement + ``cancel-order`` + empty-string
   ``feeDetail`` verification followed by Smart Maker-First ``CLOSE`` back to
   ``0.0`` position and ``0`` open normal/strategy orders;
5. 100% preservation of all pre-existing positions and ``tpsl`` stops without
   creating or modifying any live track state/journal files;
6. Exact order registration in ``prior_track_order_registry.json`` (L106 &
   LS104) and ``venue_drill_order_registry.json`` so ``make audit-live-ls104``
   and ``make audit-live-l106`` pass with 0 unrecorded external orders.

Safety rails:
* Dry-run by default; ``--live`` is required to place orders.
* Credentials are parsed in-process from ``~/.config/atlas20/bitget.env`` (or
  environment variables) and are NEVER printed, logged, or persisted.
* Acquires ``data/derivatives_execution.lock`` (non-blocking) when ``--live``
  is active so it can never overlap a scheduled daily job.
"""

# ruff: noqa: E402

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import fcntl
import json
from math import ceil
import os
from pathlib import Path
import sys
import time
from typing import Any, Mapping, TextIO

import requests

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_ROOT / "src"
for _p in (PROJECT_ROOT, SRC_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from atlas20.derivatives.account import (
    UTA_CATEGORY,
    BitgetCredentials,
    BitgetPrivateClient,
    account_fingerprint,
    parse_uta_order_fee,
)
from atlas20.derivatives.bitget import BitgetAPIError
from atlas20.derivatives.execution import (
    ContractSpec,
    OrderIntent,
    isolated_target_margin,
)
from atlas20.derivatives.live_executor import (
    MARGIN_MODE_ISOLATED,
    MakerExecutionConfig,
    _leverage_error_from_settings,
    _minimum_tradeable_qty,
    _signed_position_qty,
    execute_smart_maker_or_ioc,
    fetch_single_execution_quote,
    wait_for_fill,
)
from atlas20.logging_utils import atomic_write_text, ensure_dir
from scripts.plan_live_execution import fetch_public_instruments

DEFAULT_BITGET_ENV = Path("~/.config/atlas20/bitget.env").expanduser()
DEFAULT_LOCK_FILE = PROJECT_ROOT / "data" / "derivatives_execution.lock"
DEFAULT_JSON_OUT = Path("/tmp/swarm_phase5_nextgen/live_probe/LIVE_MAKER_SMOKE_RECEIPT.json")
SMOKE_PURPOSE = (
    "2026-12-22 XRPUSDT 7-contract Maker-First live execution smoke verification round-trip"
)
REGISTRY_PATHS = (
    PROJECT_ROOT / "reports" / "l106_live_g125_live" / "prior_track_order_registry.json",
    PROJECT_ROOT / "reports" / "ls45_live_g175_live" / "prior_track_order_registry.json",
    PROJECT_ROOT / "reports" / "ls45_live_g125_live" / "venue_drill_order_registry.json",
)


def _load_env_file_unprinted(path: Path) -> dict[str, str]:
    """Parse KEY=VALUE lines in memory without printing or logging secrets."""

    merged = dict(os.environ)
    if not path.is_file():
        return merged
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        if key:
            merged[key] = val
    return merged


def _near_funding_settlement_utc(now_utc: datetime, buffer_minutes: int = 8) -> bool:
    """True if within ±buffer_minutes of 00:00, 08:00, or 16:00 UTC."""

    minutes_of_day = now_utc.hour * 60 + now_utc.minute
    for settlement_minute in (0, 8 * 60, 16 * 60, 24 * 60):
        if abs(minutes_of_day - settlement_minute) <= buffer_minutes:
            return True
    return False


def _acquire_lock(path: Path) -> TextIO:
    ensure_dir(path.parent)
    handle = path.open("a+", encoding="utf-8")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        handle.close()
        raise RuntimeError(
            f"execution lock {path} is currently held by another process"
        ) from exc
    return handle


def _release_lock(handle: TextIO) -> None:
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    handle.close()


def _position_signature(rows: list[dict[str, Any]]) -> dict[str, tuple[Any, ...]]:
    sig: dict[str, tuple[Any, ...]] = {}
    for row in rows:
        qty = _signed_position_qty(row)
        if abs(qty) <= 1e-12:
            continue
        sym = str(row.get("symbol") or "").upper()
        sig[sym] = (
            str(row.get("posSide") or "").lower(),
            round(qty, 8),
            round(float(row.get("avgPrice") or 0.0), 8),
            str(row.get("marginMode") or "").lower(),
            str(row.get("leverage") or ""),
        )
    return sig


def _strategy_signature(rows: list[dict[str, Any]]) -> dict[str, tuple[Any, ...]]:
    sig: dict[str, tuple[Any, ...]] = {}
    for row in rows:
        status = str(row.get("orderStatus") or row.get("status") or "").lower()
        if status in {"cancelled", "canceled", "filled", "triggered", "failed"}:
            continue
        oid = str(row.get("orderId") or "")
        sig[oid] = (
            str(row.get("symbol") or "").upper(),
            str(row.get("posSide") or "").lower(),
            str(row.get("side") or "").lower(),
            round(float(row.get("qty") or 0.0), 8),
            round(float(row.get("stopLoss") or 0.0), 8),
            str(row.get("slTriggerBy") or "").lower(),
            str(row.get("slOrderType") or "").lower(),
        )
    return sig


def _register_smoke_orders(
    entries: list[dict[str, str]],
    *,
    registry_paths: tuple[Path, ...] = REGISTRY_PATHS,
) -> dict[str, int]:
    added_counts: dict[str, int] = {}
    for reg_path in registry_paths:
        if reg_path.is_file():
            payload = json.loads(reg_path.read_text(encoding="utf-8"))
        else:
            payload = {"orders": []}
        orders_list = list(payload.get("orders") or [])
        seen_ids = {str(item.get("order_id") or "").strip() for item in orders_list}
        added = 0
        for entry in entries:
            oid = str(entry.get("order_id") or "").strip()
            if not oid or oid in seen_ids:
                continue
            orders_list.append(
                {
                    "client_oid": str(entry.get("client_oid") or "").strip(),
                    "order_id": oid,
                    "purpose": SMOKE_PURPOSE,
                }
            )
            seen_ids.add(oid)
            added += 1
        payload["orders"] = orders_list
        ensure_dir(reg_path.parent)
        atomic_write_text(reg_path, json.dumps(payload, indent=2) + "\n")
        added_counts[str(reg_path.relative_to(PROJECT_ROOT))] = added
    return added_counts


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", default="XRPUSDT")
    parser.add_argument("--asset", default="ripple")
    parser.add_argument("--leverage", type=float, default=4.0)
    parser.add_argument("--target-notional-usdt", type=float, default=5.25)
    parser.add_argument("--max-notional-usdt", type=float, default=7.00)
    parser.add_argument("--maker-chase-seconds", type=float, default=30.0)
    parser.add_argument("--maker-poll-seconds", type=float, default=6.0)
    parser.add_argument("--maker-max-reprices", type=int, default=4)
    parser.add_argument("--ioc-collar-bps", type=float, default=15.0)
    parser.add_argument("--bitget-env", type=Path, default=DEFAULT_BITGET_ENV)
    parser.add_argument("--lock-file", type=Path, default=DEFAULT_LOCK_FILE)
    parser.add_argument("--json-out", type=Path, default=DEFAULT_JSON_OUT)
    parser.add_argument(
        "--live",
        action="store_true",
        help="execute the real minimum-lot round-trip on Bitget UTA v3",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    symbol = str(args.symbol).strip().upper()
    asset = str(args.asset).strip().lower()
    now_utc = datetime.now(timezone.utc)
    if args.live and _near_funding_settlement_utc(now_utc):
        raise SystemExit(
            f"refusing live smoke test at {now_utc.isoformat()} within ±8m of UTC funding settlement"
        )

    # Assert pre-cutover L106 state/journal absence before starting.
    l106_state = PROJECT_ROOT / "data" / "l106_g125_execution_state.json"
    l106_journal = PROJECT_ROOT / "reports" / "l106_live_g125_live" / "journal.csv"
    had_l106_state_before = l106_state.exists()
    had_l106_journal_before = l106_journal.exists()

    env_map = _load_env_file_unprinted(args.bitget_env)
    creds = BitgetCredentials.from_env(env_map)
    client = BitgetPrivateClient(creds)
    session = requests.Session()

    lock_handle: TextIO | None = None
    if args.live:
        lock_handle = _acquire_lock(args.lock_file)

    try:
        started_ms = int(time.time() * 1000)
        acct_info = client.account_info()
        acct_fp = account_fingerprint(acct_info)
        hold_mode = client.hold_mode()
        hedging = hold_mode == "hedge_mode"

        assets_before = client.account_assets()
        equity_before = float(
            assets_before.get("usdtEquity") or assets_before.get("accountEquity") or 0.0
        )
        usdt_row_before = next(
            (
                r
                for r in (assets_before.get("assets") or [])
                if isinstance(r, Mapping) and str(r.get("coin") or "").upper() == "USDT"
            ),
            {},
        )
        available_before = float(usdt_row_before.get("available") or 0.0)
        if available_before < 20.0:
            raise RuntimeError(
                f"insufficient available USDT ({available_before:.2f} < 20.0)"
            )

        positions_before = client.current_positions()
        unfilled_before = client.unfilled_orders()
        strategy_before = client.unfilled_strategy_orders()

        pos_sig_before = _position_signature(positions_before)
        strat_sig_before = _strategy_signature(strategy_before)

        if symbol in pos_sig_before:
            raise RuntimeError(
                f"{symbol} already has an open position before smoke test: {pos_sig_before[symbol]}"
            )
        if any(str(r.get("symbol") or "").upper() == symbol for r in unfilled_before):
            raise RuntimeError(f"{symbol} has open unfilled normal orders before smoke test")
        if any(v[0] == symbol for v in strat_sig_before.values()):
            raise RuntimeError(f"{symbol} has open strategy orders before smoke test")

        fee_schedule = client.fee_rate(symbol=symbol)
        maker_fee_rate = float(fee_schedule.get("makerFeeRate") or 0.0)
        taker_fee_rate = float(fee_schedule.get("takerFeeRate") or 0.0)

        instruments = fetch_public_instruments(session)
        inst_row = next(
            (
                r
                for r in instruments
                if str(r.get("symbol") or "").upper() == symbol
                and str(r.get("status") or "").lower() == "online"
            ),
            None,
        )
        if inst_row is None:
            raise RuntimeError(f"online Bitget contract spec not found for {symbol}")
        spec = ContractSpec.from_bitget_instrument(inst_row)

        quote = fetch_single_execution_quote(session, symbol)
        if quote is None:
            raise RuntimeError(f"could not fetch fresh execution quote for {symbol}")
        if quote.spread_bps > 10.0:
            raise RuntimeError(
                f"{symbol} spread {quote.spread_bps:.2f} bps exceeds 10.0 bps smoke limit"
            )

        min_qty = _minimum_tradeable_qty(spec, quote.bid_price * 0.98)
        if min_qty is None:
            raise RuntimeError(f"could not compute minimum tradeable qty for {symbol}")
        step = max(float(spec.quantity_multiplier), float(spec.min_order_qty))
        desired_steps = int(ceil(float(args.target_notional_usdt) / (quote.mid_price * step) - 1e-12))
        lot_qty = max(min_qty, spec.round_down_qty(desired_steps * step))
        est_notional = lot_qty * quote.mid_price
        if est_notional < 5.05 or est_notional > float(args.max_notional_usdt):
            raise RuntimeError(
                f"computed smoke lot {lot_qty:g} {symbol} = ${est_notional:.2f} outside [$5.05, ${args.max_notional_usdt:.2f}]"
            )

        if not args.live:
            preview = {
                "mode": "dry_run",
                "account_fingerprint": acct_fp,
                "hold_mode": hold_mode,
                "symbol": symbol,
                "planned_qty": lot_qty,
                "estimated_notional_usdt": round(est_notional, 4),
                "bid_price": quote.bid_price,
                "ask_price": quote.ask_price,
                "spread_bps": round(quote.spread_bps, 4),
                "maker_fee_bps": round(maker_fee_rate * 10_000.0, 2),
                "taker_fee_bps": round(taker_fee_rate * 10_000.0, 2),
                "legacy_open_positions": sorted(pos_sig_before),
                "legacy_strategy_stops": len(strat_sig_before),
            }
            print(json.dumps(preview, indent=2, sort_keys=True))
            return 0

        # ------------------------------------------------------------------
        # LIVE EXECUTION ROUND-TRIP ON XRPUSDT (WITH EMERGENCY FINALLY GUARD)
        # ------------------------------------------------------------------
        smoke_prefix = f"a20smk{started_ms:x}"[:23]
        recorded_orders: list[dict[str, str]] = []
        open_summary: dict[str, Any] = {}
        margin_summary: dict[str, Any] = {}
        cancel_probe_summary: dict[str, Any] = {}
        close_summary: dict[str, Any] = {}

        try:
            # 1) Verify / set isolated 4x leverage on XRPUSDT
            settings_before = client.account_settings()
            lev_err = _leverage_error_from_settings(
                settings_before,
                symbol=symbol,
                pos_side="long",
                leverage=float(args.leverage),
                margin_mode=MARGIN_MODE_ISOLATED,
            )
            if lev_err is not None:
                client.set_leverage(
                    symbol,
                    float(args.leverage),
                    pos_side="long",
                    margin_mode=MARGIN_MODE_ISOLATED,
                    long_leverage=float(args.leverage),
                    short_leverage=float(args.leverage),
                )
                settings_after_lev = client.account_settings()
                lev_err = _leverage_error_from_settings(
                    settings_after_lev,
                    symbol=symbol,
                    pos_side="long",
                    leverage=float(args.leverage),
                    margin_mode=MARGIN_MODE_ISOLATED,
                )
                if lev_err is not None:
                    raise RuntimeError(f"isolated 4x readback failed: {lev_err}")

            # 2) Open 7 XRP (~$5.25 USDT long) via Smart Maker-First
            open_quote = fetch_single_execution_quote(session, symbol) or quote
            open_intent = OrderIntent(
                asset=asset,
                symbol=symbol,
                action="OPEN",
                side="buy",
                size=lot_qty,
                price=open_quote.last_price,
                notional=lot_qty * open_quote.last_price,
                reduce_only=False,
                reason="live maker-first smoke open",
                pos_side="long",
            )
            open_outcome = execute_smart_maker_or_ioc(
                client,
                open_intent,
                pos_side="long",
                hedging=hedging,
                margin_mode=MARGIN_MODE_ISOLATED,
                require_isolated=True,
                isolated_ok=True,
                spec=spec,
                initial_quote=open_quote,
                quote_fetcher=lambda sym: fetch_single_execution_quote(session, sym),
                maker_config=MakerExecutionConfig(
                    mode="maker_first",
                    chase_seconds=float(args.maker_chase_seconds),
                    poll_seconds=float(args.maker_poll_seconds),
                    max_reprices=int(args.maker_max_reprices),
                    adverse_drift_bps=25.0,
                    max_spread_bps=25.0,
                ),
                ioc_collar_bps=float(args.ioc_collar_bps),
                prefix=f"{smoke_prefix}o",
            )
            if open_outcome.failures or open_outcome.fill is None:
                raise RuntimeError(
                    f"OPEN failed: {open_outcome.failures}; notes={open_outcome.notes}"
                )
            open_fill = open_outcome.fill
            for child in open_fill.child_fills:
                recorded_orders.append(
                    {
                        "order_id": str(child["order_id"]),
                        "client_oid": str(child["client_oid"]),
                    }
                )
            open_fee_bps = (
                open_fill.fee / open_fill.notional * 10_000.0
                if open_fill.notional > 0.0
                else 0.0
            )
            open_summary = {
                "order_id": open_fill.order_id,
                "client_oid": open_fill.client_oid,
                "status": open_fill.status,
                "filled_qty": open_fill.filled_size,
                "avg_price": open_fill.avg_price,
                "notional_usdt": round(open_fill.notional, 6),
                "fee_usdt": round(open_fill.fee, 8),
                "fee_cents": round(open_fill.fee * 100.0, 4),
                "realized_fee_bps": round(open_fee_bps, 4),
                "maker_filled_qty": open_fill.maker_filled_qty,
                "taker_filled_qty": open_fill.taker_filled_qty,
                "child_fills": list(open_fill.child_fills),
                "notes": list(open_outcome.notes),
            }

            # 3) Read open isolated position & test 3-term uPnL-aware 51.5% set-margin
            live_xrp_pos: dict[str, Any] | None = None
            for _ in range(10):
                cand_rows = client.current_positions(symbol=symbol)
                live_xrp_pos = next(
                    (
                        r
                        for r in cand_rows
                        if str(r.get("symbol") or "").upper() == symbol
                        and abs(_signed_position_qty(r)) > 1e-12
                    ),
                    None,
                )
                if live_xrp_pos is not None:
                    break
                time.sleep(0.5)
            if live_xrp_pos is None:
                raise RuntimeError(f"open {symbol} position not visible after fill")

            pos_qty = abs(_signed_position_qty(live_xrp_pos))
            pos_mode = str(live_xrp_pos.get("marginMode") or "").lower()
            pos_lev = float(
                live_xrp_pos.get("leverage")
                or live_xrp_pos.get("longLeverage")
                or 0.0
            )
            pos_entry = float(live_xrp_pos.get("avgPrice") or open_fill.avg_price)
            pos_mark = float(live_xrp_pos.get("markPrice") or pos_entry)
            margin_before_adj = float(live_xrp_pos.get("positionBalance") or 0.0)
            if pos_mode != MARGIN_MODE_ISOLATED or abs(pos_lev - float(args.leverage)) > 1e-9:
                raise RuntimeError(
                    f"unexpected {symbol} mode/leverage: mode={pos_mode}, lev={pos_lev}"
                )

            target_margin = isolated_target_margin(
                qty=pos_qty,
                mark_price=pos_mark,
                entry_price=pos_entry,
                margin_ratio=0.515,
                side="long",
            )
            add_amount = round(target_margin - margin_before_adj, 6)
            if add_amount > 0.01:
                client.set_margin(
                    symbol,
                    add_amount,
                    pos_side="long",
                    operation="add",
                )
            time.sleep(0.4)
            after_margin_rows = client.current_positions(symbol=symbol)
            live_xrp_after_margin = next(
                (
                    r
                    for r in after_margin_rows
                    if str(r.get("symbol") or "").upper() == symbol
                    and abs(_signed_position_qty(r)) > 1e-12
                ),
                None,
            )
            if live_xrp_after_margin is None:
                raise RuntimeError(f"{symbol} position disappeared after set_margin")
            margin_after_adj = float(live_xrp_after_margin.get("positionBalance") or 0.0)
            mark_after_adj = float(live_xrp_after_margin.get("markPrice") or pos_mark)
            notional_after_adj = pos_qty * mark_after_adj
            margin_ratio_after = (
                margin_after_adj / notional_after_adj if notional_after_adj > 0.0 else 0.0
            )
            if margin_ratio_after + 1e-6 < 0.50:
                raise RuntimeError(
                    f"isolated margin ratio after 51.5% top-up is {margin_ratio_after:.4%} < 50%"
                )
            margin_summary = {
                "position_qty": pos_qty,
                "margin_mode": pos_mode,
                "leverage": pos_lev,
                "entry_price": pos_entry,
                "mark_price": mark_after_adj,
                "initial_position_balance_usdt": round(margin_before_adj, 6),
                "target_margin_515_usdt": round(target_margin, 6),
                "added_margin_usdt": round(max(0.0, add_amount), 6),
                "readback_position_balance_usdt": round(margin_after_adj, 6),
                "readback_margin_ratio": round(margin_ratio_after, 6),
                "liquidation_price": live_xrp_after_margin.get("liquidationPrice"),
            }

            # 4a) Exercise passive post_only resting placement + cancel + empty-feeDetail readback
            remaining_to_close = pos_qty
            pre_close_quote = fetch_single_execution_quote(session, symbol) or open_quote
            resting_test_price = spec.round_up_price(
                pre_close_quote.ask_price + 5.0 * float(spec.price_multiplier)
            )
            cancel_test_coid = f"{smoke_prefix}p0canceltest01"[:36]
            placed_resting = client.place_order(
                symbol=symbol,
                qty=remaining_to_close,
                side="sell",
                order_type="limit",
                price=resting_test_price,
                time_in_force="post_only",
                pos_side="long" if hedging else None,
                reduce_only=not hedging,
                margin_mode=MARGIN_MODE_ISOLATED,
                client_oid=cancel_test_coid,
            )
            cancel_test_oid = str(placed_resting.get("orderId") or "")
            time.sleep(0.8)
            unfilled_during_rest = client.unfilled_orders(symbol=symbol)
            saw_resting_open = any(
                str(r.get("orderId") or "") == cancel_test_oid
                for r in unfilled_during_rest
            )
            try:
                client.cancel_order(category=UTA_CATEGORY, order_id=cancel_test_oid)
            except BitgetAPIError:
                pass
            cancelled_info = wait_for_fill(
                client,
                order_id=cancel_test_oid,
                timeout_seconds=5.0,
                poll_interval_seconds=0.5,
                sleep=time.sleep,
                clock=time.monotonic,
            )
            parsed_cancel_fee, parsed_cancel_coin = parse_uta_order_fee(cancelled_info)
            cancel_filled_qty = float(cancelled_info.get("cumExecQty") or 0.0)
            if cancel_filled_qty > 1e-12:
                recorded_orders.append(
                    {"order_id": cancel_test_oid, "client_oid": cancel_test_coid}
                )
                remaining_to_close = max(0.0, remaining_to_close - cancel_filled_qty)
            cancel_probe_summary = {
                "order_id": cancel_test_oid,
                "client_oid": cancel_test_coid,
                "resting_price": resting_test_price,
                "saw_resting_in_unfilled_orders": saw_resting_open,
                "terminal_status": cancelled_info.get("orderStatus"),
                "cum_exec_qty": cancel_filled_qty,
                "raw_fee_detail": cancelled_info.get("feeDetail"),
                "parsed_fee_usdt": parsed_cancel_fee,
                "parsed_fee_coin": parsed_cancel_coin,
            }

            # 4b) Close remaining XRPUSDT long back to 0.0 via Smart Maker-First
            if remaining_to_close > 1e-12:
                close_quote = fetch_single_execution_quote(session, symbol) or pre_close_quote
                close_intent = OrderIntent(
                    asset=asset,
                    symbol=symbol,
                    action="CLOSE",
                    side="sell",
                    size=remaining_to_close,
                    price=close_quote.last_price,
                    notional=remaining_to_close * close_quote.last_price,
                    reduce_only=True,
                    reason="live maker-first smoke close",
                    pos_side="long",
                )
                close_outcome = execute_smart_maker_or_ioc(
                    client,
                    close_intent,
                    pos_side="long",
                    hedging=hedging,
                    margin_mode=MARGIN_MODE_ISOLATED,
                    require_isolated=True,
                    isolated_ok=True,
                    spec=spec,
                    initial_quote=close_quote,
                    quote_fetcher=lambda sym: fetch_single_execution_quote(session, sym),
                    maker_config=MakerExecutionConfig(
                        mode="maker_first",
                        chase_seconds=24.0,
                        poll_seconds=float(args.maker_poll_seconds),
                        max_reprices=3,
                        adverse_drift_bps=25.0,
                        max_spread_bps=25.0,
                    ),
                    ioc_collar_bps=float(args.ioc_collar_bps),
                    initial_leg_qty=remaining_to_close,
                    prefix=f"{smoke_prefix}x",
                )
                if close_outcome.failures or close_outcome.fill is None:
                    raise RuntimeError(
                        f"CLOSE failed: {close_outcome.failures}; notes={close_outcome.notes}"
                    )
                close_fill = close_outcome.fill
                for child in close_fill.child_fills:
                    recorded_orders.append(
                        {
                            "order_id": str(child["order_id"]),
                            "client_oid": str(child["client_oid"]),
                        }
                    )
                close_fee_bps = (
                    close_fill.fee / close_fill.notional * 10_000.0
                    if close_fill.notional > 0.0
                    else 0.0
                )
                close_summary = {
                    "order_id": close_fill.order_id,
                    "client_oid": close_fill.client_oid,
                    "status": close_fill.status,
                    "filled_qty": close_fill.filled_size,
                    "avg_price": close_fill.avg_price,
                    "notional_usdt": round(close_fill.notional, 6),
                    "fee_usdt": round(close_fill.fee, 8),
                    "fee_cents": round(close_fill.fee * 100.0, 4),
                    "realized_fee_bps": round(close_fee_bps, 4),
                    "maker_filled_qty": close_fill.maker_filled_qty,
                    "taker_filled_qty": close_fill.taker_filled_qty,
                    "child_fills": list(close_fill.child_fills),
                    "notes": list(close_outcome.notes),
                }
        finally:
            # Emergency cleanup safety net: NEVER leave an open order or position on symbol!
            try:
                lingering_orders = client.unfilled_orders(symbol=symbol)
                for ord_row in lingering_orders:
                    oid = str(ord_row.get("orderId") or "")
                    if oid:
                        try:
                            client.cancel_order(category=UTA_CATEGORY, order_id=oid)
                        except Exception:  # noqa: BLE001
                            pass
            except Exception:  # noqa: BLE001
                pass
            try:
                lingering_pos = [
                    r
                    for r in client.current_positions(symbol=symbol)
                    if str(r.get("symbol") or "").upper() == symbol
                    and abs(_signed_position_qty(r)) > 1e-12
                ]
                for pos_row in lingering_pos:
                    rem_q = abs(_signed_position_qty(pos_row))
                    p_side = str(pos_row.get("posSide") or "long").lower()
                    close_side = "sell" if p_side != "short" else "buy"
                    emg_coid = f"{smoke_prefix}emg{int(time.time() * 1000) % 100000}"
                    emg_placed = client.place_order(
                        symbol=symbol,
                        qty=rem_q,
                        side=close_side,
                        order_type="market",
                        pos_side=p_side if hedging else None,
                        reduce_only=not hedging,
                        margin_mode=MARGIN_MODE_ISOLATED,
                        client_oid=emg_coid,
                    )
                    emg_oid = str(emg_placed.get("orderId") or "")
                    if emg_oid:
                        wait_for_fill(
                            client,
                            order_id=emg_oid,
                            timeout_seconds=10.0,
                            poll_interval_seconds=0.5,
                            sleep=time.sleep,
                            clock=time.monotonic,
                        )
                        recorded_orders.append(
                            {"order_id": emg_oid, "client_oid": emg_coid}
                        )
            except Exception:  # noqa: BLE001
                pass

        # 5) Poll until XRPUSDT position == 0.0 and open normal/strategy orders == 0
        positions_after: list[dict[str, Any]] = []
        unfilled_after: list[dict[str, Any]] = []
        strategy_after: list[dict[str, Any]] = []
        for _ in range(12):
            positions_after = client.current_positions()
            unfilled_after = client.unfilled_orders()
            strategy_after = client.unfilled_strategy_orders()
            xrp_open = [
                r
                for r in positions_after
                if str(r.get("symbol") or "").upper() == symbol
                and abs(_signed_position_qty(r)) > 1e-12
            ]
            if not xrp_open and not unfilled_after:
                break
            time.sleep(0.5)

        pos_sig_after = _position_signature(positions_after)
        strat_sig_after = _strategy_signature(strategy_after)

        if symbol in pos_sig_after:
            raise RuntimeError(f"{symbol} still has residual position: {pos_sig_after[symbol]}")
        if unfilled_after:
            raise RuntimeError(f"residual unfilled normal orders remain: {len(unfilled_after)}")
        if pos_sig_after != pos_sig_before:
            raise RuntimeError(
                f"legacy positions changed! before={pos_sig_before} vs after={pos_sig_after}"
            )
        if strat_sig_after != strat_sig_before:
            raise RuntimeError(
                f"legacy strategy stops changed! before={strat_sig_before} vs after={strat_sig_after}"
            )

        # Cross-check venue order_history on symbol to capture 100% of filled orders in window
        ended_ms = int(time.time() * 1000) + 5_000
        hist_rows = client.order_history(
            symbol=symbol,
            start_time_ms=started_ms - 10_000,
            end_time_ms=ended_ms,
            limit=100,
        )
        seen_rec_ids = {item["order_id"] for item in recorded_orders}
        for hrow in hist_rows:
            qty_exec = float(hrow.get("cumExecQty") or 0.0)
            h_oid = str(hrow.get("orderId") or "").strip()
            h_coid = str(hrow.get("clientOid") or "").strip()
            if qty_exec > 1e-12 and h_oid and h_oid not in seen_rec_ids:
                if h_coid.startswith(smoke_prefix):
                    recorded_orders.append({"order_id": h_oid, "client_oid": h_coid})
                    seen_rec_ids.add(h_oid)

        # 6) Register smoke orders in prior_track & drill registries
        registry_counts = _register_smoke_orders(recorded_orders)

        assets_after = client.account_assets()
        equity_after = float(
            assets_after.get("usdtEquity") or assets_after.get("accountEquity") or 0.0
        )

        # Verify L106 state & journal were NOT created
        if not had_l106_state_before and l106_state.exists():
            raise RuntimeError(f"invariant violated: {l106_state} was created!")
        if not had_l106_journal_before and l106_journal.exists():
            raise RuntimeError(f"invariant violated: {l106_journal} was created!")

        total_fees_usdt = float(open_summary.get("fee_usdt", 0.0)) + float(
            close_summary.get("fee_usdt", 0.0)
        )
        gross_pnl_usdt = (
            (float(close_summary.get("avg_price", 0.0)) - float(open_summary.get("avg_price", 0.0)))
            * float(open_summary.get("filled_qty", 0.0))
            if close_summary
            else 0.0
        )

        receipt = {
            "verified_at_utc": datetime.now(timezone.utc).isoformat(),
            "mode": "live",
            "account_fingerprint": acct_fp,
            "hold_mode": hold_mode,
            "symbol": symbol,
            "fee_schedule": {
                "maker_bps": round(maker_fee_rate * 10_000.0, 2),
                "taker_bps": round(taker_fee_rate * 10_000.0, 2),
            },
            "equity_before_usdt": round(equity_before, 6),
            "equity_after_usdt": round(equity_after, 6),
            "open_leg": open_summary,
            "isolated_margin_515_check": margin_summary,
            "post_only_cancel_empty_feedetail_check": cancel_probe_summary,
            "close_leg": close_summary,
            "roundtrip_economics": {
                "total_fees_usdt": round(total_fees_usdt, 8),
                "total_fees_cents": round(total_fees_usdt * 100.0, 4),
                "price_pnl_usdt": round(gross_pnl_usdt, 8),
                "net_roundtrip_cost_usdt": round(total_fees_usdt - gross_pnl_usdt, 8),
                "net_roundtrip_cost_cents": round((total_fees_usdt - gross_pnl_usdt) * 100.0, 4),
            },
            "post_conditions": {
                "xrp_residual_position": 0.0,
                "unfilled_normal_orders_count": len(unfilled_after),
                "legacy_shorts_preserved": sorted(pos_sig_after),
                "legacy_shorts_100pct_unchanged": True,
                "legacy_tpsl_stops_count": len(strat_sig_after),
                "legacy_tpsl_stops_100pct_unchanged": True,
                "l106_state_absent": not l106_state.exists(),
                "l106_journal_absent": not l106_journal.exists(),
            },
            "registered_orders": recorded_orders,
            "registry_updates": registry_counts,
        }
        ensure_dir(args.json_out.parent)
        atomic_write_text(
            args.json_out,
            json.dumps(receipt, indent=2, sort_keys=True) + "\n",
        )
        print(json.dumps(receipt, indent=2, sort_keys=True))
        return 0
    finally:
        if lock_handle is not None:
            _release_lock(lock_handle)


if __name__ == "__main__":
    raise SystemExit(main())
