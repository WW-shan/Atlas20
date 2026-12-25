"""Append-only daily ledger for the live derivatives account.

Every daily run writes exactly one row: what the account was worth, what it
held, what it traded, what it cost, and how much it made or lost since the
previous row.  The Telegram report is a rendering of this ledger plus the
venue read-back, so the numbers in the message and the numbers in the file
can never drift apart.

The journal is idempotent per ``date``: re-running on the same day (a forced
re-run after a manual fix) replaces that day's row instead of appending a
second one, so day-over-day PnL never double counts.
"""

from __future__ import annotations

import csv
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import (
    ROUND_DOWN,
    ROUND_HALF_EVEN,
    ROUND_HALF_UP,
    Decimal,
    InvalidOperation,
)
from math import fsum, isclose, isfinite
from pathlib import Path
from typing import Any

import pandas as pd

from atlas20.derivatives.execution import settled_dust_quantity
from atlas20.logging_utils import atomic_write_text

JOURNAL_COLUMNS = [
    "date",
    "run_at_utc",
    "signal_date",
    "equity",
    "position_value",
    "cash",
    "capital_flow",
    "day_pnl",
    "day_return",
    "fees_today",
    "funding_total",
    "funding_observed",
    "unrealised_pnl",
    "positions",
    "trades",
    "notes",
]

CAPITAL_FLOW_COLUMNS = ["timestamp_utc", "amount_usdt", "note"]
DEFAULT_CAPITAL_FLOWS_FILE = Path("reports/derivatives_track_live/capital_flows.csv")
_FILLED_STATUS = "filled"
_OPEN_ACTIONS = {"OPEN", "INCREASE", "EXTERNAL_OPEN"}
_TRADE_ACTIONS = _OPEN_ACTIONS | {"REDUCE", "CLOSE", "EMERGENCY_CLOSE", "EXTERNAL_CLOSE"}


OrderKey = tuple[str, str, str, str]


def order_key(venue: str, symbol: str, oid: object, kind: str = "order") -> OrderKey:
    """A numeric venue ID is unique only within this instrument and order book."""
    return (str(venue).lower(), str(symbol).upper(), kind, str(oid).strip())


def trade_key(trade: Mapping[str, Any], oid: object, venue: str = "") -> OrderKey:
    return order_key(
        str(trade.get("venue") or venue), str(trade.get("symbol") or ""),
        oid, str(trade.get("order_kind") or "order"),
    )


def is_close_action(action: object) -> bool:
    """Whether a journal fill action ends a position cycle.

    The executor records ordinary closes as ``CLOSE``, venue/manual closes as
    ``EXTERNAL_CLOSE`` and emergency risk exits as ``EMERGENCY_CLOSE``.  All
    three reduce the short quantity to zero and must reset the protected-stop
    state machine; treating only the first two as closes would let an old
    stop mask a later unprotected reopen.
    """

    text = str(action or "").strip().upper()
    return text == "CLOSE" or text.endswith("_CLOSE")


@dataclass(frozen=True)
class JournalEntry:
    date: str
    run_at_utc: str
    signal_date: str
    equity: float
    position_value: float
    cash: float
    day_pnl: float | None
    day_return: float | None
    fees_today: float
    funding_total: float
    unrealised_pnl: float
    capital_flow: float = 0.0
    positions: list[dict[str, Any]] = field(default_factory=list)
    trades: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    reset_symbols: tuple[str, ...] = field(default=(), repr=False, compare=False)
    # Distinguish a full-day recomputation that nets to zero from missing evidence.
    funding_observed: bool | None = field(default=None, repr=False, compare=False)

    def as_row(self) -> dict[str, Any]:
        funding, observed = _funding_fields(self.funding_total, self.funding_observed)
        return {
            "date": self.date,
            "run_at_utc": self.run_at_utc,
            "signal_date": self.signal_date,
            "equity": self.equity,
            "position_value": self.position_value,
            "cash": self.cash,
            "capital_flow": self.capital_flow,
            "day_pnl": self.day_pnl,
            "day_return": self.day_return,
            "fees_today": self.fees_today,
            "funding_total": funding,
            "funding_observed": observed,
            "unrealised_pnl": self.unrealised_pnl,
            "positions": json.dumps(self.positions, ensure_ascii=False, sort_keys=True),
            "trades": json.dumps(self.trades, ensure_ascii=False, sort_keys=True),
            "notes": json.dumps(self.notes, ensure_ascii=False),
        }


def _read_csv(path: Path, name: str) -> list[dict[str, str]]:
    # pandas' default parser treats literal NaN/NA as empty cells, renames
    # duplicate headers and can absorb an extra field into the index.
    try:
        with path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.reader(stream, strict=True)
            columns = next(reader, [])
            if not columns or len(set(columns)) != len(columns):
                raise ValueError(f"{name} has a missing or duplicate header")
            required = set(JOURNAL_COLUMNS) - {"capital_flow", "funding_observed"} if name == "journal" else set(CAPITAL_FLOW_COLUMNS)
            missing = required.difference(columns)
            if missing:
                raise ValueError(f"{name} is missing columns: {sorted(missing)}")
            rows = []
            for cells in reader:
                if len(cells) != len(columns):
                    raise ValueError(f"{name} has invalid field count on line {reader.line_num}")
                rows.append(dict(zip(columns, cells, strict=True)))
    except csv.Error as exc:
        raise ValueError(f"invalid {name} CSV") from exc
    if not rows and name == "journal":
        raise ValueError("journal contains no snapshots")
    return rows


