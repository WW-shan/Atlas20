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

import io
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from math import isfinite
from pathlib import Path
from typing import Any

import pandas as pd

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
    "unrealised_pnl",
    "positions",
    "trades",
    "notes",
]

CAPITAL_FLOW_COLUMNS = ["timestamp_utc", "amount_usdt", "note"]
DEFAULT_CAPITAL_FLOWS_FILE = Path("reports/derivatives_track_live/capital_flows.csv")
_FILLED_STATUS = "filled"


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

    def as_row(self) -> dict[str, Any]:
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
            "funding_total": self.funding_total,
            "unrealised_pnl": self.unrealised_pnl,
            "positions": json.dumps(self.positions, ensure_ascii=False, sort_keys=True),
            "trades": json.dumps(self.trades, ensure_ascii=False, sort_keys=True),
            "notes": json.dumps(self.notes, ensure_ascii=False),
        }


def load_journal(path: Path) -> pd.DataFrame:
    """Read the ledger; a missing file is simply an empty ledger."""

    if not Path(path).exists():
        return pd.DataFrame(columns=JOURNAL_COLUMNS)
    frame = pd.read_csv(path)
    had_capital_flow = "capital_flow" in frame.columns
    for column in JOURNAL_COLUMNS:
        if column not in frame.columns:
            frame[column] = None
    dates = frame["date"].astype(str).str.strip()
    if (dates == "").any() or dates.str.lower().eq("nan").any():
        raise ValueError("journal contains a missing date")
    duplicated = dates[dates.duplicated()].unique().tolist()
    if duplicated:
        raise ValueError(f"journal contains duplicate date(s): {', '.join(duplicated)}")
    if had_capital_flow:
        parsed_flow = pd.to_numeric(frame["capital_flow"], errors="coerce")
        if parsed_flow.isna().any():
            raise ValueError("journal capital_flow contains a missing or non-numeric value")
        if not parsed_flow.map(isfinite).all():
            raise ValueError("journal capital_flow contains a non-finite value")
        frame["capital_flow"] = parsed_flow.astype(float)
    else:
        frame["capital_flow"] = 0.0

    required_numeric = (
        "equity",
        "position_value",
        "cash",
        "fees_today",
        "funding_total",
        "unrealised_pnl",
    )
    for column in required_numeric:
        parsed = pd.to_numeric(frame[column], errors="coerce")
        if parsed.isna().any():
            raise ValueError(
                f"journal {column} contains a missing or non-numeric value"
            )
        if not parsed.map(isfinite).all():
            raise ValueError(f"journal {column} contains a non-finite value")
        frame[column] = parsed.astype(float)

    for column in ("day_pnl", "day_return"):
        raw = frame[column]
        parsed = pd.to_numeric(raw, errors="coerce")
        invalid = parsed.isna() & raw.notna() & raw.astype(str).str.strip().ne("")
        if invalid.any():
            raise ValueError(f"journal {column} contains a non-numeric value")
        if not parsed.dropna().map(isfinite).all():
            raise ValueError(f"journal {column} contains a non-finite value")
        frame[column] = parsed.astype(float)
    return frame[JOURNAL_COLUMNS]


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
        for position in snapshot:
            symbol = str(position.get("symbol") or "").upper()
            side = str(position.get("side") or "").lower()
            try:
                qty = abs(float(position.get("qty") or position.get("size") or 0.0))
            except (TypeError, ValueError):
                qty = 0.0
            if symbol and side == "short":
                snapshot_qty[symbol] = qty
                stop = _stop_price(position)
                if stop > 0.0:
                    snapshot_stops[symbol] = stop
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

    overlay = active_event.get("risk_overlay")
    if isinstance(overlay, dict):
        quantities = overlay.get("target_quantities")
        if isinstance(quantities, dict):
            return quantities
    quantities = active_event.get("target_quantities")
    return quantities if isinstance(quantities, dict) else {}


