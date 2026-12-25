"""Execute the pinned derivatives target or preview it without placing orders.

L106 uses one scheduled attempt at 01:05 UTC after the 00:18 preparation.
Normal live execution requires a current receipt and isolated margin. Auto
routing selects maker-first for L106. Manual recovery rechecks the account,
order history and frozen event before filling any remaining quantity.

The kill switch blocks trading, including risk-reducing maintenance.
Protect-only can sell or adjust margin. Reconcile-only imports venue fills
without submitting orders. Notifications follow the execution state commit.
"""

# ruff: noqa: E402

from __future__ import annotations

import argparse
from contextlib import suppress
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import fcntl
import hashlib
import json
from math import fsum, isclose, isfinite, ulp
import os
import stat
from pathlib import Path
from types import SimpleNamespace
import sys
import time
from typing import Any, Callable, Mapping, TextIO, TypedDict

import pandas as pd
import requests

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_ROOT / "src"
for path in (PROJECT_ROOT, SRC_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from atlas20.derivatives.account import (  # noqa: E402
    native_order_fees,
    UTA_CATEGORY,
    BitgetCredentials,
    BitgetPrivateClient,
    account_fingerprint,
    account_state_binding_issue,
)
from atlas20.derivatives.bitget import BitgetAPIError  # noqa: E402
from atlas20.derivatives.data_audit import audit_derivatives_data  # noqa: E402
from atlas20.derivatives.execution import ContractSpec, build_execution_plan  # noqa: E402
from atlas20.derivatives.live_chain import (  # noqa: E402
    DEFAULT_CATCHUP_HOURS,
    L106_PURELONG_G125_M090_SPEC,
    LS104_G175_M090_SPEC,
    LIVE_EQUITY_FLOOR_USDT,
    LIVE_MAX_MARK_STALENESS_HOURS,
    LIVE_MAX_QUOTE_AGE_SECONDS,
    LIVE_MIN_REBALANCE_USDT,
    configured_live_profile,
    execution_state_track_issue,
    file_sha256,
    live_execution_hint_for_signal,
    live_track_profile,
    manifest_spec_issues,
    manifest_staleness_hours,
    manifest_targets_hash_issue,
)
from atlas20.derivatives.live_executor import (  # noqa: E402
    ExecutionReport,
    LiveTradingClient,
    MakerExecutionConfig,
    OrderFill,
    _execution_fee,
    _StrategyOwnership,
    _short_stop_values,
    _venue_readback_short_stops,
    short_stop_symbol_issue,
    hydrate_execution_fee,
    _symbol_scope,
    _positions_funding_signature,
    _signed_position_qty,
    execute_plan,
    fetch_single_execution_quote,
    format_execution_report,
    known_order_identities,
    match_venue_stop_fills,
    recover_long_order_action,
)
from atlas20.derivatives.live_journal import (  # noqa: E402
    OrderKey,
    order_key,
    trade_key,
    correct_execution_fees,
    DEFAULT_CAPITAL_FLOWS_FILE,
    JournalEntry,
    check_child_notional,
    effective_event_target_quantities,
    is_close_action,
    latest_row,
    latest_short_quantities,
    load_journal,
    long_position_shortfalls,
    net_capital_flow,
    previous_row,
    protected_short_preset_stops,
    protected_short_stops,
    upsert_entry,
    validate_journal_entry,
)
from atlas20.derivatives.mapping import LiveSymbolMap
from atlas20.derivatives.quotes import (  # noqa: E402
    ExecutionQuote,
    QuoteError,
    fetch_execution_quotes,
    held_position_price as _held_position_price,
    live_quote_snapshot,
    orderbook_warnings,
    quote_warnings as quote_warnings,
    require_fresh_quotes,
)
from atlas20.derivatives.venues_private import (
    _fmt,
    _stop_client,
    DryRunVenueTradingClient,
    create_live_trading_client,
    venue_account_fingerprint,
)
from atlas20.derivatives.venues_public import (
    SUPPORTED_VENUES,
    create_venue_public_client,
)
from atlas20.logging_utils import atomic_write_text, ensure_dir  # noqa: E402

from scripts.live_execution_preparation import (  # noqa: E402
    publish_capital_handoff,
    require_preparation,
    target_identity_sha256,
)
from scripts.plan_live_execution import (  # noqa: E402
    DEFAULT_SYMBOL_MAP,
    DEFAULT_TARGETS_FILE as DEFAULT_TARGETS_FILE,
    VenueMarket,
    check_venue_paths,
    restore_paper_account,
    paper_starting_equity,
    venue_paths,
    _apply_equity_floor,
    _signed_event_target_quantities,
    _validate_v3_instrument_rows,
    account_state_from_bitget,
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
DEFAULT_JOURNAL_FILE = Path("reports/ls45_live_g125_live/journal.csv")
DEFAULT_MANIFEST_FILE = Path("reports/ls45_live_g125/manifest.json")
DEFAULT_KILL_SWITCH = Path("data/ls45_g125_execution.KILL")
DEFAULT_JSON_OUT = Path("reports/ls45_live_g125_live/latest.json")
DEFAULT_LOCK_FILE = Path("data/derivatives_execution.lock")
DEFAULT_RAW_DIR = Path("data/raw/bitget_derivatives/merged_oos_20261112")
DEFAULT_PANEL_FILE = Path("data/processed/panel_daily.csv")
DEFAULT_TOP50_READY = PROJECT_ROOT / "reports/top50_data_readiness/latest_ready.json"


def _read_state(path: Path) -> dict[str, Any]:
    """Read execution state strictly; corruption must never look like an empty run."""

    state_path = Path(path)
    if not state_path.exists():
        return {}
    try:
        raw = state_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"execution state is unreadable: {state_path}: {exc}") from exc
    try:
        state = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"execution state is invalid JSON: {state_path}: {exc}"
        ) from exc
    if not isinstance(state, dict):
        raise ValueError(f"execution state is not a JSON object: {state_path}")
    return state


def _state_track_issue(state: Mapping[str, Any], spec: str) -> str | None:
    """Reject a state file whose persisted key belongs to another track."""

    return execution_state_track_issue(state, spec)


def _require_state_track(state: Mapping[str, Any], spec_or_name: str) -> None:
    """Fail closed unless state belongs to the selected frozen live track."""

    try:
        profile = live_track_profile(str(spec_or_name))
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    issue = _state_track_issue(state, profile.spec)
    if issue is not None:
        raise SystemExit(issue)


def _require_existing_state_payload(state: Mapping[str, Any], path: Path) -> None:
    """An existing state file may be absent, but it may not silently be `{}`."""

    state_path = Path(path)
    if state_path.exists() and not state:
        raise SystemExit(f"execution state is empty: {state_path}")


def _offline_market_override_issue(args: argparse.Namespace) -> str | None:
    """Reject fixture market data on the path that can place real orders."""

    if not args.live:
        return None
    if args.prices_file is not None:
        return (
            "--prices-file is forbidden with --live; use the exchange ticker snapshot"
        )
    if args.instruments_file is not None:
        return (
            "--instruments-file is forbidden with --live; use the live Bitget "
            "instrument snapshot"
        )
    return None


def _live_quote_snapshot(
    session: requests.Session,
    symbols: set[str],
    *,
    required_symbols: set[str] | None = None,
    max_age_seconds: float = 120.0,
    spread_warning_bps: float = 50.0,
    mark_deviation_warning_bps: float = 100.0,
    now: datetime | pd.Timestamp | None = None,
) -> tuple[dict[str, float], dict[str, ExecutionQuote], list[str]]:
    """Fetch fresh ticker quotes and return prices, snapshots, and warnings."""

    return live_quote_snapshot(
        session,
        symbols,
        required_symbols=required_symbols,
        max_age_seconds=max_age_seconds,
        spread_warning_bps=spread_warning_bps,
        mark_deviation_warning_bps=mark_deviation_warning_bps,
        now=now,
        fetcher=fetch_execution_quotes,
    )


def _quote_is_fresh_for_execution(
    quote: ExecutionQuote | None,
    *,
    max_age_seconds: float,
    now: datetime | pd.Timestamp | None = None,
) -> bool:
    if quote is None:
        return False
    try:
        require_fresh_quotes(
            {quote.symbol: quote},
            {quote.symbol},
            max_age_seconds=max_age_seconds,
            now=now if now is not None else datetime.now(timezone.utc),
        )
    except (QuoteError, TypeError, ValueError):
        return False
    return True


def _fresh_collar_quotes(
    quotes: Mapping[str, ExecutionQuote],
    *,
    max_age_seconds: float,
    now: datetime | pd.Timestamp | None = None,
) -> dict[str, ExecutionQuote]:
    return {
        str(symbol).upper(): quote
        for symbol, quote in quotes.items()
        if _quote_is_fresh_for_execution(
            quote, max_age_seconds=max_age_seconds, now=now
        )
    }


_UNSET_FLOAT: Any = object()


def _optional_float_arg(raw: str) -> float | None:
    cleaned = str(raw).strip().lower()
    if cleaned in {"none", "null"}:
        return None
    try:
        return float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"invalid float or 'none' value: {raw!r}"
        ) from exc


def _resolve_default_short_stop_loss_pct(spec: object) -> float | None:
    with suppress(ValueError):
        profile = live_track_profile(str(spec))
        if "short_stop_loss_pct" in profile.frozen_config:
            raw = profile.frozen_config["short_stop_loss_pct"]
            return None if raw is None else float(raw)
    return 0.20


def _resolve_execution_mode(execution_mode: str, spec: object) -> str:
    mode = str(execution_mode or "auto").strip().lower()
    if mode in {"ioc_collar", "maker_first"}:
        return mode
    spec_text = str(spec or "").strip()
    if spec_text.upper().startswith("PR2026-12-L106-") or spec_text.lower().startswith(
        "l106-"
    ):
        return "maker_first"
    return "ioc_collar"


def _maker_config_from_args(args: argparse.Namespace) -> MakerExecutionConfig:
    resolved_mode = _resolve_execution_mode(
        str(getattr(args, "execution_mode", "auto") or "auto"),
        getattr(args, "spec", ""),
    )
    return MakerExecutionConfig(
        mode=resolved_mode,
        chase_seconds=float(getattr(args, "maker_chase_seconds", 30.0)),
        poll_seconds=float(getattr(args, "maker_poll_seconds", 6.0)),
        max_reprices=int(getattr(args, "maker_max_reprices", 4)),
        adverse_drift_bps=float(getattr(args, "maker_adverse_drift_bps", 25.0)),
        max_spread_bps=float(getattr(args, "spread_warning_bps", 50.0)),
    )


def _venue_market(
    args: argparse.Namespace,
    book: pd.DataFrame | None = None,
    *,
    paper_account: Mapping[str, Any] | None = None,
) -> tuple[LiveSymbolMap, VenueMarket | None]:
    if getattr(args, "venue", "bitget") == "bitget":
        return load_symbol_map(args.symbol_map), None
    public = None if args.paper_sim else create_venue_public_client(args.venue)
    market = VenueMarket.load(args, public, book, paper_account=paper_account)
    return market.symbols, market


def _known_logical_oids(state: Mapping[str, Any], journal: pd.DataFrame) -> set[str]:
    """Seed the wire-ID map before even the first pending order or history read."""
    _, known = known_order_identities(journal)
    # Standard live journals store parent and child IDs inside trades JSON.
    # Also accept exported CSVs with those fields in their own columns.
    for logical in journal.get("client_oid", []):
        if isinstance(logical, str) and logical.strip():
            known.add(logical.strip())
    for children in journal.get("child_client_oids", []):
        if isinstance(children, str) and children.strip():
            children = json.loads(children)
        if isinstance(children, (list, tuple)):
            known.update(known_order_identities({"child_client_oids": children})[1])

    def collect(value: Any) -> None:
        if isinstance(value, dict):
            if "submitted_client_oids" in value:
                known.update(
                    known_order_identities(
                        {"child_client_oids": value["submitted_client_oids"]}
                    )[1]
                )
            if value.get("logical_oid"):
                known.add(str(value["logical_oid"]))
            if "client_oid" in value or "child_client_oids" in value:
                known.update(known_order_identities(value)[1])
            for child in value.values():
                collect(child)
        elif isinstance(value, list):
            for child in value:
                collect(child)

    collect(state)
    return known


def _paper_checkpoint(
    client: DryRunVenueTradingClient, market: VenueMarket, *, initial_equity: float = 1000.0
) -> dict[str, Any]:
    """Keep Decimal values exact and receipts in submission order across restarts."""
    held = set(client._legs) | {
        order.contract.symbol for order in client._resting.values()
    }
    held.update(stop["symbol"] for stop in client._stops.values())
    return {
        "version": 1,
        "venue": client.venue,
        "serial": client._serial,
        "assets": sorted(
            asset for asset, symbol in market.symbols.items() if symbol in held
        ),
        "balance": str(client._balance),
        "initial_equity": initial_equity,
        "levels": {s: str(v) for s, v in client._levels.items()},
        "legs": {
            s: [str(leg.qty), str(leg.entry), str(leg.margin)]
            for s, leg in client._legs.items()
        },
        "orders": list(client._receipts.values()),
        "stops": list(client._stops.values()),
        "stop_history": list(client._stop_history),
        "resting": {
            oid: {
                "symbol": order.contract.symbol,
                "side": order.side,
                "size": str(order.size),
                "price": str(order.price) if order.price is not None else None,
                "tif": order.tif,
                "reduce": order.reduce,
                "client": order.client,
                "stop": str(order.stop) if order.stop is not None else None,
                "take_profit": order.take_profit,
                "margin_mode": order.margin_mode,
            }
            for oid, order in client._resting.items()
        },
    }


def _stop_submission(parent: Mapping[str, Any], wire: str, *, parent_order_id: str = "") -> dict[str, str]:
    # Gate's native text field includes the transport-only t- prefix.
    return {
        "venue": parent["venue"], "symbol": parent["symbol"], "order_kind": "strategy",
        "logical_stop_oid": wire.removeprefix("t-") if parent["venue"] == "gate" else wire,
        "wire_stop_oid": wire, "parent_oid": parent["logical_oid"], "parent_order_id": parent_order_id,
    }


def _bind_standalone_stop_recorder(client: Any, path: Path) -> None:
    """Record a standalone stop at the adapter boundary where its native size and parent ID exist."""
    if client.venue not in {"binance", "gate"} or not isinstance(getattr(client, "_protection", None), dict):
        return
    submit = client._trigger

    def submit_recorded(order: Any) -> Any:
        symbol = order.contract.symbol
        for (sym, oid), protection in client._protection.items():
            if sym != symbol or _stop_client(client.venue, sym, oid, _fmt(order.size)) != order.client:
                continue
            state = _read_state(path)
            parent = _submission_index(state, client.venue).get((sym, protection.entry.client))
            if not parent or not parent.get("expected_stop"):
                raise ValueError("missing persisted parent for protective order")
            child = _stop_submission(parent, order.client, parent_order_id=oid)
            pending = state.setdefault("pending_stop_submissions", [])
            if child in pending:
                raise ValueError("stop submission awaiting reconciliation")
            pending.append(child)
            atomic_write_text(path, json.dumps(state, sort_keys=True, allow_nan=False))
            break
        return submit(order)

    client._trigger = submit_recorded


def _restore_stop_intents(client: Any, state: dict[str, Any], venue: str) -> None:
    pending = state.get("pending_submissions", [])
    if not pending:
        return
    _submission_index(state, venue)  # Validate account, venue and attempt scope before binding aliases.
    register = getattr(client, "register_protection_intent", None)
    for intent in pending:
        if not intent.get("expected_stop") or intent["reduce_only"]:
            continue
        if callable(register):
            register(symbol=intent["symbol"], client_oid=intent["logical_oid"], wire_oid=intent["wire_oid"],
                     side=intent["side"], qty=intent["qty"], stop_loss=intent["expected_stop"])


def _recover_stop_links(client: Any, state: dict[str, Any], submissions: Mapping[Any, Any],
                        orders: list[dict[str, Any]], venue: str) -> None:
    """Recover the exact deterministic child for pre-upgrade write-ahead entries."""
    if venue not in {"binance", "gate"} or not state.get("pending_submissions"):
        return
    for row in orders:
        symbol = str(row.get("symbol") or "").upper()
        parent = submissions.get((symbol, row.get("clientOid")))
        if not parent or parent not in state["pending_submissions"] or not parent.get("expected_stop"):
            continue
        if not row.get("orderId") or row.get("side") != parent["side"]:
            continue
        qty = Decimal(str(row.get("cumExecQty") or 0))
        if not 0 < qty <= Decimal(str(parent["qty"])):
            continue
        contract = getattr(client, "_contract", None)
        if not callable(contract):
            continue
        oid = str(row["orderId"])
        wire = _stop_client(venue, symbol, oid, _fmt(contract(symbol).stop_size(qty)))
        link = _stop_submission(parent, wire, parent_order_id=oid)
        links = state.setdefault("pending_stop_submissions", [])
        if link not in links:
            links.append(link)


def _trading_account(
    args: argparse.Namespace,
    market: VenueMarket | None,
    *,
    state: dict[str, Any] | None = None,
) -> tuple[LiveTradingClient, str]:
    if getattr(args, "venue", "bitget") == "bitget":
        bitget = BitgetPrivateClient(BitgetCredentials.from_env())
        return bitget, account_fingerprint(bitget.account_info())
    if market is None:
        raise ValueError("missing venue contracts")
    if state is None:
        state = _read_state(args.state_file)
    if args.paper_sim:
        args.equity = paper_starting_equity(args, state, args.json_out.with_name("plan.json"))
    client = create_live_trading_client(
        args.venue,
        contracts=market.contracts,
        allow_live_orders=args.mode == "live_execute",
        dry_run=args.paper_sim,
        orderbook=None if args.paper_sim else (market.paper_books or None),
        **({"initial_equity": args.equity} if args.paper_sim else {}),
    )
    if hasattr(client, "register_client_oid_map"):
        known_logical_oids = _known_logical_oids(state, load_journal(args.journal_file))
        client.register_client_oid_map(known_logical_oids)
        if not args.paper_sim:
            for child in state.get("pending_stop_submissions", []):
                if child["venue"] != args.venue:
                    raise ValueError("pending stop venue mismatch")
                if args.venue != "bybit":
                    client.register_client_oid_map(
                        {child["logical_stop_oid"]: child["wire_stop_oid"]}, symbol=child["symbol"],
                    )
            if args.mode == "live_execute" and not args.reconcile_only:
                _bind_standalone_stop_recorder(client, args.state_file)
    if (
        args.bootstrap_track
        and not (args.reconcile_only or args.protect_only)
        and not live_track_profile(args.spec).long_only
    ):
        history = getattr(client, "strategy_order_history", None)
        if not callable(history):
            raise ValueError(
                "venue cannot verify historical protective stops for bootstrap"
            )
        # A method stub is not evidence that historical recovery is supported.
        now_ms = int(time.time() * 1000)
        try:
            sample = history(
                start_time_ms=now_ms - 60_000, end_time_ms=now_ms, limit=100
            )
        except Exception as exc:
            raise ValueError(
                f"venue cannot verify historical protective stops: {exc}"
            ) from exc
        try:
            _complete_history(sample, aggregated=hasattr(client, "order_history_all"), kind="strategy")
        except ValueError as exc:
            raise ValueError("incomplete historical protective stops for bootstrap") from exc
    if args.paper_sim:
        if not isinstance(client, DryRunVenueTradingClient):
            raise ValueError(
                "paper simulation requires a transport-free trading client"
            )
        restore_paper_account(client, state, market.paper_books)
    return client, venue_account_fingerprint(args.venue, client.account_info())


def _venue_fields(args: argparse.Namespace) -> dict[str, Any]:
    if getattr(args, "venue", "bitget") == "bitget":
        return {}
    return {"venue": args.venue, "paper_sim": args.paper_sim}


def _venue_message(args: argparse.Namespace, message: str) -> str:
    if getattr(args, "venue", "bitget") == "bitget":
        return message
    return f"[{args.venue}{' PAPER' if args.paper_sim else ''}] {message}"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--venue", choices=SUPPORTED_VENUES, default="bitget")
    parser.add_argument("--output-dir", type=Path, help="directory for venue reports")
    parser.add_argument(
        "--paper-sim",
        action="store_true",
        help="offline non-Bitget replay with synthetic grids, 1,000 USDT and 100 USDT prices unless supplied",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="read-only account preview (default)"
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="non-Bitget execution, requires --confirm-live",
    )
    parser.add_argument(
        "--confirm-live", action="store_true", help="confirm real non-Bitget orders"
    )
    parser.add_argument("--spec", default=None)
    parser.add_argument("--targets-file", type=Path, default=None)
    parser.add_argument("--symbol-map", type=Path, default=DEFAULT_SYMBOL_MAP)
    parser.add_argument(
        "--live", action="store_true", help="actually place Bitget orders"
    )
    parser.add_argument(
        "--notify", action="store_true", help="send the report to Telegram"
    )
    parser.add_argument(
        "--force", action="store_true", help="ignore same-day idempotency"
    )
    parser.add_argument(
        "--reconcile-only",
        action="store_true",
        help=(
            "read exchange stop/order history and repair the journal/state only; "
            "never plan or place an order"
        ),
    )
    parser.add_argument(
        "--protect-only",
        action="store_true",
        help=(
            "reconcile stops and run risk-reducing maintenance only; opens and "
            "increases are structurally disabled"
        ),
    )
    parser.add_argument("--allow-stale-signal", action="store_true")
    parser.add_argument(
        "--bootstrap-track",
        action="store_true",
        help=(
            "one-time activation for an empty track state/journal: apply the "
            "current frozen book even when its event row predates the latest data day"
        ),
    )
    parser.add_argument(
        "--allow-late-execution",
        action="store_true",
        help="accept a same-day manual preparation made after 01:05 UTC",
    )
    parser.add_argument(
        "--catchup-hours",
        type=float,
        default=DEFAULT_CATCHUP_HOURS,
        help="deprecated compatibility value; elapsed hours are not a freshness check",
    )
    parser.add_argument("--manifest-file", type=Path, default=None)
    parser.add_argument(
        "--require-prepared",
        action="store_true",
        help="require the successful same-day 08:18 preparation before trading",
    )
    parser.add_argument(
        "--prepared-receipt",
        type=Path,
        default=None,
        help="content-addressed preparation receipt used with --require-prepared",
    )
    parser.add_argument("--raw-dir", type=Path, default=DEFAULT_RAW_DIR)
    parser.add_argument("--panel", type=Path, default=DEFAULT_PANEL_FILE)
    parser.add_argument(
        "--require-data-audit",
        action="store_true",
        help="also enforce the data audit during a dry run (live runs always enforce it)",
    )
    parser.add_argument(
        "--max-mark-staleness-hours",
        type=float,
        default=LIVE_MAX_MARK_STALENESS_HOURS,
        help="refuse to trade when the frozen mark tree is older than this",
    )
    parser.add_argument(
        "--max-event-age-days",
        type=float,
        default=7.0,
        help="warn (do not block) when the newest book change is older than this",
    )
    parser.add_argument("--equity", "--paper-equity", type=float, help="Starting equity for --paper-sim")
    parser.add_argument("--equity-floor", type=float, default=LIVE_EQUITY_FLOOR_USDT)
    parser.add_argument("--leverage", type=float, default=None)
    parser.add_argument("--long-buffer", type=float, default=0.50)
    parser.add_argument("--short-buffer", type=float, default=0.50)
    parser.add_argument(
        "--short-stop-loss-pct",
        type=_optional_float_arg,
        default=_UNSET_FLOAT,
    )
    parser.add_argument("--max-gross-multiple", type=float, default=None)
    parser.add_argument("--max-margin-utilization", type=float, default=None)
    parser.add_argument("--cost-bps", type=float, default=20.0)
    parser.add_argument(
        "--min-rebalance-usdt", type=float, default=LIVE_MIN_REBALANCE_USDT
    )
    parser.add_argument(
        "--ioc-collar-bps",
        type=float,
        default=15.0,
        help="marketable IOC limit collar in bps around live bid/ask (0 disables)",
    )
    parser.add_argument(
        "--execution-mode",
        choices=("auto", "ioc_collar", "maker_first"),
        default="auto",
        help="auto = maker_first on L106 (2.0 bps Maker -> IOC collar -> market), ioc_collar on legacy tracks",
    )
    parser.add_argument(
        "--maker-chase-seconds",
        "--maker-max-chase-seconds",
        dest="maker_chase_seconds",
        type=float,
        default=30.0,
        help="maximum passive post_only chase window per order in seconds",
    )
    parser.add_argument(
        "--maker-poll-seconds",
        "--maker-reprice-interval-seconds",
        dest="maker_poll_seconds",
        type=float,
        default=6.0,
        help="BBO reprice check interval in seconds (preserves FIFO queue when BBO unchanged)",
    )
    parser.add_argument(
        "--maker-max-reprices",
        type=int,
        default=4,
        help="maximum passive post_only reprices before sweeping remainder via IOC collar",
    )
    parser.add_argument(
        "--maker-adverse-drift-bps",
        type=float,
        default=25.0,
        help="abort passive Maker chase early if mid-price moves adversely beyond this threshold",
    )
    parser.add_argument(
        "--max-quote-age-seconds",
        type=float,
        default=LIVE_MAX_QUOTE_AGE_SECONDS,
        help="refuse to trade when the venue’s ticker timestamp is older than this",
    )
    parser.add_argument(
        "--spread-warning-bps",
        type=float,
        default=50.0,
        help="warn when the live bid/ask spread exceeds this threshold",
    )
    parser.add_argument(
        "--mark-deviation-warning-bps",
        type=float,
        default=100.0,
        help="warn when last and mark price diverge beyond this threshold",
    )
    parser.add_argument(
        "--margin-mode",
        choices=("auto", "isolated", "crossed"),
        default="auto",
        help="auto = try isolated, fall back to crossed; require-isolated makes that fatal",
    )
    parser.add_argument("--require-isolated", action="store_true")
    parser.add_argument("--state-file", type=Path, default=None)
    parser.add_argument("--journal-file", type=Path, default=None)
    parser.add_argument("--capital-flows-file", type=Path, default=None)
    parser.add_argument("--kill-switch", type=Path, default=None)
    parser.add_argument("--json-out", type=Path, default=None)
    parser.add_argument("--lock-file", type=Path, default=None)
    parser.add_argument(
        "--lock-wait-seconds",
        type=float,
        default=0.0,
        help="bounded seconds to wait for the execution lock before alerting and failing closed",
    )
    parser.add_argument("--instruments-file", type=Path, default=None)
    parser.add_argument("--prices-file", type=Path, default=None)
    tokens = sys.argv[1:] if argv is None else argv
    parsed = parser.parse_args(tokens)
    if parsed.equity is not None and not parsed.paper_sim:
        parser.error("--equity requires --paper-sim")
    if parsed.dry_run and (parsed.live or parsed.execute or parsed.confirm_live):
        parser.error("--dry-run cannot be combined with live execution flags")
    if parsed.venue == "bitget":
        if parsed.execute or parsed.confirm_live or parsed.paper_sim:
            parser.error("Bitget uses the existing --live option only")
    else:
        if parsed.live:
            parser.error(
                "--live is Bitget-only. Other venues require --execute --confirm-live"
            )
        if parsed.paper_sim and (
            parsed.notify
            or parsed.execute
            or parsed.confirm_live
            or parsed.reconcile_only
            or parsed.protect_only
        ):
            parser.error(
                "--paper-sim is offline and incompatible with live, maintenance or notify flags"
            )
        if parsed.execute or parsed.confirm_live:
            # argparse accepts unique prefixes. Require both switches in full for live orders.
            if not {"--execute", "--confirm-live"}.issubset(tokens):
                parser.error("live orders require both --execute and --confirm-live")
            parsed.live = True
        if parsed.instruments_file:
            parser.error("--instruments-file is a Bitget snapshot")
        if parsed.margin_mode == "crossed":
            parser.error("venue execution requires isolated margin")
        parsed.require_isolated = True
        if parsed.paper_sim:
            parsed.allow_stale_signal = (
                True  # Local replay can use a historical signal.
            )
    parsed.mode = "paper_sim" if parsed.paper_sim else "dry_run"
    if parsed.live:
        parsed.mode = "reconcile_only" if parsed.reconcile_only else "live_execute"
    try:
        if parsed.spec is None:
            parsed.spec = configured_live_profile().spec
        profile = live_track_profile(parsed.spec)
    except ValueError as exc:
        parser.error(str(exc))
    if parsed.leverage is None:
        parsed.leverage = profile.venue_leverage
    if parsed.max_gross_multiple is None:
        parsed.max_gross_multiple = float(profile.frozen_config["max_total_gross"])
    if parsed.max_margin_utilization is None:
        parsed.max_margin_utilization = profile.max_margin_utilization
    parsed.targets_file = parsed.targets_file or profile.signal_dir / "oos_targets.csv"
    parsed.manifest_file = parsed.manifest_file or profile.signal_dir / "manifest.json"
    scoped, report_dir = venue_paths(profile, parsed)
    parsed.state_file = parsed.state_file or scoped.state_path("execution_state.json")
    parsed.kill_switch = parsed.kill_switch or scoped.state_path("execution.KILL")
    parsed.journal_file = parsed.journal_file or report_dir / "journal.csv"
    parsed.prepared_receipt = parsed.prepared_receipt or report_dir / "prepared.json"
    report_name = "reconcile.json" if parsed.reconcile_only else "latest.json"
    if parsed.venue != "bitget" and parsed.mode == "dry_run":
        report_name = "preview.json"
    parsed.json_out = parsed.json_out or report_dir / report_name
    parsed.lock_file = parsed.lock_file or (
        DEFAULT_LOCK_FILE
        if parsed.venue == "bitget"
        else scoped.state_path("execution.lock")
    )
    parsed.capital_flows_file = parsed.capital_flows_file or (
        DEFAULT_CAPITAL_FLOWS_FILE
        if parsed.venue == "bitget"
        else report_dir / "capital_flows.csv"
    )
    try:
        check_venue_paths(parsed, report_role=Path(report_name).stem)
    except ValueError as exc:
        parser.error(str(exc))
    if parsed.live and not (parsed.protect_only or parsed.reconcile_only):
        if profile.spec == L106_PURELONG_G125_M090_SPEC:
            parsed.require_prepared = True
    if parsed.short_stop_loss_pct is _UNSET_FLOAT:
        parsed.short_stop_loss_pct = _resolve_default_short_stop_loss_pct(parsed.spec)
    return parsed