def _number(value: Any, field: str, *, positive: bool = False) -> float:
    try:
        if isinstance(value, bool):
            raise ValueError
        parsed = float(value)
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValueError(f"journal {field} contains a missing or non-numeric value") from exc
    if not isfinite(parsed):
        raise ValueError(f"journal {field} contains a non-finite value")
    if positive and parsed <= 0.0:
        raise ValueError(f"journal {field} must be positive")
    return parsed


def _utc_timestamp(value: datetime | str, *, zoned: bool = False) -> pd.Timestamp:
    # Reject relative dates (today, now) and numeric epoch guesses. Historical
    # cash-flow records may use a UTC date alone or omit the timezone.
    if isinstance(value, str):
        if not re.fullmatch(
            r"\d{4}-\d\d-\d\d(?:[T ]\d\d:\d\d(?::\d\d(?:\.\d{1,9})?)?"
            r"(?:Z|[+-](?:[01]\d|2[0-3]):?[0-5]\d)?)?",
            value,
        ):
            raise ValueError("invalid ISO timestamp")
    elif not isinstance(value, datetime):
        raise ValueError("invalid timestamp type")
    try:
        stamp = pd.Timestamp(value)
        if pd.isna(stamp) or (zoned and stamp.tzinfo is None):
            raise ValueError
        return stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp.tz_convert("UTC")
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("invalid UTC timestamp") from exc


def _json_array(raw: Any, field: str) -> list[Any]:
    def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("duplicate JSON key")
        return result

    try:
        parsed = json.loads(
            raw, object_pairs_hook=unique_object, parse_constant=lambda n: _number(n, field),
            parse_float=lambda n: _number(n, field),
        )
    except (ValueError, TypeError, RecursionError) as exc:
        raise ValueError(f"journal {field} is not valid JSON") from exc
    item_type = str if field == "notes" else dict
    if not isinstance(parsed, list) or not all(isinstance(item, item_type) for item in parsed):
        raise ValueError(f"journal {field} has an invalid array or element type")
    return parsed


def _symbol(item: Mapping[str, Any]) -> str:
    raw = item.get("symbol")
    if not isinstance(raw, str) or not raw or any(c.isspace() for c in raw):
        raise ValueError("journal symbol is missing or invalid")
    return raw.upper()


def _positions(row: Mapping[str, Any]) -> list[dict[str, Any]]:
    records = _json_array(row.get("positions"), "positions")
    seen: set[str] = set()
    notionals: list[float] = []
    for position in records:
        symbol = _symbol(position)
        if symbol in seen:
            raise ValueError("journal contains duplicate position symbols")
        seen.add(symbol)
        if str(position.get("side")).lower() not in {"long", "short"}:
            raise ValueError("journal position side is invalid")
        qty = _number(position.get("qty", position.get("size")), "position qty", positive=True)
        if "size" in position and _number(position["size"], "position size") != qty:
            raise ValueError("journal position qty and size disagree")
        for key in ("avg_price", "mark_price", "notional", "weight", "unrealised_pnl"):
            if key in position:
                _number(position[key], key, positive=key in {"mark_price", "avg_price"})
        if position.get("funding_cumulative") is not None:
            _number(position["funding_cumulative"], "funding_cumulative")
        if "mark_price" in position:
            value = qty * float(position["mark_price"])
            if "notional" in position and not isclose(
                value, float(position["notional"]), abs_tol=1e-6, rel_tol=1e-10,
            ):
                raise ValueError("journal position notional disagrees with mark price and quantity")
            notionals.append(value)
        elif "notional" in position:
            notionals.append(_number(position["notional"], "notional", positive=True))
    if "position_value" in row:
        total = _number(row["position_value"], "position_value")
        if total < 0 or bool(records) != (total > 0) or (
            len(notionals) == len(records)
            and not isclose(sum(notionals), total, abs_tol=max(1, len(records)) * 1e-6, rel_tol=1e-10)
        ):
            raise ValueError("journal position_value disagrees with positions")
    return records


def _identifiers(trade: Mapping[str, Any], key: str) -> set[str]:
    children = trade.get(f"child_{key}s", [])
    parent = trade.get(key, "")
    if not isinstance(children, list) or not isinstance(parent, str) or any(
        not isinstance(value, str) or not value.strip() or value.strip() != value
        for value in children
    ):
        raise ValueError(f"journal invalid {key} or child identities")
    if len(set(children)) != len(children) or parent != parent.strip():
        raise ValueError(f"journal duplicate or malformed {key}")
    return set(children).union({parent} if parent else set())