def latest_position_quantities(
    frame: pd.DataFrame,
) -> dict[str, tuple[str, float]]:
    """Decode the newest journal position snapshot by venue symbol."""

    latest = latest_row(frame)
    if latest is None:
        return {}
    try:
        rows = json.loads(latest.get("positions") or "[]")
    except (TypeError, json.JSONDecodeError):
        return {}
    if not isinstance(rows, list):
        return {}
    positions: dict[str, tuple[str, float]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        symbol = str(row.get("symbol") or "").upper()
        side = str(row.get("side") or "").lower()
        try:
            qty = float(row.get("qty") or row.get("size") or 0.0)
        except (TypeError, ValueError):
            continue
        if symbol and side in {"long", "short"} and isfinite(qty) and qty > 0.0:
            positions[symbol] = (side, qty)
    return positions


def latest_short_quantities(frame: pd.DataFrame) -> dict[str, float]:
    """Newest journal short quantity for each still-open venue symbol."""

    return {
        symbol: qty
        for symbol, (side, qty) in latest_position_quantities(frame).items()
        if side == "short"
    }


def _utc_timestamp(value: datetime | str) -> pd.Timestamp:
    timestamp = pd.Timestamp(value)
    if pd.isna(timestamp):
        raise ValueError("capital flow timestamp must be valid")
    if timestamp.tzinfo is None:
        return timestamp.tz_localize("UTC")
    return timestamp.tz_convert("UTC")


def load_capital_flows(path: Path) -> pd.DataFrame:
    """Load external deposits/withdrawals (positive = deposit)."""

    if not Path(path).exists():
        return pd.DataFrame(columns=CAPITAL_FLOW_COLUMNS)
    frame = pd.read_csv(path)
    missing = set(CAPITAL_FLOW_COLUMNS).difference(frame.columns)
    if missing:
        raise ValueError(f"capital flows file is missing columns: {sorted(missing)}")
    frame = frame.loc[:, CAPITAL_FLOW_COLUMNS].copy()
    frame["timestamp_utc"] = pd.to_datetime(
        frame["timestamp_utc"],
        utc=True,
        format="mixed",
        errors="coerce",
    )
    frame["amount_usdt"] = pd.to_numeric(frame["amount_usdt"], errors="coerce")
    if frame["timestamp_utc"].isna().any() or not frame["amount_usdt"].map(isfinite).all():
        raise ValueError("capital flows contain an invalid timestamp or amount")
    frame["note"] = frame["note"].fillna("").astype(str)
    return frame.sort_values("timestamp_utc").reset_index(drop=True)


def net_capital_flow(
    path: Path,
    *,
    after: datetime | str | None = None,
    through: datetime | str | None = None,
) -> float:
    """Net external cash flow in ``(after, through]`` in USDT."""

    frame = load_capital_flows(path)
    if frame.empty:
        return 0.0
    timestamps = frame["timestamp_utc"]
    if after is not None:
        frame = frame[timestamps > _utc_timestamp(after)]
        timestamps = frame["timestamp_utc"]
    if through is not None:
        frame = frame[timestamps <= _utc_timestamp(through)]
    return float(frame["amount_usdt"].sum())


def append_capital_flow(
    path: Path,
    *,
    timestamp_utc: datetime | str,
    amount_usdt: float,
    note: str = "",
) -> pd.DataFrame:
    """Append one external deposit (positive) or withdrawal (negative)."""

    amount = float(amount_usdt)
    if not isfinite(amount) or amount == 0.0:
        raise ValueError("capital flow amount must be finite and non-zero")
    timestamp = _utc_timestamp(timestamp_utc)
    frame = load_capital_flows(path)
    row = pd.DataFrame(
        [{"timestamp_utc": timestamp, "amount_usdt": amount, "note": note}],
        columns=CAPITAL_FLOW_COLUMNS,
    )
    frame = pd.concat([frame, row], ignore_index=True).sort_values("timestamp_utc")
    buffer = io.StringIO()
    frame.to_csv(buffer, index=False)
    atomic_write_text(path, buffer.getvalue())
    return frame.reset_index(drop=True)


def upsert_entry(path: Path, entry: JournalEntry) -> pd.DataFrame:
    """Write ``entry`` for its date, replacing any earlier row for that date."""

    frame = load_journal(path)
    row = pd.DataFrame([entry.as_row()])[JOURNAL_COLUMNS]
    if not frame.empty:
        frame = frame[frame["date"].astype(str) != str(entry.date)]
    frame = pd.concat([frame, row], ignore_index=True) if not frame.empty else row
    frame = frame.sort_values("date").reset_index(drop=True)
    buffer = io.StringIO()
    frame.to_csv(buffer, index=False)
    atomic_write_text(path, buffer.getvalue())
    return frame
