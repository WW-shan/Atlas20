"""Plan the daily live rebalance from the account's real balance.

The research track always speaks in weights of a 1,000 USDT reference book.
A real account does not: its equity moves with PnL, deposits and funding, and
the order sizes only make sense against that equity.  This script is the
bridge - it combines

* the latest frozen target book for the selected track,
* the account state (live Bitget UTA API, a JSON snapshot, or ``--equity``),
* the real contract specs and last prices,

and emits the exact orders and isolated-margin adjustments for the day, in
USDT and in contract quantity.  It never trades by default; ``--notify`` sends
the plan to Telegram, and the actual orders stay manual.

Account snapshot JSON schema (``--account-file``)::

    {
      "equity": 512.34,
      "available_margin": 210.5,
      "as_of": "2026-10-09T02:00:00Z",
      "positions": [
        {"asset": "near", "symbol": "NEARUSDT", "side": "long",
         "size": 120.5, "entry_price": 3.02, "mark_price": 3.10, "margin": 192.4}
      ]
    }
"""

# ruff: noqa: E402

from __future__ import annotations

import argparse
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal, DecimalException
import json
from math import isfinite, lcm
from pathlib import Path
import sys
from typing import Any, Iterable

import pandas as pd
import requests

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_ROOT / "src"
for path in (PROJECT_ROOT, SRC_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from atlas20.derivatives.account import (  # noqa: E402
    account_state_binding_issue,
    BitgetCredentials,
    BitgetPrivateClient,
    UTA_CATEGORY,
)
from atlas20.derivatives.execution import (  # noqa: E402
    AccountState,
    ContractSpec,
    PositionState,
    build_execution_plan,
)
from atlas20.derivatives.http import get_json_with_retries  # noqa: E402
from atlas20.derivatives.live_chain import (  # noqa: E402
    LIVE_EQUITY_FLOOR_USDT,
    LIVE_MAX_QUOTE_AGE_SECONDS,
    LIVE_MIN_REBALANCE_USDT,
    LIVE_TRACK_PROFILES,
    LiveTrackProfile,
    configured_live_profile,
    execution_state_track_issue,
    live_execution_hint_for_signal,
    live_track_profile,
    manifest_spec_issues,
    manifest_targets_hash_issue,
)
from atlas20.derivatives.live_executor import LiveTradingClient
from atlas20.derivatives.live_journal import effective_event_target_quantities  # noqa: E402
from atlas20.derivatives.live_targets import (
    float_mapping_close,
    load_latest_targets,
    require_target_direction,
)
from atlas20.derivatives.mapping import LiveSymbolMap, asset_candidates  # noqa: E402
from atlas20.derivatives.orderbook import OrderBookError, require_fresh_order_books
from atlas20.derivatives.quotes import (
    ExecutionQuote,
    QuoteError,
    held_position_price as _held_position_price,
    live_quote_snapshot as _live_quote_snapshot,
    orderbook_warnings,
    require_fresh_quotes,
)
from atlas20.derivatives.venues_private import (
    DryRunVenueTradingClient,
    _Leg,
    _Order,
    create_live_trading_client,
    venue_account_fingerprint,
)
from atlas20.derivatives.venues_public import (
    SUPPORTED_VENUES,
    VenueContractMeta,
    VenuePublicClient,
    build_venue_symbol_map,
    create_venue_public_client,
)
from atlas20.logging_utils import atomic_write_text, ensure_dir  # noqa: E402

from scripts.live_execution_preparation import target_identity_sha256  # noqa: E402
from scripts.send_telegram_signal import _chat_ids, _read_state, send_telegram_message  # noqa: E402

TRACKED_SPEC = "PR2026-11-LS45-H5-LS23-PROFITLOCK-STRONGER21"
DEFAULT_TARGETS_FILE = Path("reports/ls45_live_g125/oos_targets.csv")
DEFAULT_MANIFEST_FILE = Path("reports/ls45_live_g125/manifest.json")
DEFAULT_SYMBOL_MAP = Path(
    "data/raw/bitget_derivatives/merged_oos_20261112/symbol_map.csv"
)
DEFAULT_STATE_FILE = Path("data/ls45_g125_plan_state.json")
PUBLIC_INSTRUMENTS_URL = "https://api.bitget.com/api/v3/market/instruments"
PUBLIC_TICKERS_URL = "https://api.bitget.com/api/v3/market/tickers"


def _finite_float(value: object, field: str, *, positive: bool = False) -> float:
    """Parse one required numeric venue field without a silent zero fallback."""

    if isinstance(value, bool):
        raise ValueError(f"{field} is not numeric: {value!r}")
    if value is None or value == "":
        raise ValueError(f"{field} is missing")
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{field} is not numeric: {value!r}") from exc
    if not isfinite(number):
        raise ValueError(f"{field} is not finite: {value!r}")
    if positive and number <= 0.0:
        raise ValueError(f"{field} must be positive: {value!r}")
    return number


def manifest_signal_end_date(
    path: Path,
    *,
    payload: Mapping[str, Any] | None = None,
) -> pd.Timestamp | None:
    """Return the manifest's evaluated signal date, or None when absent."""

    manifest_path = Path(path)
    if payload is None:
        if not manifest_path.is_file():
            return None
        try:
            loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SystemExit(
                f"manifest {manifest_path} could not be read: {exc}"
            ) from exc
        if not isinstance(loaded, dict):
            raise SystemExit(f"manifest {manifest_path} is not a JSON object")
        payload = loaded
    raw = payload.get("signal_end_date")
    if raw in (None, ""):
        return None
    try:
        stamp = pd.Timestamp(raw)
    except (TypeError, ValueError) as exc:
        raise SystemExit(
            f"manifest {manifest_path} has invalid signal_end_date: {raw!r}"
        ) from exc
    if pd.isna(stamp):
        raise SystemExit(
            f"manifest {manifest_path} has invalid signal_end_date: {raw!r}"
        )
    if stamp.tzinfo is None:
        stamp = stamp.tz_localize("UTC")
    else:
        stamp = stamp.tz_convert("UTC")
    return stamp.normalize()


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
    try:
        profile = live_track_profile(str(spec))
    except ValueError:
        return 0.20
    if "short_stop_loss_pct" in profile.frozen_config:
        raw = profile.frozen_config["short_stop_loss_pct"]
        return None if raw is None else float(raw)
    return 0.20


def _profile_argument_issues(
    args: argparse.Namespace, *, profile: Any | None = None
) -> list[str]:
    """Reject plan inputs that drift from the selected frozen live profile."""

    if profile is None:
        try:
            profile = live_track_profile(str(args.spec))
        except ValueError as exc:
            return [str(exc)]
    expected_config = dict(profile.frozen_config)
    expected_top_level = dict(profile.manifest_top_level)
    issues: list[str] = []
    if str(args.spec) != profile.spec:
        issues.append(f"plan --spec={args.spec!r}, expected {profile.spec!r}")
    expected_args: dict[str, float] = {
        "leverage": profile.venue_leverage,
        "max_margin_utilization": profile.max_margin_utilization,
        "max_gross_multiple": float(expected_config["max_total_gross"]),
        "long_buffer": float(expected_config["long_buffer"]),
        "cost_bps": float(expected_top_level["cost_bps"]),
        "min_rebalance_usdt": LIVE_MIN_REBALANCE_USDT,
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
                    f"plan short_buffer={raw_short_buf!r}, expected non-negative number"
                )
            else:
                if not isfinite(short_buf_val) or short_buf_val < 0.0:
                    issues.append(f"plan short_buffer={short_buf_val!r}, expected >= 0")
    expected_stop_pct = expected_config.get("short_stop_loss_pct")
    if expected_stop_pct is not None:
        expected_args["short_stop_loss_pct"] = float(expected_stop_pct)
    else:
        raw_stop_pct = getattr(args, "short_stop_loss_pct", None)
        if raw_stop_pct is not None:
            issues.append(f"plan short_stop_loss_pct={raw_stop_pct!r}, expected None")
    for name, expected_value in expected_args.items():
        raw_actual = getattr(args, name, None)
        if raw_actual is None:
            issues.append(
                f"plan {name}={raw_actual!r}, expected {float(expected_value):g}"
            )
            continue
        try:
            actual_value = float(raw_actual)
        except (TypeError, ValueError):
            issues.append(
                f"plan {name}={raw_actual!r}, expected {float(expected_value):g}"
            )
            continue
        if (
            not isfinite(actual_value)
            or abs(actual_value - float(expected_value)) > 1e-9
        ):
            issues.append(
                f"plan {name}={actual_value:g}, expected {float(expected_value):g}"
            )
    return issues


def _manifest_spec_issues(
    manifest: dict[str, Any], args: argparse.Namespace
) -> list[str]:
    """Compare a plan manifest with the selected profile, independent of CLI."""

    try:
        profile = live_track_profile(str(args.spec))
    except ValueError as exc:
        return [str(exc)]
    issues = _profile_argument_issues(args, profile=profile)
    issues.extend(
        manifest_spec_issues(
            manifest,
            expected_spec=profile.spec,
            expected_frozen_config=dict(profile.frozen_config),
            expected_top_level=dict(profile.manifest_top_level),
        )
    )
    return issues


def _offline_market_override_issue(args: argparse.Namespace) -> str | None:
    """Reject fixture market data when reading the real account."""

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


def venue_paths(
    profile: LiveTrackProfile,
    args: argparse.Namespace,
) -> tuple[LiveTrackProfile, Path]:
    """Keep the legacy defaults and scope custom roots just like reports/."""
    scoped = profile
    report = profile.live_dir
    if args.venue != "bitget":
        suffix = f"_{args.venue}" + ("_paper" if args.paper_sim else "")
        scoped = replace(profile, state_prefix=profile.state_prefix + suffix)
        report = profile.signal_dir.with_name(
            profile.signal_dir.name + suffix + ("" if args.paper_sim else "_live")
        )
    root = args.output_dir
    if root is not None:
        report = root if root.name == report.name else root / report.name
    return scoped, report


_REPORT_ROLES = {
    "journal.csv": "journal_file",
    "prepared.json": "prepared_receipt",
    "capital_flows.csv": "capital_flows_file",
    "capital_handoff.json": "handoff",
    "dashboard_snapshot.json": "dashboard",
    "prior_track_order_registry.json": "registry",
    "plan.json": "plan",
    "preview.json": "preview",
    "latest.json": "latest",
    "reconcile.json": "reconcile",
}
_STATE_ROLES = {
    "execution_state.json": "execution_state_file",
    "plan_state.json": "plan_state_file",
    "execution.kill": "kill_switch",
    "execution.lock": "lock_file",
}


def check_venue_paths(args: argparse.Namespace, *, report_role: str) -> None:
    """Validate both supplied paths and their destinations before any I/O."""
    profile = live_track_profile(args.spec)
    scoped, report = venue_paths(profile, args)
    planning = report_role == "plan"
    roles = {
        name: getattr(args, name, None)
        for name in (
            "execution_state_file",
            "journal_file",
            "kill_switch",
            "lock_file",
            "output_dir",
            "prepared_receipt",
            "capital_flows_file",
            "targets_file",
            "manifest_file",
            "symbol_map",
            "prices_file",
            "account_file",
            "instruments_file",
            "panel",
            "raw_dir",
        )
    }
    roles["plan_state_file" if planning else "execution_state_file"] = args.state_file
    roles[report_role] = args.json_out
    if not planning and args.venue == "bitget":
        roles["handoff"] = args.json_out.with_name("capital_handoff.json")
    # A custom switch augments this path, even when a different file is supplied.
    canonical_kill = scoped.state_path("execution.KILL")
    if roles["kill_switch"] != canonical_kill:
        roles["canonical_kill"] = canonical_kill
    check_artifact_paths(
        roles,
        selected_venue=args.venue,
        report=report,
        state_prefix=scoped.state_prefix,
    )


def check_artifact_paths(
    roles: Mapping[str, Path | None],
    *,
    selected_venue: str,
    report: Path,
    state_prefix: str = "",
) -> None:
    """Check resolved names and existing file identities before reading or publishing."""
    frozen = {"targets_file", "manifest_file", "prices_file"}
    reports: set[str] = set()
    signals: set[str] = set()
    prefixes: set[str] = set()
    for track in LIVE_TRACK_PROFILES.values():
        signals.add(track.signal_dir.name)
        reports.add(track.live_dir.name)
        prefixes.add(track.state_prefix)
        for venue in SUPPORTED_VENUES:
            if venue != "bitget":
                for mode in ("live", "paper"):
                    reports.add(f"{track.signal_dir.name}_{venue}_{mode}")
                    prefixes.add(
                        f"{track.state_prefix}_{venue}"
                        + ("_paper" if mode == "paper" else "")
                    )

    seen: dict[Path | tuple[int, int], str] = {}
    for role, path in roles.items():
        if path is None:
            continue
        actual_role = "kill_switch" if role == "canonical_kill" else role
        resolved = path.resolve()
        keys: list[Path | tuple[int, int]] = [resolved]
        try:
            info = resolved.stat()
        except (FileNotFoundError, NotADirectoryError):
            pass
        else:
            keys.append((info.st_dev, info.st_ino))
            if info.st_nlink > 1 and not resolved.is_dir():
                raise ValueError(f"multiply linked {role} is unsafe: {path}")
        for key in keys:
            other = seen.setdefault(key, actual_role)
            if other != actual_role:
                raise ValueError(f"overlapping {role} and {other}: {path}")
        for candidate in {path.absolute(), resolved}:
            parts = {part.casefold() for part in candidate.parts}
            name = candidate.name.casefold()
            if parts & (reports - {report.name}):
                raise ValueError(f"reserved venue/track report path: {path}")
            if parts & signals and actual_role not in frozen:
                raise ValueError(f"reserved signal path: {path}")
            if "derivatives_track_live" in parts and (
                selected_venue != "bitget" or actual_role != "capital_flows_file"
            ):
                raise ValueError(f"reserved Bitget report path: {path}")
            if name == "derivatives_execution.lock" and (
                selected_venue != "bitget" or actual_role != "lock_file"
            ):
                raise ValueError(f"reserved Bitget lock path: {path}")
            if (
                report.name in parts
                and name in _REPORT_ROLES
                and _REPORT_ROLES[name] != actual_role
            ):
                raise ValueError(f"reserved report role: {path}")
            for suffix, expected in _STATE_ROLES.items():
                prefix = name.removesuffix("_" + suffix)
                if (
                    prefix != name
                    and prefix in prefixes
                    and (prefix != state_prefix or actual_role != expected)
                ):
                    raise ValueError(f"reserved state path: {path}")


def _paper_contracts(
    venue: str, metadata: pd.DataFrame, prices: Mapping[str, Any] | None = None,
) -> list[VenueContractMeta]:
    """Synthetic, deterministic grids. No transport or credentials are used."""
    suffix = {"gate": "_USDT", "okx": "-USDT-SWAP"}.get(venue, "USDT")
    contracts: list[VenueContractMeta] = []
    for base in sorted(set(metadata["symbol"])):
        if not base.isascii() or not base.isalnum():
            continue
        whole = venue in {"gate", "okx"}
        raw_price = (prices or {}).get(base + "USDT", (prices or {}).get(base + suffix, 100.0))
        price = _finite_float(raw_price, base + "USDT", positive=True)
        # Keep at least ten significant digits, including both sides of the 1 bp spread.
        tick = Decimal(1).scaleb(min(-8, Decimal(str(price)).adjusted() - 10))
        contracts.append(
            VenueContractMeta(
                venue=venue,
                symbol=base + suffix,
                base_asset=base,
                quote_asset="USDT",
                price_divisor=1,
                contract_multiplier=0.001 if whole else 1,
                qty_step=1 if whole else 0.001,
                tick_size=float(tick),
                min_qty=1 if whole else 0.001,
                min_notional=1,
                funding_interval_hours=8,
                is_active=True,
                raw={"instCategory": "1"} if venue == "okx" else {},
            )
        )
    return contracts


@dataclass(frozen=True)
class _VenueContractSpec(ContractSpec):
    max_limit_notional_usd: float | None = None


def _venue_spec(meta: VenueContractMeta) -> ContractSpec:
    """Use the intersection of the limit and market grids for routable children."""
    lots = meta.lots
    unit = meta.base_unit
    tick = Decimal(str(meta.tick_size)) / Decimal(str(meta.price_divisor))
    if lots.step <= 0 or tick <= 0 or lots.minimum <= 0:
        raise ValueError(f"incomplete {meta.venue} contract grid for {meta.symbol}")
    # Any passive remainder may need a market sweep. A common integer lot
    # avoids private-side rounding even for non-divisible steps (.02, .03).
    scale = 10 ** max(
        0,
        -int(lots.step.as_tuple().exponent),
        -int(lots.market_step.as_tuple().exponent),
    )
    step = Decimal(lcm(int(lots.step * scale), int(lots.market_step * scale))) / scale
    return _VenueContractSpec(
        symbol=meta.base_asset + "USDT",
        min_order_qty=float(max(lots.minimum, lots.market_minimum) * unit),
        quantity_multiplier=float(step * unit),
        price_multiplier=float(tick),
        min_order_usdt=meta.min_notional,
        close_only=not meta.is_active,
        max_order_qty=meta.max_order_qty,
        max_market_order_qty=getattr(meta, "max_market_order_qty", None),
        max_limit_notional_usd=getattr(meta, "max_limit_notional_usd", None),
    )


@dataclass(frozen=True)
class VenueMarket:
    """Bridge exchange-native market identifiers to the trading client's symbols."""

    public: VenuePublicClient | None
    symbols: LiveSymbolMap
    contracts: dict[str, VenueContractMeta]
    paper_books: dict[str, tuple[float, float]]
    max_age_seconds: float

    @classmethod
    def load(
        cls,
        args: argparse.Namespace,
        public: VenuePublicClient | None,
        book: pd.DataFrame | None = None,
        *,
        paper_account: Mapping[str, Any] | None = None,
    ) -> VenueMarket:
        metadata = pd.read_csv(args.symbol_map, dtype=str, keep_default_na=False)
        if "coin_id" not in metadata:
            raise ValueError("venue symbol map requires coin_id")
        metadata["coin_id"] = metadata["coin_id"].str.strip().str.lower()
        if "symbol" not in metadata:
            if "panel_symbol" in metadata:
                metadata["symbol"] = metadata["panel_symbol"]
            elif "bitget_symbol" in metadata:
                metadata["symbol"] = metadata["bitget_symbol"].str.removesuffix("USDT")
            else:
                metadata["symbol"] = metadata["coin_id"]
        metadata["symbol"] = metadata["symbol"].str.strip().str.upper()
        if public is None:
            if not args.paper_sim or book is None:
                raise ValueError("missing public venue client")
            assets = {str(asset).strip().lower() for asset in book["asset"]}
            if paper_account:
                assets.update(paper_account["assets"])
            metadata = metadata[metadata["coin_id"].isin(assets)]
            prices = json.loads(args.prices_file.read_text()) if args.prices_file else None
            rows = _paper_contracts(args.venue, metadata, prices)
        else:
            rows = public.fetch_contracts()
        native, selected = build_venue_symbol_map(
            args.venue,
            rows,
            metadata,
            include_inactive_for_close=True,
        )
        names = {key: meta.base_asset + "USDT" for key, meta in selected.items()}
        if len(set(names.values())) != len(names):
            raise ValueError("ambiguous canonical venue symbols")
        symbols = LiveSymbolMap(
            {asset: names[key] for asset, key in native.items()},
            {names[key]: asset for key, asset in native.canonical_by_symbol.items()},
        )
        contracts = {names[key]: meta for key, meta in selected.items()}
        books: dict[str, tuple[float, float]] = {}
        if public is None:
            for symbol, meta in contracts.items():
                price = (
                    100.0
                    if prices is None
                    else _finite_float(
                        prices.get(symbol, prices.get(meta.symbol)),
                        symbol,
                        positive=True,
                    )
                )
                mid = Decimal(str(price))
                books[symbol] = float(mid * Decimal("0.9999")), float(mid * Decimal("1.0001"))
        return cls(
            public,
            symbols,
            contracts,
            books,
            float(getattr(args, "max_quote_age_seconds", LIVE_MAX_QUOTE_AGE_SECONDS)),
        )

    def require_active_targets(self, targets: Mapping[str, float]) -> None:
        for asset in targets:
            if not self.contracts[self.symbols[asset]].is_active:
                raise SystemExit(f"target contract for {asset} is close-only")

    def specs(self) -> dict[str, ContractSpec]:
        return {
            asset: _venue_spec(self.contracts[key])
            for asset, key in self.symbols.items()
        }

    def fetch_quotes(
        self,
        symbols: set[str],
        *,
        required_symbols: set[str] | None = None,
    ) -> dict[str, ExecutionQuote]:
        required = symbols if required_symbols is None else required_symbols
        if required != symbols:
            # Keep optional depth failures (including whole-request failures)
            # out of the required batch. Held legs can use their venue mark.
            result = self.fetch_quotes(required)
            for key in sorted(symbols - required):
                if key in self.contracts:
                    try:
                        result.update(self.fetch_quotes({key}))
                    except QuoteError:
                        continue
            return result
        if not symbols:
            return {}
        if self.public is None:
            stamp = pd.Timestamp.now(tz="UTC")
            return {
                key: ExecutionQuote(
                    key,
                    (bid + ask) / 2,
                    (bid + ask) / 2,
                    bid,
                    ask,
                    1e6,
                    1e6,
                    stamp,
                    stamp,
                )
                for key, (bid, ask) in self.paper_books.items()
                if key in symbols
            }
        try:
            native = {self.contracts[key].symbol: key for key in symbols}
            quotes = self.public.fetch_execution_quotes(native)
            books = self.public.fetch_order_books(native)
            require_fresh_quotes(quotes, native, max_age_seconds=self.max_age_seconds)
            require_fresh_order_books(
                books, native, max_age_seconds=self.max_age_seconds
            )
        except (KeyError, OrderBookError, ValueError, requests.RequestException) as exc:
            raise QuoteError(str(exc)) from exc
        result = {}
        for name, key in native.items():
            quote, book = quotes[name], books[name]
            if not book.bids or not book.asks:
                raise QuoteError(f"invalid venue snapshot for {name}")
            bid, ask = book.bids[0], book.asks[0]
            if not (0 < bid.price < ask.price and bid.size > 0 and ask.size > 0):
                raise QuoteError(f"invalid venue book for {name}")
            result[key] = replace(
                quote,
                symbol=key,
                bid_price=bid.price,
                ask_price=ask.price,
                bid_size=bid.size,
                ask_size=ask.size,
                observed_at=min(quote.observed_at, book.observed_at),
                received_at=min(quote.received_at, book.received_at),
            )
        return result

    def snapshot(
        self,
        session: requests.Session,
        symbols: set[str],
        *,
        required_symbols: set[str],
        max_age_seconds: float,
        spread_warning_bps: float = 50.0,
        mark_deviation_warning_bps: float = 100.0,
    ) -> tuple[dict[str, float], dict[str, ExecutionQuote], list[str]]:
        return _live_quote_snapshot(
            session,
            symbols,
            required_symbols=required_symbols,
            max_age_seconds=max_age_seconds,
            spread_warning_bps=spread_warning_bps,
            mark_deviation_warning_bps=mark_deviation_warning_bps,
            fetcher=lambda _session, wanted, **_: self.fetch_quotes(
                wanted, required_symbols=required_symbols
            ),
        )

    def refresh(self, symbol: str) -> ExecutionQuote:
        quotes = self.fetch_quotes({symbol})
        require_fresh_quotes(quotes, {symbol}, max_age_seconds=self.max_age_seconds)
        return quotes[symbol]


def paper_starting_equity(
    args: argparse.Namespace, state: Mapping[str, Any] | None, plan_path: Path | None
) -> float:
    saved = (state or {}).get("paper_account")
    override = getattr(args, "equity", None)
    if saved is not None:
        # Version-one snapshots without this field always started at 1000.
        equity = float(saved.get("initial_equity", 1000.0))
        if override is not None and float(override) != equity:
            raise ValueError("paper equity override conflicts with the existing checkpoint")
    else:
        if override is None and plan_path is not None and plan_path.is_file():
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            if (plan.get("paper_sim") and plan.get("spec") == args.spec
                    and plan.get("venue") == args.venue):
                override = plan.get("initial_equity")
        equity = 1000.0 if override is None else float(override)
    if not isfinite(equity) or equity <= 0:
        raise ValueError("paper equity must be finite and positive")
    return equity


def restore_paper_account(
    client: DryRunVenueTradingClient, state: Mapping[str, Any],
    books: Mapping[str, tuple[float, float]] | None = None,
) -> None:
    """Rehydrate only the local simulator's data, never a transport or credentials."""
    if not state:
        for symbol, book in (books or {}).items():
            client.set_book(symbol, *book)
        return
    saved = state.get("paper_account")
    if (
        not isinstance(saved, dict)
        or saved.get("venue") != client.venue
        or saved.get("version") != 1
    ):
        raise ValueError("missing or incompatible paper account checkpoint")
    client._balance = Decimal(saved["balance"])
    client._serial = int(saved["serial"])
    client._levels = {s: Decimal(v) for s, v in saved["levels"].items()}
    client._configured.update(client._levels)
    client._legs = {
        symbol: _Leg(Decimal(qty), Decimal(entry), Decimal(margin))
        for symbol, (qty, entry, margin) in saved["legs"].items()
    }
    client._receipts = {row["orderId"]: row for row in saved["orders"]}
    client._stops = {row["orderId"]: row for row in saved["stops"]}
    client._stop_history = list(saved.get("stop_history", []))
    for row in (*client._receipts.values(), *client._stops.values()):
        symbol = row["symbol"]
        if symbol in client._contracts:
            client._remember(
                client._contract(symbol), row["orderId"], row.get("clientOid", "")
            )
    for oid, item in saved["resting"].items():
        client._resting[oid] = _Order(
            client._contract(item["symbol"]),
            item["side"],
            Decimal(item["size"]),
            Decimal(item["price"]) if item["price"] else None,
            item["tif"],
            item["reduce"],
            item["client"],
            Decimal(item["stop"]) if item["stop"] else None,
            item["take_profit"],
            item.get("margin_mode", "isolated"),
        )
    # A book update can trigger stops or match resting orders. Apply it once,
    # only after their positions, IDs and receipts are restored.
    for symbol, book in (books or {}).items():
        client.set_book(symbol, *book)
    if not client._legs.keys() <= client._books.keys():
        raise ValueError("missing contract for held paper position")


def load_symbol_map(path: Path) -> LiveSymbolMap:
    """Load the live asset -> contract map, excluding unusable rows.

    A rebrand can leave two CMC ids pointing at one exchange contract
    (MATIC/POL).  A venue position only identifies the contract, so the
    reverse mapping must have exactly one canonical asset.  Prefer the row
    whose reason is ``direct`` and drop alias-only duplicates; if that still
    leaves an ambiguity, fail closed rather than silently choosing one.
    Missing contracts have an empty symbol and must never become ``"NAN"``.
    """

    frame = pd.read_csv(path)
    if not {"coin_id", "bitget_symbol"}.issubset(frame.columns):
        raise SystemExit(f"symbol map {path} needs coin_id and bitget_symbol columns")
    if "reason" not in frame.columns:
        frame["reason"] = ""

    by_symbol: dict[str, list[dict[str, object]]] = {}
    assets: dict[str, str] = {}
    seen_coin_ids: set[str] = set()
    for record in frame.to_dict("records"):
        coin_id = str(record.get("coin_id") or "").strip()
        if not coin_id or coin_id.lower() == "nan":
            continue
        raw_symbol = record.get("bitget_symbol")
        if raw_symbol is None or pd.isna(raw_symbol):
            continue
        symbol = str(raw_symbol).strip().upper()
        if not symbol or symbol == "NAN":
            continue
        if coin_id in seen_coin_ids:
            raise SystemExit(
                f"symbol map {path} contains duplicate coin_id {coin_id!r}"
            )
        seen_coin_ids.add(coin_id)
        status = str(record.get("contract_status") or "normal").strip().lower()
        if status != "normal":
            continue
        # The original Terra chain and the re-launched LUNA contract are distinct.
        # A legacy CSV may still describe the pre-fork ticker as a direct match.
        if coin_id.lower() in {"terra-luna", "terra-luna-2"}:
            expected = {base + "USDT" for base in asset_candidates(coin_id.lower(), "")}
            if symbol not in expected:
                raise SystemExit(f"symbol map {path}: {coin_id} cannot resolve to {symbol}")
        by_symbol.setdefault(symbol, []).append(record)
        assets[coin_id] = symbol

    canonical: dict[str, str] = {}
    for symbol, candidates in by_symbol.items():
        direct = [
            record
            for record in candidates
            if str(record.get("reason") or "").strip().lower() == "direct"
        ]
        eligible = direct or candidates
        if len(eligible) != 1:
            ids = ", ".join(sorted(str(record.get("coin_id")) for record in eligible))
            raise SystemExit(
                f"symbol map {path} maps {symbol} ambiguously to {len(eligible)} coin ids: {ids}"
            )
        coin_id = str(eligible[0].get("coin_id") or "").strip()
        canonical[symbol] = coin_id
    return LiveSymbolMap(assets, canonical)


def symbol_to_asset_index(symbols_by_asset: Mapping[str, str]) -> dict[str, str]:
    """Return a fail-closed venue symbol -> model asset index."""

    canonical = getattr(symbols_by_asset, "canonical_by_symbol", None)
    if isinstance(canonical, dict):
        canonical_index = {
            str(symbol).strip().upper(): str(asset)
            for symbol, asset in canonical.items()
            if str(symbol).strip()
        }
        for symbol, asset in canonical_index.items():
            mapped_symbol = str(symbols_by_asset.get(asset, "")).strip().upper()
            if mapped_symbol != symbol:
                raise ValueError(
                    f"canonical venue symbol {symbol} maps to {asset!r}, "
                    f"whose forward symbol is {mapped_symbol or '<missing>'!r}"
                )
        return canonical_index

    index: dict[str, str] = {}
    for asset, raw_symbol in symbols_by_asset.items():
        symbol = str(raw_symbol).strip().upper()
        if not symbol:
            continue
        previous = index.get(symbol)
        if previous is not None and previous != asset:
            raise ValueError(
                f"venue symbol {symbol} maps to multiple assets: {previous}, {asset}"
            )
        index[symbol] = asset
    return index


def canonical_asset_for(
    symbols_by_asset: dict[str, str] | LiveSymbolMap,
    asset: str,
) -> str:
    """Return the executable asset id for a possible CMC rebrand alias."""

    key = str(asset).strip().lower()
    if isinstance(symbols_by_asset, LiveSymbolMap):
        return symbols_by_asset.canonical_asset(key)
    return key


def _target_event_is_fresh(
    signal_date: pd.Timestamp, signal_end_date: pd.Timestamp | None
) -> bool:
    """Whether the latest target row belongs to the latest evaluated day."""

    if signal_end_date is None:
        return False
    return bool(
        pd.Timestamp(signal_date).date() == pd.Timestamp(signal_end_date).date()
    )


def _read_plan_state(path: Path) -> dict[str, Any] | None:
    """Read the execution state used by the pre-market event guard."""

    state_path = Path(path)
    if not state_path.is_file():
        return None
    try:
        payload = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(
            f"execution state could not be read: {state_path}: {exc}"
        ) from exc
    if not isinstance(payload, dict):
        raise SystemExit(f"execution state is not a JSON object: {state_path}")
    return payload


def _target_event_restatement_issue(
    state: Mapping[str, object],
    *,
    spec: str,
    signal_date: pd.Timestamp,
    target_identity: str,
    signal_end_date: pd.Timestamp | None,
) -> str | None:
    """Reject a historical target before any market or venue access.

    A fresh target may advance the active event to a newer signal date.  The
    same signal date, however, must keep one immutable target identity.  A
    missed older target is not caught up; it is surfaced as stale instead.
    """

    state_issue = execution_state_track_issue(state, spec)
    if state_issue is not None:
        return f"execution state does not belong to {spec}: {state_issue}"
    event = state.get("active_event")
    if not isinstance(event, Mapping):
        return None
    raw_event_signal = event.get("signal_date")
    if raw_event_signal in (None, ""):
        return "execution state active_event has no signal_date"
    try:
        event_day = pd.Timestamp(str(raw_event_signal)).date()
        target_day = pd.Timestamp(signal_date).date()
    except (TypeError, ValueError):
        return f"execution state active_event has invalid signal_date: {raw_event_signal!r}"
    event_identity = str(event.get("targets_sha256") or "")
    target_identity = str(target_identity or "")
    if signal_end_date is not None:
        manifest_day = pd.Timestamp(signal_end_date).date()
        if target_day > manifest_day:
            return (
                "pending target ledger/manifest snapshot is inconsistent: "
                f"target={target_day}, active={event_day}, manifest={manifest_day}"
            )
    if event_day == target_day:
        if event_identity != target_identity:
            return (
                "stale target event: frozen target was restated for "
                f"signal_date={target_day}, active={event_identity!r}, "
                f"target={target_identity!r}"
            )
        return None
    if event_day < target_day:
        # Matches execute_live_plan.py's ``plan_mode == "execute"``: an
        # event-driven ledger only appends rows when the book changes, so a
        # newer unapplied target event (active_day < target_day <= manifest_day)
        # is valid to execute at current equity even after data advances.
        return None
    return (
        "stale target event: active event is newer than the target book "
        f"(target={target_day}, active={event_day})"
    )


def _signed_event_target_quantities(
    active_event: Mapping[str, Any],
    symbols_by_asset: Mapping[str, str],
    stopped_symbols: Mapping[str, object],
    *,
    expected_weights: Mapping[str, float] | None = None,
) -> dict[str, float]:
    """Validate the frozen event once for both preview and execution."""

    raw_weights = active_event.get("target_weights")
    if not isinstance(raw_weights, dict):
        raise ValueError("active_event target_weights is missing")
    if expected_weights is not None and not float_mapping_close(
        raw_weights, expected_weights
    ):
        raise ValueError("active_event target_weights differ from the target book")
    weights = {
        str(asset): _finite_float(value, f"active_event weight for {asset}")
        for asset, value in raw_weights.items()
    }
    if not isinstance(active_event.get("target_quantities"), dict):
        raise ValueError("active_event has no frozen target quantities")
    quantities = effective_event_target_quantities(active_event)
    by_symbol = symbol_to_asset_index(symbols_by_asset)
    stopped = {str(symbol).upper() for symbol in stopped_symbols}
    result: dict[str, float] = {}
    for raw_symbol, raw_quantity in quantities.items():
        symbol = str(raw_symbol).upper()
        asset = by_symbol.get(symbol)
        if asset is None or asset not in weights or abs(weights[asset]) <= 1e-15:
            raise ValueError(
                f"active_event quantity {symbol!r} has no matching target asset"
            )
        if asset in result:
            raise ValueError(f"active_event maps multiple quantities to asset {asset}")
        quantity = _finite_float(raw_quantity, f"active_event quantity for {symbol}")
        weight = weights[asset]
        was_stopped = symbol in stopped and weight < 0.0
        if quantity < 0 or (
            quantity == 0
            and not was_stopped
            and active_event.get("risk_overlay") is None
        ):
            raise ValueError(f"active_event quantity for {symbol} is invalid")
        result[asset] = 0.0 if was_stopped else (-quantity if weight < 0 else quantity)
    for asset, weight in weights.items():
        if abs(weight) > 1e-15 and asset not in result:
            raise ValueError(
                f"active_event has no frozen quantity for target asset {asset!r}"
            )
    return result


def _active_event_plan_quantities(
    state_path: Path,
    *,
    spec: str,
    signal_date: pd.Timestamp,
    target_identity: str,
    targets: Mapping[str, float],
    symbols_by_asset: Mapping[str, str],
    state: dict[str, Any] | None = None,
) -> tuple[dict[str, float] | None, bool]:
    """Return frozen quantities when the persisted event owns this target book.

    A planner without a state file cannot know whether an unchanged target row
    is a new event or the same event drifting with prices.  The executor has
    that information in ``active_event``; this helper applies the same rule to
    the manual planner so its margin preview cannot silently use a fresh
    equity-weighted target instead of the frozen event quantities.
    """

    if state is None:
        state = _read_plan_state(state_path)
    if state is None:
        return None, False
    issue = execution_state_track_issue(state, spec)
    if issue is not None:
        raise SystemExit(f"execution state does not belong to {spec}: {issue}")
    event = state.get("active_event")
    if not isinstance(event, dict):
        return None, False
    event_signal = str(event.get("signal_date") or "")
    expected_signal = str(pd.Timestamp(signal_date).date())
    if event_signal != expected_signal:
        raise SystemExit(
            "execution state active_event signal_date does not match the target book: "
            f"state={event_signal!r}, target={expected_signal!r}"
        )
    event_identity = str(event.get("targets_sha256") or "")
    if event_identity != str(target_identity):
        raise SystemExit(
            "execution state active_event targets_sha256 does not match the target book: "
            f"state={event_identity!r}, target={str(target_identity)!r}"
        )
    stopped = event.get("stopped_symbols", {})
    if not isinstance(stopped, dict):
        raise SystemExit("execution state active_event stopped_symbols is invalid")
    try:
        quantities = _signed_event_target_quantities(
            event,
            symbols_by_asset,
            stopped,
            expected_weights=targets,
        )
    except ValueError as exc:
        raise SystemExit(f"execution state {exc}") from exc
    status = str(event.get("position_status") or "")
    if status not in {"ok", "partial"}:
        raise SystemExit("execution state active_event position_status is invalid")
    return quantities, status == "partial"


def target_weights_from_book(
    book: pd.DataFrame,
    symbols_by_asset: dict[str, str] | LiveSymbolMap,
    *,
    spec: str | None = None,
) -> dict[str, float]:
    """Build signed target weights after resolving venue-contract aliases."""

    if spec is not None:
        require_target_direction(book, spec)
    targets: dict[str, float] = {}
    for record in book.to_dict("records"):
        source_asset = str(record.get("asset") or "").strip().lower()
        if not source_asset:
            raise ValueError("target book contains an empty asset")
        try:
            weight = float(record["target_weight"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"target weight for {source_asset!r} is invalid") from exc
        if not isfinite(weight):
            raise ValueError(f"target weight for {source_asset!r} is not finite")
        if abs(weight) <= 0.0:
            continue
        asset = canonical_asset_for(symbols_by_asset, source_asset)
        targets[asset] = targets.get(asset, 0.0) + weight
    return targets


def missing_asset_mappings(
    symbols_by_asset: dict[str, str] | LiveSymbolMap,
    required_assets: Iterable[str],
) -> list[str]:
    """Return required model assets that have no normal Bitget contract."""

    known = {str(asset).strip().lower() for asset in symbols_by_asset}
    return sorted(
        str(asset).strip().lower()
        for asset in required_assets
        if str(asset).strip().lower() not in known
    )


def _apply_equity_floor(
    plan: Any,
    *,
    floor_usdt: float,
) -> tuple[Any, list[Any]]:
    """Keep exits enabled but suppress new/increased exposure below the floor."""

    blocked = [order for order in plan.orders if not order.reduce_only]
    if plan.equity >= floor_usdt or not (blocked or plan.margin_intents):
        return plan, []
    filtered = replace(
        plan,
        orders=[order for order in plan.orders if order.reduce_only],
        margin_intents=[],
        warnings=[
            *plan.warnings,
            (
                f"account equity {plan.equity:.2f} USDT is below the "
                f"{floor_usdt:.2f} USDT floor; only risk-reducing orders are allowed"
            ),
        ],
    )
    return filtered, blocked


def load_account_file(path: Path) -> AccountState:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    positions: dict[str, PositionState] = {}
    if not isinstance(payload, dict) or not isinstance(
        payload.get("positions", []), list
    ):
        raise ValueError("invalid account snapshot or positions array")
    seen_symbols: set[str] = set()
    for record in payload.get("positions", []):
        if not isinstance(record, dict):
            raise ValueError("position must be an object")
        asset = str(record.get("asset") or "").strip().lower()
        symbol = str(record.get("symbol", asset.upper()) or "").strip().upper()
        if not asset or not symbol or asset in positions or symbol in seen_symbols:
            raise ValueError("position has an empty or duplicate asset or symbol")
        seen_symbols.add(symbol)
        side = str(record.get("side", "long")).strip().lower()
        if side not in {"long", "short"}:
            raise ValueError(f"{asset} side must be 'long' or 'short': {side!r}")
        positions[asset] = PositionState(
            asset=asset,
            symbol=symbol,
            side=side,
            size=_finite_float(record["size"], f"{asset} size", positive=True),
            entry_price=_finite_float(
                record["entry_price"], f"{asset} entry_price", positive=True
            ),
            mark_price=_finite_float(
                record["mark_price"], f"{asset} mark_price", positive=True
            ),
            margin=_finite_float(record["margin"], f"{asset} margin", positive=True),
        )
    as_of = None
    if payload.get("as_of") is not None:
        as_of = pd.Timestamp(payload["as_of"])
        if pd.isna(as_of):
            raise ValueError("account snapshot as_of is invalid")
        as_of = (
            as_of.tz_localize("UTC") if as_of.tz is None else as_of.tz_convert("UTC")
        )
    return AccountState(
        equity=_finite_float(payload.get("equity"), "equity"),
        available_margin=_finite_float(
            payload.get("available_margin"), "available_margin"
        ),
        positions=positions,
        as_of=as_of,
    )


def account_state_from_bitget(
    client: LiveTradingClient, symbols_by_asset: dict[str, str]
) -> AccountState:
    assets = client.account_assets()
    usdt_rows = [
        row
        for row in assets.get("assets", [])
        if isinstance(row, dict) and str(row.get("coin", "")).strip().upper() == "USDT"
    ]
    if len(usdt_rows) != 1:
        raise ValueError("account assets must have exactly one USDT available balance")
    usdt = usdt_rows[0]
    if assets.get("usdtEquity") is not None:
        equity = _finite_float(assets.get("usdtEquity"), "account usdtEquity")
    elif assets.get("accountEquity") is not None:
        equity = _finite_float(assets.get("accountEquity"), "account accountEquity")
    else:
        raise ValueError("account assets contain neither usdtEquity nor accountEquity")
    available = _finite_float(usdt.get("available"), "USDT available")
    by_symbol = symbol_to_asset_index(symbols_by_asset)
    positions: dict[str, PositionState] = {}
    unknown: set[str] = set()
    for row in client.current_positions():
        symbol = str(row.get("symbol") or "").upper()
        if not symbol:
            raise ValueError("venue position row has no symbol")
        raw_total = _finite_float(row.get("total"), f"{symbol} total")
        total = abs(raw_total)
        if total <= 0.0:
            continue
        asset = by_symbol.get(symbol)
        if asset is None:
            unknown.add(symbol or "<empty-symbol>")
            continue
        if asset in positions:
            raise RuntimeError(
                f"multiple venue positions map to asset {asset!r}; hedge-mode/duplicate rows "
                "need explicit review before planning"
            )
        reported_side = str(row.get("posSide") or "").lower()
        if reported_side not in {"", "long", "short", "net"}:
            raise ValueError(f"{symbol} posSide is invalid: {reported_side!r}")
        side = (
            "short"
            if reported_side == "short"
            or (reported_side in {"", "net"} and raw_total < 0.0)
            else "long"
        )
        margin_value = row.get("positionBalance")
        if margin_value is None:
            margin_value = row.get("marginSize")
        if margin_value is None:
            margin_value = row.get("isolatedMargin")
        crossed = str(row.get("marginMode") or "").lower() in {"cross", "crossed"}
        positions[asset] = PositionState(
            asset=asset,
            symbol=symbol,
            side=side or "long",
            size=total,
            entry_price=_finite_float(
                row.get("avgPrice"), f"{symbol} avgPrice", positive=True
            ),
            mark_price=_finite_float(
                row.get("markPrice"), f"{symbol} markPrice", positive=True
            ),
            margin=0.0 if crossed else _finite_float(
                margin_value, f"{symbol} positionBalance", positive=True
            ),
        )
    if unknown:
        raise RuntimeError(
            "account has position(s) whose symbols are not in the frozen symbol map: "
            + ", ".join(sorted(unknown))
        )
    return AccountState(equity=equity, available_margin=available, positions=positions)


def _public_payload(session: requests.Session, url: str) -> dict[str, Any]:
    payload = get_json_with_retries(
        session,
        url,
        params={"category": "USDT-FUTURES"},
        timeout_seconds=30.0,
    )
    code = str(payload.get("code", ""))
    if code not in {"0", "00000"}:
        raise ValueError(f"Bitget {url} error {code}: {payload.get('msg', '')}")
    return payload


def fetch_public_instruments(session: requests.Session) -> list[dict[str, Any]]:
    payload = _public_payload(session, PUBLIC_INSTRUMENTS_URL)
    data = payload.get("data") or []
    if not isinstance(data, list):
        raise ValueError("Bitget instruments data is not a list")
    return [dict(row) for row in data if isinstance(row, dict)]


def fetch_public_prices(session: requests.Session) -> dict[str, float]:
    """Last price by Bitget symbol from the public UTA tickers endpoint."""

    payload = _public_payload(session, PUBLIC_TICKERS_URL)
    data = payload.get("data") or []
    if not isinstance(data, list):
        raise ValueError("Bitget tickers data is not a list")
    prices: dict[str, float] = {}
    for row in data:
        if not isinstance(row, dict):
            continue
        symbol = str(row.get("symbol", "")).upper()
        price = row.get("lastPrice") or row.get("markPrice") or row.get("price")
        try:
            number = float(price) if price is not None else 0.0
        except (TypeError, ValueError):
            continue
        if symbol and isfinite(number) and number > 0.0:
            prices[symbol] = number
    return prices


def spec_symbol_universe(
    symbols_by_asset: dict[str, str], targets: Iterable[str] = ()
) -> LiveSymbolMap:
    """Every asset whose venue contract the planner may need, asset -> symbol.

    Specs used to be resolved from today's target set alone.  A "go to cash"
    book has no targets at all, so the held leg had no contract and
    ``build_execution_plan`` raised ``KeyError: 'near'`` on the 2026-10-13 live
    run - the position stayed open on the one signal where the exit mattered
    most.  The account can hold any asset in the symbol map, so the contract
    set has to cover the whole map, plus a symbol fallback for a target the map
    does not know yet.
    """

    universe = {
        str(asset): str(symbol).upper() for asset, symbol in symbols_by_asset.items()
    }
    canonical = dict(getattr(symbols_by_asset, "canonical_by_symbol", {}) or {})
    for asset in targets:
        key = str(asset)
        if key not in universe:
            universe[key] = f"{key.upper()}USDT"
            canonical.setdefault(universe[key], key)
    if not canonical:
        counts: dict[str, int] = {}
        for symbol in universe.values():
            counts[symbol] = counts.get(symbol, 0) + 1
        canonical = {
            symbol: asset
            for asset, symbol in universe.items()
            if counts.get(symbol) == 1
        }
    return LiveSymbolMap(universe, canonical)


def _on_venue_grid(value: object, precision: int) -> bool:
    """Check the venue's declared decimal step before any float rounding."""

    try:
        step = Decimal(str(value))
        unit = Decimal(1).scaleb(-precision)
        return step.is_finite() and step > 0 and step == step.quantize(unit)
    except (DecimalException, OverflowError):
        return False


def _validate_v3_instrument_rows(
    rows: list[dict[str, Any]],
    symbols_by_asset: Mapping[str, str],
    *,
    targets: Mapping[str, float],
) -> None:
    """Reject a target on any RWA alias before account access, retaining the exit grid."""
    from atlas20.derivatives.mapping import is_rwa_contract

    restricted = {
        str(row.get("symbol") or "").strip().upper()
        for row in rows
        if isinstance(row, dict) and is_rwa_contract(row)
    }
    for asset, weight in targets.items():
        symbol = symbols_by_asset.get(asset, "").strip().upper()
        if weight and symbol in restricted:
            raise ValueError(f"{asset}: RWA contract {symbol} is close-only")


def specs_from_instruments(
    rows: list[dict[str, Any]], symbols_by_asset: Mapping[str, str]
) -> dict[str, ContractSpec]:
    """Return only complete, online perpetual specs from the venue snapshot.

    RWA instruments retain the venue grid exclusively for legacy CLOSE orders.
    ContractSpec.close_only is enforced by both the planner and executor.
    A symbol present but offline, non-perpetual or missing a required quantity
    grid must fail the live preflight instead of becoming a zero-step contract
    that appears tradeable.
    """

    by_symbol: dict[str, dict[str, Any] | None] = {}
    for instrument in rows:
        if not isinstance(instrument, dict):
            continue
        key = str(instrument.get("symbol", "")).strip().upper()
        by_symbol[key] = instrument if key not in by_symbol else None
    specs: dict[str, ContractSpec] = {}
    for asset, symbol in symbols_by_asset.items():
        row = by_symbol.get(symbol.upper())
        if row is None:
            continue
        if str(row.get("status") or "").strip().lower() != "online":
            continue
        if str(row.get("type") or "").strip().lower() != "perpetual":
            continue
        category = str(row.get("category") or UTA_CATEGORY).strip().upper()
        if category != UTA_CATEGORY:
            continue
        spec = ContractSpec.from_bitget_instrument(row)
        if (
            spec.quantity_multiplier <= 0.0
            or spec.min_order_qty <= 0.0
            or spec.min_order_usdt <= 0.0
            or spec.price_multiplier <= 0.0
            or spec.quantity_precision is None
            or spec.price_precision is None
            or not _on_venue_grid(
                row.get("quantityMultiplier"), spec.quantity_precision
            )
            or not (
                _on_venue_grid(row["priceEndStep"], 0)
                if row.get("priceEndStep") not in (None, "")
                else _on_venue_grid(row.get("priceMultiplier"), spec.price_precision)
            )
            or (
                spec.child_qty_cap is not None
                and spec.round_down_qty(spec.child_qty_cap) < spec.min_order_qty
            )
        ):
            continue
        specs[asset] = spec
    return specs


def target_gross_weight(targets: dict[str, float]) -> float:
    """Signed target weights summed as gross exposure."""

    return float(sum(abs(float(weight)) for weight in targets.values()))


def missing_contract_specs(
    specs: dict[str, ContractSpec],
    required_assets: Iterable[str],
) -> list[str]:
    """Required assets with no venue contract spec; live code must fail."""

    return sorted({str(asset) for asset in required_assets}.difference(specs))


def _fmt_money(value: float) -> str:
    return f"{value:,.2f}"


def format_execution_plan(
    plan: Any,
    *,
    signal_date: pd.Timestamp,
    execution_hint: pd.Timestamp,
    research_execution_hint: pd.Timestamp | None = None,
    signal_end_date: pd.Timestamp | None = None,
    spec: str = TRACKED_SPEC,
) -> str:
    event_line = f"最新事件 {signal_date.date()}（UTC）"
    if signal_end_date is not None:
        event_line += f" · 数据评估日 {signal_end_date.date()}（UTC）"
    lines = [
        f"Atlas20 实盘执行计划 · {spec}",
        f"{event_line} · 建议执行 {execution_hint.strftime('%Y-%m-%d %H:%M')} UTC "
        f"/ 北京 {(execution_hint + pd.Timedelta(hours=8)).strftime('%Y-%m-%d %H:%M')}",
        f"账户权益 {_fmt_money(plan.equity)} USDT（目标名义 "
        f"{_fmt_money(plan.expected_gross_notional)}，保证金 {_fmt_money(plan.expected_margin)}，"
        f"保证金率 {plan.target_margin_ratio:.1%}）",
        "",
        "今日调仓:",
    ]
    # Retained as a compatibility argument; live and research now share one
    # execution clock, so a second line would be misleading.
    del research_execution_hint
    if not plan.orders:
        lines.append("  无需调仓（已与目标一致或在最小下单量以内）")
    for order in plan.orders:
        verb = {"OPEN": "开仓", "INCREASE": "加仓", "REDUCE": "减仓", "CLOSE": "平仓"}[
            order.action
        ]
        lines.append(
            f"  {verb} {order.asset.upper()}：{order.side} {order.size:.8g} 枚"
            f"（名义 {_fmt_money(order.notional)} USDT @ {order.price:.8g}"
            f"{'，reduce-only' if order.reduce_only else ''}"
            f"{f'，止损 {order.stop_loss:.8g}' if order.stop_loss is not None else ''}）"
        )
    lines += ["", "保证金调整:"]
    if not plan.margin_intents:
        lines.append("  无需调整")
    for intent in plan.margin_intents:
        verb = "追加" if intent.operation == "add" else "撤出"
        lines.append(
            f"  {verb} {intent.asset.upper()} {_fmt_money(intent.amount)} USDT"
            f"（isolated · {intent.symbol} · {intent.pos_side}）"
        )
    if plan.warnings:
        lines += ["", "提示:"]
        lines += [f"  - {warning}" for warning in plan.warnings]
    lines += ["", "仅供手动执行；本消息不代替风控判断。"]
    return "\n".join(lines)


def _mark_plan_sent(path: Path, chat_id: str, key: str) -> None:
    state = _read_state(path)
    sent_keys = state.get("sent_keys")
    if not isinstance(sent_keys, dict):
        sent_keys = {}
    sent_keys[str(chat_id)] = key
    state["sent_keys"] = sent_keys
    state["last_sent_key"] = key
    state["sent_at"] = datetime.now(timezone.utc).isoformat()
    atomic_write_text(path, json.dumps(state, indent=2, sort_keys=True))


def main(argv: list[str] | None = None) -> None:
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
        "--funding",
        "--fetch-funding",
        action="store_true",
        help="include current funding for non-Bitget targets",
    )
    parser.add_argument("--spec", default=None)
    parser.add_argument("--targets-file", type=Path, default=None)
    parser.add_argument("--manifest-file", type=Path, default=None)
    parser.add_argument("--symbol-map", type=Path, default=DEFAULT_SYMBOL_MAP)
    parser.add_argument("--account-file", type=Path, default=None)
    parser.add_argument(
        "--equity",
        type=float,
        default=None,
        help="manual equity for a plan without positions",
    )
    parser.add_argument(
        "--live", action="store_true", help="read the account from the selected venue"
    )
    parser.add_argument("--leverage", type=float, default=None)
    parser.add_argument("--long-buffer", type=float, default=0.50)
    parser.add_argument("--short-buffer", type=float, default=0.50)
    parser.add_argument(
        "--short-stop-loss-pct",
        type=_optional_float_arg,
        default=_UNSET_FLOAT,
        help="attach a mark-price stop this far above each short entry ('none' disables)",
    )
    parser.add_argument(
        "--max-gross-multiple",
        type=float,
        default=None,
        help="hard cap on absolute target notional divided by account equity",
    )
    parser.add_argument(
        "--max-margin-utilization",
        type=float,
        default=None,
        help="portfolio isolated-margin utilization cap",
    )
    parser.add_argument(
        "--cost-bps", type=float, default=20.0, help="reserve for trading costs"
    )
    parser.add_argument(
        "--ioc-collar-bps",
        type=float,
        default=15.0,
        help="buy IOC price collar for risk preview",
    )
    parser.add_argument(
        "--min-rebalance-usdt", type=float, default=LIVE_MIN_REBALANCE_USDT
    )
    parser.add_argument(
        "--execution-mode",
        choices=("auto", "ioc_collar", "maker_first"),
        default="auto",
        help="execution routing mode preview (auto = maker_first on L106, ioc_collar on legacy tracks)",
    )
    parser.add_argument("--instruments-file", type=Path, default=None)
    parser.add_argument("--prices-file", type=Path, default=None)
    parser.add_argument("--json-out", type=Path, default=None)
    parser.add_argument(
        "--notify", action="store_true", help="send the plan to Telegram"
    )
    parser.add_argument("--state-file", type=Path, default=None)
    parser.add_argument(
        "--execution-state-file",
        type=Path,
        default=None,
        help=(
            "read the active frozen event from this execution state so a "
            "no-new-event plan preserves event quantities"
        ),
    )
    parser.add_argument(
        "--bootstrap-track",
        action="store_true",
        help="preview a one-time track bootstrap when the execution state does not exist yet",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="send even if this plan was already notified",
    )
    args = parser.parse_args(argv)
    if args.paper_sim and (
        args.live or args.notify or args.account_file or args.funding
    ):
        parser.error(
            "--paper-sim is offline and cannot use --live, --notify, --account-file or --funding"
        )
    if args.venue == "bitget" and (args.paper_sim or args.funding):
        parser.error("--paper-sim and --funding require a non-Bitget venue")
    if args.venue != "bitget" and args.instruments_file:
        parser.error("--instruments-file is a Bitget snapshot")
    try:
        if args.spec is None:
            args.spec = configured_live_profile().spec
        profile = live_track_profile(args.spec)
    except ValueError as exc:
        parser.error(str(exc))
    args.targets_file = args.targets_file or profile.signal_dir / "oos_targets.csv"
    args.manifest_file = args.manifest_file or profile.signal_dir / "manifest.json"
    scoped, report_dir = venue_paths(profile, args)
    args.state_file = args.state_file or scoped.state_path("plan_state.json")
    if args.venue != "bitget" or args.output_dir is not None:
        args.json_out = args.json_out or report_dir / "plan.json"
    if (
        args.execution_state_file is None
        and (args.paper_sim or (
            args.live
            and args.targets_file == profile.signal_dir / "oos_targets.csv"
            and args.manifest_file == profile.signal_dir / "manifest.json"
        ))
    ):
        args.execution_state_file = scoped.state_path("execution_state.json")
    try:
        check_venue_paths(args, report_role="plan")
    except ValueError as exc:
        parser.error(str(exc))
    if args.leverage is None:
        args.leverage = profile.venue_leverage
    if args.max_gross_multiple is None:
        args.max_gross_multiple = float(profile.frozen_config["max_total_gross"])
    if args.max_margin_utilization is None:
        args.max_margin_utilization = profile.max_margin_utilization
    if args.short_stop_loss_pct is _UNSET_FLOAT:
        args.short_stop_loss_pct = _resolve_default_short_stop_loss_pct(args.spec)

    profile_issues = _profile_argument_issues(args)
    if profile_issues:
        raise SystemExit(
            "execution plan parameters do not match the frozen live track: "
            + "; ".join(profile_issues)
        )
    offline_market_issue = _offline_market_override_issue(args)
    if offline_market_issue is not None:
        raise SystemExit(offline_market_issue)
    if args.live and not args.manifest_file.is_file():
        raise SystemExit(
            f"live execution planning requires the frozen manifest at {args.manifest_file}"
        )

    manifest: dict[str, Any] | None = None
    if args.manifest_file.is_file():
        manifest_payload = json.loads(args.manifest_file.read_text(encoding="utf-8"))
        if not isinstance(manifest_payload, dict):
            raise SystemExit(f"manifest {args.manifest_file} is not a JSON object")
        manifest = manifest_payload
    targets_content: bytes | None = None
    if manifest is not None:
        if args.live and not manifest.get("targets_sha256"):
            raise SystemExit("live execution planning requires manifest targets_sha256")
        manifest_issues = _manifest_spec_issues(manifest, args)
        if manifest_issues:
            raise SystemExit(
                "frozen manifest does not match the execution plan profile: "
                + "; ".join(manifest_issues)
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
        signal_date, ledger_execution_hint, book = load_latest_targets(
            args.targets_file,
            content=targets_content,
            fallback_signal_date=manifest.get("signal_end_date"),
        )
    else:
        signal_date, ledger_execution_hint, book = load_latest_targets(
            args.targets_file,
            content=targets_content,
        )
    signal_end_date = manifest_signal_end_date(
        args.manifest_file,
        payload=manifest,
    )
    if signal_end_date is not None and signal_date > signal_end_date:
        raise SystemExit(
            "pending target ledger/manifest snapshot is inconsistent: target is ahead of manifest"
        )
    fresh_target_event = _target_event_is_fresh(signal_date, signal_end_date)
    target_identity = target_identity_sha256(manifest, targets_content, paper=args.paper_sim)
    plan_state: dict[str, Any] | None = None
    if args.execution_state_file is not None:
        plan_state = _read_plan_state(args.execution_state_file)
        if args.bootstrap_track and plan_state:
            raise SystemExit(
                "track bootstrap refused: execution state already contains track history"
            )
        if plan_state is not None:
            event_issue = _target_event_restatement_issue(
                plan_state,
                spec=args.spec,
                signal_date=signal_date,
                target_identity=target_identity,
                signal_end_date=signal_end_date,
            )
            if event_issue is not None:
                raise SystemExit(event_issue)
        if (
            args.live
            and not fresh_target_event
            and not args.bootstrap_track
            and plan_state is None
        ):
            raise SystemExit(
                "live execution planning without a fresh target event requires "
                f"a readable --execution-state-file; got {args.execution_state_file}"
            )
    elif args.live and not fresh_target_event and not args.bootstrap_track:
        raise SystemExit(
            "live execution planning without a fresh target event requires "
            "--execution-state-file; refusing to load market data"
        )
    delayed_new_target_event = False
    if isinstance(plan_state, dict) and isinstance(
        plan_state.get("active_event"), dict
    ):
        raw_active_signal = plan_state["active_event"].get("signal_date")
        if raw_active_signal not in (None, ""):
            try:
                delayed_new_target_event = (
                    pd.Timestamp(str(raw_active_signal)).date()
                    < pd.Timestamp(signal_date).date()
                )
            except (TypeError, ValueError):
                delayed_new_target_event = False
    market: VenueMarket | None = None
    if args.venue == "bitget":
        symbols_by_asset = load_symbol_map(args.symbol_map)
    else:
        public = None if args.paper_sim else create_venue_public_client(args.venue)
        market = VenueMarket.load(
            args, public, book, paper_account=(plan_state or {}).get("paper_account")
        )
        symbols_by_asset = market.symbols
    execution_hint = pd.Timestamp(
        live_execution_hint_for_signal(signal_end_date or signal_date)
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
    relevant_symbols = spec_symbol_universe(symbols_by_asset, targets)
    active_event_quantities: dict[str, float] | None = None
    active_event_partial = False
    if (
        args.execution_state_file is not None
        and plan_state is not None
        and not delayed_new_target_event
        and not args.bootstrap_track
    ):
        active_event_quantities, active_event_partial = _active_event_plan_quantities(
            args.execution_state_file,
            spec=args.spec,
            signal_date=signal_date,
            target_identity=target_identity,
            targets=targets,
            symbols_by_asset=relevant_symbols,
            state=plan_state,
        )
    if (
        args.live
        and not fresh_target_event
        and not delayed_new_target_event
        and not args.bootstrap_track
        and active_event_quantities is None
    ):
        state_hint = (
            str(args.execution_state_file)
            if args.execution_state_file is not None
            else "<missing>"
        )
        raise SystemExit(
            "live execution planning without a fresh target event requires "
            f"--execution-state-file with an active frozen event; got {state_hint}"
        )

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

    account: AccountState | None = None
    if args.live:
        client: LiveTradingClient
        if market is None:
            client = BitgetPrivateClient(BitgetCredentials.from_env())
        else:
            client = create_live_trading_client(
                args.venue,
                contracts=market.contracts,
                allow_live_orders=False,
                dry_run=False,
            )
            fingerprint = venue_account_fingerprint(args.venue, client.account_info())
            if plan_state and (
                issue := account_state_binding_issue(plan_state, fingerprint)
            ):
                raise SystemExit(issue.replace("Bitget", args.venue))
        account = account_state_from_bitget(client, relevant_symbols)
    elif args.paper_sim and market is not None:
        args.equity = paper_starting_equity(args, plan_state, args.json_out)
        paper_client = DryRunVenueTradingClient(
            args.venue, contracts=market.contracts, initial_equity=args.equity
        )
        restore_paper_account(paper_client, plan_state or {}, market.paper_books)
        account = account_state_from_bitget(paper_client, relevant_symbols)
    elif args.account_file is not None:
        account = load_account_file(args.account_file)
    elif args.equity is not None:
        if not isfinite(args.equity) or args.equity <= 0.0:
            raise SystemExit("--equity must be positive")
        account = AccountState(
            equity=float(args.equity), available_margin=float(args.equity)
        )
    else:
        raise SystemExit("provide --live, --account-file or --equity to size the plan")

    missing_specs = missing_contract_specs(
        specs,
        set(targets).union(account.positions),
    )
    if missing_specs:
        raise SystemExit(
            f"no {args.venue.capitalize()} contract spec for required asset(s): "
            + ", ".join(missing_specs)
        )

    prices: dict[str, float] = {}
    quotes: dict[str, ExecutionQuote] = {}
    warnings: list[str] = []
    if args.prices_file is not None and not args.paper_sim:
        price_payload = json.loads(Path(args.prices_file).read_text(encoding="utf-8"))
        prices = {
            str(key).upper(): _finite_float(value, f"{key} price", positive=True)
            for key, value in price_payload.items()
        }
    elif targets:
        # Fetch after the account read, as in execution. A full exit needs
        # only the held quantity and its venue mark, even during an outage.
        required = {relevant_symbols[asset].upper() for asset in targets}
        held = {leg.symbol.upper() for leg in account.positions.values()}
        try:
            snapshot = _live_quote_snapshot if market is None else market.snapshot
            prices, quotes, warnings = snapshot(
                session,
                required | held,
                required_symbols=required,
                max_age_seconds=LIVE_MAX_QUOTE_AGE_SECONDS,
            )
        except QuoteError as exc:
            raise SystemExit(f"live quote check failed: {exc}") from exc

    missing_prices = [
        asset
        for asset in targets
        if prices.get(relevant_symbols[asset].upper(), 0.0) <= 0.0
    ]
    if missing_prices:
        raise SystemExit(f"no usable price for: {', '.join(sorted(missing_prices))}")
    prices_by_asset = {
        asset: prices[relevant_symbols[asset].upper()] for asset in targets
    }
    for asset, position in account.positions.items():
        if asset in prices_by_asset:
            continue
        symbol = position.symbol.upper()
        if args.prices_file is not None and symbol in prices:
            prices_by_asset[asset] = prices[symbol]
            continue
        prices_by_asset[asset], warning = _held_position_price(
            symbol,
            venue_mark=position.mark_price,
            quotes=quotes,
            max_age_seconds=LIVE_MAX_QUOTE_AGE_SECONDS,
        )
        if warning:
            warnings.append(warning)

    plan = build_execution_plan(
        account,
        targets,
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
        max_gross_multiple=float(args.max_gross_multiple),
        max_margin_utilization=float(args.max_margin_utilization),
        taker_fee_rate=max(float(args.cost_bps), 0.0) / 10_000.0,
        min_rebalance_usdt=float(args.min_rebalance_usdt),
        block_new_risk=any(p.margin == 0 for p in account.positions.values()),
        rebalance_to_target=(
            (fresh_target_event and active_event_quantities is None)
            or delayed_new_target_event
            or active_event_partial
            or bool(args.bootstrap_track)
            or args.paper_sim
        ),
        target_quantities=active_event_quantities,
        long_ask_prices={
            asset: quotes[symbol.upper()].ask_price
            for asset, symbol in relevant_symbols.items()
            if symbol.upper() in quotes and asset in targets
        },
        ioc_collar_bps=args.ioc_collar_bps,
        mark_prices={
            asset: quotes[symbol.upper()].mark_price
            for asset, symbol in relevant_symbols.items()
            if symbol.upper() in quotes and asset in targets
        },
    )
    plan, _blocked = _apply_equity_floor(plan, floor_usdt=LIVE_EQUITY_FLOOR_USDT)
    if quotes:
        warnings.extend(
            orderbook_warnings(
                quotes,
                [(order.symbol, order.side, order.notional) for order in plan.orders],
            )
        )
    if warnings:
        plan = replace(plan, warnings=[*plan.warnings, *warnings])
    message = format_execution_plan(
        plan,
        signal_date=signal_date,
        execution_hint=execution_hint,
        research_execution_hint=None,
        signal_end_date=signal_end_date,
        spec=args.spec,
    )
    extra: dict[str, Any] = {}
    if market is not None:
        extra = {"venue": args.venue, "paper_sim": args.paper_sim}
        message = f"[{args.venue}{' PAPER' if args.paper_sim else ''}] {message}"
        if args.funding and market.public is not None:
            extra["funding"] = {
                asset: market.public.fetch_current_funding(
                    market.contracts[relevant_symbols[asset]].symbol
                )
                for asset in targets
            }
    print(message)

    if args.json_out is not None:
        resolved_mode = (
            "maker_first"
            if str(args.execution_mode) == "auto"
            and (
                str(args.spec).upper().startswith("PR2026-12-L106-")
                or str(args.spec).lower().startswith("l106-")
            )
            else (
                "ioc_collar"
                if str(args.execution_mode) == "auto"
                else str(args.execution_mode)
            )
        )
        ensure_dir(Path(args.json_out).parent)
        atomic_write_text(
            args.json_out,
            json.dumps(
                {
                    **extra,
                    **({"initial_equity": args.equity} if args.paper_sim else {}),
                    "spec": args.spec,
                    "execution_mode": resolved_mode,
                    "signal_date": str(signal_date.date()),
                    "execution_hint": str(execution_hint),
                    "ledger_execution_hint": str(ledger_execution_hint),
                    "quotes": {
                        asset: quotes[symbol.upper()].as_dict()
                        for asset, symbol in relevant_symbols.items()
                        if symbol.upper() in quotes and asset in targets
                    },
                    "plan": plan.as_dict(),
                },
                indent=2,
                sort_keys=True,
                default=str,
            ),
        )

    if args.notify:
        import os

        key = f"{args.spec}|{signal_date.date()}"
        chat_ids = _chat_ids(os.environ.get("ATLAS20_TELEGRAM_CHAT_ID"))
        if not chat_ids:
            raise SystemExit("ATLAS20_TELEGRAM_CHAT_ID is not set")
        state = _read_state(args.state_file)
        raw_sent_keys = state.get("sent_keys")
        sent_keys = raw_sent_keys if isinstance(raw_sent_keys, dict) else {}
        pending = (
            chat_ids
            if args.force
            else [cid for cid in chat_ids if sent_keys.get(cid) != key]
        )
        if not pending:
            print(f"Already notified {key}; skipping")
            return
        token = os.environ.get("ATLAS20_TELEGRAM_BOT_TOKEN")
        if not token:
            raise SystemExit("ATLAS20_TELEGRAM_BOT_TOKEN is not set")
        api_base = os.environ.get(
            "ATLAS20_TELEGRAM_API_BASE", "https://api.telegram.org"
        )
        for chat_id in pending:
            send_telegram_message(
                message, token=token, chat_id=chat_id, api_base=api_base
            )
            _mark_plan_sent(args.state_file, chat_id, key)
            print(f"Notified execution plan {key} to {chat_id}")


if __name__ == "__main__":
    main()