def is_venue_quote_quantization(
    left: float | int | str,  # noqa: PYI041
    right: float | int | str,  # noqa: PYI041
    *,
    min_decimals: int = 2,
    max_decimals: int = 8,
    max_abs_diff: float = 0.01,
    max_rel_diff: float = 2e-3,
) -> bool:
    """Whether two quote values differ only by venue decimal quantization."""
    if (
        isinstance(min_decimals, bool)
        or isinstance(max_decimals, bool)
        or min_decimals < 0
        or max_decimals < min_decimals
        or not isfinite(max_abs_diff)
        or not 0 <= max_abs_diff <= 0.01
        or not isfinite(max_rel_diff)
        or not 0 <= max_rel_diff <= 2e-3
    ):
        return False

    values: list[Decimal] = []
    for value in (left, right):
        if isinstance(value, bool) or not isinstance(value, (float, int, str)):
            return False
        try:
            parsed = Decimal(str(value))
        except (InvalidOperation, ValueError):
            return False
        if not parsed.is_finite() or parsed <= 0:
            return False
        values.append(parsed)

    first, second = values
    try:
        first_float = float(first)
        second_float = float(second)
        diff_float = abs(float(first - second))
    except (OverflowError, ValueError):
        return False
    if not all(isfinite(value) for value in (first_float, second_float, diff_float)):
        return False
    larger_float = max(first_float, second_float)
    if diff_float <= max(1e-6, larger_float * 1e-8):
        return True
    if diff_float > max_abs_diff + 1e-12 or diff_float / larger_float > max_rel_diff:
        return False

    for decimals in range(min_decimals, max_decimals + 1):
        quantum = Decimal(1).scaleb(-decimals)
        for exact, less_precise in ((first, second), (second, first)):
            for rounding in (ROUND_DOWN, ROUND_HALF_UP, ROUND_HALF_EVEN):
                try:
                    if exact == less_precise.quantize(quantum, rounding=rounding):
                        return True
                except InvalidOperation:
                    continue
    return False


def check_child_notional(child: Mapping[str, Any], *, price_tick: float | None = None) -> float:
    """Validate a child quote against its exact quantity-price product."""
    raw_qty = child.get("qty")
    raw_price = child.get("avg_price")
    qty = _number(raw_qty, "child qty", positive=True)
    price = _number(raw_price, "child avg_price", positive=True)
    value = _number(child.get("notional"), "child notional", positive=True)
    tick = _number(child.get("price_tick", 0.0) if price_tick is None else price_tick, "child price tick")
    try:
        exact_notional = Decimal(str(raw_qty)) * Decimal(str(raw_price))
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError("journal child notional conflicts with quantity and price") from None
    if not exact_notional.is_finite() or exact_notional <= 0 or tick < 0 or tick > price:
        raise ValueError("journal child notional conflicts with quantity and price")
    tick_tolerance = qty * tick + 1e-9
    within_price_tick = abs(value - float(exact_notional)) <= tick_tolerance
    if not is_venue_quote_quantization(value, str(exact_notional)) and not within_price_tick:
        raise ValueError("journal child notional conflicts with quantity and price")
    return value


def _check_child_fills(trade: Mapping[str, Any], qty: float) -> None:
    children = trade.get("child_fills", [])
    if not isinstance(children, list) or any(not isinstance(c, dict) for c in children):
        raise ValueError("journal child_fills must be an array of objects")
    for key in ("order_id", "client_oid"):
        if trade.get(f"child_{key}s", []) != [c.get(key) for c in children]:
            raise ValueError(f"journal child {key}s disagree with fills")
    if not children:
        if trade.get("execution_mode") == "maker_first" and qty > 0:
            raise ValueError("journal missing child fills for a filled maker order")
        return
    for child in children:
        check_child_notional(child)
        if child.get("leg_type") not in {"post_only", "ioc_collar", "market"}:
            raise ValueError("journal child fill type is invalid")
    for key, tolerance in (("qty", 1e-12), ("notional", 1e-6), ("fee", 1e-8)):
        summed = fsum(_number(c.get(key), key, positive=key != "fee") for c in children)
        parent = qty if key == "qty" else _number(trade.get(key), key)
        if not isclose(summed, parent, abs_tol=tolerance, rel_tol=1e-15 if key == "qty" else 1e-10):
            raise ValueError(f"journal child {key} does not match parent")
    for key, passive in (("maker_filled_qty", True), ("taker_filled_qty", False)):
        filled = sum(float(c["qty"]) for c in children if (c["leg_type"] == "post_only") == passive)
        if not isclose(filled, _number(trade.get(key), key), abs_tol=1e-12, rel_tol=1e-10):
            raise ValueError(f"journal child quantity does not match {key}")


def _trades(row: Mapping[str, Any]) -> list[dict[str, Any]]:
    records = _json_array(row.get("trades"), "trades")
    identities: dict[str, set[OrderKey]] = {"order_id": set(), "client_oid": set()}
    for trade in records:
        _symbol(trade)
        side = str(trade.get("side") or "").lower()
        action = str(trade.get("action") or "").upper()
        status = str(trade.get("status") or "").lower()
        if side not in {"buy", "sell"}:
            raise ValueError("journal trade side is invalid")
        if action not in _TRADE_ACTIONS:
            raise ValueError("journal trade action is invalid")
        if status not in {"filled", "canceled", "cancelled", "partially_filled", "live", "new"}:
            raise ValueError("journal trade status is invalid")
        position_side = str(trade.get("position_side") or "").lower()
        if action and position_side not in {"", "net"}:
            long = (side == "buy") == (action in _OPEN_ACTIONS)
            if position_side != ("long" if long else "short"):
                raise ValueError("journal trade direction conflicts with position_side")
        if trade.get("triggered_at") not in (None, ""):
            _utc_timestamp(trade["triggered_at"], zoned=True)
        qty = _number(trade.get("qty", trade.get("filled_size")), "trade qty")
        if qty < 0 or (qty == 0 and status in {"filled", "partially_filled"}):
            raise ValueError("journal trade qty conflicts with status")
        if "filled_size" in trade and _number(trade["filled_size"], "filled_size") != qty:
            raise ValueError("journal trade qty conflicts with filled_size")
        for key in ("avg_price", "notional", "fee", "maker_filled_qty", "taker_filled_qty"):
            if key in trade:
                number = _number(trade[key], key)
                if (key != "fee" and number < 0) or (qty > 0 and key in {"avg_price", "notional"} and not number):
                    raise ValueError(f"journal trade {key} is invalid")
        if not (trade.get("order_id") or trade.get("client_oid")):
            raise ValueError("journal trade lacks an order identity")
        for key, seen in identities.items():
            ids = {trade_key(trade, value) for value in _identifiers(trade, key)}
            if seen.intersection(ids):
                raise ValueError(f"journal duplicate trade {key}")
            seen.update(ids)
        _check_child_fills(trade, qty)
    return records