def _prior_attempt_count(state: dict[str, Any], key: str) -> int:
    """Return a monotonic persisted attempt count for one execution key.

    ``runs`` is deliberately capped for state-file size.  Counting only that
    truncated history makes the clientOid namespace repeat after 40 retries,
    which can make a later retry collide with an old venue order.  Prefer the
    dedicated counter; fall back to the visible runs only for old state files.
    """

    counts = state.get("attempt_counts")
    if counts is not None:
        if not isinstance(counts, dict):
            raise ValueError("execution state attempt_counts is not an object")
        if key in counts:
            raw_value = counts[key]
            if isinstance(raw_value, bool):
                raise ValueError("execution state attempt_counts value is invalid")
            try:
                value = float(raw_value)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    "execution state attempt_counts value is not numeric"
                ) from exc
            if not isfinite(value) or value < 0.0 or not value.is_integer():
                raise ValueError("execution state attempt_counts value is invalid")
            return int(value)
    runs = state.get("runs")
    if not isinstance(runs, list):
        return 0
    return sum(
        1
        for row in runs
        if isinstance(row, dict)
        and str(row.get("key") or "") == key
        and row.get("mode") != "reconcile_only"
    )


def _next_attempt(state: dict[str, Any], key: str) -> int:
    number = _prior_attempt_count(state, key)
    for intent in state.get("pending_submissions", []):
        if intent["attempt_key"] == key:
            number = max(number, int(intent["attempt"]) + 1)
    return number


def _submission_recorder(
    path: Path, *, key: str, account_fp: str, venue: str, run_at: datetime,
    bootstrap: bool = False, paper: dict[str, Any] | None = None,
) -> Callable[[dict[str, Any]], None]:
    """Write ahead of every POST under the execution lock, including emergency legs."""
    attempt = _next_attempt(_read_state(path), key)
    prefix = _client_prefix_for_attempt(key, attempt, account_fp)

    def record(intent: dict[str, Any]) -> None:
        state = _read_state(path)
        if not account_fp or state.get("account_fingerprint", account_fp) != account_fp:
            raise ValueError("pending submission account binding mismatch")
        if not intent["logical_oid"].startswith(prefix):
            raise ValueError("submission does not match reserved attempt")
        if not state:
            state.update(runs=[], last_key=key, last_status="pending", account_fingerprint=account_fp)
            if paper is not None:
                state["paper_account"] = paper
        state.setdefault("account_fingerprint", account_fp)
        pending = state.setdefault("pending_submissions", [])
        if any(r["symbol"] == intent["symbol"] and r["wire_oid"] == intent["wire_oid"] for r in pending):
            raise ValueError("duplicate pending submission")
        pending.append({
            **intent, "venue": venue, "attempt_key": key, "attempt": attempt,
            "execution_day": run_at.date().isoformat(), "run_at": run_at.isoformat(),
            "account_fingerprint": account_fp, "bootstrap": bootstrap,
        })
        if intent.get("expected_stop") and venue in {"bybit", "okx"}:
            wire = intent["wire_oid"]
            link = _stop_client(venue, intent["symbol"], wire) if venue == "okx" else wire
            state.setdefault("pending_stop_submissions", []).append(_stop_submission(pending[-1], link))
        ensure_dir(path.parent)
        atomic_write_text(path, json.dumps(state, sort_keys=True, allow_nan=False))

    return record


def _submission_index(
    state: Mapping[str, Any], venue: str
) -> dict[tuple[str, str], dict[str, Any]]:
    index: dict[tuple[str, str], dict[str, Any]] = {}
    account = state.get("account_fingerprint")
    for record in [*state.get("runs", []), {"submissions": state.get("pending_submissions", [])}]:
        for intent in record.get("submissions", []):
            key = intent["attempt_key"]
            if not account or intent["account_fingerprint"] != account or intent["venue"] != venue:
                raise ValueError("submission venue or account mismatch")
            if state.get("last_key") and key.split("|", 1)[0] != state["last_key"].split("|", 1)[0]:
                raise ValueError("submission track mismatch")
            prefix = _client_prefix_for_attempt(key, int(intent["attempt"]), account)
            if not intent["logical_oid"].startswith(prefix) or not intent.get("symbol"):
                raise ValueError("unscoped submission identity")
            for field in ("logical_oid", "wire_oid"):
                alias = (intent["symbol"], intent[field])
                if index.setdefault(alias, intent) != intent:
                    raise ValueError("ambiguous stored wire order identity")
    return index


def _attempt_client_oid_prefix(
    key: str, state: dict[str, Any], *, account_fp: str = ""
) -> str:
    """A pending or committed attempt consumes its namespace, including cancelled makers."""
    return _client_prefix_for_attempt(key, _next_attempt(state, key), account_fp)


def _client_prefix_for_attempt(key: str, prior_attempts: int, account_fp: str) -> str:
    seed = key if prior_attempts == 0 else f"{key}|attempt={prior_attempts + 1}"
    if account_fp:
        seed = f"{account_fp}|{seed}"
    return "a20" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:20]


def _previous_long_attempts(state: dict[str, Any]) -> dict[str, int]:
    """Return committed L106 order prefixes and their maker retry limits.

    A partial run owns its prefix even when its last acknowledgement arrived
    after the journal write. Work backwards from the monotonic counter because
    only the latest 40 runs are stored. No current/future attempt is included.
    """

    account_fp = str(state.get("account_fingerprint") or "").strip()
    runs = state.get("runs")
    if not account_fp or not isinstance(runs, list):
        return {}
    remaining: dict[str, int] = {}
    result: dict[str, int] = {}
    for run in reversed(runs):
        if not isinstance(run, dict) or run.get("mode") == "reconcile_only":
            continue
        key = str(run.get("key") or "")
        if not key.startswith(L106_PURELONG_G125_M090_SPEC + "|"):
            continue
        if key not in remaining:
            remaining[key] = _prior_attempt_count(state, key)
        remaining[key] -= 1
        retries = run.get("maker_max_reprices", MakerExecutionConfig.max_reprices)
        if remaining[key] < 0 or type(retries) is not int or retries < 0:
            raise ValueError(
                "invalid prior execution attempt count or maker retry limit"
            )
        result[_client_prefix_for_attempt(key, remaining[key], account_fp)] = retries
    return result


def _execution_key(
    spec: str,
    signal_date: str,
    run_day: str,
    target_identity: str,
) -> str:
    """Idempotency key bound to both the execution day and exact target book."""

    identity = str(target_identity or "").strip() or "no-target-manifest"
    return f"{spec}|{signal_date}|{identity}|{run_day}"


def _require_prepared_inputs(
    args: argparse.Namespace,
    *,
    manifest: Mapping[str, Any],
    execution_hint: pd.Timestamp,
    now: datetime | pd.Timestamp,
    manifest_sha256: str | None = None,
) -> None:
    """Bind the scheduled fill to the exact audited pre-fill artifacts."""

    if not args.require_prepared:
        return
    try:
        track = configured_live_profile().name
        signal_end = pd.Timestamp(manifest["signal_end_date"])
        expected_day = (signal_end.date() + timedelta(days=1)).isoformat()
        current = pd.Timestamp(now).tz_convert("UTC")
        if pd.isna(current) or current.date().isoformat() != expected_day:
            raise ValueError(
                f"expected execution day {expected_day}, UTC clock is {current}"
            )
        if execution_hint.date().isoformat() != expected_day:
            raise ValueError(
                f"execution hint {execution_hint.isoformat()} is not the fill for {signal_end.date()}"
            )
        receipt = require_preparation(
            receipt_path=args.prepared_receipt,
            targets_file=args.targets_file,
            manifest_file=args.manifest_file,
            track=track,
            spec=args.spec,
            execution_day=expected_day,
            allow_manual_catchup=bool(args.allow_late_execution),
            venue=getattr(args, "venue", "bitget"),
        )
        if pd.Timestamp(receipt["prepared_at"]) > current:
            raise ValueError("prepared receipt is dated in the future")
        if (
            manifest_sha256 is not None
            and receipt["manifest_sha256"] != manifest_sha256
        ):
            raise ValueError("manifest changed after execution inputs were loaded")
    except (KeyError, OSError, TypeError, ValueError) as exc:
        raise SystemExit(f"scheduled preparation check failed: {exc}") from exc


def _execution_window_error(
    *,
    execution_hint: datetime | pd.Timestamp,
    now: datetime | pd.Timestamp,
    catchup_hours: float,
    allow_late: bool,
) -> str | None:
    """Return why the plan may not execute now, or ``None`` when allowed."""

    hint = pd.Timestamp(execution_hint)
    current = pd.Timestamp(now)
    if hint.tzinfo is None:
        hint = hint.tz_localize("UTC")
    else:
        hint = hint.tz_convert("UTC")
    if current.tzinfo is None:
        current = current.tz_localize("UTC")
    else:
        current = current.tz_convert("UTC")
    if catchup_hours < 0.0:
        raise ValueError("catchup_hours must be non-negative")
    if current < hint:
        return (
            f"target execution time {hint.isoformat()} is not due yet "
            f"(now {current.isoformat()})"
        )
    return None


def _effective_execution_hint(
    *,
    signal_end_date: object,
    event_execution_hint: pd.Timestamp,
) -> pd.Timestamp:
    """Daily execution time for an event book whose latest row may be old."""

    if signal_end_date in (None, ""):
        return pd.Timestamp(event_execution_hint)
    try:
        normalized = pd.Timestamp(signal_end_date)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"manifest signal_end_date is invalid: {signal_end_date!r}"
        ) from exc
    if pd.isna(normalized):
        raise ValueError(f"manifest signal_end_date is invalid: {signal_end_date!r}")
    if normalized.tzinfo is None:
        normalized = normalized.tz_localize("UTC")
    else:
        normalized = normalized.tz_convert("UTC")
    return pd.Timestamp(live_execution_hint_for_signal(normalized.normalize()))


def _target_event_is_fresh(signal_date: pd.Timestamp, manifest: dict[str, Any]) -> bool:
    """Whether the latest target row was produced for today's execution cycle.

    The frozen ledger is an event series.  A missing daily row means "keep the
    current book", not "trade the old book back to its original weights".  Only
    equality between the event date and the latest evaluated data date authorizes
    a fresh target rebalance.
    """

    signal_end = manifest.get("signal_end_date")
    if signal_end in (None, ""):
        return False
    try:
        event_day = pd.Timestamp(signal_date).date()
        data_day = pd.Timestamp(signal_end).date()
    except (TypeError, ValueError):
        return False
    return bool(event_day == data_day)


def _event_plan_mode(
    *,
    fresh_target_event: bool,
    active_event: dict[str, Any] | None,
    bootstrap_track: bool = False,
    target_signal_date: object | None = None,
    target_identity: object | None = None,
    manifest_signal_end_date: object | None = None,
) -> str:
    """Choose how a run may use the target book.

    ``fresh`` is the first application of the newest event and is sized from
    the event's weights and current equity.  ``complete`` resumes an event that
    was persisted as partial and must use its frozen quantities.  ``execute``
    applies a newer event when the active event is older.  ``maintain`` keeps
    same-side drift and permits only risk-reducing/account-maintenance work.

    A delayed event may be applied once when newer than the active event.
    A changed or unbound event with the same date is stale.  A target
    ahead of the manifest is a mixed snapshot and is ``pending``.  Stale and
    pending decisions are deliberately made before any venue or market access.
    """

    def event_date(value: Any) -> Any:
        if value in (None, ""):
            return None
        try:
            return pd.Timestamp(value).date()
        except (TypeError, ValueError):
            return None

    target_date = event_date(target_signal_date)
    manifest_date = event_date(manifest_signal_end_date)
    active_date = (
        event_date(active_event.get("signal_date"))
        if isinstance(active_event, dict)
        else None
    )
    active_identity = (
        str(active_event.get("targets_sha256") or "")
        if isinstance(active_event, dict)
        else ""
    )
    target_identity_text = (
        str(target_identity or "") if target_identity is not None else ""
    )
    identity_matches = (
        not target_identity_text or active_identity == target_identity_text
    )
    active_owns_target = (
        isinstance(active_event, dict)
        and (target_date is None or active_date == target_date)
        and identity_matches
    )

    if (
        target_date is not None
        and manifest_date is not None
        and target_date > manifest_date
    ):
        return "pending"
    if not isinstance(active_event, dict):
        if bootstrap_track:
            return "fresh"
        if (
            target_date is not None
            and manifest_date is not None
            and target_date < manifest_date
        ):
            return "stale"
        return "fresh" if fresh_target_event else "maintain"

    # An event-driven ledger only appends a row when the target book changes, so
    # the newest target date is normally *older* than the evaluated data day.
    # The active-date comparison must therefore run first: a brand-new event
    # (active_date < target_date) is an ordinary event to apply, not a
    # restatement.  Returning "stale" here permanently blocked the 2026-12-04
    # event, because a data day that keeps advancing can never be caught up.
    if target_date is not None and (active_date is None or pd.isna(active_date)):
        return "stale"
    if target_date is not None and active_date is not None:
        if active_date < target_date:
            return "execute"
        if active_date > target_date:
            return "stale"
        if not identity_matches:
            return "stale"

    # A missing status cannot grant permission to open an absent leg. Only
    # a known partial run may use the frozen event to complete its book.
    if not active_owns_target:
        return "stale"
    return {"ok": "maintain", "partial": "complete"}.get(
        str(active_event.get("position_status") or ""),
        "stale",
    )


def _bootstrap_track_issues(
    *,
    requested: bool,
    state: Mapping[str, Any],
    journal: pd.DataFrame,
    manifest: Mapping[str, Any] | None,
) -> list[str]:
    """Return why a one-time track bootstrap is unsafe, or an empty list."""

    if not requested:
        return []
    issues: list[str] = []
    if any(key in state for key in ("active_event", "last_key", "last_status", "runs")):
        issues.append("execution state already contains track history")
    if not journal.empty:
        issues.append("track journal is not empty")
    if not manifest or not str(manifest.get("targets_sha256") or ""):
        issues.append("manifest has no targets_sha256")
    return issues