def _funding_fields(total: Any, observed: bool | None) -> tuple[float | None, bool]:
    if observed is False and total in (None, ""):
        return None, False
    amount = _number(total, "funding_total")
    if observed is None:  # Legacy ledgers supplied only a numeric total.
        observed = amount != 0.0
    return (amount if observed else None), observed


def _validated_row(row: dict[str, Any]) -> dict[str, Any]:
    for key in ("date", "signal_date"):
        try:
            if date.fromisoformat(row[key]).isoformat() != row[key]:
                raise ValueError
        except (TypeError, ValueError) as exc:
            raise ValueError(f"journal {key} is not an ISO calendar date") from exc
    try:
        if _utc_timestamp(row["run_at_utc"], zoned=True).date().isoformat() != row["date"]:
            raise ValueError
    except ValueError as exc:
        raise ValueError("journal run_at_utc is invalid or outside its UTC date") from exc
    row.setdefault("capital_flow", 0.0)  # Older ledgers predate external-flow tracking.
    flag = str(row.get("funding_observed", "")).strip().lower()
    if flag not in {"true", "false", "1", "0", ""}:
        raise ValueError("invalid journal funding_observed")
    row["funding_total"], row["funding_observed"] = _funding_fields(
        row.get("funding_total"), flag in {"true", "1"} if flag else None
    )
    for key in ("capital_flow", "equity", "position_value", "cash", "fees_today", "unrealised_pnl"):
        row[key] = _number(row[key], key)
    for key in ("day_pnl", "day_return"):
        row[key] = None if row[key] in (None, "") else _number(row[key], key)
    _positions(row)
    _trades(row)
    _json_array(row.get("notes"), "notes")
    return row


def _check_fill_dates(rows: Iterable[Mapping[str, Any]]) -> None:
    """A venue fill belongs to one UTC ledger date, even when grouped under a parent."""

    seen: set[OrderKey] = set()
    totals: dict[OrderKey, tuple[float, str, str]] = {}
    for row in sorted(rows, key=lambda item: str(item.get("date", ""))):
        for trade in _json_array(row["trades"], "trades"):
            qty = float(trade.get("qty", trade.get("filled_size")))
            if qty <= 0:
                continue
            ids = {trade_key(trade, value) for value in _identifiers(trade, "order_id")}
            overlap = seen.intersection(ids)
            if "cumulative_qty" in trade:
                key = trade_key(trade, trade.get("order_id"))
                previous, side, client = totals.get(key, (0.0, "", ""))
                cumulative = _number(trade["cumulative_qty"], "cumulative_qty", positive=True)
                if (overlap != {key} or previous <= 0 or trade.get("child_fills")
                        or side != trade.get("side") or client != str(trade.get("client_oid") or "")
                        or not isclose(previous + qty, cumulative, abs_tol=1e-12, rel_tol=1e-15)):
                    raise ValueError("journal invalid cumulative fill continuation")
            elif overlap:
                raise ValueError(f"journal duplicate filled order_id across dates: {sorted(overlap)}")
            seen.update(ids)
            for receipt in trade.get("child_fills") or [trade]:
                if receipt.get("order_id"):
                    identity = trade_key(trade, receipt["order_id"])
                    totals[identity] = (
                        float(receipt.get("cumulative_qty", receipt.get("qty", qty))),
                        str(trade.get("side") or ""), str(receipt.get("client_oid") or ""),
                    )


def validate_journal_entry(entry: JournalEntry, *, journal: pd.DataFrame | None = None) -> None:
    """Validate the next snapshot before publishing any execution artifacts."""

    row = _validated_row(entry.as_row())
    if journal is not None and not journal.empty:
        other_days = journal.loc[journal["date"] != entry.date]
        _check_fill_dates([*other_days.to_dict("records"), row])


def load_journal(path: Path) -> pd.DataFrame:
    """Read a validated ledger. Only an absent journal denotes a new track."""

    if not Path(path).exists():
        return pd.DataFrame(columns=JOURNAL_COLUMNS)
    rows = _read_csv(Path(path), "journal")
    rows_checked = [_validated_row(dict(row)) for row in rows]
    frame = pd.DataFrame(rows_checked, columns=JOURNAL_COLUMNS)
    if frame["date"].duplicated().any():
        raise ValueError("journal contains duplicate dates")
    _check_fill_dates(rows_checked)
    return frame


def _short_cycle_state(
    frame: pd.DataFrame,
    *,
    max_preset_open_date: str = "2026-12-21",
) -> tuple[dict[str, float], dict[str, float]]:
    """Return ``(current_stops, legacy_preset_stops)`` for still-open protected shorts."""

    if frame.empty:
        return {}, {}

    def _records(value: Any) -> list[dict[str, Any]] | None:
        if value is None or (isinstance(value, float) and pd.isna(value)):
            return None
        try:
            parsed = json.loads(value or "[]")
        except (TypeError, json.JSONDecodeError):
            return None
        if not isinstance(parsed, list):
            return None
        return [item for item in parsed if isinstance(item, dict)]

    def _qty(trade: dict[str, Any], *, allow_requested_fallback: bool = True) -> float:
        for key in ("qty", "filled_size"):
            if key in trade and trade.get(key) is not None:
                try:
                    value = abs(float(trade.get(key) or 0.0))
                except (TypeError, ValueError):
                    value = 0.0
                return value if isfinite(value) else 0.0
        if not allow_requested_fallback:
            return 0.0
        if "requested_size" in trade and trade.get("requested_size") is not None:
            try:
                value = abs(float(trade.get("requested_size") or 0.0))
            except (TypeError, ValueError):
                value = 0.0
            return value if isfinite(value) else 0.0
        # Legacy test/ledger rows carried only symbol/side/stop.
        return 1.0

    def _stop_is_confirmed(trade: dict[str, Any]) -> bool:
        try:
            stop_loss = float(trade.get("stop_loss") or 0.0)
        except (TypeError, ValueError):
            return False
        if stop_loss <= 0.0:
            return False
        requested_raw = trade.get("requested_stop_loss")
        if requested_raw not in (None, ""):
            try:
                requested = float(requested_raw)
            except (TypeError, ValueError):
                return False
            tolerance = max(1e-9, abs(requested) * 1e-8)
            if abs(stop_loss - requested) > tolerance:
                return False
        # Older journal rows did not carry the trigger metadata.  New rows do;
        # once those keys exist, require the exact venue contract.
        if "stop_trigger_by" not in trade and "stop_order_type" not in trade:
            return True
        return (
            str(trade.get("stop_trigger_by") or "").lower() == "mark"
            and str(trade.get("stop_order_type") or "").lower() == "market"
        )

    def _stop_price(trade: dict[str, Any]) -> float:
        for key in ("normalized_stop_loss", "stop_loss"):
            try:
                value = float(trade.get(key) or 0.0)
            except (TypeError, ValueError):
                continue
            if isfinite(value) and value > 0.0:
                return value
        return 0.0

    def _preset_stop_price(trade: dict[str, Any]) -> float:
        try:
            value = float(trade.get("stop_loss") or 0.0)
        except (TypeError, ValueError):
            return 0.0
        return value if isfinite(value) and value > 0.0 else 0.0

    def _trade_direction(trade: dict[str, Any]) -> tuple[str, str]:
        explicit = str(trade.get("position_side") or "").lower()
        side = str(trade.get("side") or "").lower()
        action = str(trade.get("action") or "").upper()
        if is_close_action(action) and action != "CLOSE":
            action = "CLOSE"
        if explicit in {"long", "short"}:
            return explicit, action
        if side == "sell" and action in {"OPEN", "INCREASE"}:
            return "short", action
        if side == "buy" and action in {"REDUCE", "CLOSE"}:
            return "short", action
        if side == "buy" and action in {"OPEN", "INCREASE"}:
            return "long", action
        if side == "sell" and action in {"REDUCE", "CLOSE"}:
            return "long", action
        # Legacy rows had no action; a stopped sell is a short entry and a buy
        # is a short reduction for this function's purposes.
        if side == "sell" and _stop_is_confirmed(trade):
            return "short", "OPEN"
        if side == "buy":
            return "short", "REDUCE"
        return "", action

    ordered = (
        frame.sort_values([column for column in ("date", "run_at_utc") if column in frame.columns])
        if any(column in frame.columns for column in ("date", "run_at_utc"))
        else frame
    )
    short_qty: dict[str, float] = {}
    protected: dict[str, bool] = {}
    stops: dict[str, float] = {}
    legacy_presets: dict[str, float] = {}
    for _, row in ordered.iterrows():
        row_date = str(row.get("date") or "").strip() if "date" in row else ""
        for trade in _records(row.get("trades")) or []:
            symbol = str(trade.get("symbol") or "").upper()
            if not symbol:
                continue
            status = str(trade.get("status") or "").lower()
            is_filled_status = not status or status == _FILLED_STATUS
            direction, action = _trade_direction(trade)
            if direction != "short":
                continue
            qty = _qty(trade, allow_requested_fallback=is_filled_status)
            if qty <= 0.0:
                continue
            current = short_qty.get(symbol, 0.0)
            if action in {"OPEN", "INCREASE"}:
                confirmed = _stop_is_confirmed(trade)
                protected[symbol] = confirmed if current <= 1e-12 else (
                    protected.get(symbol, False) and confirmed
                )
                if protected[symbol]:
                    stops[symbol] = _stop_price(trade)
                    preset = _preset_stop_price(trade)
                    if row_date and row_date <= max_preset_open_date and preset > 0.0:
                        legacy_presets[symbol] = preset
                    else:
                        legacy_presets.pop(symbol, None)
                else:
                    stops.pop(symbol, None)
                    legacy_presets.pop(symbol, None)
                short_qty[symbol] = current + qty
            elif action in {"REDUCE", "CLOSE"}:
                remaining = max(0.0, current - qty)
                if remaining <= 1e-12:
                    short_qty.pop(symbol, None)
                    protected.pop(symbol, None)
                    stops.pop(symbol, None)
                    legacy_presets.pop(symbol, None)
                else:
                    short_qty[symbol] = remaining

        snapshot = _records(row.get("positions"))
        if snapshot is None:
            continue
        snapshot_qty: dict[str, float] = {}
        snapshot_stops: dict[str, float] = {}
        verified: set[str] = set()
        for position in snapshot:
            symbol = str(position.get("symbol") or "").upper()
            side = str(position.get("side") or "").lower()
            try:
                qty = abs(float(position.get("qty") or position.get("size") or 0.0))
            except (TypeError, ValueError):
                qty = 0.0
            if symbol and side == "short":
                snapshot_qty[symbol] = qty
                if position.get("stop_verified") is False:
                    stops.pop(symbol, None)
                    legacy_presets.pop(symbol, None)
                    continue
                retained = position.get("last_confirmed_stop_loss")
                stop = _stop_price(position) if retained is None else _number(
                    retained, "last_confirmed_stop_loss", positive=True
                )
                if stop > 0.0:
                    snapshot_stops[symbol] = stop
                    if (position.get("stop_verified") is True or retained is not None) and short_qty.get(symbol, 0.0) > 0:
                        verified.add(symbol)
        for symbol in set(short_qty).difference(snapshot_qty):
            short_qty.pop(symbol, None)
            protected.pop(symbol, None)
            stops.pop(symbol, None)
            legacy_presets.pop(symbol, None)
        for symbol, qty in snapshot_qty.items():
            if short_qty.get(symbol, 0.0) <= 1e-12:
                # A short present without a journaled open is unsafe by default.
                protected[symbol] = False
                stops.pop(symbol, None)
                legacy_presets.pop(symbol, None)
                short_qty[symbol] = 1.0
            elif qty > 1e-12:
                short_qty[symbol] = qty
            # A recovered entry may have no stop echo in ordinary order history.
            # Only a confirmed full-leg venue read may establish it here.
            if symbol in verified:
                protected[symbol] = True
            if protected.get(symbol, False) and snapshot_stops.get(symbol, 0.0) > 0.0:
                stops[symbol] = snapshot_stops[symbol]
                if row_date and row_date > max_preset_open_date:
                    # A post-fix run read back the live venue stop into positions;
                    # the pre-fix unnormalized preset is no longer active.
                    legacy_presets.pop(symbol, None)

    active_stops = {
        symbol: stops[symbol]
        for symbol, qty in short_qty.items()
        if qty > 1e-12
        and protected.get(symbol, False)
        and stops.get(symbol, 0.0) > 0.0
    }
    active_presets = {
        symbol: preset
        for symbol, preset in legacy_presets.items()
        if symbol in active_stops
        and abs(preset - active_stops[symbol])
        <= max(1e-9, abs(active_stops[symbol]) * 0.005)
    }
    return active_stops, active_presets