def _executable_universe_commitment_issue(
    manifest: Mapping[str, Any],
    *,
    current_ready_path: Path | None = None,
    panel_path: Path = DEFAULT_PANEL_FILE,
    symbol_map_path: Path = DEFAULT_SYMBOL_MAP,
) -> str | None:
    """Fail closed if a live manifest no longer matches the current READY pointer."""

    required = manifest.get("tracked_spec") in (
        L106_PURELONG_G125_M090_SPEC,
        LS104_G175_M090_SPEC,
    )
    executable = manifest.get("executable_universe")
    if executable is None:
        return "manifest is missing executable_universe" if required else None
    if not isinstance(executable, Mapping):
        return "manifest executable_universe is not an object"

    def valid_sha256(value: object) -> bool:
        text = str(value or "")
        return (
            text.startswith("sha256:")
            and len(text) == 71
            and all(character in "0123456789abcdef" for character in text[7:])
        )

    expected_sha = str(executable.get("source_sha256") or "")
    expected_fingerprint = str(executable.get("fingerprint") or "")
    expected_as_of = str(executable.get("as_of") or "")
    if not valid_sha256(expected_sha):
        return "manifest executable_universe source_sha256 is invalid"
    if not valid_sha256(expected_fingerprint):
        return "manifest executable_universe fingerprint is invalid"
    if not expected_as_of:
        return "manifest executable_universe as_of is missing"

    raw_source = str(executable.get("source") or "").strip()
    if not raw_source:
        return "manifest executable_universe source is missing"
    source_path = Path(raw_source).expanduser()
    if not source_path.is_absolute():
        source_path = PROJECT_ROOT / source_path
    ready_path = Path(current_ready_path or DEFAULT_TOP50_READY).expanduser()
    if not ready_path.is_absolute():
        ready_path = PROJECT_ROOT / ready_path
    if source_path.resolve() != ready_path.resolve():
        return "manifest executable universe is not bound to the current READY pointer"
    if not ready_path.is_file():
        return "current Top50 READY pointer is missing"

    actual_sha = "sha256:" + file_sha256(ready_path)
    if actual_sha != expected_sha:
        return "current Top50 READY pointer changed after the signal"
    try:
        payload = json.loads(ready_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return f"current Top50 READY pointer is unreadable: {exc}"
    if not isinstance(payload, dict) or payload.get("ready") is not True:
        return "current Top50 READY pointer is not a READY payload"
    if str(payload.get("as_of") or "") != expected_as_of:
        return "current Top50 READY pointer as_of does not match the manifest"
    if str(payload.get("fingerprint") or "") != expected_fingerprint:
        return "current Top50 READY pointer fingerprint does not match the manifest"
    if required:
        from atlas20.derivatives.top50_readiness import load_ready_top20

        try:
            ready = load_ready_top20(
                ready_path,
                expected_as_of=datetime.fromisoformat(
                    str(manifest.get("signal_end_date"))
                ).date(),
                expected_fingerprint=expected_fingerprint,
                panel_path=panel_path,
                metadata_path=panel_path.with_name("metadata.csv"),
                symbol_map_path=symbol_map_path,
                require_current_inputs=True,
            )
        except (KeyError, OSError, ValueError, TypeError) as exc:
            return f"current Top50 READY evidence is invalid: {exc}"
        for key, value in {
            "source_sha256": ready.source_sha256,
            "source_fingerprint": ready.source_fingerprint,
            "input_files": dict(ready.input_files),
            "members": [asdict(member) for member in ready.members],
            "skipped": [item.as_dict() for item in ready.skipped],
        }.items():
            if executable.get(key) != value:
                return f"current Top50 READY {key} does not match the manifest"
    return None


def _risk_overlay_quantities(
    active_event: dict[str, Any],
    *,
    capped_quantities: Mapping[str, float],
    symbol_assets: Mapping[str, str],
) -> dict[str, float]:
    """Apply only planned hard-cap reductions to the frozen quantities.

    An exchange snapshot is independent evidence for the subsequent comparison.
    Using it as the new target would validate missing positions and failed fills.
    """

    prior = effective_event_target_quantities(active_event)
    result: dict[str, float] = {}
    for raw_symbol, raw_qty in prior.items():
        symbol = str(raw_symbol).upper()
        asset = symbol_assets.get(symbol)
        if not asset:
            raise ValueError(f"risk overlay cannot map symbol {symbol}")
        qty = float(raw_qty)
        capped = float(capped_quantities.get(asset, qty))
        if not isfinite(capped) or capped < 0:
            raise ValueError(f"risk overlay has an invalid quantity for {symbol}")
        result[symbol] = min(qty, capped)
    return result


def _record_dust_adjustments(event: dict[str, Any], fills: list[OrderFill]) -> None:
    """Record only fully settled, bounded exceptions to the original event size."""
    for fill in fills:
        if not fill.dust_adjustment or fill.status != "filled":
            continue
        symbol = fill.symbol.upper()
        candidate = {**event.get("dust_adjustments", {}), symbol: fill.dust_adjustment}
        try:
            effective_event_target_quantities({**event, "dust_adjustments": candidate})
        except ValueError:
            # A cash-limited order can be much smaller than the event anchor.
            # Leave that event incomplete until its actual target is reached.
            continue
        event["dust_adjustments"] = candidate


def _event_completion_issues(
    active_event: dict[str, Any],
    *,
    positions: list[dict[str, Any]],
    symbol_assets: Mapping[str, str],
    specs_by_symbol: Mapping[str, ContractSpec],
) -> list[str]:
    """Check the live book against the event's frozen quantity invariant."""

    from scripts.audit_live_track import _event_quantity_issues  # noqa: PLC0415

    try:
        target_quantities = effective_event_target_quantities(active_event)
    except ValueError as exc:
        return [str(exc)]
    target_weights = active_event.get("target_weights")
    prices = active_event.get("prices")
    stopped = active_event.get("stopped_symbols")
    if not isinstance(target_weights, dict) or not isinstance(target_quantities, dict):
        return ["active target event lacks frozen quantities or directions"]
    if target_weights and not target_quantities:
        return ["active target event lacks frozen quantities or directions"]
    return _event_quantity_issues(
        target_quantities=target_quantities,
        target_weights=target_weights,
        symbol_assets=symbol_assets,
        positions=positions,
        specs_by_symbol=specs_by_symbol,
        event_prices=prices if isinstance(prices, dict) else {},
        stopped_symbols=stopped if isinstance(stopped, dict) else {},
        risk_cap_scaled=active_event.get("risk_overlay") is not None,
    )


def _position_application_failures(
    failures: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Failures that can leave an event's position book incomplete.

    Isolated-margin adjustments are account maintenance rather than a change
    in the signed target book; they can retry on later daily runs without
    authorizing a stale target rebalance.
    """

    return [
        dict(failure)
        for failure in failures
        if str(failure.get("action") or "").upper() != "MARGIN"
    ]


def _active_event_record(
    plan: Any,
    targets: dict[str, float],
    specs_by_asset: dict[str, Any],
    prices_by_asset: dict[str, float],
    *,
    track_spec: str,
    signal_date: pd.Timestamp,
    target_identity: str,
    execution_hint: pd.Timestamp,
    applied_at: str,
    failures: list[dict[str, Any]],
    previous: dict[str, Any] | None = None,
    fills: list[OrderFill] | None = None,
) -> dict[str, Any]:
    """Freeze the plan's intended quantities before applying execution receipts."""

    return _updated_active_event(
        track_spec=track_spec,
        signal_date=signal_date,
        target_identity=target_identity,
        target_weights=targets,
        target_quantities=_event_target_quantities(
            plan, targets, specs_by_asset, prices_by_asset
        ),
        prices=prices_by_asset,
        execution_hint=execution_hint,
        applied_at=applied_at,
        previous=previous,
        report=ExecutionReport(
            signal_date=str(pd.Timestamp(signal_date).date()),
            equity_before=float(getattr(plan, "equity", 0.0)),
            failures=failures,
            fills=fills or [],
        ),
    )


def _updated_active_event(
    *,
    track_spec: str,
    signal_date: pd.Timestamp | str,
    target_identity: str,
    target_weights: Mapping[str, float],
    target_quantities: Mapping[str, float],
    prices: Mapping[str, float],
    applied_at: str,
    report: ExecutionReport,
    previous: dict[str, Any] | None = None,
    execution_hint: pd.Timestamp | None = None,
) -> dict[str, Any]:
    """Bind a report's settled dust receipts to the event's frozen targets."""

    position_failures = _position_application_failures(report.failures)
    same_event = (
        isinstance(previous, dict)
        and str(previous.get("signal_date") or "")
        == str(pd.Timestamp(signal_date).date())
        and str(previous.get("targets_sha256") or "") == str(target_identity)
    )
    event_applied_at = (
        str(previous.get("applied_at") or applied_at)
        if same_event and previous is not None and previous.get("applied_at")
        else applied_at
    )
    stopped_symbols = (
        dict(previous.get("stopped_symbols") or {})
        if same_event
        and previous is not None
        and isinstance(previous.get("stopped_symbols"), dict)
        else {}
    )
    event = {
        "track_spec": str(track_spec),
        "signal_date": str(pd.Timestamp(signal_date).date()),
        "targets_sha256": str(target_identity),
        "execution_hint": pd.Timestamp(
            execution_hint if execution_hint is not None else applied_at
        ).isoformat(),
        "applied_at": event_applied_at,
        "equity_at_execution": float(report.equity_before),
        "target_weights": {
            str(asset): float(weight) for asset, weight in target_weights.items()
        },
        "prices": {str(asset): float(price) for asset, price in prices.items()},
        "target_quantities": dict(target_quantities),
        "position_status": "ok" if not position_failures else "partial",
        "position_failures": position_failures,
        "stopped_symbols": stopped_symbols,
    }
    _record_dust_adjustments(event, report.fills)
    return event


def _event_target_quantities(
    plan: Any,
    targets: dict[str, float],
    specs_by_asset: dict[str, Any],
    prices_by_asset: dict[str, float],
) -> dict[str, float]:
    """Freeze an event's target size in coin quantity, not today's USD weight.

    The research engine rebalances only when the target event changes.  Its
    position quantities then drift with price.  Comparing a live account to
    ``target_weight * today's equity`` would silently demand a daily rebalance
    the strategy never performs.  This event-time quantity becomes the stable
    audit anchor until the next target event.
    """

    quantities: dict[str, float] = {}
    desired_targets = getattr(plan, "desired_target_notional", None) or {}
    signed_targets = getattr(plan, "signed_target_notional", {}) or {}
    for asset, weight in targets.items():
        if abs(float(weight)) <= 1e-15:
            continue
        spec = specs_by_asset.get(asset)
        price = float(prices_by_asset.get(asset, 0.0))
        if spec is None or not isfinite(price) or price <= 0.0:
            continue
        notional = abs(float(desired_targets.get(asset, 0.0)))
        if notional <= 0.0:
            notional = abs(float(signed_targets.get(asset, 0.0)))
        if notional <= 0.0:
            notional = abs(float(weight)) * float(getattr(plan, "equity", 0.0))
        if notional <= 0.0:
            continue
        quantities[str(spec.symbol).upper()] = notional / price
    return quantities


def _profile_argument_issues(
    args: argparse.Namespace, *, profile: Any | None = None
) -> list[str]:
    """Reject CLI values that drift from the selected frozen live profile."""

    if profile is None:
        try:
            profile = live_track_profile(str(args.spec))
        except ValueError as exc:
            return [str(exc)]
    expected_config = dict(profile.frozen_config)
    expected_top_level = dict(profile.manifest_top_level)
    issues: list[str] = []
    if str(args.spec) != profile.spec:
        issues.append(f"live --spec={args.spec!r}, expected {profile.spec!r}")
    expected_args: dict[str, float] = {
        "leverage": profile.venue_leverage,
        "max_margin_utilization": profile.max_margin_utilization,
        "max_gross_multiple": float(expected_config["max_total_gross"]),
        "long_buffer": float(expected_config["long_buffer"]),
        "cost_bps": float(expected_top_level["cost_bps"]),
        "catchup_hours": DEFAULT_CATCHUP_HOURS,
        "max_quote_age_seconds": LIVE_MAX_QUOTE_AGE_SECONDS,
        "equity_floor": LIVE_EQUITY_FLOOR_USDT,
        "min_rebalance_usdt": LIVE_MIN_REBALANCE_USDT,
        "max_mark_staleness_hours": LIVE_MAX_MARK_STALENESS_HOURS,
    }
    if expected_config.get("short_buffer") is not None:
        expected_args["short_buffer"] = float(expected_config["short_buffer"])
    else:
        raw_short_buf = getattr(args, "short_buffer", None)
        if raw_short_buf is not None:
            try:
                short_buf_val = float(raw_short_buf)
            except (TypeError, ValueError):
                issues.append(
                    f"live short_buffer={raw_short_buf!r}, expected non-negative number"
                )
            else:
                if not isfinite(short_buf_val) or short_buf_val < 0.0:
                    issues.append(f"live short_buffer={short_buf_val!r}, expected >= 0")
    expected_stop_pct = expected_config.get("short_stop_loss_pct")
    if expected_stop_pct is not None:
        expected_args["short_stop_loss_pct"] = float(expected_stop_pct)
    else:
        raw_stop_pct = getattr(args, "short_stop_loss_pct", None)
        if raw_stop_pct is not None:
            issues.append(f"live short_stop_loss_pct={raw_stop_pct!r}, expected None")
    for name, expected_value in expected_args.items():
        raw_actual = getattr(args, name, None)
        if raw_actual is None:
            issues.append(
                f"live {name}={raw_actual!r}, expected {float(expected_value):g}"
            )
            continue
        try:
            actual_value = float(raw_actual)
        except (TypeError, ValueError):
            issues.append(
                f"live {name}={raw_actual!r}, expected {float(expected_value):g}"
            )
            continue
        if (
            not isfinite(actual_value)
            or abs(actual_value - float(expected_value)) > 1e-9
        ):
            issues.append(
                f"live {name}={actual_value:g}, expected {float(expected_value):g}"
            )
    raw_collar = getattr(args, "ioc_collar_bps", None)
    if raw_collar is not None:
        try:
            collar_val = float(raw_collar)
        except (TypeError, ValueError):
            issues.append(
                f"live ioc_collar_bps={raw_collar!r}, expected non-negative number"
            )
        else:
            if not isfinite(collar_val) or collar_val < 0.0:
                issues.append(f"live ioc_collar_bps={collar_val!r}, expected >= 0")
    raw_exec_mode = getattr(args, "execution_mode", "auto")
    if str(raw_exec_mode or "auto") not in {"auto", "ioc_collar", "maker_first"}:
        issues.append(
            f"live execution_mode={raw_exec_mode!r}, expected auto|ioc_collar|maker_first"
        )
    for float_attr in (
        "maker_chase_seconds",
        "maker_poll_seconds",
        "maker_adverse_drift_bps",
    ):
        raw_val = getattr(args, float_attr, None)
        if raw_val is None:
            continue
        try:
            num_val = float(raw_val)
        except (TypeError, ValueError):
            issues.append(
                f"live {float_attr}={raw_val!r}, expected non-negative number"
            )
        else:
            if not isfinite(num_val) or num_val < 0.0:
                issues.append(f"live {float_attr}={num_val!r}, expected >= 0")
    raw_reprices = getattr(args, "maker_max_reprices", None)
    if raw_reprices is not None:
        try:
            rep_val = int(raw_reprices)
        except (TypeError, ValueError):
            issues.append(
                f"live maker_max_reprices={raw_reprices!r}, expected non-negative integer"
            )
        else:
            if rep_val < 0:
                issues.append(f"live maker_max_reprices={rep_val!r}, expected >= 0")
    return issues


def _manifest_spec_issues(
    manifest: dict[str, Any], args: argparse.Namespace
) -> list[str]:
    """Check that the manifest and live CLI describe the same frozen book."""

    try:
        profile = live_track_profile(str(args.spec))
    except ValueError as exc:
        return [str(exc)]
    expected_config = dict(profile.frozen_config)
    expected_top_level = dict(profile.manifest_top_level)
    issues = _profile_argument_issues(args, profile=profile)
    issues.extend(
        manifest_spec_issues(
            manifest,
            expected_spec=profile.spec,
            expected_frozen_config=expected_config,
            expected_top_level=expected_top_level,
        )
    )
    return issues


def _stamp_assets(
    rows: list[dict[str, Any]], symbols_by_asset: Mapping[str, str]
) -> list[dict[str, Any]]:
    """Add the model's asset id to each venue position row."""

    by_symbol = symbol_to_asset_index(symbols_by_asset)
    stamped: list[dict[str, Any]] = []
    for row in rows:
        record = dict(row)
        symbol = str(record.get("symbol") or "").upper()
        record["asset"] = by_symbol.get(symbol, symbol.replace("USDT", "")).lower()
        stamped.append(record)
    return stamped


def _completed_close_symbol(fill: Any) -> str:
    """Return the symbol only when a close order actually finished filling."""

    record = fill if isinstance(fill, dict) else vars(fill)
    if not is_close_action(record.get("action")):
        return ""
    if str(record.get("status") or "").lower() != "filled":
        return ""
    raw_qty = record.get("filled_size", record.get("qty"))
    raw_requested = record.get("requested_size", raw_qty)
    if (
        raw_qty is None
        or raw_requested is None
        or isinstance(raw_qty, bool)
        or isinstance(raw_requested, bool)
    ):
        return ""
    try:
        qty = float(raw_qty)
        requested = float(raw_requested)
    except (TypeError, ValueError, OverflowError):
        return ""
    if not (
        isfinite(qty)
        and isfinite(requested)
        and qty > 0
        and requested > 0
        and qty + 1e-12 >= requested
    ):
        return ""
    return str(record.get("symbol") or "").upper()


def _resets_funding_baseline(fill: Any) -> bool:
    # A recovered maker child or a manual order can fill completely while the
    # original leg remains open. Only position history can prove that reset.
    row = fill if isinstance(fill, dict) else vars(fill)
    return (
        row.get("action") != "EXTERNAL_CLOSE"
        and row.get("reason") != "prior_execution_receipt"
    )


def _close_history_starts(
    fills: list[Any], start: pd.Timestamp
) -> dict[str, pd.Timestamp]:
    """A late-reported close extends the lookback for its own symbol only."""

    starts: dict[str, pd.Timestamp] = {}
    for fill in fills:
        symbol = _completed_close_symbol(fill)
        if not symbol:
            continue
        raw = (
            fill.get("triggered_at")
            if isinstance(fill, dict)
            else getattr(fill, "triggered_at", "")
        )
        if not raw:
            continue
        triggered = pd.to_datetime(raw, utc=True, errors="coerce")
        if pd.notna(triggered) and triggered <= start:
            starts[symbol] = min(
                starts.get(symbol, start), triggered - pd.Timedelta(seconds=1)
            )
    return starts


def _closed_funding_from_history(
    history: list[dict[str, Any]],
    *,
    previous: dict[str, Any] | None,
    current_positions: list[dict[str, Any]],
    fills: list[Any],
    previous_run_at: datetime | str,
    run_at: datetime | str,
) -> tuple[dict[str, float], list[str]]:
    """Match closed cycles to their final cumulative funding.

    The current-position payload only covers legs that still exist.  When a
    cycle disappears (or flips side), its final ``totalFunding`` is available
    from position history.  Only cycles whose close falls in the daily window
    are attributed here.
    """

    if previous is None:
        return {}, []
    try:
        prior_positions = json.loads(previous.get("positions") or "[]")
    except (TypeError, json.JSONDecodeError):
        prior_positions = []
    if not isinstance(prior_positions, list):
        return {}, ["资金费归因不完整：上一行 positions 不是数组"]

    current_by_symbol: dict[str, str] = {}
    for row in current_positions:
        symbol = str(row.get("symbol") or "").upper()
        if not symbol:
            continue
        pos_side = str(row.get("posSide") or "").lower()
        raw_total = row.get("total")
        try:
            total = float(raw_total) if raw_total is not None else 0.0
        except (TypeError, ValueError):
            total = 0.0
        if abs(total) <= 1e-12:
            continue
        current_by_symbol[symbol] = (
            "short"
            if pos_side == "short" or (pos_side in {"", "net"} and total < 0)
            else "long"
        )

    previous_by_symbol: dict[str, dict[str, Any]] = {}
    for row in prior_positions:
        if not isinstance(row, dict):
            continue
        symbol = str(row.get("symbol") or "").upper()
        if not symbol:
            continue
        previous_by_symbol[symbol] = row
    candidates: set[str] = set()
    for symbol, row in previous_by_symbol.items():
        prior_side = str(row.get("side") or "").lower()
        if symbol not in current_by_symbol or current_by_symbol[symbol] != prior_side:
            candidates.add(symbol)
    candidates.update(
        symbol for fill in fills if (symbol := _completed_close_symbol(fill))
    )
    if not candidates:
        return {}, []

    start = pd.Timestamp(previous_run_at)
    end = pd.Timestamp(run_at)
    if start.tzinfo is None:
        start = start.tz_localize("UTC")
    else:
        start = start.tz_convert("UTC")
    if end.tzinfo is None:
        end = end.tz_localize("UTC")
    else:
        end = end.tz_convert("UTC")
    end_bound = end + pd.Timedelta(seconds=5)

    starts = _close_history_starts(fills, start)
    baselines_used: set[str] = set()
    funding: dict[str, float] = {}
    matched: set[str] = set()
    notes: list[str] = []
    seen_positions: set[tuple[str, str]] = set()
    for row in history:
        symbol = str(row.get("symbol") or "").upper()
        if symbol not in candidates:
            continue
        position_id = str(row.get("positionId") or "")
        identity = position_id or "|".join(
            str(row.get(key) or "")
            for key in (
                "symbol",
                "posSide",
                "createdTime",
                "updatedTime",
                "totalFunding",
            )
        )
        try:
            raw_updated = row.get("updatedTime")
            updated_ms = int(raw_updated) if raw_updated is not None else -1
            if raw_updated is None:
                raise ValueError("missing updatedTime")
        except (TypeError, ValueError):
            updated = pd.NaT
        else:
            updated = pd.to_datetime(updated_ms, unit="ms", utc=True, errors="coerce")
        lower = starts.get(symbol, start)
        if pd.isna(updated) or not (lower < updated <= end_bound):
            continue
        if (symbol, identity) in seen_positions:
            continue
        seen_positions.add((symbol, identity))
        try:
            raw_tf = row.get("totalFunding")
            amount = float(raw_tf) if raw_tf is not None else float("nan")
        except (TypeError, ValueError):
            amount = float("nan")
        if not isfinite(amount):
            notes.append(f"资金费归因不完整：{symbol} 平仓历史 totalFunding 非法")
            continue
        prior = previous_by_symbol.get(symbol)
        carries_previous_cycle = False
        prior_funding: float | None = None
        if prior is not None:
            prior_side = str(prior.get("side") or "").lower()
            row_side = str(row.get("posSide") or "").lower()
            try:
                raw_created = row.get("createdTime")
                created_ms = int(raw_created) if raw_created is not None else -1
            except (TypeError, ValueError):
                created_ms = -1
            try:
                raw_cand = prior.get("funding_cumulative")
                candidate_funding = (
                    float(raw_cand) if raw_cand is not None else float("nan")
                )
            except (TypeError, ValueError):
                candidate_funding = float("nan")
            if isfinite(candidate_funding):
                prior_funding = candidate_funding
            carries_previous_cycle = (
                prior_side == row_side
                and created_ms >= 0
                and created_ms <= int(lower.timestamp() * 1000)
                and symbol not in baselines_used
            )
        contribution = amount
        if carries_previous_cycle:
            baselines_used.add(symbol)
            if prior_funding is None:
                notes.append(
                    f"资金费归因不完整：{symbol} 跨日周期缺少上次累计基线，已按完整累计值计入"
                )
            else:
                contribution = amount - prior_funding
        funding[symbol] = funding.get(symbol, 0.0) + contribution
        matched.add(symbol)

    for symbol in sorted(candidates - matched):
        notes.append(f"资金费归因不完整：{symbol} 当日平仓周期未在持仓历史中匹配到")
    return funding, notes


def _restore_journal_stops(
    event: dict[str, Any], journal: pd.DataFrame, venue: str,
) -> dict[str, Any]:
    """Replay stop markers without booking already committed executions again."""
    signal = event.get("signal_date")
    if not signal or journal.empty:
        return event
    fills = []
    for row in journal.loc[journal["signal_date"] == signal].itertuples():
        for trade in _decoded_trade_rows(row.trades, field="trades"):
            if trade.get("venue", venue) != venue or trade.get("side") != "buy":
                continue
            action = trade.get("action")
            triggered_close = (
                is_close_action(action) and trade.get("strategy_order_id")
                and trade.get("triggered_at") and trade.get("stop_loss")
            )
            if not triggered_close and not (
                trade.get("reason") == "venue_strategy_stop" and action in {"CLOSE", "REDUCE"}
            ):
                continue
            qty = float(trade.get("qty", trade.get("filled_size", 0)))
            if qty > 0:
                fills.append(SimpleNamespace(**dict(trade, reason="venue_strategy_stop", filled_size=qty)))
    # A daily row can contain trades from an earlier event. Apply the same
    # trigger-time boundary as a newly applied event when replaying history.
    return _record_stopped_fills(event, fills) if fills else event


def _record_stopped_fills(
    active_event: dict[str, Any],
    fills: list[Any],
    *,
    include_before_application: bool = False,
) -> dict[str, Any]:
    """Attach confirmed stop closures to the event whose target leg stopped."""

    record = dict(active_event)
    stopped = record.get("stopped_symbols")
    stopped_map = dict(stopped) if isinstance(stopped, dict) else {}
    applied_at: pd.Timestamp | None = None
    if record.get("applied_at"):
        try:
            applied_at = pd.Timestamp(record["applied_at"])
            if applied_at.tzinfo is None:
                applied_at = applied_at.tz_localize("UTC")
            else:
                applied_at = applied_at.tz_convert("UTC")
        except (TypeError, ValueError):
            applied_at = None
    for fill in fills:
        if str(getattr(fill, "reason", "")) != "venue_strategy_stop":
            continue
        symbol = str(getattr(fill, "symbol", "") or "").upper()
        if not symbol:
            continue
        if applied_at is not None:
            try:
                triggered_at = pd.Timestamp(getattr(fill, "triggered_at", ""))
                if triggered_at.tzinfo is None:
                    triggered_at = triggered_at.tz_localize("UTC")
                else:
                    triggered_at = triggered_at.tz_convert("UTC")
            except (TypeError, ValueError):
                triggered_at = None
            if (
                triggered_at is not None
                and triggered_at < applied_at
                and not include_before_application
            ):
                continue
        stopped_map[symbol] = {
            "order_id": str(getattr(fill, "order_id", "") or ""),
            "strategy_order_id": str(getattr(fill, "strategy_order_id", "") or ""),
            "triggered_at": str(getattr(fill, "triggered_at", "") or ""),
            "quantity": float(getattr(fill, "filled_size", 0.0)),
            "requested_quantity": float(getattr(fill, "requested_size", 0.0) or 0.0),
            "stop_loss": float(getattr(fill, "stop_loss", 0.0) or 0.0),
            "stop_trigger_by": str(getattr(fill, "stop_trigger_by", "") or ""),
            "stop_order_type": str(getattr(fill, "stop_order_type", "") or ""),
        }
    record["stopped_symbols"] = stopped_map
    return record


def _external_order_fills(
    order_rows: list[dict[str, Any]],
    *,
    known_order_ids: set[Any],
    matched_order_ids: set[Any],
    known_client_oids: set[Any] | None = None,
    venue: str = "bitget",
    submissions: Mapping[tuple[str, str], dict[str, Any]] | None = None,
    prior_long_attempts: Mapping[str, int] | None = None,
    symbol_assets: Mapping[str, str],
    errors: list[dict[str, Any]] | None = None,
) -> list[OrderFill]:
    """Reconcile manual trades and delayed receipts of committed attempts.

    The executor handles its own in-flight namespace. Only previous attempts
    whose client IDs match this account, track, symbol and intent belong here.
    """

    assets_by_symbol = {
        str(symbol).upper(): str(asset).lower()
        for symbol, asset in symbol_assets.items()
    }
    fills: list[OrderFill] = []
    seen_orders = known_order_ids | matched_order_ids
    seen_clients = set(known_client_oids or ())
    for row in order_rows:
        order_id = str(row.get("orderId") or "").strip()
        client_oid = str(row.get("clientOid") or "").strip()
        symbol = str(row.get("symbol") or "").upper()
        intent = (submissions or {}).get((symbol, client_oid))
        if intent:
            client_oid = intent["logical_oid"]
        key = order_key(venue, symbol, order_id)
        client_key = order_key(venue, symbol, client_oid)
        prefix = client_oid[:23]
        retries = (prior_long_attempts or {}).get(prefix) if not intent else None
        if not intent and client_oid.startswith(("a20", "atlas20")) and retries is None:
            continue
        asset = assets_by_symbol.get(symbol) or (intent or {}).get("asset")
        if asset is None and retries is None:
            continue
        status = str(row.get("orderStatus") or row.get("status") or "").strip().lower()
        canceled = status.replace("_", "") in {"canceled", "cancelled", "partiallyfilledcanceled", "partiallyfilledcancelled"}
        if status != "filled" and not canceled:
            continue
        if canceled and not isinstance(row.get("cumExecQty"), bool):
            # A canceled child can carry an empty price and precision-formatted zero.
            with suppress(InvalidOperation):
                executed = Decimal(str(row.get("cumExecQty")))
                if executed.is_finite() and executed.is_zero():
                    continue
        if not order_id or key in seen_orders or order_id in seen_orders:
            if not order_id:
                if errors is not None:
                    errors.append(
                        {
                            "symbol": symbol,
                            "action": "VERIFY",
                            "side": str(row.get("side") or "-"),
                            "size": str(row.get("qty") or "-"),
                            "error": "filled external order has no orderId",
                        }
                    )
            continue
        if client_oid and (client_key in seen_clients or client_oid in seen_clients):
            if errors is not None:
                errors.append(
                    {
                        "symbol": symbol,
                        "action": "VERIFY",
                        "side": str(row.get("side") or "-"),
                        "size": str(row.get("qty") or "-"),
                        "error": "external fill clientOid conflicts with another recorded orderId",
                    }
                )
            continue
        side = str(row.get("side") or "").lower()
        prior_action = ""
        if intent:
            reported = str(row.get("posSide") or "").lower()
            if side != intent["side"] or reported not in {"", "net", intent["position_side"]}:
                raise ValueError("pending execution direction conflicts with venue receipt")
            if _recorded_amount(row.get("cumExecQty"), order_id, "cumExecQty") > float(intent["qty"]) + 1e-12:
                raise ValueError("pending execution exceeds submitted quantity")
            prior_action = intent["action"]
        if retries is not None:
            try:
                reported_side = str(row.get("posSide") or "").lower()
                if asset is None or reported_side not in {"", "net", "long", "short"}:
                    raise ValueError("unmapped instrument or unexpected position side")
                if any(
                    row.get(k) in (None, "") or isinstance(row.get(k), bool)
                    for k in ("qty", "cumExecQty", "avgPrice")
                ):
                    raise ValueError("missing or invalid execution quantity or price")
                if (
                    reported_side != "short"
                    and side == "buy"
                    and str(row.get("reduceOnly") or "").lower() in {"yes", "true", "1"}
                ):
                    raise ValueError("long buy marked reduce-only")
                prior_action = recover_long_order_action(
                    client_oid,
                    prefix=prefix,
                    symbol=symbol,
                    side=side,
                    max_reprices=retries,
                    pos_side="short" if reported_side == "short" else "long",
                )
            except ValueError as exc:
                if errors is not None:
                    errors.append(
                        {
                            "symbol": symbol or "*",
                            "action": "VERIFY",
                            "side": side or "-",
                            "size": str(row.get("qty") or "-"),
                            "error": f"invalid prior order: {exc}",
                        }
                    )
                continue
        assert asset is not None
        try:
            raw_qty = row.get("cumExecQty")
            if any(
                isinstance(row.get(field), bool)
                for field in ("qty", "cumExecQty", "avgPrice")
            ):
                raise ValueError("invalid execution quantity or price")
            if canceled and raw_qty in (None, ""):
                raise ValueError("missing cumulative fill quantity for canceled order")
            filled_size = float(
                row.get("qty", 0.0) if raw_qty in (None, "") else raw_qty
            )
            if canceled and filled_size == 0.0:
                continue
            requested_size = float(
                filled_size if row.get("qty") in (None, "") else row["qty"]
            )
            if not isfinite(requested_size) or requested_size < filled_size - 1e-12:
                raise ValueError("requested quantity does not cover the fill")
            avg_price = float(
                row["avgPrice"] if row.get("avgPrice") not in (None, "") else 0.0
            )
        except (TypeError, ValueError, OverflowError) as exc:
            if errors is not None:
                errors.append(
                    {
                        "symbol": symbol,
                        "action": "VERIFY",
                        "side": str(row.get("side") or "-"),
                        "size": str(row.get("qty") or "-"),
                        "error": f"filled external order has invalid quantity/price: {exc}",
                    }
                )
            continue
        if not (isfinite(filled_size) and isfinite(avg_price)):
            if errors is not None:
                errors.append(
                    {
                        "symbol": symbol,
                        "action": "VERIFY",
                        "side": str(row.get("side") or "-"),
                        "size": str(row.get("qty") or "-"),
                        "error": "filled external order has non-finite quantity/price",
                    }
                )
            continue
        if filled_size <= 1e-12 or avg_price <= 0.0:
            if errors is not None:
                errors.append(
                    {
                        "symbol": symbol,
                        "action": "VERIFY",
                        "side": str(row.get("side") or "-"),
                        "size": str(row.get("qty") or "-"),
                        "error": "filled external order has non-positive quantity/price",
                    }
                )
            continue
        if side not in {"buy", "sell"}:
            if errors is not None:
                errors.append(
                    {
                        "symbol": symbol,
                        "action": "VERIFY",
                        "side": side or "-",
                        "size": f"{filled_size:.12g}",
                        "error": "filled external order has an invalid side",
                    }
                )
            continue
        reduce_only = str(row.get("reduceOnly") or "").lower() in {"yes", "true", "1"}
        pos_side = str(row.get("posSide") or "").lower()
        if intent:
            pos_side = intent["position_side"]
            reduce_only = intent["reduce_only"]
        cutover_close = (
            prior_action == "CLOSE" and pos_side == "short" and side == "buy"
        )
        if (
            prior_long_attempts is not None
            and not cutover_close
            and (pos_side not in {"", "net", "long"} or (side == "buy" and reduce_only))
        ):
            if errors is not None:
                errors.append(
                    {
                        "symbol": symbol,
                        "action": "VERIFY",
                        "side": side,
                        "size": f"{filled_size:.12g}",
                        "error": "external order direction conflicts with long-only account",
                    }
                )
            continue
        if prior_long_attempts is not None:
            position_side = "short" if cutover_close else "long"
        elif pos_side in {"long", "short"}:
            position_side = pos_side
        elif reduce_only:
            position_side = "short" if side == "buy" else "long"
        else:
            position_side = "long" if side == "buy" else "short"
        closes_position = (
            reduce_only
            or (side == "buy" and position_side == "short")
            or (side == "sell" and position_side == "long")
        )
        try:
            fee, fee_coin = _execution_fee({**row, "cumExecQty": filled_size})
            if native_order_fees(row) and errors is not None:
                errors.append({"symbol": symbol, "action": "VERIFY", "side": side, "size": str(filled_size),
                               "error": "execution contains unvalued native fees"})
        except ValueError as exc:
            fee, fee_coin = 0.0, ""
            if errors is not None:
                errors.append(
                    {
                        "symbol": symbol,
                        "action": "VERIFY",
                        "side": side,
                        "size": f"{filled_size:.12g}",
                        "error": f"external fill fee could not be reconciled: {exc}",
                    }
                )
            # Do not let an invented zero fee suppress a corrected receipt.
            if prior_long_attempts is not None and not native_order_fees(row):
                continue
        notional_raw = row.get("cumExecValue")
        try:
            notional = float(notional_raw) if notional_raw not in (None, "") else 0.0
        except (TypeError, ValueError):
            notional = 0.0
        if not isfinite(notional) or notional <= 0.0:
            notional = filled_size * avg_price
        updated_raw = row.get("updatedTime") or row.get("createdTime")
        try:
            updated_ms = int(updated_raw) if updated_raw is not None else 0
        except (TypeError, ValueError):
            updated_ms = 0
        triggered_at = (
            pd.to_datetime(updated_ms, unit="ms", utc=True).isoformat()
            if updated_ms > 0
            else ""
        )
        seen_orders.add(key)
        if client_oid:
            seen_clients.add(client_key)
        fills.append(
            OrderFill(
                asset=asset,
                symbol=symbol,
                action=prior_action
                or ("EXTERNAL_CLOSE" if closes_position else "EXTERNAL_OPEN"),
                side=side,
                stop_loss=float(row["stopLoss"]) if intent and row.get("stopLoss") else None,
                requested_stop_loss=(intent or {}).get("expected_stop"),
                stop_trigger_by=str(row.get("slTriggerBy") or ""),
                stop_order_type=str(row.get("slOrderType") or ""),
                requested_size=requested_size,
                filled_size=filled_size,
                avg_price=avg_price,
                notional=notional,
                fee=fee,
                fee_coin=fee_coin,
                unvalued_fees=native_order_fees(row),
                order_id=order_id,
                status="partially_filled"
                if filled_size < requested_size - 1e-12
                else "filled",
                position_side=position_side,
                client_oid=client_oid,
                reason="prior_execution_receipt"
                if prior_action
                else "external_venue_order",
                triggered_at=triggered_at,
            )
        )
    return fills


def _recorded_amount(value: Any, order_id: str, field: str) -> float:
    try:
        qty = float(value)
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValueError(f"invalid {field} for recorded order {order_id}") from exc
    if isinstance(value, bool) or not isfinite(qty) or qty < 0:
        raise ValueError(f"invalid {field} for recorded order {order_id}")
    return qty


def _observed_quantity(
    trade: dict[str, Any],
    receipt: dict[str, Any],
    matches: list[dict[str, Any]],
) -> float:
    """Both aliases must identify one unambiguous cumulative venue receipt."""
    oid = str(receipt.get("order_id") or "")
    client = str(receipt.get("client_oid") or "")
    row = matches[0]
    for key, old in (
        ("orderId", oid),
        ("clientOid", client),
        ("symbol", trade.get("symbol")),
        ("side", trade.get("side")),
        ("posSide", trade.get("position_side")),
    ):
        new = str(row.get(key) or "")
        if key in {"symbol", "side", "posSide"}:
            old, new = str(old or "").upper(), new.upper()
        if key == "posSide" and "NET" in {old, new}:
            continue
        if old and new and old != new:
            raise ValueError(f"conflicting {key} for recorded order {oid or client}")
    observed = _recorded_amount(row.get("cumExecQty"), oid or client, "cumExecQty")
    fields = (
        "orderId",
        "clientOid",
        "symbol",
        "side",
        "posSide",
        "qty",
        "avgPrice",
        "cumExecValue",
        "orderStatus",
        "feeDetail",
        "reduceOnly",
    )
    for other in matches[1:]:
        if other is not row and (
            any(row.get(k) != other.get(k) for k in fields)
            or _recorded_amount(other.get("cumExecQty"), oid or client, "cumExecQty")
            != observed
        ):
            raise ValueError(f"conflicting history for recorded order {oid or client}")
    return observed


def _recorded_long_orders(
    journal: pd.DataFrame,
    history: list[dict[str, Any]],
    day: str,
    *, venue: str | None = None,
    prior_days: dict[OrderKey, list[dict[str, Any]]] | None = None,
) -> tuple[set[Any], set[Any]]:
    """Release changed receipts, preserving earlier UTC days as the fill baseline."""
    # Overlapping pages can repeat a fill. Reject conflicting evidence for
    # a recorded identity, independent of which page was received first.
    by_id: dict[OrderKey, list[dict[str, Any]]] = {}
    by_client: dict[OrderKey, list[dict[str, Any]]] = {}
    for row in history:
        for field, index in (("orderId", by_id), ("clientOid", by_client)):
            if row.get(field):
                identity = order_key(venue or "", str(row.get("symbol") or ""), row[field])
                index.setdefault(identity, []).append(row)

    recorded: list[dict[str, Any]] = []
    settled: set[OrderKey] = set()
    changed: list[dict[str, Any]] = []
    for record in journal.to_dict("records"):
        same_day = str(record.get("date")) == day
        for trade in _decoded_trade_rows(record.get("trades"), field="trades"):
            children = trade.get("child_fills", [])
            if not trade.get("symbol"):
                # Migrate an old bare ID only when every matching alias is
                # attributable to one symbol. Never mask a Binance collision.
                ids, aliases = known_order_identities(trade)
                candidates = {k[1] for index, keys in ((by_id, ids), (by_client, aliases))
                              for k in index if k[-1] in keys}
                if not candidates:
                    continue  # This legacy alias is absent from the queried window.
                if len(candidates) != 1:
                    raise ValueError("ambiguous legacy order identity requires migration")
                trade["symbol"] = candidates.pop()
            if not isinstance(children, list) or any(
                not isinstance(c, dict) for c in children
            ):
                raise ValueError("invalid journal child_fills")
            if not children and trade.get("child_order_ids"):
                # Legacy identity-only records have no comparable child quantities.
                if trade.get("qty", trade.get("filled_size")) is not None:
                    raise ValueError("missing child fills for recorded maker order")
                recorded.append(trade)
                continue
            for receipt in children or [trade]:
                oid = str(receipt.get("order_id") or "")
                client = str(receipt.get("client_oid") or "")
                matches = (by_id.get(trade_key(trade, oid, venue or ""), [])
                           + by_client.get(trade_key(trade, client, venue or ""), []))
                if not matches and client and any(k[-1] == client for k in by_client):
                    raise ValueError("conflicting symbol for recorded client identity")
                qty = receipt.get("qty", receipt.get("filled_size"))
                if not matches or (qty is None and not children):
                    continue
                observed = _observed_quantity(trade, receipt, matches)
                identity = trade_key(trade, oid, venue or "")
                previous = _recorded_amount(receipt.get("cumulative_qty", qty), oid or client, "journal quantity")
                if isclose(
                    observed, previous, rel_tol=0.0, abs_tol=1e-9 if children else 1e-12
                ):
                    settled.add(identity)
                    continue
                if (prior_days is not None and oid and str(record.get("date")) < day
                        and observed > previous > 0):
                    prior_days.setdefault(identity, []).append(receipt)
                    changed.append({**receipt, "symbol": trade["symbol"]})
                    continue
                if children and same_day:
                    changed.append({**receipt, "symbol": trade["symbol"]})
                    continue
                if not children and observed > previous and (same_day or previous == 0):
                    # A later journal date may already contain this first fill.
                    break
                raise ValueError(
                    f"conflicting cumulative quantity for recorded order {oid or client}: "
                    f"journal={previous} venue={observed}"
                )
            else:
                recorded.append(trade)
    # The parent aliases its last child. Remove changes after collecting both.
    ids, clients = known_order_identities(recorded, venue=venue)
    changed = [r for r in changed if trade_key(r, r.get("order_id"), venue or "") not in settled]
    late_ids, late_clients = known_order_identities(changed, venue=venue)
    return ids - late_ids, clients - late_clients


def _daily_fill_delta(fill: OrderFill, receipts: list[dict[str, Any]]) -> OrderFill:
    """Subtract already booked lots and quote amounts, never cumulative average prices."""
    if not receipts:
        return fill
    prior_qty = fsum(float(r.get("qty", r.get("filled_size"))) for r in receipts)
    prior_value = fsum(float(r["notional"]) if r.get("notional") is not None else
                       float(r["avg_price"]) * float(r.get("qty", r.get("filled_size"))) for r in receipts)
    qty = fill.filled_size - prior_qty
    value = fill.notional - prior_value
    if qty <= 0 or value <= 0 or fill.requested_size < fill.filled_size:
        raise ValueError(f"inconsistent cumulative execution for order {fill.order_id}")
    native = {coin: amount - fsum(r.get("unvalued_fees", {}).get(coin, 0) for r in receipts)
              for coin, amount in fill.unvalued_fees.items()}
    return replace(
        fill, cumulative_qty=fill.filled_size, requested_size=fill.requested_size - prior_qty,
        filled_size=qty, avg_price=value / qty, notional=value,
        fee=fill.fee - fsum(float(r.get("fee") or 0) for r in receipts), unvalued_fees=native,
    )


def _refresh_maker_parents(
    trades: list[dict[str, Any]],
    known_ids: set[Any],
    fills: list[OrderFill],
    errors: list[dict[str, Any]],
    history: list[dict[str, Any]],
    *, venue: str = "bitget",
) -> list[OrderFill]:
    """Replace cumulative children once, before journal and position reconciliation.

    Re-importing the child as a standalone order would double-count it in the
    position check and then discard it when merging the same-day journal.
    """
    if not any(t.get("child_fills") for t in trades):
        return fills
    by_id = {order_key(venue, fill.symbol, fill.order_id): fill for fill in fills}
    # Conflicting copies of recorded orders were rejected during the identity scan.
    rows = {order_key(venue, str(r.get("symbol") or ""), r["orderId"]): r for r in history if r.get("orderId")}
    for trade in trades:
        children = [dict(c) for c in trade.get("child_fills", [])]
        updated = None
        for child in children:
            oid = child["order_id"]
            identity = trade_key(trade, oid, venue)
            if identity in known_ids or oid in known_ids:
                continue
            fill = by_id.pop(identity, None)
            if fill is None or fill.filled_size < float(child["qty"]):
                raise ValueError(
                    f"cannot reconcile changed cumulative quantity for maker child {oid}"
                )
            # A replacement must not fall back to an invented notional or
            # treat a partial execution as a completely filled child.
            row = rows[identity]
            status = str(row.get("orderStatus") or row.get("status") or "").lower()
            if (
                row.get("cumExecValue") not in (None, "")
                and _recorded_amount(row["cumExecValue"], oid, "cumExecValue") <= 0
            ):
                raise ValueError(
                    f"non-positive cumulative notional for maker child {oid}"
                )
            if status == "filled" and fill.is_partial:
                raise ValueError(f"filled maker child {oid} has inconsistent size")
            child.update(
                qty=fill.filled_size,
                avg_price=fill.avg_price,
                notional=fill.notional,
                fee=fill.fee,
                fee_coin=fill.fee_coin,
                status=status,
            )
            check_child_notional(child)
            child.pop("unvalued_fees", None)
            if fill.unvalued_fees:
                child["unvalued_fees"] = fill.unvalued_fees
            updated = fill
        if updated is None:
            continue
        qty = fsum(float(c["qty"]) for c in children)
        if not all(
            trade.get(key)
            for key in ("order_id", "client_oid", "action", "execution_mode")
        ):
            raise ValueError("incomplete parent receipt for late maker fill")
        requested = _recorded_amount(
            trade.get("requested_size"), trade["order_id"], "requested_size"
        )
        if requested <= 0:
            raise ValueError("invalid requested size for late maker fill")
        if qty > requested + 1e-9 or trade.get("dust_adjustment"):
            errors.append(
                {
                    "symbol": updated.symbol,
                    "action": "VERIFY",
                    "side": updated.side,
                    "size": str(qty),
                    "error": "late maker fill exceeds request or invalidates dust settlement",
                }
            )
        native = {coin for c in children for coin in c.get("unvalued_fees", {})}
        by_id[trade_key(trade, trade["order_id"], venue)] = replace(
            updated,
            order_id=trade["order_id"],
            client_oid=trade["client_oid"],
            action=trade["action"],
            execution_mode=trade["execution_mode"],
            requested_size=requested,
            filled_size=qty,
            status="filled"
            if isclose(qty, requested, abs_tol=1e-12, rel_tol=0)
            else "partially_filled",
            avg_price=fsum(float(c["qty"]) * float(c["avg_price"]) for c in children)
            / qty,
            notional=fsum(float(c["notional"]) for c in children),
            fee=fsum(float(c["fee"]) for c in children),
            fee_coin="USDT",
            unvalued_fees={
                coin: fsum(c.get("unvalued_fees", {}).get(coin, 0.0) for c in children)
                for coin in native
            },
            maker_filled_qty=fsum(
                float(c["qty"]) for c in children if c["leg_type"] == "post_only"
            ),
            taker_filled_qty=fsum(
                float(c["qty"]) for c in children if c["leg_type"] != "post_only"
            ),
            child_order_ids=tuple(trade["child_order_ids"]),
            child_client_oids=tuple(trade["child_client_oids"]),
            child_fills=tuple(children),
        )
    return list(by_id.values())


def _complete_history(rows: Any, *, aggregated: bool, kind: str) -> list[dict[str, Any]]:
    """A bounded raw page lacks the completeness guarantee of a paged adapter."""
    complete = getattr(rows, "complete", getattr(rows, "is_complete", None))
    truncated = getattr(rows, "truncated", getattr(rows, "is_truncated", None))
    if not isinstance(rows, list) or complete is False or truncated is True or (
        len(rows) >= 100 and not (aggregated or complete is True or truncated is False)
    ):
        raise ValueError(f"venue {kind} history may be truncated")
    return rows


def _history_range(
    client: Any, start: int, end: int, *, strategy: bool = False
) -> list[dict[str, Any]]:
    aggregated = hasattr(client, "order_history_all")
    if strategy:
        read = client.strategy_order_history
        aggregated = aggregated or getattr(client, "venue", "bitget") == "bitget"
    else:
        read = client.order_history_all if aggregated else client.order_history
    result: list[dict[str, Any]] = []
    while start < end:
        # Several derivatives APIs cap inclusive ranges at seven days.
        through = min(end, start + 7 * 86400_000 - 1)
        # Leave two timestamps for the inclusive tail. Bitget rejects [end, end].
        if through == end - 1:
            through -= 1
        rows = read(start_time_ms=start, end_time_ms=through, limit=100)
        result.extend(_complete_history(rows, aggregated=aggregated, kind="strategy" if strategy else "order"))
        start = through + 1
    return result


def _pending_receipts(
    client: Any, orders: list[dict[str, Any]], state: dict[str, Any],
    submissions: dict[tuple[str, str], dict[str, Any]],
) -> list[dict[str, Any]]:
    """Bind shortened wire IDs and query still-missing submissions by exact alias."""
    seen: set[tuple[str, str]] = set()
    normalized = []
    for row in orders:
        symbol = str(row.get("symbol") or "").upper()
        intent = submissions.get((symbol, str(row.get("clientOid") or "")))
        if intent:
            row = {**row, "clientOid": intent["logical_oid"]}
            seen.add((symbol, intent["logical_oid"]))
        normalized.append(row)
    lookup = getattr(client, "order_info", None)
    for intent in state.get("pending_submissions", []):
        symbol, logical = intent["symbol"], intent["logical_oid"]
        if (symbol, logical) in seen or not callable(lookup):
            continue
        try:
            detail = lookup(client_oid=logical, **_symbol_scope(lookup, symbol))
        except (BitgetAPIError, requests.RequestException, ValueError, TimeoutError):
            continue
        if not isinstance(detail, dict) or not detail.get("orderId"):
            continue
        if (str(detail.get("symbol") or symbol).upper() != symbol
                or detail.get("clientOid") not in (logical, intent["wire_oid"])):
            raise ValueError("pending detail identity mismatch")
        normalized.append({**hydrate_execution_fee(client, detail, symbol=symbol), "symbol": symbol, "clientOid": logical})
    return normalized


def _unresolved_submission_errors(
    state: Mapping[str, Any], resolved: set[tuple[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """Keep the write-ahead record until its outcome can be committed."""
    return [
        {
            "symbol": intent["symbol"], "side": intent["side"], "size": str(intent["qty"]),
            "action": "VERIFY", "pending_oid": intent["logical_oid"],
            "logical_oid": intent["logical_oid"], "wire_oid": intent["wire_oid"],
            "error": "pending submission lacks terminal execution evidence",
        }
        for intent in state.get("pending_submissions", [])
        if (intent["symbol"], intent["logical_oid"]) not in (resolved or set())
    ]


def _recover_venue_stop_fills(
    client: Any,
    *,
    journal: pd.DataFrame,
    state: dict[str, Any],
    symbol_assets: dict[str, str],
    run_at: datetime,
    long_only: bool = False,
    journal_path: Path | None = None,
) -> tuple[list[Any], list[dict[str, Any]]]:
    """Reconcile venue fills, including manual trades on a pure-long account."""

    previous_at: pd.Timestamp | None = None
    raw_previous = state.get("stop_reconciliation_through")
    if raw_previous in (None, ""):
        raw_previous = state.get("last_run_at")
    if raw_previous not in (None, ""):
        previous_at = pd.Timestamp(raw_previous)
    elif not journal.empty:
        latest = latest_row(journal)
        if latest and latest.get("run_at_utc"):
            previous_at = pd.Timestamp(latest["run_at_utc"])
    if previous_at is None:
        previous_at = pd.Timestamp(run_at) - pd.Timedelta(days=1)
    if pd.isna(previous_at):
        raise ValueError("invalid order history checkpoint")
    if previous_at.tzinfo is None:
        previous_at = previous_at.tz_localize("UTC")
    else:
        previous_at = previous_at.tz_convert("UTC")
    current = pd.Timestamp(run_at)
    if current.tzinfo is None:
        current = current.tz_localize("UTC")
    else:
        current = current.tz_convert("UTC")
    if previous_at > current:
        raise ValueError("execution state last_run_at is later than the current run")
    # Re-scan a full day and rely on journal order ids for deduplication.  A
    # venue history row can arrive late; a one-hour overlap can permanently
    # miss it once the high-water mark has advanced.  Never reach back before
    # a track's bootstrap baseline into a previous track's stop/order history.
    scan_start = previous_at - pd.Timedelta(hours=24)
    raw_bootstrapped = state.get("track_bootstrapped_at")
    if raw_bootstrapped not in (None, ""):
        bootstrapped_at = pd.Timestamp(raw_bootstrapped)
        if bootstrapped_at.tzinfo is None:
            bootstrapped_at = bootstrapped_at.tz_localize("UTC")
        else:
            bootstrapped_at = bootstrapped_at.tz_convert("UTC")
        if scan_start < bootstrapped_at:
            scan_start = bootstrapped_at
    venue = getattr(client, "venue", "bitget")
    venue = venue if isinstance(venue, str) else "bitget"
    submissions = _submission_index(state, venue)
    for intent in state.get("pending_submissions", []):
        when = pd.Timestamp(intent["run_at"])
        scan_start = min(scan_start, when - pd.Timedelta(minutes=5))
    start_ms = int(scan_start.timestamp() * 1000)
    end_ms = int((current + pd.Timedelta(minutes=5)).timestamp() * 1000)

    # Only books with a short exposure need the separate TPSL history endpoint.
    # The active-order preflight is independent and still applies to all books.
    need_strategy_history = not long_only or bool(latest_short_quantities(journal))
    if venue in {"bybit", "okx"}:
        _restore_stop_intents(client, state, venue)
    order_rows = _history_range(client, start_ms, end_ms)
    order_rows = [hydrate_execution_fee(client, row) for row in order_rows]
    order_rows = _pending_receipts(client, order_rows, state, submissions)
    # Standalone adapters can place a missing trigger during a detail lookup.
    # Rebind only after history/detail recovery to keep this pass read-only.
    if venue in {"binance", "gate"}:
        _restore_stop_intents(client, state, venue)
    _recover_stop_links(client, state, submissions, order_rows, venue)
    prior_days: dict[OrderKey, list[dict[str, Any]]] = {}
    known_order_ids, known_client_oids = _recorded_long_orders(
        journal, order_rows, current.strftime("%Y-%m-%d"), venue=venue, prior_days=prior_days,
    )
    fee_evidence: dict[OrderKey, dict[str, Any]] = {}
    for row in order_rows:
        identity = order_key(venue, str(row.get("symbol") or ""), row.get("orderId"))
        if identity not in known_order_ids:
            continue
        try:
            fee, coin = _execution_fee(row)
        except ValueError:
            continue
        if (coin == "USDT" and fee) or native_order_fees(row):
            evidence = dict(qty=float(row.get("cumExecQty") or 0), fee=fee,
                            client_oid=row.get("clientOid"), side=row.get("side"),
                            unvalued_fees=native_order_fees(row))
            if fee_evidence.setdefault(identity, evidence) != evidence:
                raise ValueError("conflicting delayed fee evidence")
    correct_execution_fees(journal, venue, fee_evidence, path=journal_path)
    fills: list[Any] = []
    errors: list[dict[str, Any]] = []
    if need_strategy_history:
        if not hasattr(client, "strategy_order_history"):
            raise ValueError("venue cannot verify historical protective stops")
        strategy_rows = _history_range(client, start_ms, end_ms, strategy=True)
        fills, errors = match_venue_stop_fills(
            strategy_rows,
            order_rows,
            short_quantities=latest_short_quantities(journal),
            known_order_ids=known_order_ids,
            venue=venue,
            symbol_assets=symbol_assets,
        )
    fills.extend(
        _external_order_fills(
            order_rows,
            known_order_ids=known_order_ids,
            venue=venue, submissions=submissions,
            known_client_oids=known_client_oids,
            prior_long_attempts=_previous_long_attempts(state) if long_only else None,
            matched_order_ids={order_key(venue, fill.symbol, fill.order_id) for fill in fills},
            symbol_assets=symbol_assets,
            errors=errors,
        )
    )
    if prior_days:
        fills = [_daily_fill_delta(f, prior_days.get(order_key(venue, f.symbol, f.order_id), [])) for f in fills]
    if long_only or fills:
        fills = _refresh_maker_parents(
            _same_day_prior_trades(journal, run_at),
            known_order_ids,
            fills,
            errors,
            order_rows,
            venue=venue,
        )
    if state.get("pending_submissions") and not isinstance(client, DryRunVenueTradingClient):
        # A terminal status by itself cannot settle a missing or malformed fill.
        recorded_ids = known_order_ids | known_order_identities(fills, venue=venue)[0]
        resolved: set[tuple[str, str]] = set()
        for row in order_rows:
            symbol = str(row.get("symbol") or "").upper()
            alias = symbol, str(row.get("clientOid") or "")
            if alias not in submissions or not row.get("orderId"):
                continue
            status = str(row.get("orderStatus") or row.get("status") or "").lower().replace("_", "")
            canceled = status in {
                "canceled", "cancelled", "partiallyfilledcanceled", "partiallyfilledcancelled", "rejected"
            }
            if status != "filled" and not canceled:
                continue
            try:
                qty = _recorded_amount(row.get("cumExecQty"), str(row["orderId"]), "cumExecQty")
                if qty > 0:
                    _execution_fee(row)
                    if order_key(venue, symbol, row["orderId"]) not in recorded_ids:
                        continue
                elif qty != 0 or not canceled:
                    continue
            except ValueError:
                continue
            resolved.add(alias)
        errors.extend(_unresolved_submission_errors(state, resolved))
    if need_strategy_history:
        errors.extend(
            _venue_stop_reconciliation_errors(
                fills,
                expected_stops=protected_short_stops(journal),
                expected_short_qty=latest_short_quantities(journal),
                legacy_preset_stops=protected_short_preset_stops(journal),
            )
        )
    # A recovered reduction ends the position cycle only on a flat readback.
    reductions = [i for i, f in enumerate(fills) if f.action == "REDUCE" and f.reason == "prior_execution_receipt"]
    if reductions and callable(getattr(client, "current_positions", None)):
        positions = client.current_positions()
        if isinstance(positions, list):
            seen_legs: set[tuple[str, str]] = set()
            for i in sorted(reductions, key=lambda j: (fills[j].triggered_at, j), reverse=True):
                fill = fills[i]
                leg = fill.symbol, fill.position_side
                if leg in seen_legs:
                    continue
                seen_legs.add(leg)
                direction = -1 if fill.position_side == "short" else 1
                if not any(str(p.get("symbol") or "").upper() == fill.symbol and
                           direction * _signed_position_qty(p) > 0 for p in positions):
                    fills[i] = replace(fill, action="CLOSE")
    if venue != "bitget":
        fills = [replace(fill, venue=venue) for fill in fills]
    return fills, errors


def _same_day_prior_trades(
    journal: pd.DataFrame,
    run_at: datetime,
) -> list[dict[str, Any]]:
    day = run_at.strftime("%Y-%m-%d")
    if journal.empty:
        return []
    same_day = journal.loc[journal["date"].astype(str) == day]
    if same_day.empty:
        return []
    prior_row = same_day.sort_values("run_at_utc").iloc[-1].to_dict()
    return _decoded_trade_rows(prior_row.get("trades"), field="trades")


def _closed_funding_for_report(
    client: Any,
    *,
    previous: dict[str, Any] | None,
    report: ExecutionReport,
    run_at: datetime,
    prior_trades: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, float], list[str]]:
    """Attribute the final funding of every cycle closed by this report."""

    if previous is None or not previous.get("run_at_utc"):
        return {}, []
    try:
        prior_positions = json.loads(previous.get("positions") or "[]")
    except (TypeError, json.JSONDecodeError):
        prior_positions = []
    current_sides = {
        str(row.get("symbol") or "").upper(): (
            "short"
            if str(row.get("posSide") or "").lower() == "short"
            or (
                str(row.get("posSide") or "").lower() in {"", "net"}
                and float(row.get("total") or 0.0) < 0.0
            )
            else "long"
        )
        for row in report.positions_after
        if str(row.get("symbol") or "") and abs(float(row.get("total") or 0.0)) > 1e-12
    }
    combined_fills: list[Any] = [*(prior_trades or []), *report.fills]
    needs_closed_funding = any(
        isinstance(prior, dict)
        and str(prior.get("symbol") or "")
        and current_sides.get(str(prior.get("symbol") or "").upper())
        != str(prior.get("side") or "").lower()
        for prior in (prior_positions if isinstance(prior_positions, list) else [])
    ) or any(_completed_close_symbol(fill) for fill in combined_fills)
    if not needs_closed_funding:
        return {}, []
    if not hasattr(client, "position_history"):
        return {}, ["closed position funding history unavailable on this venue"]
    try:
        previous_at = pd.to_datetime(previous["run_at_utc"], utc=True)
        starts = _close_history_starts(combined_fills, previous_at)
        earliest = min(starts.values(), default=previous_at)
        start_ms = int((earliest - pd.Timedelta(hours=1)).timestamp() * 1000)
        end_ms = int((pd.Timestamp(run_at) + pd.Timedelta(hours=1)).timestamp() * 1000)
        history = client.position_history(
            start_time_ms=start_ms,
            end_time_ms=end_ms,
        )
        return _closed_funding_from_history(
            history,
            previous=previous,
            current_positions=report.positions_after,
            fills=combined_fills,
            previous_run_at=previous_at,
            run_at=run_at,
        )
    except (BitgetAPIError, ValueError, OSError, requests.RequestException) as exc:
        return {}, [f"资金费归因不完整：读取平仓持仓历史失败（{exc}）"]


def _protect_only_status(
    *,
    previous_status: object,
    failures: list[dict[str, Any]],
) -> str:
    """Protect-only status that cannot hide a failed execution.

    It may preserve an already-successful day, but when the last execution was
    partial this risk-reduction pass must remain partial: otherwise the next
    scheduled retry would see ``last_status=ok`` and never finish the missing
    open legs.
    """

    if failures:
        return "partial"
    return "ok" if str(previous_status or "") == "ok" else "partial"


def _reconcile_only_status(
    *,
    previous_status: object,
    active_event: dict[str, Any],
    stop_errors: list[dict[str, Any]],
) -> str:
    """A read-only reconciliation may preserve but never upgrade run status."""

    if (
        stop_errors
        or str(previous_status or "") != "ok"
        or str(active_event.get("position_status") or "") != "ok"
    ):
        return "partial"
    return "ok"


def _same_day_execution_is_confirmed(
    state: Mapping[str, Any], key: str, run_at: datetime,
) -> bool:
    """Whether a duplicate execution still has a confirmed same-day receipt."""

    if (
        state.get("last_key") != key
        or state.get("last_status") != "ok"
        or state.get("last_run_mode") != "execution"
    ):
        return False
    runs = state.get("runs")
    if not isinstance(runs, list) or not runs or not isinstance(runs[-1], dict):
        return False
    latest = runs[-1]
    if (
        latest.get("key") != key
        or latest.get("mode") != "execution"
        or latest.get("status") != "ok"
        or latest.get("failures", []) != []
    ):
        return False
    event = state.get("active_event")
    parts = key.split("|")
    if (
        not isinstance(event, dict)
        or len(parts) < 2
        or event.get("signal_date") != parts[1]
    ):
        return False
    raw_run_at = (
        latest.get("run_at_utc")
        or latest.get("ran_at")
        or state.get("last_run_at")
    )
    try:
        committed = pd.Timestamp(raw_run_at)
        current = pd.Timestamp(run_at)
    except (TypeError, ValueError):
        return False
    if pd.isna(committed) or pd.isna(current):
        return False
    if committed.tzinfo is None:
        committed = committed.tz_localize("UTC")
    else:
        committed = committed.tz_convert("UTC")
    if current.tzinfo is None:
        current = current.tz_localize("UTC")
    else:
        current = current.tz_convert("UTC")
    return committed.date() == current.date() and committed <= current


def _same_day_execution_snapshot_matches(
    args: argparse.Namespace, report: ExecutionReport,
) -> bool:
    """Require the clean repeat account snapshot to match the execution receipt."""

    paths = [args.json_out]
    latest_path = args.json_out.with_name("latest.json")
    if latest_path not in paths:
        paths.append(latest_path)
    previous: dict[str, Any] | None = None
    for path in paths:
        try:
            document = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
        except (OSError, json.JSONDecodeError):
            document = None
        if (
            isinstance(document, dict)
            and document.get("mode") == "execution"
            and document.get("status") == "ok"
            and isinstance(document.get("report"), dict)
        ):
            previous = document["report"]
            break
    if previous is None or report.equity_after is None:
        return False

    def position_signature(rows: object) -> list[tuple[str, str, float, str]] | None:
        if not isinstance(rows, list):
            return None
        result: list[tuple[str, str, float, str]] = []
        for row in rows:
            if not isinstance(row, dict):
                return None
            try:
                qty = float(row["total"] if "total" in row else row["qty"])
                if not isfinite(qty):
                    return None
                result.append((
                    str(row.get("symbol") or "").upper(),
                    str(row.get("posSide") or row.get("side") or "").lower(),
                    qty,
                    str(row.get("marginMode") or "").lower(),
                ))
            except (KeyError, TypeError, ValueError, OverflowError):
                return None
        return sorted(result)

    positions = position_signature(report.positions_after)
    if positions is None or positions != position_signature(previous.get("positions_after")):
        return False

    try:
        prior_balance = float(previous["balance_after"])
        prior_equity = float(previous["equity_after"])
        prior_available = float(previous["available_after"])
        balance = float(report.balance_after)
        equity = float(report.equity_after)
        available = float(report.available_after)
    except (KeyError, TypeError, ValueError, OverflowError):
        return False
    if not all(isfinite(v) for v in (
        prior_balance, prior_equity, prior_available, balance, equity, available,
    )):
        return False
    if min(prior_equity, equity) <= 0 or min(prior_available, available) < 0:
        return False
    if not isclose(prior_balance, balance, rel_tol=0.0, abs_tol=1e-6):
        return False
    # Only open positions can move equity and available margin through unrealized PnL.
    return bool(positions) or (
        isclose(prior_equity, equity, rel_tol=0.0, abs_tol=1e-8)
        and isclose(prior_available, available, rel_tol=0.0, abs_tol=1e-8)
    )


def _reconcile_live_stops_from_context(
    args: argparse.Namespace,
    *,
    client: Any,
    state: dict[str, Any],
    symbol_assets: Mapping[str, str],
    account_fp: str,
    run_at: datetime,
    paper_account: dict[str, Any] | None = None,
    preserve_execution_evidence: bool = False,
) -> int:
    """Repair journal/state for venue stops without planning any new risk."""

    _require_state_track(state, args.spec)
    binding_issue = account_state_binding_issue(state, account_fp)
    if binding_issue is not None:
        raise SystemExit(binding_issue)
    active_event = state.get("active_event")
    if not isinstance(active_event, dict):
        raise SystemExit(
            "reconcile-only requires an active target event in execution state"
        )
    key = str(state.get("last_key") or "")
    if not key:
        raise SystemExit("reconcile-only requires the last persisted execution key")

    journal = load_journal(args.journal_file)
    venue = getattr(args, "venue", "bitget")
    active_event = _restore_journal_stops(active_event, journal, venue)
    stop_fills, stop_errors = _recover_venue_stop_fills(
        client,
        journal=journal,
        journal_path=args.journal_file,
        state=state,
        symbol_assets=dict(symbol_assets),
        long_only=live_track_profile(args.spec).long_only,
        run_at=run_at,
    )
    raw_positions = client.current_positions()
    sig_before = _positions_funding_signature(raw_positions)
    assets = client.account_assets()
    if sig_before:
        try:
            check_positions = client.current_positions()
        except (BitgetAPIError, ValueError, requests.RequestException):
            check_positions = raw_positions
        if _positions_funding_signature(check_positions) != sig_before:
            assets = client.account_assets()
            raw_positions = client.current_positions()
    positions = _stamp_assets(
        raw_positions,
        {asset: symbol for symbol, asset in symbol_assets.items()},
    )
    usdt = next(
        (
            row
            for row in assets.get("assets") or []
            if isinstance(row, dict) and str(row.get("coin") or "").upper() == "USDT"
        ),
        {},
    )
    equity_value = assets.get("usdtEquity", assets.get("accountEquity"))
    raw_avail = usdt.get("available")
    raw_bal = usdt.get("balance")
    if equity_value is None or raw_avail is None or raw_bal is None:
        raise ValueError("reconcile-only account snapshot has invalid equity/margin")
    try:
        equity = float(equity_value)
        available = float(raw_avail)
        balance = float(raw_bal)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            "reconcile-only account snapshot has invalid equity/margin"
        ) from exc
    if not all(isfinite(value) for value in (equity, available, balance)):
        raise ValueError("reconcile-only account snapshot is not finite")

    report = ExecutionReport(
        signal_date=str(active_event.get("signal_date") or ""),
        equity_before=equity,
        equity_after=equity,
        available_after=available,
        balance_after=balance,
        fills=list(stop_fills),
        failures=list(stop_errors),
        positions_after=positions,
        traded=bool(stop_fills),
    )
    report.margin_mode = next(
        (
            str(row.get("marginMode") or "")
            for row in positions
            if row.get("marginMode")
        ),
        "",
    )
    shorts = [p for p in positions if _signed_position_qty(p) < 0]
    retained_stops: dict[str, float] = {}
    if shorts:
        identities = _strategy_identities(journal, state, venue)
        confirmed = protected_short_stops(journal)
        expected = {**confirmed, **identities["pending_short_stops"]}
        ownership = _StrategyOwnership(
            identities["known_strategy_ids"], identities["known_strategy_client_ids"],
            legacy_attached=set(expected) if venue == "bitget" else set(),
            parent_links=identities["known_stop_parent_links"],
            require_liquidation=not isinstance(client, DryRunVenueTradingClient),
        )
        try:
            active = client.unfilled_strategy_orders(category=UTA_CATEGORY)
            if not isinstance(active, list):
                raise ValueError("invalid active stop response")
            if venue == "bybit" and callable(getattr(client, "hold_mode", None)):
                ownership.hedging = client.hold_mode() == "hedge_mode"
            ownership.capture(client, set(expected))
            query_error = ""
        except (BitgetAPIError, ValueError, OSError, RuntimeError, AttributeError) as exc:
            active, query_error = [], f"could not verify active stops: {exc}"
            # A failed read supplies no cancellation evidence. Retain only
            # previously confirmed intent for the same, untouched short leg.
            previous_qty = latest_short_quantities(journal)
            touched = {fill.symbol.upper() for fill in stop_fills}
            for short in shorts:
                sym = str(short["symbol"]).upper()
                if (sym in confirmed and sym not in touched
                        and isclose(abs(_signed_position_qty(short)), abs(previous_qty.get(sym, 0)),
                                    rel_tol=0.0, abs_tol=1e-12)):
                    retained_stops[sym] = confirmed[sym]
        for position in shorts:
            symbol = str(position["symbol"]).upper()
            issue = query_error or short_stop_symbol_issue(
                position, active, expected_stop=expected.get(symbol), ownership=ownership, legacy=venue == "bitget",
            )
            if issue or symbol not in expected:
                problem = {"symbol": symbol, "action": "VERIFY", "side": "short", "size": str(position["total"]),
                           "error": issue or "missing confirmed stop intent"}
                stop_errors.append(problem)
                report.failures.append(problem)
                continue
            report.normalized_short_stops.update(_venue_readback_short_stops(
                active, [position], ownership=ownership, expected_stops=expected, legacy=venue == "bitget",
            ))
            if venue != "bitget":
                report.strategy_receipts.extend(
                    {"venue": venue, "symbol": symbol, "order_kind": "strategy", "order_id": str(r["orderId"]),
                     "client_oid": str(r.get("clientOid") or "")}
                    for r in active if str(r.get("symbol") or "").upper() == symbol and r.get("orderId")
                    and _short_stop_values(r, legacy=False) is not None and ownership.owns(r)
                )
    reconciled_event = _record_stopped_fills(
        dict(active_event),
        stop_fills,
        include_before_application=True,
    )
    stop_high_water = run_at.isoformat() if not stop_errors else None

    previous = previous_row(journal, run_at.strftime("%Y-%m-%d"))
    prev_equity = (
        float(previous["equity"])
        if previous is not None and previous.get("equity") is not None
        else None
    )
    capital_flow = _capital_flow_for_run(
        journal,
        args.capital_flows_file,
        run_at=run_at,
    )
    same_day_prior = _same_day_prior_trades(journal, run_at)
    post_reconcile_at = max(run_at, datetime.now(timezone.utc))
    closed_funding, funding_notes = _closed_funding_for_report(
        client,
        previous=previous,
        report=report,
        run_at=post_reconcile_at,
        prior_trades=same_day_prior,
    )
    notes = [
        "只读成交对账，本次没有生成交易计划或下单",
        *funding_notes,
    ]
    entry = _journal_entry(
        report,
        signal_date=str(active_event.get("signal_date") or ""),
        run_at=run_at,
        prev_equity=prev_equity,
        capital_flow=capital_flow,
        warnings=notes,
        previous=previous,
        closed_position_funding=closed_funding,
        prior_trades=same_day_prior,
    )
    for position in entry.positions:
        symbol = position["symbol"]
        if position["side"] == "short" and symbol in retained_stops:
            position.update(stop_verified=None, last_confirmed_stop_loss=retained_stops[symbol])
    status = _reconcile_only_status(
        previous_status=state.get("last_status"),
        active_event=active_event,
        stop_errors=stop_errors,
    )
    if (
        preserve_execution_evidence
        and not stop_fills
        and not stop_errors
        and status == "ok"
        and _same_day_execution_snapshot_matches(args, report)
    ):
        if not args.reconcile_only:
            try:
                latest_doc = json.loads(args.json_out.with_name("latest.json").read_text(encoding="utf-8"))
                if isinstance(latest_doc, dict):
                    publish_capital_handoff(
                        handoff_path=args.json_out.with_name("capital_handoff.json"),
                        track=os.environ.get("ATLAS20_TRACK_PROFILE", "").strip() or None,
                        spec=args.spec,
                        as_of_utc=run_at.isoformat(),
                        state_file=args.state_file,
                        targets_file=args.targets_file,
                        manifest_file=args.manifest_file,
                        panel_path=args.panel,
                        prepared_receipt_path=args.prepared_receipt,
                        active_latest_doc=latest_doc,
                    )
            except (Exception, SystemExit) as exc:
                print(
                    f"warning: clean repeat handoff publication failed: {str(exc) or type(exc).__name__}",
                    file=sys.stderr,
                )
        print(f"reconcile-only: no new fills through {run_at.isoformat()}")
        return 0
    message = format_execution_report(
        report,
        signal_date=str(active_event.get("signal_date") or ""),
        spec=args.spec,
        execution_hint=str(active_event.get("execution_hint") or ""),
        targets=None,
        planned_orders=[],
        warnings=notes,
        prev_equity=prev_equity,
        capital_flow=capital_flow,
        run_at=run_at,
        target_rebalance_enabled=False,
    )
    message = _venue_message(args, message)

    def notify_reconcile() -> None:
        token = os.environ.get("ATLAS20_TELEGRAM_BOT_TOKEN")
        if not token:
            raise SystemExit("ATLAS20_TELEGRAM_BOT_TOKEN is not set")
        chat_ids = _chat_ids(os.environ.get("ATLAS20_TELEGRAM_CHAT_ID"))
        if not chat_ids:
            raise SystemExit("ATLAS20_TELEGRAM_CHAT_ID is not set")
        api_base = os.environ.get(
            "ATLAS20_TELEGRAM_API_BASE", "https://api.telegram.org"
        )
        for chat_id in chat_ids:
            send_telegram_message(
                message, token=token, chat_id=chat_id, api_base=api_base
            )

    _persist_execution_artifacts(
        json_out=args.json_out,
        payload={
            **_venue_fields(args),
            "spec": args.spec,
            "mode": "reconcile_only",
            "signal_date": str(active_event.get("signal_date") or ""),
            "report": report.as_dict(),
            "status": status,
        },
        journal_file=args.journal_file,
        entry=entry,
        state_file=args.state_file,
        key=key,
        status=status,
        report=report,
        account_fp=account_fp,
        active_event=reconciled_event,
        stop_reconciliation_through=stop_high_water,
        mode="reconcile_only",
        paper_account=paper_account,
        notify=(
            notify_reconcile if args.notify and (stop_fills or stop_errors) else None
        ),
        targets_file=args.targets_file,
        manifest_file=args.manifest_file,
        panel_file=args.panel,
        prepared_receipt=args.prepared_receipt,
    )
    if stop_fills or stop_errors:
        print(message)
    else:
        print(f"reconcile-only: no new fills through {run_at.isoformat()}")
    return 1 if status != "ok" else 0


def _venue_stop_reconciliation_errors(
    fills: list[Any],
    *,
    expected_stops: dict[str, float],
    expected_short_qty: dict[str, float],
    legacy_preset_stops: Mapping[str, float] | None = None,
) -> list[dict[str, Any]]:
    """Require every imported stop close to belong to the open journal cycle."""

    errors: list[dict[str, Any]] = []
    for fill in fills:
        if str(getattr(fill, "reason", "")) != "venue_strategy_stop":
            continue
        symbol = str(getattr(fill, "symbol", "") or "").upper()
        size = float(getattr(fill, "filled_size", 0.0))
        expected_qty = float(expected_short_qty.get(symbol, 0.0))
        expected_stop = float(expected_stops.get(symbol, 0.0))
        if expected_qty <= 0.0 or expected_stop <= 0.0:
            errors.append(
                {
                    "symbol": symbol or "*",
                    "action": "VERIFY",
                    "side": "buy",
                    "size": f"{size:.12g}",
                    "error": (
                        "venue strategy stop has no open journal short cycle "
                        "with a confirmed stop"
                    ),
                }
            )
            continue
        if abs(size - expected_qty) > 4 * ulp(expected_qty):
            errors.append(
                {
                    "symbol": symbol,
                    "action": "VERIFY",
                    "side": "buy",
                    "size": f"{size:.12g}",
                    "error": (
                        "venue strategy stop quantity differs from the open journal "
                        f"short ({size:.8g} vs {expected_qty:.8g})"
                    ),
                }
            )
        fill_stop = float(getattr(fill, "stop_loss", 0.0) or 0.0)
        requested_stop = float(getattr(fill, "requested_stop_loss", 0.0) or 0.0)
        tolerance = max(1e-9, abs(expected_stop) * 1e-8)
        stop_matches_expected = (
            fill_stop > 0.0
            and requested_stop > 0.0
            and abs(fill_stop - expected_stop) <= tolerance
            and abs(requested_stop - expected_stop) <= tolerance
        )
        legacy_preset = float((legacy_preset_stops or {}).get(symbol, 0.0) or 0.0)
        stop_matches_legacy_preset = False
        if legacy_preset > 0.0 and abs(legacy_preset - expected_stop) <= max(
            1e-9, abs(expected_stop) * 0.005
        ):
            preset_tol = max(1e-9, abs(legacy_preset) * 1e-8)
            stop_matches_legacy_preset = (
                fill_stop > 0.0
                and requested_stop > 0.0
                and abs(fill_stop - legacy_preset) <= preset_tol
                and abs(requested_stop - legacy_preset) <= preset_tol
            )
        if (
            not (stop_matches_expected or stop_matches_legacy_preset)
            or str(getattr(fill, "stop_trigger_by", "")).lower() != "mark"
            or str(getattr(fill, "stop_order_type", "")).lower() != "market"
        ):
            errors.append(
                {
                    "symbol": symbol,
                    "action": "VERIFY",
                    "side": "buy",
                    "size": f"{size:.12g}",
                    "error": (
                        "venue strategy stop contract differs from the journaled "
                        f"stop ({fill_stop:.8g}/{expected_stop:.8g})"
                    ),
                }
            )
    return errors


def _journal_entry(
    report: ExecutionReport,
    *,
    signal_date: str,
    run_at: datetime,
    prev_equity: float | None,
    capital_flow: float,
    warnings: list[str],
    previous: dict[str, Any] | None = None,
    closed_position_funding: dict[str, float] | None = None,
    bootstrap_track: bool = False,
    prior_trades: list[dict[str, Any]] | None = None,
) -> JournalEntry:
    equity = (
        report.equity_after if report.equity_after is not None else report.equity_before
    )
    positions: list[dict[str, Any]] = []
    position_value = 0.0
    unrealised = 0.0
    funding = 0.0
    funding_notes: list[str] = []
    previous_by_symbol: dict[str, dict[str, Any]] = {}
    if previous is not None:
        try:
            parsed_previous = json.loads(previous.get("positions") or "[]")
        except (TypeError, json.JSONDecodeError):
            parsed_previous = []
        if isinstance(parsed_previous, list):
            previous_by_symbol = {
                str(item.get("symbol") or "").upper(): item
                for item in parsed_previous
                if isinstance(item, dict) and item.get("symbol")
            }
    reset_symbols = {
        symbol
        for fill in [*(prior_trades or []), *report.fills]
        if (symbol := _completed_close_symbol(fill)) and _resets_funding_baseline(fill)
    }
    reset_symbols.update(
        str(symbol).upper() for symbol in (closed_position_funding or {})
    )
    for row in report.positions_after:
        raw_pos_total = row.get("total")
        if raw_pos_total is None:
            funding_notes.append(
                f"资金费归因不完整：{row.get('symbol') or '<unknown>'} 的持仓数量非法"
            )
            continue
        try:
            raw_total = float(raw_pos_total)
        except (TypeError, ValueError):
            funding_notes.append(
                f"资金费归因不完整：{row.get('symbol') or '<unknown>'} 的持仓数量非法"
            )
            continue
        size = abs(raw_total)
        if size <= 0.0:
            continue
        reported_side = str(row.get("posSide") or "").lower()
        side = (
            "short"
            if reported_side == "short"
            or (reported_side in {"", "net"} and raw_total < 0.0)
            else "long"
        )
        mark = float(row.get("markPrice") or row.get("avgPrice") or 0.0)
        notional = size * mark
        position_value += notional
        unrealised += float(row.get("unrealisedPnl") or 0.0)
        symbol = str(row.get("symbol") or "").upper()
        funding_cumulative: float | None = None
        raw_funding = row.get("totalFunding")
        if raw_funding not in (None, ""):
            try:
                parsed_funding = float(raw_funding)
            except (TypeError, ValueError):
                parsed_funding = float("nan")
            if isfinite(parsed_funding):
                funding_cumulative = parsed_funding
            else:
                funding_notes.append(f"资金费归因不完整：{symbol} totalFunding 非法")
        else:
            funding_notes.append(f"资金费归因不完整：{symbol} 缺少 totalFunding")

        funding_delta = 0.0
        if funding_cumulative is not None:
            prior = previous_by_symbol.get(symbol)
            same_cycle = (
                prior is not None
                and str(prior.get("side") or "").lower() == side
                and symbol not in reset_symbols
            )
            prior_funding: float | None = None
            if same_cycle and prior is not None:
                raw_prior_fc = prior.get("funding_cumulative")
                try:
                    candidate = (
                        float(raw_prior_fc)
                        if raw_prior_fc is not None
                        else float("nan")
                    )
                except (TypeError, ValueError):
                    candidate = float("nan")
                if isfinite(candidate):
                    prior_funding = candidate
            if bootstrap_track and previous is None:
                # A new track inherits the venue positions, not the previous
                # track's funding history.  Keep the cumulative value as the
                # next-run baseline without counting it in this track's PnL.
                funding_delta = 0.0
            elif same_cycle and prior_funding is not None:
                funding_delta = funding_cumulative - prior_funding
            else:
                funding_delta = funding_cumulative
                if same_cycle:
                    funding_notes.append(
                        f"资金费基线未知：{symbol} 首次记录累计值 {funding_cumulative:+.8f}"
                    )
            funding += funding_delta
        positions.append(
            {
                "asset": str(row.get("asset") or "").lower(),
                "symbol": str(row.get("symbol") or ""),
                "side": side,
                "qty": size,
                "avg_price": float(row.get("avgPrice") or 0.0),
                "mark_price": mark,
                "notional": round(notional, 6),
                "weight": (
                    round((notional if side == "long" else -notional) / equity, 6)
                    if equity > 0
                    else 0.0
                ),
                "unrealised_pnl": round(float(row.get("unrealisedPnl") or 0.0), 6),
                "normalized_stop_loss": report.normalized_short_stops.get(symbol),
                **({"stop_verified": symbol in report.normalized_short_stops} if side == "short" else {}),
                "funding_cumulative": (
                    round(funding_cumulative, 8)
                    if funding_cumulative is not None
                    else None
                ),
            }
        )
    if closed_position_funding:
        for symbol, amount in sorted(closed_position_funding.items()):
            try:
                daily_amount = float(amount)
            except (TypeError, ValueError):
                funding_notes.append(f"资金费归因不完整：{symbol} 平仓资金费非法")
                continue
            if not isfinite(daily_amount):
                funding_notes.append(f"资金费归因不完整：{symbol} 平仓资金费非有限值")
                continue
            funding += daily_amount
    day_pnl = (
        None
        if prev_equity is None
        else round(equity - float(prev_equity) - float(capital_flow), 6)
    )
    capital_base = (
        None if prev_equity is None else float(prev_equity) + float(capital_flow)
    )
    day_return = (
        None
        if not capital_base or capital_base <= 0 or day_pnl is None
        else round(day_pnl / capital_base, 8)
    )
    return JournalEntry(
        date=run_at.strftime("%Y-%m-%d"),
        run_at_utc=run_at.isoformat(),
        signal_date=signal_date,
        equity=round(equity, 6),
        position_value=round(position_value, 6),
        cash=round(report.balance_after, 6),
        day_pnl=day_pnl,
        day_return=day_return,
        fees_today=round(report.fee_total, 8),
        funding_total=round(funding, 8),
        unrealised_pnl=round(unrealised, 6),
        capital_flow=round(float(capital_flow), 6),
        positions=positions,
        trades=[
            {
                "order_id": fill.order_id,
                **({"venue": fill.venue, "order_kind": fill.order_kind} if getattr(fill, "venue", "") else {}),
                "symbol": fill.symbol,
                "side": fill.side,
                "action": fill.action,
                "qty": fill.filled_size,
                **({"cumulative_qty": fill.cumulative_qty} if getattr(fill, "cumulative_qty", None) is not None else {}),
                "requested_size": fill.requested_size,
                "avg_price": fill.avg_price,
                "notional": round(fill.notional, 6),
                "fee": round(fill.fee, 8),
                **(
                    {"unvalued_fees": dict(fill.unvalued_fees)}
                    if fill.unvalued_fees
                    else {}
                ),
                "status": fill.status,
                "stop_loss": fill.stop_loss,
                "requested_stop_loss": fill.requested_stop_loss,
                "position_side": fill.position_side,
                "client_oid": fill.client_oid,
                "stop_trigger_by": fill.stop_trigger_by,
                "stop_order_type": fill.stop_order_type,
                "normalized_stop_loss": fill.normalized_stop_loss,
                "reason": fill.reason,
                **(
                    {"dust_adjustment": fill.dust_adjustment}
                    if fill.dust_adjustment
                    else {}
                ),
                "strategy_order_id": fill.strategy_order_id,
                "triggered_at": fill.triggered_at,
                "execution_mode": fill.execution_mode,
                "maker_filled_qty": fill.maker_filled_qty,
                "taker_filled_qty": fill.taker_filled_qty,
                "child_order_ids": list(fill.child_order_ids),
                "child_client_oids": list(fill.child_client_oids),
                "child_fills": [dict(c) for c in fill.child_fills],
            }
            for fill in report.fills
        ],
        notes=[*report.margin_notes, *warnings, *funding_notes],
        reset_symbols=tuple(sorted(reset_symbols)),
        funding_observed=bool(bootstrap_track or closed_position_funding or positions)
        and not (
            funding_notes
            or any(note.startswith(("资金费归因不完整", "closed position funding history unavailable")) for note in warnings)
        ),
    )


def _write_state(
    path: Path,
    key: str,
    status: str,
    report: ExecutionReport,
    *,
    account_fp: str = "",
    active_event: dict[str, Any] | None = None,
    stop_reconciliation_through: str | None = None,
    track_bootstrapped_at: str | None = None,
    mode: str = "execution",
    telegram_sent_key: str | None = None,
    maker_max_reprices: int = MakerExecutionConfig.max_reprices,
    run_at_utc: str | None = None,
    committed_at_utc: str | None = None,
    paper_account: dict[str, Any] | None = None,
) -> None:
    state = _read_state(path)
    expected_track = key.split("|", 1)[0]
    track_issue = _state_track_issue(state, expected_track)
    if track_issue is not None:
        raise ValueError(track_issue)
    if account_fp:
        state["account_fingerprint"] = account_fp
    state["last_key"] = key
    state["last_status"] = status
    state.pop("handoff_publication_warning", None)
    state["last_run_mode"] = mode
    # A standalone snapshot can supply a single logical timestamp. Live
    # publication provides a separate commit time after the journal write.
    state["last_run_at"] = (
        committed_at_utc or run_at_utc or datetime.now(timezone.utc).isoformat()
    )
    if telegram_sent_key is not None:
        state["telegram_sent_key"] = telegram_sent_key
        state["telegram_sent_at"] = state["last_run_at"]
    if active_event is not None:
        state["active_event"] = active_event
    if stop_reconciliation_through is not None:
        state["stop_reconciliation_through"] = stop_reconciliation_through
    if track_bootstrapped_at is not None:
        state["track_bootstrapped_at"] = track_bootstrapped_at
    runs = state.get("runs")
    if not isinstance(runs, list):
        runs = []
    # Read-only reconciliation does not consume a venue idempotency namespace:
    # no order can have been placed by that mode.  Incrementing it there could
    # hide a fill from an earlier crashed execution whose deterministic prefix
    # must still be recoverable by the next real attempt.
    pending = state.get("pending_submissions", [])
    if mode != "reconcile_only":
        prior_attempts = max(
            [_prior_attempt_count(state, key)]
            + [int(item["attempt"]) for item in pending if item["attempt_key"] == key]
        )
        attempt_counts = state.get("attempt_counts")
        if not isinstance(attempt_counts, dict):
            attempt_counts = {}
        for intent in pending:
            reserved = intent["attempt_key"]
            attempt_counts[reserved] = max(int(attempt_counts.get(reserved, 0)), int(intent["attempt"]) + 1)
        attempt_counts[key] = prior_attempts + 1
        state["attempt_counts"] = attempt_counts
    # Persist the event's frozen quantity anchor with the run so audit_live_track
    # can prove it was never rewritten for an already-applied signal date.  The
    # hash alone cannot detect a rewritten anchor, because a restated book gets a
    # new hash and still looks internally consistent.
    run_target_quantities = (
        dict(active_event.get("target_quantities") or {})
        if isinstance(active_event, dict)
        else {}
    )
    runs.append(
        {
            "key": key,
            "status": status,
            "mode": mode,
            "ran_at": state["last_run_at"],
            **({"run_at_utc": run_at_utc} if run_at_utc is not None else {}),
            "maker_max_reprices": maker_max_reprices,
            "fills": [fill.as_dict() for fill in report.fills],
            **({"strategy_receipts": report.strategy_receipts}
               if getattr(report, "strategy_receipts", None) else {}),
            **({"submissions": state.pop("pending_submissions")} if pending and mode != "reconcile_only" else {}),
            "failures": list(report.failures),
            **(
                {"submitted_client_oids": report.submitted_client_oids}
                if getattr(report, "submitted_client_oids", None)
                else {}
            ),
            "target_quantities": run_target_quantities,
        }
    )
    # Migrate live receipts from pre-upgrade states before pruning their last run.
    held = {str(row.get("symbol") or "").upper() for row in getattr(report, "positions_after", [])
            if _signed_position_qty(row) < 0}
    pinned = state.get("active_stop_ownership")
    if pinned is None:
        pinned = [r for run in runs for r in run.get("strategy_receipts", [])]
    fresh = getattr(report, "strategy_receipts", [])
    refreshed = {r["symbol"] for r in fresh}
    active = {(r["symbol"], r["order_id"]): r for r in pinned if r["symbol"] in held - refreshed}
    active.update({(r["symbol"], r["order_id"]): r for r in fresh if r["symbol"] in held})
    if active or "active_stop_ownership" in state or pinned:
        state["active_stop_ownership"] = list(active.values())
    state["runs"] = runs[-40:]
    if pending and mode != "reconcile_only":
        unresolved = {(e.get("symbol"), e.get("pending_oid")) for e in report.failures if e.get("pending_oid")}
        retained = [r for r in pending if (r["symbol"], r["logical_oid"]) in unresolved]
        if retained:
            state["pending_submissions"] = retained
        if "pending_stop_submissions" in state:
            children = state.pop("pending_stop_submissions")
            runs[-1]["stop_submissions"] = children
            outstanding = [r for r in children if (r["symbol"], r["parent_oid"]) in unresolved]
            if outstanding:
                state["pending_stop_submissions"] = outstanding
    if paper_account is not None:
        state["paper_account"] = paper_account
        state.pop("pending_paper_entry", None)
    atomic_write_text(path, json.dumps(state, indent=2, sort_keys=True))


def _decoded_trade_rows(raw: Any, *, field: str) -> list[dict[str, Any]]:
    if raw is None or (isinstance(raw, float) and pd.isna(raw)):
        return []
    try:
        rows = json.loads(raw or "[]")
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError(f"journal {field} is not valid JSON") from exc
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError(f"journal {field} is not an array of objects")
    return [dict(row) for row in rows]


class _StrategyIdentities(TypedDict):
    known_strategy_ids: set[tuple[str, str]]
    known_strategy_client_ids: set[tuple[str, str]]
    known_order_ids: set[tuple[str, str]]
    known_order_client_ids: set[tuple[str, str]]
    pending_short_stops: dict[str, float]
    known_stop_parent_links: set[tuple[str, str]]


def _strategy_identities(
    journal: pd.DataFrame, state: Mapping[str, Any] | None = None, venue: str = "bitget"
) -> _StrategyIdentities:
    state = state or {}
    recorded = _submission_index(state, venue)
    order_ids: set[tuple[str, str]] = set()
    order_clients: set[tuple[str, str]] = set()
    order_clients.update(recorded)
    pending_stops = {
        r["symbol"]: float(r["expected_stop"]) for r in state.get("pending_submissions", [])
        if r.get("expected_stop") and r["position_side"] == "short" and not r["reduce_only"]
    }
    ids: set[tuple[str, str]] = set()
    clients: set[tuple[str, str]] = set()
    parents: set[tuple[str, str]] = set()
    for parent in state.get("pending_submissions", []):
        if not parent.get("expected_stop"):
            continue
        if venue == "bybit":
            parents.add((parent["symbol"], parent["wire_oid"]))
        elif venue == "okx":
            clients.add((parent["symbol"], _stop_client(venue, parent["symbol"], parent["wire_oid"])))
    for child in state.get("pending_stop_submissions", []):
        symbol = child["symbol"]
        parent = recorded.get((symbol, child["parent_oid"]))
        if child["venue"] != venue or not parent or not parent.get("expected_stop"):
            raise ValueError("unscoped pending stop submission")
        clients.update((symbol, child[k]) for k in ("logical_stop_oid", "wire_stop_oid"))
    for run in [*state.get("runs", []), {"strategy_receipts": state.get("active_stop_ownership", [])}]:
        for receipt in run.get("strategy_receipts", []):
            if receipt.get("venue") != venue or receipt.get("order_kind") != "strategy":
                raise ValueError("strategy receipt scope mismatch")
            ids.add((receipt["symbol"], receipt["order_id"]))
            if receipt.get("client_oid"):
                clients.add((receipt["symbol"], receipt["client_oid"]))
    for raw in journal.get("trades", []):
        for trade in _decoded_trade_rows(raw, field="trades"):
            # Observing an external trade is not a delegation to cancel its orders.
            if str(trade.get("action") or "").startswith("EXTERNAL_"):
                continue
            orders, logicals = known_order_identities(trade, venue=venue)
            order_ids.update((sym, oid) for _, sym, kind, oid in orders if kind == "order")
            order_clients.update((sym, cid) for _, sym, kind, cid in logicals if kind == "order")
            symbol = str(trade.get("symbol") or "").upper()
            if not symbol:
                continue
            if oid := trade.get("strategy_order_id"):
                ids.add((symbol, str(oid)))
            if trade.get("stop_loss") and trade.get("action") in {"OPEN", "INCREASE"}:
                clients.update(
                    (symbol, oid)
                    for oid in known_order_identities(trade)[1]
                    if oid.startswith(("a20", "atlas20"))
                )
    clients.update(alias for alias, intent in recorded.items() if intent.get("expected_stop"))
    return {
        "known_strategy_ids": ids, "known_strategy_client_ids": clients,
        "known_order_ids": order_ids, "known_order_client_ids": order_clients,
        "pending_short_stops": pending_stops, "known_stop_parent_links": parents,
    }


def _decoded_notes(raw: Any) -> list[str]:
    if raw is None or (isinstance(raw, float) and pd.isna(raw)):
        return []
    try:
        notes = json.loads(raw or "[]")
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError("journal notes is not valid JSON") from exc
    if not isinstance(notes, list) or any(not isinstance(note, str) for note in notes):
        raise ValueError("journal notes is not an array of strings")
    return notes


def _capital_flow_for_run(
    journal: pd.DataFrame,
    capital_flows_file: Path,
    *,
    run_at: datetime,
) -> float:
    """Total external flow for a run day, including an earlier same-day retry.

    A retry replaces the day's journal row, so it must not re-add deposits that
    the first row already accounted for.  The first same-day run carries the
    flow since the previous daily row; later runs carry that amount plus only
    the new flow after their predecessor's ``run_at_utc``.
    """

    day = run_at.date().isoformat()
    same_day = (
        journal.loc[journal["date"].astype(str) == day]
        if not journal.empty
        else journal
    )
    carried = 0.0
    after: datetime | str | None = None
    if not same_day.empty:
        prior = same_day.sort_values("run_at_utc").iloc[-1].to_dict()
        carried = float(prior.get("capital_flow") or 0.0)
        after = prior.get("run_at_utc")
    else:
        prior_day = previous_row(journal, day)
        if prior_day is not None:
            after = prior_day.get("run_at_utc")
    return carried + net_capital_flow(
        capital_flows_file,
        after=after,
        through=run_at,
    )


def _merge_trade_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep a maker aggregate in place of any re-imported constituent fills."""

    legacy: dict[tuple[str, str], str] = {}
    for row in rows:
        if not row.get("venue"):
            for field in ("order_id", "client_oid"):
                if row.get(field):
                    original = legacy.setdefault((field, str(row[field])), row.get("symbol", ""))
                    if original != row.get("symbol", ""):
                        raise ValueError("conflicting unscoped legacy trade identities")
    children: dict[tuple[str, OrderKey], dict[str, Any]] = {}
    for row in rows:
        for key in ("order_id", "client_oid"):
            for value in row.get(f"child_{key}s") or []:
                children[(key, trade_key(row, value))] = row
    merged: list[dict[str, Any]] = []
    by_id: dict[tuple[str, OrderKey], int] = {}
    for row in rows:
        identities = [
            (key, trade_key(row, row[key])) for key in ("order_id", "client_oid") if row.get(key)
        ]
        if not (row.get("child_order_ids") or row.get("child_client_oids")):
            parents = [children[k] for k in identities if k in children]
            if parents:
                parent = parents[0]
                if any(children.get(k) is not parent for k in identities) or any(
                    row.get(k) and parent.get(k) and row[k] != parent[k]
                    for k in ("symbol", "side")
                ):
                    raise ValueError(
                        "journal child identities conflict with maker aggregate"
                    )
                pairs = list(
                    zip(
                        parent.get("child_order_ids") or [],
                        parent.get("child_client_oids") or [],
                    )
                )
                if (
                    len(identities) == 2
                    and (row["order_id"], row["client_oid"]) not in pairs
                ):
                    raise ValueError(
                        "journal child identifiers conflict with one another"
                    )
                continue
        earlier = {by_id[k] for k in identities if k in by_id}
        if len(earlier) > 1:
            raise ValueError("journal order and client identities conflict")
        if earlier:
            index = earlier.pop()
            prior = merged[index]
            if any(
                prior.get(k) and row.get(k) and prior[k] != row[k]
                for k in (
                    "order_id",
                    "client_oid",
                    "symbol",
                    "side",
                    "child_order_ids",
                    "child_client_oids",
                )
            ):
                raise ValueError("journal trade identities conflict")
            if float(prior.get("qty") or 0) > float(row.get("qty") or 0):
                continue
            merged[index] = {**prior, **row}
            if (
                row.get("child_fills")
                and row["child_fills"] != prior.get("child_fills")
                and not row.get("dust_adjustment")
            ):
                # Only the original children witnessed the earlier settlement.
                merged[index].pop("dust_adjustment", None)
        else:
            index = len(merged)
            merged.append(row)
        for identity in identities:
            by_id[identity] = index
    return merged


def _merge_same_day_entry(
    previous: dict[str, Any], current: JournalEntry
) -> JournalEntry:
    """Keep every same-day execution while refreshing the end-of-day snapshot."""

    prior_trades = _decoded_trade_rows(previous.get("trades"), field="trades")
    trades = _merge_trade_rows([*prior_trades, *current.trades])
    fees = 0.0
    for trade in trades:
        try:
            fee = float(trade.get("fee") or 0.0)
        except (TypeError, ValueError) as exc:
            raise ValueError("journal trade fee is not numeric") from exc
        if not isfinite(fee):
            raise ValueError("journal trade fee is not finite")
        fees += fee
    funding_total = float(current.funding_total)
    try:
        prior_raw = previous.get("funding_total")
        prior_funding = 0.0 if pd.isna(prior_raw) else float(prior_raw or 0.0)
    except (TypeError, ValueError) as exc:
        raise ValueError("journal funding_total is not numeric") from exc
    if not isfinite(funding_total) or not isfinite(prior_funding):
        raise ValueError("journal funding_total is not finite")
    # A later same-day reconciliation can observe a flat/reopened book and
    # therefore have no current cumulative funding to subtract.  That is not
    # evidence that earlier same-day funding disappeared.
    prior_close_symbols = {
        str(trade.get("symbol") or "").upper()
        for trade in prior_trades
        if _resets_funding_baseline(trade)
        and (
            _completed_close_symbol(trade)
            or (
                is_close_action(trade.get("action"))
                and "status" not in trade
                and "qty" not in trade
            )
        )
    }
    current_open_symbols = {
        str(pos.get("symbol") or "").upper()
        for pos in current.positions
        if isinstance(pos, dict) and str(pos.get("symbol") or "")
    }
    unhandled_resets = (prior_close_symbols & current_open_symbols) - set(
        current.reset_symbols
    )
    prior_observed = str(previous.get("funding_observed", "")).lower() in {"true", "1"}
    carry_funding = not current.funding_observed and abs(funding_total) <= 1e-12 and (
        prior_observed or abs(prior_funding) > 1e-12
    )
    if carry_funding:
        funding_total = prior_funding
    elif unhandled_resets:
        try:
            prior_positions_raw = json.loads(previous.get("positions") or "[]")
        except (TypeError, json.JSONDecodeError):
            prior_positions_raw = []
        prior_pos_map = (
            {
                str(item.get("symbol") or "").upper(): item
                for item in prior_positions_raw
                if isinstance(item, dict) and item.get("symbol")
            }
            if isinstance(prior_positions_raw, list)
            else {}
        )
        incremental_delta = 0.0
        can_adjust_from_prior = bool(prior_pos_map)
        for pos in current.positions:
            sym_u = str(pos.get("symbol") or "").upper()
            cur_fc = pos.get("funding_cumulative")
            prev_item = prior_pos_map.get(sym_u)
            if (
                prev_item is None
                or str(prev_item.get("side") or "").lower()
                != str(pos.get("side") or "").lower()
                or cur_fc is None
                or prev_item.get("funding_cumulative") is None
            ):
                can_adjust_from_prior = False
                break
            incremental_delta += float(cur_fc) - float(prev_item["funding_cumulative"])
        funding_total = (
            prior_funding + incremental_delta
            if can_adjust_from_prior
            else prior_funding
        )

    prior_notes = _decoded_notes(previous.get("notes"))
    # A retry refreshes volatile run facts instead of appending every observed
    # value.  Keeping both old and new capital-flow/freshness notes makes the
    # row look as if cash was deposited twice or the data moved backwards.
    volatile_prefixes = ("外部资金流 ", "数据管线:", "最新信号事件在 ")
    stable_prior = [
        note
        for note in prior_notes
        if not any(note.startswith(prefix) for prefix in volatile_prefixes)
    ]
    notes = list(dict.fromkeys([*stable_prior, *current.notes]))
    return replace(
        current,
        fees_today=round(fees, 8),
        funding_total=round(funding_total, 8),
        funding_observed=bool(carry_funding or current.funding_observed or (
            current.funding_observed is None and funding_total != 0
        )),
        trades=trades,
        notes=notes,
    )


def _mark_telegram_sent(path: Path, key: str) -> None:
    """Stamp successful Telegram delivery without mutating run history/counters."""

    state = _read_state(path)
    if not state:
        return
    now_iso = datetime.now(timezone.utc).isoformat()
    state["telegram_sent_key"] = key
    state["telegram_sent_at"] = now_iso
    state.pop("telegram_last_error", None)
    atomic_write_text(path, json.dumps(state, indent=2, sort_keys=True))


def _persist_execution_artifacts(
    *,
    json_out: Path,
    payload: dict[str, Any],
    journal_file: Path,
    entry: JournalEntry,
    state_file: Path,
    key: str,
    status: str,
    report: ExecutionReport,
    account_fp: str = "",
    active_event: dict[str, Any] | None = None,
    stop_reconciliation_through: str | None = None,
    track_bootstrapped_at: str | None = None,
    mode: str = "execution",
    notify: Callable[[], None] | None = None,
    paper_account: dict[str, Any] | None = None,
    targets_file: Path | None = None,
    manifest_file: Path | None = None,
    panel_file: Path | None = None,
    prepared_receipt: Path | None = None,
    maker_max_reprices: int = MakerExecutionConfig.max_reprices,
) -> None:
    """Persist artifacts before notification so a Telegram error never split-brains state."""

    # Validate the state before writing the journal or latest report.  A corrupt
    # file must not be silently replaced with a fresh state after an execution.
    state = _read_state(state_file)
    if state_file.exists() and not state:
        raise ValueError(f"execution state is empty: {state_file}")
    track_issue = _state_track_issue(state, key.split("|", 1)[0])
    if track_issue is not None:
        raise ValueError(track_issue)
    journal = load_journal(journal_file)
    if (
        not journal.empty
        and pd.Timestamp(entry.run_at_utc)
        < pd.to_datetime(
            journal["run_at_utc"],
            utc=True,
            format="mixed",
        ).max()
    ):
        raise ValueError("journal update would replace a newer snapshot")
    same_day = journal.loc[journal["date"].astype(str) == entry.date]
    if not same_day.empty:
        entry = _merge_same_day_entry(same_day.iloc[-1].to_dict(), entry)
    validate_journal_entry(entry, journal=journal)
    payload = {**payload, "run_at_utc": entry.run_at_utc}
    ensure_dir(json_out.parent)
    atomic_write_text(
        json_out,
        json.dumps(payload, indent=2, sort_keys=True, default=str),
    )
    if paper_account is not None:
        # Durably pair simulated fills with the snapshot before publishing the CSV.
        # If interrupted on either side of upsert, the same dated row is replayable.
        state.setdefault("runs", [])
        state.setdefault("last_key", key)
        state.setdefault("last_status", "pending")
        state.update(paper_account=paper_account, pending_paper_entry=asdict(entry), account_fingerprint=account_fp)
        if active_event is not None and not state.get("active_event") and not state.get("pending_submissions"):
            state["active_event"] = active_event
        ensure_dir(state_file.parent)
        atomic_write_text(state_file, json.dumps(state, sort_keys=True, allow_nan=False))
    upsert_entry(journal_file, entry)
    _write_state(
        state_file,
        key,
        status,
        report,
        account_fp=account_fp,
        active_event=active_event,
        stop_reconciliation_through=stop_reconciliation_through,
        track_bootstrapped_at=track_bootstrapped_at,
        mode=mode,
        telegram_sent_key=None,
        maker_max_reprices=maker_max_reprices,
        run_at_utc=entry.run_at_utc,
        committed_at_utc=datetime.now(timezone.utc).isoformat(),
        paper_account=paper_account,
    )
    if "venue" not in payload:
        try:
            publish_capital_handoff(
                handoff_path=json_out.with_name("capital_handoff.json"),
                track=os.environ.get("ATLAS20_TRACK_PROFILE", "").strip() or None,
                spec=str(payload.get("spec") or key.split("|", 1)[0]),
                as_of_utc=datetime.now(timezone.utc).isoformat(),
                state_file=state_file,
                targets_file=targets_file,
                manifest_file=manifest_file,
                panel_path=panel_file,
                prepared_receipt_path=prepared_receipt,
                active_latest_doc=payload,
            )
        except (Exception, SystemExit) as exc:
            # The exchange result is committed. Publication must not trigger a retry.
            warning = (
                f"capital handoff publication failed: {str(exc) or type(exc).__name__}"
            )
            report.margin_notes.append(warning)
            print(f"warning: {warning}", file=sys.stderr)
            try:
                state_after = _read_state(state_file)
                if state_after.get("last_key") == key:
                    state_after["handoff_publication_warning"] = warning
                    atomic_write_text(
                        state_file, json.dumps(state_after, indent=2, sort_keys=True)
                    )
            except (OSError, ValueError) as write_exc:
                print(
                    f"warning: failed to save publication warning: {write_exc}",
                    file=sys.stderr,
                )
    if notify is not None:
        try:
            notify()
        except (Exception, SystemExit) as exc:
            detail = str(exc) or type(exc).__name__
            print(
                f"warning: Telegram notification failed after state persistence: {detail}",
                file=sys.stderr,
            )
            state_after = _read_state(state_file)
            if state_after:
                state_after["telegram_last_error"] = detail
                atomic_write_text(
                    state_file, json.dumps(state_after, indent=2, sort_keys=True)
                )
            payload_with_error = dict(payload)
            payload_with_error["telegram_error"] = detail
            atomic_write_text(
                json_out,
                json.dumps(payload_with_error, indent=2, sort_keys=True, default=str),
            )
        else:
            _mark_telegram_sent(state_file, key)


# Retain the existing execution entry point for callers of the run-level API.
_persist_run_result = _persist_execution_artifacts


def _acquire_execution_lock(path: Path) -> TextIO | None:
    """Take a non-blocking process lock; the OS releases it on process death."""

    ensure_dir(path.parent)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    handle = os.fdopen(fd, "r+", encoding="utf-8")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or not os.path.samestat(info, path.lstat())
        ):
            raise ValueError(f"unsafe execution lock: {path}")
        handle.truncate(0)
        handle.write(str(os.getpid()))
        handle.flush()
        os.fsync(fd)
    except BlockingIOError:
        handle.close()
        return None
    except BaseException:
        handle.close()
        raise
    return handle


def _acquire_execution_lock_with_wait(
    path: Path,
    *,
    wait_seconds: float,
    poll_seconds: float = 2.0,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
) -> TextIO | None:
    """Acquire the execution lock, optionally retrying briefly before failing closed."""

    handle = _acquire_execution_lock(path)
    if handle is not None or wait_seconds <= 0.0:
        return handle
    deadline = clock_fn() + float(wait_seconds)
    while True:
        remaining = deadline - clock_fn()
        if remaining <= 0.0:
            return None
        sleep_fn(min(float(poll_seconds), remaining))
        handle = _acquire_execution_lock(path)
        if handle is not None:
            return handle


def _release_execution_lock(handle: TextIO) -> None:
    with suppress(OSError):
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    handle.close()


def _protect_only_main(args: argparse.Namespace) -> int:
    """Normalize stops and enforce risk reductions without opening risk."""

    if not args.live:
        raise SystemExit("--protect-only requires --live")
    profile_issues = _profile_argument_issues(args)
    if profile_issues:
        raise SystemExit(
            "protect-only profile parameters do not match the frozen live track: "
            + "; ".join(profile_issues)
        )
    state = _read_state(args.state_file)
    if not state:
        raise SystemExit("protect-only requires an existing execution state")
    _require_state_track(state, args.spec)
    active_event = state.get("active_event")
    if not isinstance(active_event, dict):
        raise SystemExit("protect-only requires an active target event")
    key = str(state.get("last_key") or "")
    if not key:
        raise SystemExit("protect-only requires the last execution key")
    if not args.manifest_file.is_file():
        raise SystemExit(
            f"protect-only requires the frozen manifest at {args.manifest_file}"
        )
    manifest_payload = json.loads(args.manifest_file.read_text(encoding="utf-8"))
    if not isinstance(manifest_payload, dict):
        raise SystemExit(f"manifest {args.manifest_file} is not a JSON object")
    manifest_issues = _manifest_spec_issues(manifest_payload, args)
    if manifest_issues:
        raise SystemExit(
            "protect-only manifest does not match the selected frozen track: "
            + "; ".join(manifest_issues)
        )
    manifest_target_identity = str(manifest_payload.get("targets_sha256") or "")
    active_target_identity = str(active_event.get("targets_sha256") or "")
    if (
        not manifest_target_identity
        or active_target_identity != manifest_target_identity
    ):
        raise SystemExit(
            "protect-only active_event targets_sha256 is not bound to the manifest: "
            f"active_event={active_target_identity!r}, "
            f"manifest={manifest_target_identity!r}"
        )

    symbols_by_asset, market = _venue_market(args)
    relevant_symbols = spec_symbol_universe(symbols_by_asset)
    session = requests.Session()
    specs = (
        market.specs()
        if market is not None
        else specs_from_instruments(fetch_public_instruments(session), relevant_symbols)
    )
    client, account_fp = _trading_account(args, market, state=state)
    binding_issue = account_state_binding_issue(state, account_fp)
    if binding_issue is not None:
        raise SystemExit(binding_issue)
    account = account_state_from_bitget(client, relevant_symbols)
    missing_specs = missing_contract_specs(specs, set(account.positions))
    if missing_specs:
        raise SystemExit(
            "protect-only has no contract spec for " + ", ".join(missing_specs)
        )

    run_at = datetime.now(timezone.utc)
    journal = load_journal(args.journal_file)
    active_event = _restore_journal_stops(active_event, journal, getattr(args, "venue", "bitget"))
    try:
        stop_fills, stop_errors = _recover_venue_stop_fills(
            client,
            journal=journal,
            journal_path=args.journal_file,
            state=state,
            symbol_assets=symbol_to_asset_index(relevant_symbols),
            long_only=live_track_profile(args.spec).long_only
            and all(leg.side == "long" for leg in account.positions.values()),
            run_at=run_at,
        )
    except (BitgetAPIError, ValueError, OSError) as exc:
        stop_fills = []
        stop_errors = [
            {
                "symbol": "*",
                "action": "VERIFY",
                "side": "-",
                "size": "-",
                "error": f"protect-only could not reconcile order history ({exc})",
            }
        ]
        stop_errors.extend(_unresolved_submission_errors(state))
    if stop_fills:
        account = account_state_from_bitget(client, relevant_symbols)

    weights = active_event.get("target_weights")
    weights = dict(weights) if isinstance(weights, dict) else {}
    required_assets = set(account.positions)
    try:
        snapshot = _live_quote_snapshot if market is None else market.snapshot
        _prices, quotes, warnings = snapshot(
            session,
            set(relevant_symbols.values())
            if market is None
            else {p.symbol for p in account.positions.values()},
            # Protect-only never opens risk.  A held leg must still be closable
            # when the public ticker is missing or stale, so use the venue's
            # authoritative mark as the fallback below instead of failing before
            # stop normalization or a risk-reducing exit can run.
            required_symbols=set(),
            max_age_seconds=float(args.max_quote_age_seconds),
            spread_warning_bps=float(args.spread_warning_bps),
            mark_deviation_warning_bps=float(args.mark_deviation_warning_bps),
        )
    except QuoteError as exc:
        _prices, quotes = {}, {}
        warnings = [f"protect-only public ticker unavailable; using venue marks: {exc}"]
    prices_by_asset: dict[str, float] = {}
    for asset in required_assets:
        position = account.positions[asset]
        price, price_warning = _held_position_price(
            position.symbol,
            venue_mark=position.mark_price,
            quotes=quotes,
            max_age_seconds=float(args.max_quote_age_seconds),
        )
        prices_by_asset[asset] = price
        if price_warning is not None:
            warnings.append(price_warning)

    stopped_symbols = (
        dict(active_event.get("stopped_symbols") or {})
        if isinstance(active_event.get("stopped_symbols"), dict)
        else {}
    )
    stop_scope = _record_stopped_fills(
        dict(active_event),
        stop_fills,
        include_before_application=True,
    )
    if isinstance(stop_scope.get("stopped_symbols"), dict):
        stopped_symbols = stop_scope["stopped_symbols"]
    plan_quantities = _signed_event_target_quantities(
        active_event,
        relevant_symbols,
        stopped_symbols,
    )
    plan = build_execution_plan(
        account,
        weights,
        specs,
        prices_by_asset,
        leverage=float(args.leverage),
        long_buffer=float(args.long_buffer),
        short_buffer=(
            float(args.short_buffer) if args.short_buffer is not None else 0.50
        ),
        short_stop_loss_pct=(
            float(args.short_stop_loss_pct)
            if args.short_stop_loss_pct is not None
            else None
        ),
        max_gross_exposure=(
            float(args.max_gross_multiple) * account.equity
            if account.equity > 0.0
            else None
        ),
        max_gross_multiple=(float(args.max_gross_multiple)),
        max_margin_utilization=float(args.max_margin_utilization),
        taker_fee_rate=max(float(args.cost_bps), 0.0) / 10_000.0,
        min_rebalance_usdt=float(args.min_rebalance_usdt),
        rebalance_to_target=False,
        target_quantities=plan_quantities,
        mark_prices={asset: leg.mark_price for asset, leg in account.positions.items()},
    )
    plan, floor_blocked_orders = _apply_equity_floor(
        plan,
        floor_usdt=float(args.equity_floor),
    )
    if any(not order.reduce_only for order in plan.orders):
        raise RuntimeError("protect-only planner produced a non-reducing order")
    if quotes:
        warnings.extend(
            orderbook_warnings(
                quotes,
                [(order.symbol, order.side, order.notional) for order in plan.orders],
            )
        )

    requested = {
        "auto": "isolated",
        "isolated": "isolated",
        "crossed": "crossed",
    }[args.margin_mode]
    hold_mode = client.hold_mode()
    journal_stops = protected_short_stops(journal)
    for fill in stop_fills:
        journal_stops.pop(fill.symbol.upper(), None)
    collar_bps = float(getattr(args, "ioc_collar_bps", 0.0) or 0.0)
    protect_maker_cfg = _maker_config_from_args(args)
    protect_fresh_quotes = _fresh_collar_quotes(
        quotes,
        max_age_seconds=float(args.max_quote_age_seconds),
    )
    report = execute_plan(
        client,
        plan,
        signal_date=str(active_event.get("signal_date") or ""),
        leverage=float(args.leverage),
        margin_mode=requested,
        require_isolated=bool(args.require_isolated),
        long_only=live_track_profile(args.spec).long_only,
        planned_position_quantities={
            leg.symbol.upper(): leg.size if leg.side == "long" else -leg.size
            for leg in account.positions.values()
        },
        max_gross_multiple=(float(args.max_gross_multiple)),
        max_margin_utilization=float(args.max_margin_utilization),
        equity_floor=float(args.equity_floor),
        kill_switch=lambda: _active_kill_switch(args) is not None,
        known_protected_short_stops=journal_stops,
        **_strategy_identities(journal, state, args.venue),
        before_submit=_submission_recorder(
            args.state_file, key=key, account_fp=account_fp, venue=args.venue, run_at=run_at
        ),
        symbol_assets=symbol_to_asset_index(relevant_symbols),
        short_stop_loss_pct=(
            float(args.short_stop_loss_pct)
            if args.short_stop_loss_pct is not None
            else None
        ),
        contract_specs_by_symbol={spec.symbol.upper(): spec for spec in specs.values()},
        quotes_by_symbol=protect_fresh_quotes,
        marketable_limit_collar_bps=collar_bps if collar_bps > 0.0 else None,
        max_quote_age_seconds=float(args.max_quote_age_seconds),
        maker_config=protect_maker_cfg,
        quote_fetcher=market.refresh
        if market
        else lambda sym: fetch_single_execution_quote(session, sym),
        hold_mode=hold_mode,
        client_oid_prefix=_attempt_client_oid_prefix(
            key,
            state,
            account_fp=account_fp,
        ),
    )
    report.fills = [*stop_fills, *report.fills]
    report.failures.extend(stop_errors)
    report.positions_after = _stamp_assets(report.positions_after, relevant_symbols)
    for order in floor_blocked_orders:
        report.failures.append(
            {
                "symbol": order.symbol,
                "action": order.action,
                "side": order.side,
                "size": f"{order.size:.12g}",
                "error": "protect-only blocked a non-reducing order",
            }
        )

    protected_event = _record_stopped_fills(
        dict(active_event),
        stop_fills,
        include_before_application=True,
    )
    _record_dust_adjustments(protected_event, report.fills)
    if plan.risk_cap_quantities and not _position_application_failures(report.failures):
        protected_event["risk_overlay"] = {
            "reason": "risk_cap_scaled",
            "applied_at": run_at.isoformat(),
            "target_quantities": _risk_overlay_quantities(
                protected_event,
                capped_quantities=plan.risk_cap_quantities,
                symbol_assets=symbol_to_asset_index(relevant_symbols),
            ),
        }
    completion_issues = _event_completion_issues(
        protected_event,
        positions=report.positions_after,
        symbol_assets=symbol_to_asset_index(relevant_symbols),
        specs_by_symbol={spec.symbol.upper(): spec for spec in specs.values()},
    )
    for issue in completion_issues:
        report.failures.append(
            {
                "symbol": "*",
                "action": "VERIFY",
                "side": "-",
                "size": "-",
                "error": f"protect-only position completion failed: {issue}",
            }
        )
    position_failures = _position_application_failures(report.failures)
    protected_event["position_status"] = "ok" if not position_failures else "partial"
    protected_event["position_failures"] = position_failures
    # protect-only can reduce risk, but it cannot complete the open legs that a
    # failed execution left missing.  Preserve "partial" for the same key so a
    # later scheduled retry still runs the full executor instead of being
    # suppressed as an already-finished day.
    status = _protect_only_status(
        previous_status=state.get("last_status"),
        failures=report.failures,
    )
    stop_high_water = run_at.isoformat() if not stop_errors else None

    previous = previous_row(journal, run_at.strftime("%Y-%m-%d"))
    prev_equity = (
        float(previous["equity"])
        if previous is not None and previous.get("equity") is not None
        else None
    )
    prev_day_pnl = (
        float(previous["day_pnl"])
        if previous is not None and previous.get("day_pnl") is not None
        else None
    )
    capital_flow = _capital_flow_for_run(
        journal,
        args.capital_flows_file,
        run_at=run_at,
    )
    same_day_prior = _same_day_prior_trades(journal, run_at)
    post_protect_at = max(run_at, datetime.now(timezone.utc))
    closed_funding, funding_notes = _closed_funding_for_report(
        client,
        previous=previous,
        report=report,
        run_at=post_protect_at,
        prior_trades=same_day_prior,
    )
    notes = [
        "protect-only 只允许减仓、平仓和风险维护",
        *plan.warnings,
        *warnings,
        *funding_notes,
    ]
    entry = _journal_entry(
        report,
        signal_date=str(active_event.get("signal_date") or ""),
        run_at=run_at,
        prev_equity=prev_equity,
        capital_flow=capital_flow,
        warnings=notes,
        previous=previous,
        closed_position_funding=closed_funding,
        prior_trades=same_day_prior,
    )
    message = format_execution_report(
        report,
        signal_date=str(active_event.get("signal_date") or ""),
        spec=args.spec,
        execution_hint=str(active_event.get("execution_hint") or ""),
        targets=weights,
        lot_notional={
            asset: float(spec.min_order_qty or spec.quantity_multiplier)
            * prices_by_asset[asset]
            for asset, spec in specs.items()
            if asset in prices_by_asset
        },
        planned_orders=[],
        warnings=notes,
        prev_equity=prev_equity,
        prev_day_pnl=prev_day_pnl,
        capital_flow=capital_flow,
        run_at=run_at,
        target_rebalance_enabled=False,
        target_status_note="保护性维护只降低风险，不开仓",
    )
    message = _venue_message(args, message)

    def notify_protection() -> None:
        token = os.environ.get("ATLAS20_TELEGRAM_BOT_TOKEN")
        if not token:
            raise SystemExit("ATLAS20_TELEGRAM_BOT_TOKEN is not set")
        chat_ids = _chat_ids(os.environ.get("ATLAS20_TELEGRAM_CHAT_ID"))
        if not chat_ids:
            raise SystemExit("ATLAS20_TELEGRAM_CHAT_ID is not set")
        api_base = os.environ.get(
            "ATLAS20_TELEGRAM_API_BASE", "https://api.telegram.org"
        )
        for chat_id in chat_ids:
            send_telegram_message(
                message, token=token, chat_id=chat_id, api_base=api_base
            )

    _persist_run_result(
        json_out=args.json_out,
        payload={
            **_venue_fields(args),
            "spec": args.spec,
            "mode": "protect_only",
            "signal_date": str(active_event.get("signal_date") or ""),
            "plan": plan.as_dict(),
            "report": report.as_dict(),
            "status": status,
        },
        journal_file=args.journal_file,
        entry=entry,
        state_file=args.state_file,
        key=key,
        status=status,
        report=report,
        account_fp=account_fp,
        active_event=protected_event,
        stop_reconciliation_through=stop_high_water,
        mode="protect_only",
        maker_max_reprices=protect_maker_cfg.max_reprices,
        notify=(
            notify_protection
            if args.notify and (report.fills or report.failures)
            else None
        ),
        targets_file=args.targets_file,
        manifest_file=args.manifest_file,
        panel_file=args.panel,
        prepared_receipt=args.prepared_receipt,
    )
    if report.fills or report.failures:
        print(message)
    else:
        print("protect-only: no orders placed during risk maintenance")
    return 1 if report.failures else 0


def _reconcile_only_main(args: argparse.Namespace) -> int:
    """Load the account context for a no-order stop reconciliation."""

    if not args.live:
        raise SystemExit("--reconcile-only requires --live to read the real account")
    state = _read_state(args.state_file)
    if not state:
        raise SystemExit("reconcile-only requires an existing execution state")
    _require_state_track(state, args.spec)
    symbols_by_asset, market = _venue_market(args)
    relevant_symbols = spec_symbol_universe(symbols_by_asset)
    client, account_fp = _trading_account(args, market, state=state)
    binding_issue = account_state_binding_issue(state, account_fp)
    if binding_issue is not None:
        raise SystemExit(binding_issue)
    # Validate that every venue position has a canonical asset mapping before
    # writing a new journal snapshot.  This path never uses a contract spec or
    # plans an order.
    account_state_from_bitget(client, relevant_symbols)
    return _reconcile_live_stops_from_context(
        args,
        client=client,
        state=state,
        symbol_assets=symbol_to_asset_index(relevant_symbols),
        account_fp=account_fp,
        run_at=datetime.now(timezone.utc),
    )


def _active_kill_switch(args: argparse.Namespace) -> Path | None:
    scoped, _ = venue_paths(live_track_profile(args.spec), args)
    canonical = scoped.state_path("execution.KILL")
    if canonical.exists():
        return canonical
    return args.kill_switch if args.kill_switch.exists() else None


def _main(args: argparse.Namespace) -> int:
    apply_orders = args.live or args.paper_sim
    if args.live:
        try:
            selected_spec = configured_live_profile().spec
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        if selected_spec != args.spec:
            raise SystemExit(
                "ATLAS20_TRACK_PROFILE conflicts with the selected live execution spec"
            )
    if args.reconcile_only and args.protect_only:
        raise SystemExit("--reconcile-only and --protect-only are mutually exclusive")
    offline_market_issue = _offline_market_override_issue(args)
    if offline_market_issue is not None:
        raise SystemExit(offline_market_issue)
    if args.reconcile_only:
        return _reconcile_only_main(args)
    if (stop_path := _active_kill_switch(args)) is not None:
        raise SystemExit(
            f"kill switch present at {stop_path}; refusing to trade "
            "(delete the file to resume)"
        )
    if args.protect_only:
        return _protect_only_main(args)
    state = _read_state(args.state_file)
    _require_existing_state_payload(state, args.state_file)
    _require_state_track(state, args.spec)
    if (
        state
        and not args.bootstrap_track
        and not state.get("pending_submissions")
        and not isinstance(state.get("active_event"), dict)
    ):
        raise SystemExit(
            "execution state has no active_event; a historical state cannot be "
            "treated as a delayed target event"
        )

    manifest: dict[str, Any] | None = None
    manifest_sha256: str | None = None
    if args.manifest_file.exists():
        manifest_content = args.manifest_file.read_bytes()
        manifest_sha256 = hashlib.sha256(manifest_content).hexdigest()
        payload = json.loads(manifest_content)
        if not isinstance(payload, dict):
            raise SystemExit(f"manifest {args.manifest_file} is not a JSON object")
        manifest = payload
    if args.live and manifest is None:
        raise SystemExit(
            f"live execution requires the frozen manifest at {args.manifest_file}; "
            "refusing to trade without an evaluated-date and mark-freshness proof"
        )
    if args.live and manifest is not None:
        readiness_issue = _executable_universe_commitment_issue(
            manifest, panel_path=args.panel, symbol_map_path=args.symbol_map
        )
        if readiness_issue is not None:
            raise SystemExit(
                "executable universe changed before live execution: " + readiness_issue
            )
    targets_content: bytes | None = None
    if manifest is not None:
        if args.live and not manifest.get("targets_sha256"):
            raise SystemExit(
                "live execution requires manifest targets_sha256; "
                "rebuild the selected track signal so the target file is content-addressed"
            )
        manifest_issues = _manifest_spec_issues(manifest, args)
        if manifest_issues:
            raise SystemExit(
                "frozen manifest does not match the current live track "
                "specification: " + "; ".join(manifest_issues)
            )
        try:
            targets_content = args.targets_file.read_bytes()
        except OSError as exc:
            raise SystemExit(
                f"targets file {args.targets_file} could not be read: {exc}"
            ) from exc
        targets_hash_issue = manifest_targets_hash_issue(
            manifest,
            args.targets_file,
            content=targets_content,
        )
        if targets_hash_issue is not None:
            raise SystemExit(targets_hash_issue)
    if args.paper_sim and targets_content is None:
        targets_content = args.targets_file.read_bytes()
    header_only_snapshot = (
        targets_content is not None
        and len([line for line in targets_content.splitlines() if line.strip()]) <= 1
    )
    if (
        header_only_snapshot
        and manifest is not None
        and manifest.get("signal_end_date")
    ):
        signal_date, event_execution_hint, book = load_latest_targets(
            args.targets_file,
            content=targets_content,
            fallback_signal_date=manifest.get("signal_end_date"),
        )
    else:
        signal_date, event_execution_hint, book = load_latest_targets(
            args.targets_file,
            content=targets_content,
        )
    target_identity = target_identity_sha256(manifest, targets_content, paper=args.paper_sim)
    active_event = state.get("active_event")
    fresh_target_event = (
        _target_event_is_fresh(signal_date, manifest) if manifest is not None else False
    )
    # A new in-memory book replays the latest event, including an older cash target.
    interrupted_start = bool(state.get("pending_submissions") and not active_event and not state.get("runs"))
    paper_start = args.paper_sim and (not state or interrupted_start)
    resuming_bootstrap = interrupted_start and any(
        row.get("bootstrap") for row in state.get("pending_submissions", [])
    )
    early_plan_mode = _event_plan_mode(
        fresh_target_event=fresh_target_event,
        active_event=active_event if isinstance(active_event, dict) else None,
        bootstrap_track=bool(args.bootstrap_track) or paper_start or resuming_bootstrap,
        target_signal_date=signal_date,
        target_identity=target_identity,
        manifest_signal_end_date=manifest.get("signal_end_date") if manifest else None,
    )
    if early_plan_mode == "pending":
        raise SystemExit(
            "pending target ledger/manifest snapshot is inconsistent: "
            f"target={pd.Timestamp(signal_date).date()}, "
            f"active={active_event.get('signal_date') if isinstance(active_event, dict) else '<none>'}, "
            f"manifest={manifest.get('signal_end_date') if manifest else '<none>'}; "
            "rebuild the frozen signal or review the mixed snapshot before trading"
        )
    if early_plan_mode == "stale":
        raise SystemExit(
            "stale target event: the target event is not owned by the active "
            f"event (target={pd.Timestamp(signal_date).date()}, "
            f"active={active_event.get('signal_date') if isinstance(active_event, dict) else '<none>'}, "
            f"active_sha={active_event.get('targets_sha256') if isinstance(active_event, dict) else '<none>'!r}, "
            f"target_sha={target_identity!r}); archive and rebuild the frozen signal before trading"
        )
    if manifest is not None and (args.live or args.require_data_audit):
        required_assets = {
            str(record["asset"])
            for record in book.to_dict("records")
            if abs(float(record["target_weight"])) > 1e-15
        }
        required_short_assets = {
            str(record["asset"])
            for record in book.to_dict("records")
            if float(record["target_weight"]) < -1e-15
        }
        data_audit = audit_derivatives_data(
            args.raw_dir,
            args.panel,
            args.symbol_map,
            args.manifest_file,
            required_short_assets=required_short_assets,
            required_leverage_assets=required_assets,
            required_funding_assets=required_assets,
            required_leverage=float(args.leverage),
            require_all_funding_fresh=False,
        )
        if not data_audit.passed:
            raise SystemExit(
                "data audit failed before live execution: "
                + "; ".join(data_audit.hard_failures[:10])
            )
        audited_manifest = data_audit.provenance.get("manifest_sha256")
        if audited_manifest and audited_manifest != manifest_sha256:
            raise SystemExit("manifest changed during the live data audit")
        expected_fingerprint = manifest.get("data_fingerprint")
        actual_fingerprint = data_audit.provenance.get("fingerprint")
        if not expected_fingerprint:
            raise SystemExit(
                "manifest is missing data_fingerprint; rebuild the selected track signal"
            )
        if expected_fingerprint != actual_fingerprint:
            raise SystemExit(
                "manifest data_fingerprint does not match the current inputs: "
                f"manifest={expected_fingerprint}, current={actual_fingerprint}"
            )
        if manifest.get("data_audit_passed") is not True:
            raise SystemExit(
                "manifest records a failed data audit; refusing to execute"
            )
    try:
        execution_hint = _effective_execution_hint(
            signal_end_date=manifest.get("signal_end_date") if manifest else None,
            event_execution_hint=event_execution_hint,
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    timing_error = _execution_window_error(
        execution_hint=execution_hint,
        now=datetime.now(timezone.utc),
        catchup_hours=float(args.catchup_hours),
        allow_late=bool(args.allow_late_execution),
    )
    if timing_error is not None and not args.paper_sim:
        raise SystemExit(timing_error)
    if args.live and args.allow_stale_signal:
        raise SystemExit("--allow-stale-signal is only available for offline replay")
    _require_prepared_inputs(
        args,
        manifest=manifest or {},
        execution_hint=execution_hint,
        now=datetime.now(timezone.utc),
        manifest_sha256=manifest_sha256,
    )
    event_age_days = (
        pd.Timestamp.now(tz="UTC").normalize() - pd.Timestamp(signal_date).normalize()
    ).days

    # The frozen book is an *event* series: it only gets a new row when a
    # sleeve changes its pick.  A book dated days ago is therefore normal -
    # what must be current is the data behind it.  Guard that instead.
    freshness_note: str | None = None
    if manifest is not None:
        staleness = manifest_staleness_hours(manifest, datetime.now(timezone.utc))
        index_end = str(manifest.get("index_end_date") or "")
        signal_end = str(manifest.get("signal_end_date") or "")
        if not args.allow_stale_signal:
            if staleness > args.max_mark_staleness_hours:
                raise SystemExit(
                    f"mark tree is {staleness:.1f}h old "
                    f"(> {args.max_mark_staleness_hours:g}h); "
                    "run make derivatives-live-data first"
                )
            if not index_end or not signal_end:
                raise SystemExit(
                    f"manifest {args.manifest_file} is missing index_end_date or "
                    "signal_end_date; refusing to trade without an evaluated-date proof"
                )
            if index_end != signal_end:
                raise SystemExit(
                    f"target book was only evaluated through {index_end} while data "
                    f"reaches {signal_end}; refresh the selected track signal first"
                )
        freshness_note = (
            f"数据管线: mark 最新 {manifest.get('last_mark')}（{staleness:.1f}h 前）、"
            f"账本评估到 {index_end}、信号事件 {signal_date.date()}（{event_age_days} 天前）"
        )
    elif not args.allow_stale_signal and event_age_days > 1:
        raise SystemExit(
            f"no manifest at {args.manifest_file} and the newest book row is "
            f"{event_age_days} days old; refresh the pipeline "
            "(make derivatives-live-data derivatives-ls45-signal) or pass --allow-stale-signal"
        )

    warnings: list[str] = []
    if event_age_days > args.max_event_age_days:
        warnings.append(
            f"最新信号事件在 {event_age_days} 天前（事件驱动策略，无变化＝继续持有；"
            "若与回测不一致请跑 make audit-live）"
        )

    symbols_by_asset, market = _venue_market(
        args, book, paper_account=state.get("paper_account")
    )
    targets = target_weights_from_book(book, symbols_by_asset, spec=args.spec)
    missing_mappings = missing_asset_mappings(symbols_by_asset, targets)
    if missing_mappings:
        raise SystemExit(
            f"frozen target has no normal {args.venue.capitalize()} contract mapping: "
            + ", ".join(missing_mappings)
        )
    if market is not None:
        market.require_active_targets(targets)
    gross_weight = target_gross_weight(targets)
    if gross_weight > float(args.max_gross_multiple) + 1e-9:
        raise SystemExit(
            f"frozen target gross {gross_weight:.6f}x exceeds the "
            f"{float(args.max_gross_multiple):g}x spec cap"
        )
    # Resolve the venue contract for every asset the account can hold, not just
    # today's targets: a "go to cash" book has no targets at all and the close
    # of the held leg still needs its contract.
    relevant_symbols = spec_symbol_universe(symbols_by_asset, targets)
    if isinstance(active_event, dict) and early_plan_mode in {"complete", "maintain"}:
        stopped = active_event.get("stopped_symbols", {})
        if not isinstance(stopped, dict):
            raise SystemExit("execution state active_event stopped_symbols is invalid")
        try:
            _signed_event_target_quantities(
                active_event,
                relevant_symbols,
                stopped,
                expected_weights=targets,
            )
        except ValueError as exc:
            raise SystemExit(f"execution state {exc}") from exc
    session = requests.Session()
    if market is not None:
        specs = market.specs()
    else:
        if args.instruments_file is not None:
            payload = json.loads(
                Path(args.instruments_file).read_text(encoding="utf-8")
            )
            rows = (
                payload.get("data", payload) if isinstance(payload, dict) else payload
            )
        else:
            rows = fetch_public_instruments(session)
        _validate_v3_instrument_rows(rows, relevant_symbols, targets=targets)
        specs = specs_from_instruments(rows, relevant_symbols)

    client, account_fp = _trading_account(args, market, state=state)
    account = account_state_from_bitget(client, relevant_symbols)
    missing_specs = missing_contract_specs(
        specs,
        set(targets).union(account.positions),
    )
    if missing_specs:
        raise SystemExit(
            f"no {args.venue.capitalize()} contract spec for required asset(s): "
            + ", ".join(missing_specs)
        )
    # A held leg that is absent from the target book only needs to be closed.
    # Its venue mark is a safe size/price fallback if the public ticker is
    # unavailable; requiring a fresh public quote here could block the exit.
    required_assets = set(targets)
    required_symbols = {
        str(relevant_symbols[asset]).upper()
        for asset in required_assets
        if asset in relevant_symbols
    }
    quotes: dict[str, ExecutionQuote] = {}
    if args.prices_file is not None and not args.paper_sim:
        price_payload = json.loads(Path(args.prices_file).read_text(encoding="utf-8"))
        prices = {
            str(key).upper(): float(value) for key, value in price_payload.items()
        }
    else:
        try:
            snapshot = _live_quote_snapshot if market is None else market.snapshot
            prices, quotes, live_quote_warnings = snapshot(
                session,
                (
                    set(relevant_symbols.values())
                    if market is None
                    else required_symbols
                    | {leg.symbol for leg in account.positions.values()}
                ),
                required_symbols=required_symbols,
                max_age_seconds=float(args.max_quote_age_seconds),
                spread_warning_bps=float(args.spread_warning_bps),
                mark_deviation_warning_bps=float(args.mark_deviation_warning_bps),
            )
        except QuoteError as exc:
            raise SystemExit(f"live quote check failed: {exc}") from exc
        warnings.extend(live_quote_warnings)

    prices_by_asset: dict[str, float] = {}
    for asset in targets:
        symbol = relevant_symbols[asset].upper()
        if prices.get(symbol, 0.0) <= 0.0:
            raise SystemExit(f"no usable price for {symbol}")
        prices_by_asset[asset] = prices[symbol]

    # Idempotency is per *run day and exact target book*.  Keying only on the
    # signal date would skip every unchanged day; keying only on the run day
    # lets a stale no-op block a later catch-up after the book is rebuilt.
    run_day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    key = _execution_key(
        args.spec,
        str(signal_date.date()),
        run_day,
        target_identity,
    )
    binding_issue = account_state_binding_issue(state, account_fp)
    if binding_issue is not None:
        raise SystemExit(
            f"{binding_issue}; archive and reset the old execution state before trading"
        )
    if args.paper_sim and state.get("pending_paper_entry"):
        upsert_entry(args.journal_file, JournalEntry(**state["pending_paper_entry"]))
    already = (state.get("last_key") == key and state.get("last_status") == "ok"
               and not state.get("pending_submissions") and not state.get("pending_paper_entry"))
    if already and args.paper_sim and not args.force:
        if not isinstance(client, DryRunVenueTradingClient) or market is None:
            raise ValueError("paper replay requires a local simulator")
        checkpoint = _paper_checkpoint(client, market, initial_equity=args.equity)
        if checkpoint != state.get("paper_account") or (
            isinstance(active_event, dict)
            and _restore_journal_stops(active_event, load_journal(args.journal_file), args.venue) != active_event
        ):
            return _reconcile_live_stops_from_context(
                args, client=client, state=state, symbol_assets=symbol_to_asset_index(relevant_symbols),
                account_fp=account_fp, run_at=datetime.now(timezone.utc), paper_account=checkpoint,
            )
        print(f"[{args.venue} PAPER] already executed {key}")
        return 0
    if already and not args.force and args.live:
        # Late fills can arrive after the first successful run. Reconcile
        # the ledger without planning or submitting another order.
        repeat_run_at = datetime.now(timezone.utc)
        return _reconcile_live_stops_from_context(
            args,
            client=client,
            state=state,
            symbol_assets=symbol_to_asset_index(relevant_symbols),
            account_fp=account_fp,
            run_at=repeat_run_at,
            preserve_execution_evidence=_same_day_execution_is_confirmed(
                state, key, repeat_run_at,
            ),
        )
    client_oid_prefix = _attempt_client_oid_prefix(key, state, account_fp=account_fp)

    run_at = datetime.now(timezone.utc)
    journal = load_journal(args.journal_file)
    bootstrap_issues = _bootstrap_track_issues(
        requested=bool(args.bootstrap_track) and not resuming_bootstrap,
        state=state,
        journal=journal,
        manifest=manifest,
    )
    if bootstrap_issues:
        raise SystemExit("track bootstrap refused: " + "; ".join(bootstrap_issues))
    bootstrap_track = bool(args.bootstrap_track) or resuming_bootstrap
    if bootstrap_track:
        warnings.append(
            "一次性新 track 启动：按当前冻结账本建立首个事件基线，"
            "不会重放历史盈亏或历史成交"
        )
    previous = previous_row(journal, run_at.strftime("%Y-%m-%d"))
    prev_equity = (
        float(previous["equity"])
        if previous and previous.get("equity") is not None
        else None
    )
    capital_flow = _capital_flow_for_run(
        journal,
        args.capital_flows_file,
        run_at=run_at,
    )
    if abs(capital_flow) > 0.005:
        warnings.append(f"外部资金流 {capital_flow:+.2f} USDT（已从盈亏中剔除）")
    prev_day_pnl = (
        float(previous["day_pnl"])
        if previous and previous.get("day_pnl") is not None
        else None
    )

    stop_fills: list[Any] = []
    stop_errors: list[dict[str, Any]] = []
    stop_reconciliation_through: str | None = None
    hold_mode = ""
    requested = {
        "auto": "isolated",
        "isolated": "isolated",
        "crossed": "crossed",
    }[args.margin_mode]
    if apply_orders:
        if bootstrap_track and not state.get("pending_submissions"):
            # A one-time track bootstrap establishes the new track's baseline
            # from live venue positions without importing prior-track historical
            # stop/external fills into the empty journal.
            stop_fills = []
            stop_errors = []
            stop_reconciliation_through = run_at.isoformat()
        else:
            try:
                stop_fills, stop_errors = _recover_venue_stop_fills(
                    client,
                    journal=journal,
                    journal_path=args.journal_file,
                    state=state,
                    symbol_assets=symbol_to_asset_index(relevant_symbols),
                    long_only=live_track_profile(args.spec).long_only
                    and all(leg.side == "long" for leg in account.positions.values()),
                    run_at=run_at,
                )
            except (BitgetAPIError, ValueError, OSError) as exc:
                stop_errors = [
                    {
                        "symbol": "*",
                        "action": "VERIFY",
                        "side": "-",
                        "size": "-",
                        "error": (
                            "could not reconcile venue order history; "
                            f"new risk is blocked ({exc})"
                        ),
                    }
                ]
                stop_errors.extend(_unresolved_submission_errors(state))
            if stop_fills:
                # A fill can race the first account read. Plan from the latest book.
                account = account_state_from_bitget(client, relevant_symbols)
            if live_track_profile(args.spec).long_only:
                shortfalls = long_position_shortfalls(
                    journal,
                    {
                        p.symbol.upper(): p.size
                        for p in account.positions.values()
                        if p.side == "long"
                    },
                    (fill.as_dict() for fill in stop_fills),
                )
                for symbol, (minimum, observed) in shortfalls.items():
                    stop_errors.append(
                        {
                            "symbol": symbol,
                            "action": "VERIFY",
                            "side": "long",
                            "size": f"{observed:.12g}",
                            "error": f"long quantity below confirmed minimum {minimum:.12g}; new buys blocked",
                        }
                    )
            if not stop_errors:
                stop_reconciliation_through = run_at.isoformat()
        hold_mode = client.hold_mode()

    # Reconciliation can change the set of held legs and their marks. Resolve
    # every exit against the same account snapshot used to size the plan.
    missing_specs = missing_contract_specs(specs, set(account.positions))
    if missing_specs:
        raise SystemExit(
            f"no {args.venue.capitalize()} contract spec for required asset(s): "
            + ", ".join(missing_specs)
        )
    for asset, position in account.positions.items():
        if asset in prices_by_asset:
            continue
        if args.prices_file is not None and position.symbol.upper() in prices:
            prices_by_asset[asset] = prices[position.symbol.upper()]
            continue
        held_price, held_warning = _held_position_price(
            position.symbol,
            venue_mark=position.mark_price,
            quotes=quotes,
            max_age_seconds=float(args.max_quote_age_seconds),
        )
        prices_by_asset[asset] = held_price
        if held_warning is not None:
            warnings.append(held_warning)

    lot_notional = {
        asset: float(spec.min_order_qty or spec.quantity_multiplier)
        * prices_by_asset[asset]
        for asset, spec in specs.items()
        if asset in prices_by_asset
    }
    existing_active_event = state.get("active_event")
    plan_active_event = (
        existing_active_event if isinstance(existing_active_event, dict) else None
    )
    active_event_owns_target = (
        isinstance(plan_active_event, dict)
        and str(plan_active_event.get("signal_date") or "") == str(signal_date.date())
        and (
            not target_identity
            or str(plan_active_event.get("targets_sha256") or "") == target_identity
        )
    )
    if isinstance(plan_active_event, dict) and active_event_owns_target:
        plan_active_event = _record_stopped_fills(
            _restore_journal_stops(plan_active_event, journal, args.venue),
            stop_fills,
            include_before_application=True,
        )
    # Stops belong only to the active target event that opened those short legs.
    # When advancing to a brand-new target event (active_event_owns_target=False),
    # a stop from the old event must never strip the new event's short or long
    # targets; even within the same event, a short stop never strips a long.
    if active_event_owns_target and isinstance(plan_active_event, dict):
        raw_stopped = plan_active_event.get("stopped_symbols")
        stopped_symbols: dict[str, Any] = (
            dict(raw_stopped) if isinstance(raw_stopped, dict) else {}
        )
    else:
        stopped_symbols = {}
    plan_mode = _event_plan_mode(
        fresh_target_event=fresh_target_event,
        active_event=plan_active_event if isinstance(plan_active_event, dict) else None,
        bootstrap_track=bootstrap_track or paper_start,
        target_signal_date=signal_date,
        target_identity=target_identity,
        manifest_signal_end_date=manifest.get("signal_end_date") if manifest else None,
    )
    if plan_mode == "pending":
        raise SystemExit(
            "pending target ledger/manifest snapshot is inconsistent: "
            f"target={pd.Timestamp(signal_date).date()}, "
            f"active={((plan_active_event or {}).get('signal_date') if isinstance(plan_active_event, dict) else None) or '<none>'}, "
            f"manifest={manifest.get('signal_end_date') if manifest else '<none>'}; "
            "rebuild the frozen signal or review the mixed snapshot before trading"
        )
    if plan_mode == "stale":
        active_sha = (
            plan_active_event.get("targets_sha256")
            if isinstance(plan_active_event, dict)
            else None
        )
        raise SystemExit(
            "stale target event: the frozen target was restated after its signal "
            f"date was already applied (target={pd.Timestamp(signal_date).date()}, "
            f"active={active_sha!r}, "
            f"targets={target_identity!r}); archive and rebuild the signal before trading"
        )

    plan_quantities: dict[str, float] | None = None
    if isinstance(plan_active_event, dict) and plan_mode in {"complete", "maintain"}:
        plan_quantities = _signed_event_target_quantities(
            plan_active_event,
            relevant_symbols,
            stopped_symbols,
        )
    stopped_upper = {str(symbol).upper() for symbol in stopped_symbols}
    stopped_assets = {
        asset
        for asset, symbol in relevant_symbols.items()
        if str(symbol).upper() in stopped_upper
    }
    plan_targets = {
        asset: weight
        for asset, weight in targets.items()
        if not (asset in stopped_assets and float(weight) < 0.0)
    }
    block_new_risk = bool(stop_errors) and live_track_profile(args.spec).long_only
    rebalance_to_target = plan_mode in {"fresh", "execute", "complete"} and (
        not stop_errors or block_new_risk
    )
    plan = build_execution_plan(
        account,
        plan_targets,
        specs,
        prices_by_asset,
        leverage=float(args.leverage),
        long_buffer=float(args.long_buffer),
        short_buffer=(
            float(args.short_buffer) if args.short_buffer is not None else 0.50
        ),
        short_stop_loss_pct=(
            float(args.short_stop_loss_pct)
            if args.short_stop_loss_pct is not None
            else None
        ),
        max_gross_exposure=(
            float(args.max_gross_multiple) * account.equity
            if account.equity > 0.0
            else None
        ),
        max_gross_multiple=(float(args.max_gross_multiple)),
        max_margin_utilization=float(args.max_margin_utilization),
        taker_fee_rate=max(float(args.cost_bps), 0.0) / 10_000.0,
        min_rebalance_usdt=float(args.min_rebalance_usdt),
        rebalance_to_target=rebalance_to_target,
        block_new_risk=block_new_risk or any(p.margin == 0 for p in account.positions.values()),
        target_quantities=plan_quantities,
        long_ask_prices={
            asset: quotes[symbol.upper()].ask_price
            for asset, symbol in relevant_symbols.items()
            if symbol.upper() in quotes and asset in plan_targets
        },
        ioc_collar_bps=float(getattr(args, "ioc_collar_bps", 0.0) or 0.0),
        mark_prices={
            asset: quotes[symbol.upper()].mark_price
            for asset, symbol in relevant_symbols.items()
            if symbol.upper() in quotes and asset in plan_targets
        },
    )
    plan, floor_blocked_orders = _apply_equity_floor(
        plan, floor_usdt=float(args.equity_floor)
    )
    if quotes:
        warnings.extend(
            orderbook_warnings(
                quotes,
                [(order.symbol, order.side, order.notional) for order in plan.orders],
            )
        )
    warnings = [*plan.warnings, *warnings]
    if plan_mode == "complete":
        warnings.append(
            "正在按最近目标事件冻结的币数量补齐未完成的仓位；不会按今日权益重算目标"
        )
    elif plan_mode == "maintain" and not fresh_target_event:
        warnings.append(
            "今日没有新的目标事件：保留当前同向持仓漂移，不按旧事件权重日常再平衡；"
            "只执行风险降低和逐仓保证金维护"
        )
    if stop_errors:
        warnings.append(
            "成交历史未能完整对账，本轮禁止新开和加仓，只执行风险降低和账户维护"
        )
    notes = list(warnings)
    if freshness_note:
        notes.append(freshness_note)

    planned_orders: list[Any]
    if not apply_orders:
        warnings.append(
            "DRY RUN：本次没有真的下单（加 --live 才会执行）"
            if market is None
            else "DRY RUN: read-only preview, no orders placed"
        )
        report = ExecutionReport(
            signal_date=str(signal_date.date()),
            equity_before=account.equity,
            equity_after=account.equity,
            available_after=account.available_margin,
            positions_after=client.current_positions(),
        )
        report.margin_mode = next(
            (
                str(row.get("marginMode"))
                for row in report.positions_after
                if row.get("marginMode")
            ),
            "",
        )
        report.positions_after = _stamp_assets(report.positions_after, relevant_symbols)
        planned_orders = list(plan.orders)
    else:
        journal_stops = protected_short_stops(journal)
        for fill in stop_fills:
            journal_stops.pop(fill.symbol.upper(), None)
        collar_bps = float(getattr(args, "ioc_collar_bps", 0.0) or 0.0)
        exec_maker_cfg = _maker_config_from_args(args)
        fresh_exec_quotes = (
            _fresh_collar_quotes(
                quotes,
                max_age_seconds=float(args.max_quote_age_seconds),
            )
            if args.prices_file is None or args.paper_sim
            else None
        )
        paper_options: dict[str, Any] = {}
        if (
            isinstance(client, DryRunVenueTradingClient)
            and market is not None
            and args.paper_sim
        ):
            paper_options["sleep"] = lambda _: client.simulate_maker_fills()
        report = execute_plan(
            client,
            plan,
            signal_date=str(signal_date.date()),
            leverage=float(args.leverage),
            margin_mode=requested,
            require_isolated=bool(args.require_isolated),
            long_only=live_track_profile(args.spec).long_only,
            planned_position_quantities={
                leg.symbol.upper(): leg.size if leg.side == "long" else -leg.size
                for leg in account.positions.values()
            },
            max_gross_multiple=(float(args.max_gross_multiple)),
            max_margin_utilization=float(args.max_margin_utilization),
            equity_floor=float(args.equity_floor),
            kill_switch=lambda: _active_kill_switch(args) is not None,
            known_protected_short_stops=journal_stops,
            **_strategy_identities(journal, state, args.venue),
            before_submit=_submission_recorder(
                args.state_file, key=key, account_fp=account_fp, venue=args.venue,
                run_at=run_at, bootstrap=bootstrap_track,
                paper=_paper_checkpoint(client, market, initial_equity=args.equity)
                if args.paper_sim and market is not None and isinstance(client, DryRunVenueTradingClient) else None,
            ),
            bitget_cutover=args.venue == "bitget" and bootstrap_track,
            symbol_assets=symbol_to_asset_index(relevant_symbols),
            short_stop_loss_pct=(
                float(args.short_stop_loss_pct)
                if args.short_stop_loss_pct is not None
                else None
            ),
            contract_specs_by_symbol={
                spec.symbol.upper(): spec for spec in specs.values()
            },
            quotes_by_symbol=fresh_exec_quotes,
            marketable_limit_collar_bps=collar_bps if collar_bps > 0.0 else None,
            max_quote_age_seconds=float(args.max_quote_age_seconds),
            maker_config=exec_maker_cfg,
            quote_fetcher=(
                market.refresh
                if market is not None
                else (lambda sym: fetch_single_execution_quote(session, sym))
                if args.prices_file is None
                else None
            ),
            hold_mode=hold_mode,
            client_oid_prefix=client_oid_prefix,
            **paper_options,
        )
        report.fills = [*stop_fills, *report.fills]
        if stop_fills:
            report.traded = True
        report.failures.extend(stop_errors)
        report.positions_after = _stamp_assets(report.positions_after, relevant_symbols)
        for order in floor_blocked_orders:
            report.failures.append(
                {
                    "symbol": order.symbol,
                    "action": order.action,
                    "side": order.side,
                    "size": f"{order.size:.12g}",
                    "error": (
                        f"new risk blocked because equity {account.equity:.2f} USDT "
                        f"is below the {float(args.equity_floor):.2f} USDT floor"
                    ),
                }
            )
        planned_orders = []
        if (
            args.require_isolated
            and report.positions_after
            and report.margin_mode != "isolated"
        ):
            warnings.append(
                "REQUIRE-ISOLATED：持仓回读不是 isolated，规格未满足；"
                "新的 open/increase 已被阻断，请复核并处理现有仓位"
            )

    if (
        active_event_owns_target
        and isinstance(plan_active_event, dict)
        and plan_mode in {"maintain", "complete"}
    ):
        active_event = dict(plan_active_event)
        _record_dust_adjustments(active_event, report.fills)
    else:
        fresh = plan_mode in {"fresh", "execute"} or bootstrap_track
        active_event = _active_event_record(
            plan,
            targets,
            specs,
            prices_by_asset,
            track_spec=args.spec,
            signal_date=signal_date,
            target_identity=target_identity,
            execution_hint=execution_hint,
            applied_at=run_at.isoformat()
            if fresh
            else str(state.get("last_run_at") or run_at.isoformat()),
            failures=report.failures,
            fills=report.fills,
        )
        if not fresh:
            latest_journal_row = latest_row(journal) if not journal.empty else None
            latest_journal_signal = (
                str(latest_journal_row.get("signal_date"))
                if latest_journal_row is not None
                else ""
            )
            if state.get("last_status") != "ok" or latest_journal_signal != str(
                pd.Timestamp(signal_date).date()
            ):
                active_event["position_status"] = "partial"
    active_event = _record_stopped_fills(
        active_event,
        stop_fills,
        include_before_application=active_event_owns_target,
    )
    if plan.risk_cap_quantities and not _position_application_failures(report.failures):
        active_event["risk_overlay"] = {
            "reason": "risk_cap_scaled",
            "applied_at": run_at.isoformat(),
            "target_quantities": _risk_overlay_quantities(
                active_event,
                capped_quantities=plan.risk_cap_quantities,
                symbol_assets=symbol_to_asset_index(relevant_symbols),
            ),
        }

    completion_issues = (
        _event_completion_issues(
            active_event,
            positions=report.positions_after,
            symbol_assets=symbol_to_asset_index(relevant_symbols),
            specs_by_symbol={spec.symbol.upper(): spec for spec in specs.values()},
        )
        if apply_orders
        else []
    )
    for issue in completion_issues:
        report.failures.append(
            {
                "symbol": "*",
                "action": "VERIFY",
                "side": "-",
                "size": "-",
                "error": f"active event position completion failed: {issue}",
            }
        )
    position_failures = _position_application_failures(report.failures)
    active_event["position_status"] = "ok" if not position_failures else "partial"
    active_event["position_failures"] = position_failures

    status = "ok" if not report.failures else "partial"
    message = format_execution_report(
        report,
        signal_date=str(signal_date.date()),
        spec=args.spec,
        execution_hint=execution_hint.strftime("%Y-%m-%d %H:%M UTC"),
        targets=targets,
        lot_notional=lot_notional,
        planned_orders=planned_orders,
        warnings=warnings,
        prev_equity=prev_equity,
        prev_day_pnl=prev_day_pnl,
        capital_flow=capital_flow,
        run_at=run_at,
        event_age_days=event_age_days,
        target_rebalance_enabled=apply_orders and plan_mode in {"fresh", "execute"},
        target_status_note=(
            "DRY RUN：以下为按当前计划应达到的目标，未回读为已成交仓位"
            if not apply_orders
            else (
                "按冻结事件数量补齐未完成仓位，不按今日权益重算"
                if plan_mode == "complete"
                else (
                    "延迟应用最新目标事件：按当前权益执行冻结权重，不沿用旧 active 数量"
                    if plan_mode == "execute"
                    else (
                        "今日无新目标事件，不做权重再平衡"
                        if not fresh_target_event
                        else "最新目标事件已完整应用，不做旧权重再平衡"
                    )
                )
            )
        ),
    )
    message = _venue_message(args, message)
    print(message)

    def notify_report() -> None:
        token = os.environ.get("ATLAS20_TELEGRAM_BOT_TOKEN")
        if not token:
            raise SystemExit("ATLAS20_TELEGRAM_BOT_TOKEN is not set")
        chat_ids = _chat_ids(os.environ.get("ATLAS20_TELEGRAM_CHAT_ID"))
        if not chat_ids:
            raise SystemExit("ATLAS20_TELEGRAM_CHAT_ID is not set")
        api_base = os.environ.get(
            "ATLAS20_TELEGRAM_API_BASE", "https://api.telegram.org"
        )
        for chat_id in chat_ids:
            send_telegram_message(
                message, token=token, chat_id=chat_id, api_base=api_base
            )
            print(f"Notified execution report {key} to {chat_id}")

    if apply_orders:
        same_day_prior = _same_day_prior_trades(journal, run_at)
        post_exec_at = max(run_at, datetime.now(timezone.utc))
        closed_funding, funding_notes = _closed_funding_for_report(
            client,
            previous=previous,
            report=report,
            run_at=post_exec_at,
            prior_trades=same_day_prior,
        )
        notes.extend(funding_notes)
        entry = _journal_entry(
            report,
            signal_date=str(signal_date.date()),
            run_at=run_at,
            prev_equity=prev_equity,
            capital_flow=capital_flow,
            warnings=notes,
            previous=previous,
            closed_position_funding=closed_funding,
            bootstrap_track=bootstrap_track,
            prior_trades=same_day_prior,
        )
        _persist_run_result(
            json_out=args.json_out,
            payload={
                **_venue_fields(args),
                "spec": args.spec,
                "mode": "paper_sim" if args.paper_sim else "execution",
                "execution_mode": _resolve_execution_mode(
                    str(getattr(args, "execution_mode", "auto") or "auto"),
                    args.spec,
                ),
                "signal_date": str(signal_date.date()),
                "execution_hint": str(execution_hint),
                "live_execution_hint": str(execution_hint),
                "event_execution_hint": str(event_execution_hint),
                "client_oid_prefix": client_oid_prefix,
                "quotes": {
                    asset: quotes[symbol].as_dict()
                    for asset, symbol in relevant_symbols.items()
                    if asset in required_assets and symbol in quotes
                },
                "plan": plan.as_dict(),
                "report": report.as_dict(),
                "status": status,
            },
            journal_file=args.journal_file,
            entry=entry,
            state_file=args.state_file,
            key=key,
            status=status,
            report=report,
            account_fp=account_fp,
            active_event=active_event,
            stop_reconciliation_through=stop_reconciliation_through,
            track_bootstrapped_at=(run_at.isoformat() if bootstrap_track else None),
            mode="paper_sim" if args.paper_sim else "execution",
            notify=notify_report if args.notify else None,
            paper_account=(
                _paper_checkpoint(client, market, initial_equity=args.equity)
                if args.paper_sim
                and isinstance(client, DryRunVenueTradingClient)
                and market is not None
                else None
            ),
            maker_max_reprices=exec_maker_cfg.max_reprices,
            targets_file=args.targets_file,
            manifest_file=args.manifest_file,
            panel_file=args.panel,
            prepared_receipt=args.prepared_receipt,
        )
        print(f"journal updated: {args.journal_file} ({entry.date})")
    else:
        if market is not None:
            ensure_dir(args.json_out.parent)
            atomic_write_text(
                args.json_out,
                json.dumps(
                    {
                        **_venue_fields(args),
                        "mode": "dry_run",
                        "spec": args.spec,
                        "signal_date": str(signal_date.date()),
                        "plan": plan.as_dict(),
                        "report": report.as_dict(),
                        "status": status,
                    },
                    indent=2,
                    sort_keys=True,
                    default=str,
                ),
            )
        if args.notify:
            notify_report()

    if report.failures:
        print(f"{len(report.failures)} order(s) failed; state written as {status}")
        return 1
    return 0


def _compact_fatal_reason(detail: str) -> str:
    text = " ".join(str(detail or "").split())
    if "data audit failed before live execution" in text:
        return "盘前数据未到最新完整日"
    if "scheduled preparation check failed" in text:
        return "08:18 盘前准备回执缺失或未通过校验"
    if "another Atlas20 process still holds" in text or "execution lock" in text:
        return "执行锁被占用，未能启动实盘执行"
    if "target execution time" in text and ("not due yet" in text or "old" in text):
        return "当前不在允许的执行窗口"
    if "data_fingerprint" in text or "targets_sha256" in text:
        return "数据版本校验未通过"
    if "live quote check failed" in text:
        return "实时行情检查未通过"
    if "account equity" in text:
        return "账户权益检查未通过"
    if "kill-switch" in text or "kill switch" in text:
        return "熔断开关已开启"
    return text if len(text) <= 180 else text[:177].rstrip() + "..."


def _short_spec_label(spec: str) -> str:
    if "L106" in spec and "G125-M090" in spec:
        return "L106-PURELONG-G125-M090"
    if "LS104" in spec and "G175-M090" in spec:
        return "LS104-G175-M090"
    if "LS45" in spec and "G125" in spec:
        return "LS45-G125"
    return str(spec)


def _format_fatal_execution_message(
    *,
    spec: str,
    error: BaseException,
    now: datetime,
) -> str:
    moment = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
    beijing = moment.astimezone(timezone(timedelta(hours=8)))
    detail = _compact_fatal_reason(str(error) or type(error).__name__)
    return "\n".join(
        [
            "🚨 Atlas20 执行失败",
            f"时间：{beijing.strftime('%Y-%m-%d %H:%M')} 北京",
            f"策略：{_short_spec_label(spec)}",
            f"原因：{detail}",
            "状态：未确认完成，请检查执行报告",
        ]
    )


def _handle_fatal_execution(
    args: argparse.Namespace,
    exc: BaseException,
    *,
    persist_report: bool = True,
) -> int:
    """Persist and notify a pre-report execution failure without marking done."""

    now = datetime.now(timezone.utc)
    detail = str(exc) or type(exc).__name__
    message = _format_fatal_execution_message(
        spec=args.spec,
        error=exc,
        now=now,
    )
    message = _venue_message(args, message)
    if args.live and persist_report:
        payload = {
            **_venue_fields(args),
            "spec": args.spec,
            "status": "error",
            "occurred_at": now.isoformat(),
            "error_type": type(exc).__name__,
            "error": detail,
        }
        try:
            ensure_dir(args.json_out.parent)
            atomic_write_text(
                args.json_out,
                json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False),
            )
        except OSError as persist_exc:
            print(
                f"could not persist fatal execution report: {persist_exc}",
                file=sys.stderr,
            )
        else:
            if args.venue == "bitget":
                try:
                    publish_capital_handoff(
                        handoff_path=args.json_out.with_name("capital_handoff.json"),
                        track=os.environ.get("ATLAS20_TRACK_PROFILE", "").strip()
                        or None,
                        spec=args.spec,
                        as_of_utc=now.isoformat(),
                        state_file=args.state_file,
                        targets_file=args.targets_file,
                        manifest_file=args.manifest_file,
                        panel_path=args.panel,
                        prepared_receipt_path=args.prepared_receipt,
                        active_latest_doc=payload,
                    )
                except (Exception, SystemExit) as publish_exc:
                    print(
                        f"warning: capital handoff publication failed: {publish_exc}",
                        file=sys.stderr,
                    )
    print(message)
    if args.notify:
        token = os.environ.get("ATLAS20_TELEGRAM_BOT_TOKEN", "")
        chat_ids = _chat_ids(os.environ.get("ATLAS20_TELEGRAM_CHAT_ID"))
        if token and chat_ids:
            api_base = os.environ.get(
                "ATLAS20_TELEGRAM_API_BASE", "https://api.telegram.org"
            )
            for chat_id in chat_ids:
                try:
                    send_telegram_message(
                        message,
                        token=token,
                        chat_id=chat_id,
                        api_base=api_base,
                    )
                except Exception as notify_exc:
                    print(
                        f"could not send fatal Telegram alert: {notify_exc}",
                        file=sys.stderr,
                    )
        else:
            print(
                "no Telegram credentials available for fatal alert",
                file=sys.stderr,
            )
    return 1


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.live and not args.reconcile_only and not args.require_isolated:
        return _handle_fatal_execution(
            args,
            SystemExit(
                "live execution requires --require-isolated for the frozen live track"
            ),
        )
    lock: TextIO | None = None
    if args.live or args.paper_sim:
        try:
            lock = _acquire_execution_lock_with_wait(
                args.lock_file,
                wait_seconds=max(0.0, float(args.lock_wait_seconds)),
            )
        except Exception as exc:
            return _handle_fatal_execution(args, exc)
        if lock is None:
            return _handle_fatal_execution(
                args,
                SystemExit(
                    f"another Atlas20 process still holds {args.lock_file}; "
                    "live execution could not start"
                ),
                persist_report=False,
            )
    try:
        try:
            return _main(args)
        except SystemExit as exc:
            code = exc.code
            if code in (None, 0):
                return 0
            return _handle_fatal_execution(args, exc)
        except Exception as exc:
            return _handle_fatal_execution(args, exc)
    finally:
        if lock is not None:
            _release_execution_lock(lock)


if __name__ == "__main__":
    raise SystemExit(main())