def _current_short_protected_stops(frame: pd.DataFrame) -> dict[str, float]:
    """Current short symbols whose whole open cycle carried a venue stop."""

    stops, _ = _short_cycle_state(frame)
    return stops


def protected_short_stops(frame: pd.DataFrame) -> dict[str, float]:
    """Most recent confirmed stop price for every still-open protected short."""

    return _current_short_protected_stops(frame)


def protected_short_preset_stops(
    frame: pd.DataFrame,
    *,
    max_open_date: str = "2026-12-21",
) -> dict[str, float]:
    """Pre-fix venue preset stop prices for open shorts not yet normalized post-fix."""

    _, presets = _short_cycle_state(frame, max_preset_open_date=max_open_date)
    return presets


def protected_short_symbols(frame: pd.DataFrame) -> set[str]:
    """Current short symbols whose whole open cycle carried a venue stop."""

    return set(_current_short_protected_stops(frame))


def previous_row(frame: pd.DataFrame, date: str) -> dict[str, Any] | None:
    """Most recent ledger row strictly before ``date`` (string compare, ISO)."""

    if frame.empty:
        return None
    candidates = frame[frame["date"].astype(str) < str(date)]
    if candidates.empty:
        return None
    record = candidates.sort_values("date").iloc[-1].to_dict()
    return {key: (None if pd.isna(value) else value) for key, value in record.items()}


def latest_row(frame: pd.DataFrame) -> dict[str, Any] | None:
    """Most recent ledger row, including today's row."""

    if frame.empty:
        return None
    record = frame.sort_values(["date", "run_at_utc"]).iloc[-1].to_dict()
    return {key: (None if pd.isna(value) else value) for key, value in record.items()}


def effective_event_target_quantities(
    active_event: Mapping[str, Any],
) -> dict[str, Any]:
    """Return the event quantity anchor after any recorded risk-cap overlay."""

    original = active_event.get("target_quantities")
    adjustments = active_event.get("dust_adjustments", {})
    if not isinstance(adjustments, dict):
        raise ValueError("invalid active event dust adjustments")
    if adjustments:
        if not isinstance(original, dict):
            raise ValueError("dust adjustments lack original quantities")
        original = dict(original)
        for symbol, receipt in adjustments.items():
            if symbol not in original or not isinstance(receipt, dict) or receipt.get("symbol") != symbol:
                raise ValueError("dust adjustment does not match frozen contract")
            original[symbol] = settled_dust_quantity(receipt, frozen_size=original[symbol])
    overlay = active_event.get("risk_overlay")
    if overlay is None:
        return original if isinstance(original, dict) else {}
    # A damaged overlay must never silently restore the pre-cap exposure.
    if not isinstance(overlay, dict) or overlay.get("reason") != "risk_cap_scaled":
        raise ValueError("active event risk_overlay reason is invalid")
    quantities = overlay.get("target_quantities")
    if not isinstance(quantities, dict) or not quantities or not isinstance(original, dict):
        raise ValueError("active event risk_overlay lacks its original or adjusted quantities")
    if quantities.keys() != original.keys():
        raise ValueError("active event risk_overlay does not cover the original target legs")
    for symbol, raw in quantities.items():
        before = original[symbol]
        if isinstance(raw, bool) or isinstance(before, bool):
            raise ValueError(f"active event risk_overlay has an invalid quantity for {symbol}")
        try:
            quantity, anchor = float(raw), float(before)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"active event risk_overlay quantity for {symbol} is invalid") from exc
        if (
            not isfinite(quantity) or not isfinite(anchor) or quantity < 0.0
            or anchor <= 0.0 or quantity > anchor + max(1e-12, anchor * 1e-10)
        ):
            raise ValueError(f"active event risk_overlay is not a reduction for {symbol}")
    return quantities


def latest_position_quantities(
    frame: pd.DataFrame,
) -> dict[str, tuple[str, float]]:
    """Decode the newest journal position snapshot by venue symbol."""

    latest = latest_row(frame)
    if latest is None:
        return {}
    return {
        _symbol(row): (str(row["side"]).lower(), float(row["qty"] if "qty" in row else row["size"]))
        for row in _positions(latest)
    }


def long_position_shortfalls(
    frame: pd.DataFrame,
    current: Mapping[str, float],
    recovered: Iterable[Mapping[str, Any]],
) -> dict[str, tuple[float, float]]:
    """Return (minimum confirmed long, observed long) for unexplained losses of size.

    Keep two independent lower bounds. A snapshot remains evidence until a
    sale is recorded. Net fills also cover purchases missing from every read.
    Adding late buys to the snapshot could count a single purchase twice.
    """

    held: dict[str, float] = {}
    net: dict[str, float] = {}
    cumulative: dict[OrderKey, float] = {}

    def apply_fill(trade: Mapping[str, Any]) -> None:
        side = str(trade.get("side") or "").lower()
        action = str(trade.get("action") or "").upper()
        if str(trade.get("position_side") or "").lower() not in {"", "net", "long"}:
            return
        purchase = side == "buy" and action in _OPEN_ACTIONS
        if not purchase and not (side == "sell" and (action == "REDUCE" or is_close_action(action))):
            return
        symbol = _symbol(trade)
        qty = _number(trade.get("qty", trade.get("filled_size")), "trade qty")
        for receipt in trade.get("child_fills") or [trade]:
            if order_id := receipt.get("order_id"):
                key = trade_key(trade, order_id)
                previous = cumulative.get(key, 0.0)
                lot = float(receipt.get("qty", qty))
                observed = float(receipt.get("cumulative_qty", lot))
                cumulative[key] = max(previous, observed)
                # A continuation represents only the interval (observed - lot, observed].
                qty -= min(lot, max(0.0, previous - (observed - lot)))
        if qty <= 0:
            return
        net[symbol] = net.get(symbol, 0.0) + (qty if purchase else -qty)
        if not purchase:
            held[symbol] = max(0.0, held.get(symbol, 0.0) - qty)

    if not frame.empty:
        for row in frame.sort_values("date").to_dict("records"):
            for trade in _json_array(row["trades"], "trades"):
                apply_fill(trade)
            for position in _positions(row):
                if str(position["side"]).lower() == "long":
                    symbol = _symbol(position)
                    qty = _number(position.get("qty", position.get("size")), "position qty")
                    held[symbol] = max(held.get(symbol, 0.0), qty)
    for fill in recovered:
        apply_fill(fill)
    missing: dict[str, tuple[float, float]] = {}
    for symbol in sorted(held.keys() | net.keys()):
        minimum = max(held.get(symbol, 0.0), net.get(symbol, 0.0))
        observed = current.get(symbol, 0.0)
        if observed < minimum and not isclose(observed, minimum, rel_tol=1e-9, abs_tol=1e-12):
            missing[symbol] = (minimum, observed)
    return missing


def latest_short_quantities(frame: pd.DataFrame) -> dict[str, float]:
    """Newest journal short quantity for each still-open venue symbol."""

    return {
        symbol: qty
        for symbol, (side, qty) in latest_position_quantities(frame).items()
        if side == "short"
    }


def load_capital_flows(path: Path) -> pd.DataFrame:
    """Load external deposits/withdrawals (positive = deposit)."""

    if not Path(path).exists():
        return pd.DataFrame(columns=CAPITAL_FLOW_COLUMNS)
    rows = _read_csv(Path(path), "capital flows file")
    validated = []
    for row in rows:
        try:
            stamp = _utc_timestamp(row["timestamp_utc"])
            amount = _number(row["amount_usdt"], "amount_usdt")
            if not amount:
                raise ValueError
        except ValueError as exc:
            raise ValueError("capital flows contain an invalid timestamp or amount") from exc
        validated.append((stamp, amount, row["note"]))
    frame = pd.DataFrame(validated, columns=CAPITAL_FLOW_COLUMNS)
    if frame.duplicated().any():
        raise ValueError("capital flows contain a duplicate transfer")
    return frame.sort_values("timestamp_utc", kind="stable").reset_index(drop=True)


def net_capital_flow(
    path: Path,
    *,
    after: datetime | str | None = None,
    through: datetime | str | None = None,
) -> float:
    """Net external cash flow in (after, through] in USDT."""

    start = _utc_timestamp(after) if after is not None else None
    end = _utc_timestamp(through) if through is not None else None
    if start is not None and end is not None and start > end:
        raise ValueError("capital flow interval is reversed")
    frame = load_capital_flows(path)
    if frame.empty:
        return 0.0
    if start is not None:
        frame = frame[frame["timestamp_utc"] > start]
    if end is not None:
        frame = frame[frame["timestamp_utc"] <= end]
    try:
        return fsum(frame["amount_usdt"])
    except OverflowError as exc:
        raise ValueError("capital flow total is not finite") from exc


def append_capital_flow(
    path: Path,
    *,
    timestamp_utc: datetime | str,
    amount_usdt: float,
    note: str = "",
) -> pd.DataFrame:
    """Append a transfer once, identified by its UTC instant, amount and note."""

    amount = _number(amount_usdt, "amount_usdt")
    if amount == 0.0 or not isinstance(note, str):
        raise ValueError("capital flow requires a non-zero amount and a text note")
    timestamp = _utc_timestamp(timestamp_utc)
    frame = load_capital_flows(path)
    if not frame.empty and (
        (frame["timestamp_utc"] == timestamp) & (frame["amount_usdt"] == amount) & (frame["note"] == note)
    ).any():
        return frame
    row = pd.DataFrame([(timestamp, amount, note)], columns=CAPITAL_FLOW_COLUMNS)
    frame = pd.concat([frame, row], ignore_index=True) if not frame.empty else row
    frame = frame.sort_values("timestamp_utc", kind="stable").reset_index(drop=True)
    atomic_write_text(path, frame.to_csv(index=False))
    return frame


def correct_execution_fees(
    frame: pd.DataFrame, venue: str, evidence: Mapping[OrderKey, Mapping[str, Any]], *,
    path: Path | None = None,
) -> None:
    """Amend a delayed fee on its original UTC day without booking another fill."""
    if frame.empty or not evidence:
        return
    corrected = frame.copy()
    booked: dict[OrderKey, list[dict[str, Any]]] = {}
    changed = False
    for index, row in frame.iterrows():
        trades = _json_array(row["trades"], "trades")
        dirty = False
        for trade in trades:
            children = trade.get("child_fills") or []
            updated = False
            for receipt in children or [trade]:
                if not receipt.get("order_id"):
                    continue
                key = trade_key(trade, receipt["order_id"], venue)
                source = evidence.get(key)
                if source is None:
                    continue
                qty = receipt.get("qty", receipt.get("filled_size"))
                if qty is None or float(qty) <= 0:
                    continue
                # History reports cumulative fees. Attribute the residual to
                # the matching continuation and leave earlier UTC lots alone.
                prior = booked.setdefault(key, [])
                if not isclose(float(receipt.get("cumulative_qty", qty)), source["qty"],
                               rel_tol=1e-15, abs_tol=1e-12):
                    prior.append(receipt)
                    continue
                if any(old and new and old != new for old, new in (
                    (trade.get("side"), source.get("side")),
                    (receipt.get("client_oid"), source.get("client_oid")),
                )):
                    raise ValueError("conflicting identity for delayed fee")
                if source["fee"] and not float(receipt.get("fee") or 0):
                    delta = source["fee"] - fsum(float(r.get("fee") or 0) for r in prior)
                    if delta:
                        receipt.update(fee=delta, fee_coin="USDT")
                        updated = True
                prior_native = receipt.get("unvalued_fees") or {}
                merged = dict(prior_native)
                for coin, amount in source["unvalued_fees"].items():
                    delta = amount - fsum((r.get("unvalued_fees") or {}).get(coin, 0) for r in prior)
                    if delta:
                        merged[coin] = delta
                    else:
                        merged.pop(coin, None)
                if merged != prior_native:
                    receipt["unvalued_fees"] = merged
                    updated = True
            if updated and children:
                trade["fee"] = fsum(float(c.get("fee") or 0) for c in children)
                native = {coin for c in children for coin in c.get("unvalued_fees", {})}
                if native:
                    trade["unvalued_fees"] = {
                        coin: fsum(c.get("unvalued_fees", {}).get(coin, 0) for c in children)
                        for coin in native
                    }
            dirty |= updated
        if dirty:
            corrected.at[index, "trades"] = json.dumps(trades, ensure_ascii=False, sort_keys=True)
            corrected.at[index, "fees_today"] = round(fsum(float(t.get("fee") or 0) for t in trades), 8)
            changed = True
    if changed:
        if path is not None:
            for row in corrected.to_dict("records"):
                _trades(row)
            _check_fill_dates(corrected.to_dict("records"))
            atomic_write_text(path, corrected.to_csv(index=False))
        frame["trades"] = corrected["trades"]
        frame["fees_today"] = corrected["fees_today"]


def upsert_entry(path: Path, entry: JournalEntry) -> pd.DataFrame:
    """Replace a day's snapshot only after validating its contents and timestamp."""

    frame = load_journal(path)
    row = pd.DataFrame([_validated_row(entry.as_row())], columns=JOURNAL_COLUMNS)
    if not frame.empty:
        same_day = frame["date"] == entry.date
        if same_day.any():
            previous_stamp = frame.loc[same_day, "run_at_utc"].iloc[0]
            if _utc_timestamp(entry.run_at_utc) < _utc_timestamp(previous_stamp):
                raise ValueError("journal update would replace a newer snapshot")
        frame = frame[~same_day]
    frame = pd.concat([frame, row], ignore_index=True) if not frame.empty else row
    _check_fill_dates(frame.to_dict("records"))
    frame = frame.sort_values("date").reset_index(drop=True)
    atomic_write_text(path, frame.to_csv(index=False))
    return frame
