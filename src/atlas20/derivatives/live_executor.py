"""Push the daily derivatives plan through a real Bitget account.

``atlas20.derivatives.execution`` answers *what* should change; this module
answers *how to get it done on a live venue* and *what actually happened*.
It is deliberately small and synchronous:

1. try to put the symbol on the intended margin mode / leverage,
2. place one market order per intent and poll the venue until it is filled,
3. try the isolated-margin top-ups,
4. hand back the venue's own numbers - filled quantity, average price, fee,
   and the position book read back after trading.

Everything the daily Telegram report shows comes from step 4, because the
owner wants *real* positions, not a recomputed model book.

Venue quirks this module absorbs (all observed live on 2026-10-10):

* ``25200 fixedMargin not support`` - the key/account cannot hold isolated
  futures.  The order is retried without ``marginMode`` (the venue default is
  crossed) and the report says so, loudly, instead of pretending.
* hedge accounts need ``posSide`` and reject ``posSide`` + ``reduceOnly``;
  one-way accounts are the mirror image.
* ``40731`` - the key is a copy-trading/elite key and refuses isolated-margin
  adjustments entirely; that becomes a report note, not a crash.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
from math import ceil, isfinite
import time
from typing import Any, Callable, Protocol

import requests

from atlas20.derivatives.account import (
    MARK_PRICE_TRIGGER,
    UTA_CATEGORY,
    isolated_margin_capability_error,
    parse_uta_order_fee,
)
from atlas20.derivatives.bitget import BitgetAPIError
from atlas20.derivatives.execution import (
    ContractSpec,
    ExecutionPlan,
    OrderIntent,
    isolated_target_margin,
)
from atlas20.derivatives.quotes import (
    BITGET_TICKERS_URL,
    ExecutionQuote,
    _quote_from_row,
    _timestamp_ms,
)

MARGIN_MODE_ISOLATED = "isolated"
MARGIN_MODE_CROSSED = "crossed"
_FILLED = "filled"
_CANCELLED = "cancelled"
_ISOLATED_UNSUPPORTED_MARKERS = ("fixedMargin", "40731", "not support copy trading")


class LiveTradingClient(Protocol):
    """The slice of :class:`~atlas20.derivatives.account.BitgetPrivateClient`
    the executor needs (a protocol so tests can inject a fake)."""

    def account_assets(self) -> dict[str, Any]: ...

    def account_info(self) -> dict[str, Any]: ...

    def current_positions(self) -> list[dict[str, Any]]: ...

    def hold_mode(self) -> str: ...

    def account_settings(self) -> dict[str, Any]: ...

    def set_leverage(
        self,
        symbol: str,
        leverage: float,
        *,
        pos_side: str | None = ...,
        margin_mode: str = ...,
        category: str = ...,
        long_leverage: float | None = ...,
        short_leverage: float | None = ...,
    ) -> Any: ...

    def set_margin(
        self,
        symbol: str,
        amount: float,
        *,
        pos_side: str | None = ...,
        operation: str = ...,
        category: str = ...,
    ) -> Any: ...

    def place_order(
        self,
        *,
        symbol: str,
        qty: float,
        side: str,
        order_type: str = ...,
        pos_side: str | None = ...,
        reduce_only: bool = ...,
        client_oid: str | None = ...,
        margin_mode: str | None = ...,
        price: float | None = ...,
        time_in_force: str | None = ...,
        stop_loss: float | None = ...,
        sl_trigger_by: str = ...,
        sl_order_type: str = ...,
        category: str = ...,
    ) -> dict[str, Any]: ...

    def order_info(
        self,
        *,
        order_id: str | None = ...,
        client_oid: str | None = ...,
    ) -> dict[str, Any]: ...

    def unfilled_orders(
        self,
        *,
        category: str = ...,
        symbol: str | None = ...,
        start_time_ms: int | None = ...,
        end_time_ms: int | None = ...,
        limit: int = ...,
    ) -> list[dict[str, Any]]: ...

    def cancel_order(
        self,
        *,
        order_id: str | None = ...,
        client_oid: str | None = ...,
        category: str = ...,
    ) -> dict[str, Any]: ...

    def unfilled_strategy_orders(
        self,
        *,
        category: str = ...,
        strategy_type: str | None = ...,
    ) -> list[dict[str, Any]]: ...

    def modify_strategy_order(
        self,
        *,
        order_id: str | None = ...,
        client_oid: str | None = ...,
        qty: float | None = ...,
        stop_loss: float | None = ...,
        sl_trigger_by: str = ...,
        sl_order_type: str = ...,
    ) -> dict[str, Any]: ...

    def cancel_strategy_order(
        self,
        *,
        order_id: str | None = ...,
        client_oid: str | None = ...,
    ) -> dict[str, Any]: ...

    def order_history(
        self,
        *,
        category: str = ...,
        symbol: str | None = ...,
        start_time_ms: int | None = ...,
        end_time_ms: int | None = ...,
        limit: int = ...,
    ) -> list[dict[str, Any]]: ...


@dataclass(frozen=True)
class OrderFill:
    """One order as the venue reported it back."""

    asset: str
    symbol: str
    action: str
    side: str
    stop_loss: float | None
    requested_size: float
    filled_size: float
    avg_price: float
    notional: float
    fee: float
    fee_coin: str
    order_id: str
    status: str
    position_side: str = ""
    client_oid: str = ""
    requested_stop_loss: float | None = None
    stop_trigger_by: str = ""
    stop_order_type: str = ""
    normalized_stop_loss: float | None = None
    reason: str = ""
    strategy_order_id: str = ""
    triggered_at: str = ""
    execution_mode: str = ""
    maker_filled_qty: float = 0.0
    taker_filled_qty: float = 0.0
    child_order_ids: tuple[str, ...] = ()
    child_client_oids: tuple[str, ...] = ()
    child_fills: tuple[dict[str, Any], ...] = ()

    @property
    def is_partial(self) -> bool:
        return self.status != _FILLED

    @property
    def short_stop_confirmed(self) -> bool:
        """Whether this fill is a short entry with the required venue stop."""

        if (
            self.position_side != "short"
            or self.stop_loss is None
            or self.requested_stop_loss is None
        ):
            return False
        tolerance = max(1e-9, abs(float(self.requested_stop_loss)) * 1e-8)
        return (
            self.stop_loss > 0.0
            and abs(self.stop_loss - self.requested_stop_loss) <= tolerance
            and self.stop_trigger_by.lower() == MARK_PRICE_TRIGGER
            and self.stop_order_type.lower() == "market"
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "asset": self.asset,
            "symbol": self.symbol,
            "action": self.action,
            "side": self.side,
            "stop_loss": self.stop_loss,
            "requested_size": self.requested_size,
            "filled_size": self.filled_size,
            "avg_price": self.avg_price,
            "notional": self.notional,
            "fee": self.fee,
            "fee_coin": self.fee_coin,
            "order_id": self.order_id,
            "status": self.status,
            "position_side": self.position_side,
            "client_oid": self.client_oid,
            "requested_stop_loss": self.requested_stop_loss,
            "stop_trigger_by": self.stop_trigger_by,
            "stop_order_type": self.stop_order_type,
            "normalized_stop_loss": self.normalized_stop_loss,
            "reason": self.reason,
            "strategy_order_id": self.strategy_order_id,
            "triggered_at": self.triggered_at,
            "execution_mode": self.execution_mode,
            "maker_filled_qty": self.maker_filled_qty,
            "taker_filled_qty": self.taker_filled_qty,
            "child_order_ids": list(self.child_order_ids),
            "child_client_oids": list(self.child_client_oids),
            "child_fills": [dict(item) for item in self.child_fills],
        }


@dataclass
class ExecutionReport:
    """What the venue did, plus the real book afterwards."""

    signal_date: str
    equity_before: float = 0.0
    equity_after: float | None = None
    available_after: float = 0.0
    balance_after: float = 0.0
    fills: list[OrderFill] = field(default_factory=list)
    failures: list[dict[str, str]] = field(default_factory=list)
    margin_notes: list[str] = field(default_factory=list)
    positions_after: list[dict[str, Any]] = field(default_factory=list)
    normalized_short_stops: dict[str, float] = field(default_factory=dict)
    margin_mode: str = ""
    traded: bool = False

    @property
    def fee_total(self) -> float:
        return sum(fill.fee for fill in self.fills if fill.fee_coin.upper() == "USDT")

    @property
    def position_value(self) -> float:
        return sum(
            abs(_to_float(row.get("total")))
            * _to_float(row.get("markPrice") or row.get("avgPrice"))
            for row in self.positions_after
        )

    @property
    def bought_notional(self) -> float:
        return sum(fill.notional for fill in self.fills if fill.side == "buy")

    @property
    def sold_notional(self) -> float:
        return sum(fill.notional for fill in self.fills if fill.side == "sell")

    def as_dict(self) -> dict[str, Any]:
        return {
            "signal_date": self.signal_date,
            "equity_before": self.equity_before,
            "equity_after": self.equity_after,
            "available_after": self.available_after,
            "balance_after": self.balance_after,
            "position_value": self.position_value,
            "fills": [fill.as_dict() for fill in self.fills],
            "failures": list(self.failures),
            "margin_notes": list(self.margin_notes),
            "positions_after": list(self.positions_after),
            "normalized_short_stops": dict(self.normalized_short_stops),
            "margin_mode": self.margin_mode,
            "traded": self.traded,
        }


def _error_text(error: Exception) -> str:
    return str(error)


def is_isolated_unsupported(error: Exception) -> bool:
    """True when the venue says this key/account cannot hold isolated futures."""

    text = _error_text(error).lower()
    return any(marker.lower() in text for marker in _ISOLATED_UNSUPPORTED_MARKERS)


def _fee_from_detail(payload: Mapping[str, Any]) -> tuple[float, str]:
    return parse_uta_order_fee(payload)


def known_order_identities(source: Any) -> tuple[set[str], set[str]]:
    """Collect every recorded parent and child venue order_id / client_oid.

    Accepts a journal ``DataFrame`` (with a ``trades`` JSON column) or an
    iterable of :class:`OrderFill` / trade mapping objects.
    """

    order_ids: set[str] = set()
    client_oids: set[str] = set()

    def _collect_one(item: Any) -> None:
        if isinstance(item, OrderFill):
            raw: Mapping[str, Any] = item.as_dict()
        elif isinstance(item, Mapping):
            raw = item
        else:
            return
        oid = str(raw.get("order_id") or "").strip()
        if oid:
            order_ids.add(oid)
        coid = str(raw.get("client_oid") or "").strip()
        if coid:
            client_oids.add(coid)
        raw_child_ids = raw.get("child_order_ids")
        if isinstance(raw_child_ids, Iterable) and not isinstance(
            raw_child_ids, (str, bytes)
        ):
            for entry in raw_child_ids:
                text = str(entry or "").strip()
                if text:
                    order_ids.add(text)
        raw_child_coids = raw.get("child_client_oids")
        if isinstance(raw_child_coids, Iterable) and not isinstance(
            raw_child_coids, (str, bytes)
        ):
            for entry in raw_child_coids:
                text = str(entry or "").strip()
                if text:
                    client_oids.add(text)
        raw_children = raw.get("child_fills")
        if isinstance(raw_children, Iterable) and not isinstance(
            raw_children, (str, bytes)
        ):
            for child in raw_children:
                if not isinstance(child, Mapping):
                    continue
                c_oid = str(child.get("order_id") or "").strip()
                if c_oid:
                    order_ids.add(c_oid)
                c_coid = str(child.get("client_oid") or "").strip()
                if c_coid:
                    client_oids.add(c_coid)

    if hasattr(source, "empty") and hasattr(source, "columns"):
        if not source.empty and "trades" in source.columns:
            for cell in source["trades"]:
                if cell is None or cell == "":
                    continue
                try:
                    parsed = json.loads(str(cell))
                except (TypeError, ValueError):
                    continue
                if isinstance(parsed, list):
                    for trade_obj in parsed:
                        _collect_one(trade_obj)
        return order_ids, client_oids

    if isinstance(source, Iterable) and not isinstance(source, (str, bytes, Mapping)):
        for elem in source:
            _collect_one(elem)
    elif source is not None:
        _collect_one(source)
    return order_ids, client_oids


def _to_float(value: Any) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _required_float(value: Any, field: str, *, positive: bool = False) -> float:
    """Parse one required exchange field; invalid data must stop trading."""

    if value is None or value == "":
        raise ValueError(f"{field} is missing")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} is not numeric: {value!r}") from exc
    if not isfinite(number):
        raise ValueError(f"{field} is not finite: {value!r}")
    if positive and number <= 0.0:
        raise ValueError(f"{field} must be positive, got {number!r}")
    return number


def _account_equity(assets: dict[str, Any]) -> float:
    """Read equity with explicit precedence; non-positive still permits exits."""

    if assets.get("usdtEquity") is not None:
        return _required_float(assets.get("usdtEquity"), "account usdtEquity")
    if assets.get("accountEquity") is not None:
        return _required_float(assets.get("accountEquity"), "account accountEquity")
    raise ValueError("account assets contain neither usdtEquity nor accountEquity")


def _signed_position_qty(row: dict[str, Any]) -> float:
    """Signed quantity from hedge and one-way position payloads."""

    total = _required_float(
        row.get("total"),
        f"{str(row.get('symbol') or '<unknown>')} position total",
    )
    if abs(total) <= 1e-12:
        return 0.0
    pos_side = str(row.get("posSide") or "").strip().lower()
    if pos_side not in {"", "long", "short", "net"}:
        raise ValueError(
            f"{str(row.get('symbol') or '<unknown>')} posSide is invalid: {pos_side!r}"
        )
    short = pos_side == "short" or (pos_side in {"", "net"} and total < 0.0)
    return -abs(total) if short else abs(total)


def wait_for_fill(
    client: LiveTradingClient,
    *,
    order_id: str,
    timeout_seconds: float,
    poll_interval_seconds: float,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> dict[str, Any]:
    """Poll ``order-info`` until the order is filled (or time runs out)."""

    deadline = clock() + max(timeout_seconds, 0.0)
    last: dict[str, Any] = {}
    while True:
        try:
            last = client.order_info(order_id=order_id)
        except (BitgetAPIError, requests.RequestException):
            last = last or {}
        status = str(last.get("orderStatus") or "")
        if status == _FILLED or status == _CANCELLED:
            return last
        if clock() >= deadline:
            return last
        sleep(poll_interval_seconds)


def _lookup_order_by_client_oid(
    client: LiveTradingClient,
    client_oid: str,
) -> dict[str, Any]:
    """Best-effort recovery after an ambiguous placement response."""

    if not client_oid:
        return {}
    try:
        payload = client.order_info(client_oid=client_oid)
    except (BitgetAPIError, ValueError, requests.RequestException):
        return {}
    return dict(payload) if isinstance(payload, dict) else {}


def _recovered_order_matches(
    payload: dict[str, Any],
    *,
    symbol: str,
    side: str,
    pos_side: str,
) -> bool:
    if not payload:
        return False
    payload_symbol = str(payload.get("symbol") or "").upper()
    payload_side = str(payload.get("side") or "").lower()
    payload_pos_side = str(payload.get("posSide") or "").lower()
    if payload_symbol and payload_symbol != symbol.upper():
        return False
    if payload_side and payload_side != side.lower():
        return False
    if payload_pos_side and payload_pos_side not in {pos_side.lower(), "net"}:
        return False
    return True


def _invalid_margin_modes(positions: list[dict[str, Any]]) -> list[str]:
    modes = {
        str(row.get("marginMode") or "").strip().lower() or "<missing>"
        for row in positions
        if abs(_signed_position_qty(row)) > 1e-12
    }
    return sorted(mode for mode in modes if mode != MARGIN_MODE_ISOLATED)


def _live_position_margin_mode(
    positions: list[dict[str, Any]],
    *,
    symbol: str,
    pos_side: str,
) -> str:
    """Resolve the exact venue margin mode for one open hedge leg.

    Bitget hedge closes require the live leg's ``marginMode``.  Guessing the
    field is unsafe: omitting it can reject an isolated close, and a crossed
    request against an isolated leg is not interchangeable.  If the selected
    leg has no unique position row, return an empty string so the caller can
    fail closed rather than send an ambiguous order.
    """

    upper = str(symbol).strip().upper()
    side = str(pos_side).strip().lower()
    matches: list[dict[str, Any]] = []
    for row in positions:
        if str(row.get("symbol") or "").strip().upper() != upper:
            continue
        row_side = str(row.get("posSide") or "").strip().lower()
        if row_side not in {"", "net", side}:
            continue
        if abs(_signed_position_qty(row)) <= 1e-12:
            continue
        matches.append(row)
    if len(matches) != 1:
        return ""
    mode = str(matches[0].get("marginMode") or "").strip().lower()
    return mode if mode in {MARGIN_MODE_ISOLATED, MARGIN_MODE_CROSSED} else ""


def _is_terminal_order_status(status: str) -> bool:
    return status.lower() in {_FILLED, _CANCELLED, "canceled"}


def _client_oid(
    prefix: str,
    *,
    purpose: str,
    symbol: str,
    action: str,
    side: str,
    pos_side: str,
    reduce_only: bool,
) -> str:
    """Stable, compact idempotency key for one logical order."""

    tag = {
        "order": "o",
        "fallback": "f",
        "stop-close": "r",
        "gap-close": "u",
    }[purpose]
    identity = "|".join(
        (
            purpose,
            symbol.upper(),
            action.upper(),
            side.lower(),
            pos_side.lower(),
            "reduce" if reduce_only else "open",
        )
    )
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
    return f"{prefix}{tag}{digest}"


def _history_fill_action(row: dict[str, Any], positions: list[dict[str, Any]]) -> str:
    side = str(row.get("side") or "").lower()
    pos_side = str(row.get("posSide") or "").lower()
    if pos_side == "long":
        return "OPEN" if side == "buy" else "REDUCE"
    if pos_side == "short":
        return "OPEN" if side == "sell" else "REDUCE"
    reduce_only = str(row.get("reduceOnly") or "").upper() in {"YES", "TRUE", "1"}
    if reduce_only:
        return "REDUCE"
    symbol = str(row.get("symbol") or "").upper()
    current = next(
        (
            item
            for item in positions
            if str(item.get("symbol") or "").upper() == symbol
            and abs(_signed_position_qty(item)) > 1e-12
        ),
        None,
    )
    if current is not None:
        current_short = _signed_position_qty(current) < 0.0
        if side == "buy":
            return "REDUCE" if current_short else "OPEN"
        if side == "sell":
            return "OPEN" if current_short else "REDUCE"
    return "OPEN" if side in {"buy", "sell"} else "UNKNOWN"


def _asset_for_symbol(
    symbol: str,
    symbol_assets: Mapping[str, str] | None,
) -> str:
    """Resolve a venue symbol through the frozen asset map when available."""

    upper = str(symbol).strip().upper()
    mapped = (symbol_assets or {}).get(upper)
    return str(mapped or upper.removesuffix("USDT") or upper).lower()


def _recover_fills_from_order_history(
    client: LiveTradingClient,
    *,
    client_oid_prefix: str,
    report: ExecutionReport,
    positions: list[dict[str, Any]],
    symbol_assets: Mapping[str, str] | None = None,
) -> None:
    """Recover fills that landed before a crash or lost response reached the CSV."""

    end = datetime.now(timezone.utc)
    start = end - timedelta(days=2)
    try:
        rows = client.order_history(
            start_time_ms=int(start.timestamp() * 1000),
            end_time_ms=int(end.timestamp() * 1000),
            limit=100,
        )
    except (BitgetAPIError, ValueError, requests.RequestException) as exc:
        report.failures.append(
            {
                "symbol": "*",
                "action": "VERIFY",
                "side": "-",
                "size": "-",
                "error": f"could not recover current-run fills from order history: {_error_text(exc)}",
            }
        )
        return

    known_order_ids, known_client_oids = known_order_identities(report.fills)
    for row in rows:
        client_oid = str(row.get("clientOid") or "")
        if not client_oid.startswith(client_oid_prefix):
            continue
        order_id = str(row.get("orderId") or "")
        if not order_id or order_id in known_order_ids or (client_oid and client_oid in known_client_oids):
            continue
        try:
            filled = _required_float(row.get("cumExecQty"), "recovered cumExecQty")
        except ValueError as exc:
            report.failures.append(
                {
                    "symbol": str(row.get("symbol") or "*"),
                    "action": "VERIFY",
                    "side": str(row.get("side") or "-"),
                    "size": str(row.get("qty") or "-"),
                    "error": f"order-history fill could not be recovered: {exc}",
                }
            )
            continue
        if filled <= 0.0:
            continue
        symbol = str(row.get("symbol") or "").upper()
        try:
            avg_price = _required_float(row.get("avgPrice"), "recovered avgPrice", positive=True)
        except ValueError as exc:
            report.failures.append(
                {
                    "symbol": symbol,
                    "action": "VERIFY",
                    "side": str(row.get("side") or "-"),
                    "size": f"{filled:.12g}",
                    "error": f"order-history fill could not be recovered: {exc}",
                }
            )
            continue
        try:
            notional = _required_float(
                row.get("cumExecValue"),
                "recovered cumExecValue",
                positive=True,
            )
        except ValueError:
            notional = filled * avg_price
        try:
            fee, fee_coin = _fee_from_detail(row)
        except ValueError as exc:
            report.failures.append(
                {
                    "symbol": symbol,
                    "action": "VERIFY",
                    "side": str(row.get("side") or "-"),
                    "size": f"{filled:.12g}",
                    "error": f"order-history fee could not be reconciled: {exc}",
                }
            )
            fee, fee_coin = 0.0, ""
        status = str(row.get("orderStatus") or "unknown")
        action = _history_fill_action(row, positions)
        requested_raw = row.get("qty")
        try:
            requested = _required_float(requested_raw, "recovered requested qty", positive=True)
        except ValueError:
            requested = filled
        stop = _to_float(row.get("stopLoss"))
        report.fills.append(
            OrderFill(
                asset=_asset_for_symbol(symbol, symbol_assets),
                symbol=symbol,
                action=action,
                side=str(row.get("side") or "").lower(),
                stop_loss=stop if stop > 0.0 else None,
                requested_size=requested,
                filled_size=filled,
                avg_price=avg_price,
                notional=notional,
                fee=fee,
                fee_coin=fee_coin,
                order_id=order_id,
                status=status,
                position_side=str(row.get("posSide") or "").lower(),
                client_oid=client_oid,
                requested_stop_loss=stop if stop > 0.0 else None,
                stop_trigger_by=str(row.get("slTriggerBy") or ""),
                stop_order_type=str(row.get("slOrderType") or ""),
            )
        )
        known_order_ids.add(order_id)
        report.traded = True
        report.margin_notes.append(
            f"{symbol}: 已从交易所订单历史恢复本次未落账成交 {order_id}"
        )
        if status != _FILLED or filled + 1e-12 < requested:
            report.failures.append(
                {
                    "symbol": symbol,
                    "action": action,
                    "side": str(row.get("side") or "-"),
                    "size": f"{requested:.12g}",
                    "error": (
                        "recovered order did not fully fill "
                        f"(status={status}, filled {filled:.8g}/{requested:.8g})"
                    ),
                }
            )


def match_venue_stop_fills(
    strategy_rows: list[dict[str, Any]],
    order_rows: list[dict[str, Any]],
    *,
    known_order_ids: set[str],
    symbol_assets: Mapping[str, str] | None = None,
    match_window_ms: int = 10_000,
) -> tuple[list[OrderFill], list[dict[str, Any]]]:
    """Match triggered short stops to the venue order that actually closed them.

    Bitget exposes a triggered TPSL row as ``status=success`` but returns the
    resulting market execution as a separate normal order with a new venue
    order id.  The external order is created at the same instant.  A unique
    symbol/side/posSide/quantity match inside a narrow timestamp window is
    required; ambiguity is a reconciliation failure, never a best guess.
    """

    if match_window_ms < 0:
        raise ValueError("match_window_ms must be non-negative")
    known = {str(order_id) for order_id in known_order_ids if str(order_id)}
    fills: list[OrderFill] = []
    errors: list[dict[str, Any]] = []
    for strategy in strategy_rows:
        status = str(strategy.get("status") or "").lower()
        if status != "success":
            continue
        strategy_id = str(strategy.get("orderId") or "")
        symbol = str(strategy.get("symbol") or "").upper()
        pos_side = str(strategy.get("posSide") or "").lower()
        side = str(strategy.get("side") or "").lower()
        if pos_side not in {"", "short", "net"} or side != "buy":
            continue
        one_way = pos_side in {"", "net"}
        if not strategy_id or not symbol:
            errors.append(
                {
                    "symbol": symbol or "*",
                    "action": "VERIFY",
                    "side": "buy",
                    "size": str(strategy.get("qty") or "-"),
                    "error": "triggered short buy stop has no identifiable identity",
                }
            )
            continue
        try:
            raw_updated = strategy.get("updatedTime")
            if raw_updated is None:
                raise ValueError("strategy stop updatedTime is missing")
            triggered_ms = int(raw_updated)
            strategy_qty = _required_float(
                strategy.get("qty"),
                "strategy stop qty",
                positive=True,
            )
        except (TypeError, ValueError) as exc:
            errors.append(
                {
                    "symbol": symbol,
                    "action": "VERIFY",
                    "side": "buy",
                    "size": str(strategy.get("qty") or "-"),
                    "error": f"triggered strategy stop is not reconcilable: {exc}",
                }
            )
            continue

        candidates: list[dict[str, Any]] = []
        for order in order_rows:
            order_id = str(order.get("orderId") or "")
            if not order_id:
                continue
            if str(order.get("orderStatus") or "").lower() != _FILLED:
                continue
            if str(order.get("symbol") or "").upper() != symbol:
                continue
            if str(order.get("side") or "").lower() != side:
                continue
            order_pos_side = str(order.get("posSide") or "").lower()
            if (
                order_pos_side not in {"", "net"}
                if one_way
                else order_pos_side != pos_side
            ):
                continue
            try:
                order_qty = _required_float(
                    order.get("qty"),
                    "executed stop qty",
                    positive=True,
                )
            except ValueError:
                continue
            if abs(order_qty - strategy_qty) > max(1e-9, strategy_qty * 1e-8):
                continue
            timestamps: list[int] = []
            for key in ("createdTime", "updatedTime"):
                raw_ts = order.get(key)
                if raw_ts is None:
                    continue
                try:
                    timestamps.append(int(raw_ts))
                except (TypeError, ValueError):
                    continue
            if not any(
                abs(timestamp - triggered_ms) <= match_window_ms
                for timestamp in timestamps
            ):
                continue
            candidates.append(order)

        if len(candidates) != 1:
            errors.append(
                {
                    "symbol": symbol,
                    "action": "VERIFY",
                    "side": "buy",
                    "size": f"{strategy_qty:.12g}",
                    "error": (
                        "triggered strategy stop could not be matched to exactly one "
                        f"executed order ({len(candidates)} candidates)"
                    ),
                }
            )
            continue
        order = candidates[0]
        order_id = str(order.get("orderId") or "")
        if order_id in known:
            continue
        try:
            filled = _required_float(
                order.get("cumExecQty"),
                "executed stop cumExecQty",
                positive=True,
            )
            avg_price = _required_float(
                order.get("avgPrice"),
                "executed stop avgPrice",
                positive=True,
            )
            raw_notional = order.get("cumExecValue")
            notional = (
                _required_float(
                    raw_notional,
                    "executed stop cumExecValue",
                    positive=True,
                )
                if raw_notional not in (None, "")
                else filled * avg_price
            )
        except ValueError as exc:
            errors.append(
                {
                    "symbol": symbol,
                    "action": "VERIFY",
                    "side": "buy",
                    "size": f"{strategy_qty:.12g}",
                    "error": f"executed strategy stop values are invalid: {exc}",
                }
            )
            continue
        if abs(filled - strategy_qty) > max(1e-9, strategy_qty * 1e-8):
            errors.append(
                {
                    "symbol": symbol,
                    "action": "VERIFY",
                    "side": "buy",
                    "size": f"{strategy_qty:.12g}",
                    "error": (
                        "executed strategy stop quantity differs from the strategy "
                        f"row ({filled:.8g} vs {strategy_qty:.8g})"
                    ),
                }
            )
        try:
            fee, fee_coin = _fee_from_detail(order)
        except ValueError as exc:
            errors.append(
                {
                    "symbol": symbol,
                    "action": "VERIFY",
                    "side": "buy",
                    "size": f"{strategy_qty:.12g}",
                    "error": f"executed strategy stop fee is invalid: {exc}",
                }
            )
            fee, fee_coin = 0.0, ""
        stop = _to_float(strategy.get("stopLoss"))
        triggered_at = datetime.fromtimestamp(
            triggered_ms / 1000.0, tz=timezone.utc
        ).isoformat()
        fills.append(
            OrderFill(
                asset=_asset_for_symbol(symbol, symbol_assets),
                symbol=symbol,
                action="CLOSE",
                side="buy",
                stop_loss=stop if stop > 0.0 else None,
                requested_size=strategy_qty,
                filled_size=filled,
                avg_price=avg_price,
                notional=notional,
                fee=fee,
                fee_coin=fee_coin,
                order_id=order_id,
                status=_FILLED,
                position_side="short",
                client_oid=str(order.get("clientOid") or ""),
                requested_stop_loss=stop if stop > 0.0 else None,
                stop_trigger_by=str(strategy.get("slTriggerBy") or ""),
                stop_order_type=str(strategy.get("slOrderType") or ""),
                reason="venue_strategy_stop",
                strategy_order_id=strategy_id,
                triggered_at=triggered_at,
            )
        )
    return fills, errors


def _preflight_unfilled_orders(
    client: LiveTradingClient,
    *,
    report: ExecutionReport,
) -> tuple[bool, bool]:
    """Cancel Atlas20's stale zero-fill orders; block on anything else.

    The query is account-wide, not limited to today's target symbols: a stale
    order from an older plan can still fill after that asset has left the new
    book.  Unknown/manual open orders are never cancelled.  A partially filled
    stale order is cancelled when possible but still blocks the plan because
    its economic effect must be reconciled first.
    """

    blocked = False
    mutated = False
    try:
        rows = client.unfilled_orders(category=UTA_CATEGORY)
    except (BitgetAPIError, ValueError, requests.RequestException) as exc:
        report.failures.append(
            {
                "symbol": "*",
                "action": "VERIFY",
                "side": "-",
                "size": "-",
                "error": f"could not query unfilled orders before trading: {_error_text(exc)}",
            }
        )
        return False, False
    for row in rows:
        symbol = str(row.get("symbol") or "").upper() or "<missing-symbol>"
        order_id = str(row.get("orderId") or "")
        client_oid = str(row.get("clientOid") or "")
        try:
            filled = _required_float(row.get("cumExecQty"), "unfilled order cumExecQty")
            fill_error = ""
        except ValueError as exc:
            filled = float("nan")
            fill_error = str(exc)
        own_order = bool(client_oid) and client_oid.startswith(("a20", "atlas20"))
        if not own_order:
            report.failures.append(
                {
                    "symbol": symbol,
                    "action": "VERIFY",
                    "side": str(row.get("side") or "-"),
                    "size": str(row.get("qty") or "-"),
                    "error": (
                        "an unrelated unfilled order exists on this symbol; "
                        f"clientOid={client_oid or '<missing>'}, orderId={order_id or '<missing>'}"
                    ),
                }
            )
            blocked = True
            continue

        cancel_error = ""
        if order_id or client_oid:
            mutated = True
            try:
                client.cancel_order(
                    category=UTA_CATEGORY,
                    order_id=order_id or None,
                    client_oid=None if order_id else client_oid,
                )
            except (BitgetAPIError, ValueError, requests.RequestException) as exc:
                cancel_error = _error_text(exc)
        else:
            cancel_error = "unfilled order has neither orderId nor clientOid"

        final_status = str(row.get("orderStatus") or "")
        if order_id:
            try:
                after = client.order_info(order_id=order_id)
                final_status = str(after.get("orderStatus") or final_status)
                if after.get("cumExecQty") not in (None, ""):
                    filled = _required_float(after.get("cumExecQty"), "unfilled order cumExecQty")
                    fill_error = ""
            except (BitgetAPIError, ValueError, requests.RequestException) as exc:
                cancel_error = f"{cancel_error}; {_error_text(exc)}".strip("; ")
        fill_unknown = not isfinite(filled)
        if (
            cancel_error
            or fill_unknown
            or filled > 1e-12
            or not _is_terminal_order_status(final_status)
        ):
            report.failures.append(
                {
                    "symbol": symbol,
                    "action": "VERIFY",
                    "side": str(row.get("side") or "-"),
                    "size": str(row.get("qty") or "-"),
                    "error": (
                        "stale run order could not be proven flat"
                        f" (status={final_status or 'unknown'}, "
                        f"filled={'unknown' if fill_unknown else f'{filled:.8g}'}"
                        + (f", fill error={fill_error}" if fill_error else "")
                        + (f", cancel error={cancel_error}" if cancel_error else "")
                        + "); new orders are blocked until reconciliation"
                    ),
                }
            )
            blocked = True
        else:
            report.margin_notes.append(
                f"{symbol}: 已撤销上次遗留的零成交订单 {order_id or client_oid}"
            )
    return not blocked, mutated


def _preflight_strategy_orders(
    client: LiveTradingClient,
    *,
    positions: list[dict[str, Any]],
    report: ExecutionReport,
    required_for_opens: bool,
) -> tuple[bool, list[dict[str, Any]] | None]:
    """Verify that pending TPSL orders cannot ambush a new entry.

    An active strategy order is only expected as a mark-price market stop for
    an open short.  Anything else blocks *new risk* but must not prevent a
    risk-reducing close from being attempted.
    """

    try:
        rows = client.unfilled_strategy_orders(category=UTA_CATEGORY)
    except (BitgetAPIError, ValueError, requests.RequestException) as exc:
        detail = f"could not query strategy orders: {_error_text(exc)}"
        if required_for_opens:
            report.failures.append(
                {
                    "symbol": "*",
                    "action": "VERIFY",
                    "side": "-",
                    "size": "-",
                    "error": detail + "; new opens are blocked",
                }
            )
        else:
            report.margin_notes.append(detail + "; no new risk was requested")
        return False, None

    positions_by_symbol = {
        str(row.get("symbol") or "").upper(): _signed_position_qty(row)
        for row in positions
        if str(row.get("symbol") or "")
    }
    ok = True
    for row in rows:
        if _terminal_strategy_order(row):
            continue
        symbol = str(row.get("symbol") or "").upper()
        order_id = str(row.get("orderId") or row.get("clientOid") or "<unknown>")
        signed_qty = positions_by_symbol.get(symbol, 0.0)
        if abs(signed_qty) <= 1e-12:
            issue = f"strategy order {order_id} exists with no open position"
        elif signed_qty > 0.0:
            issue = f"strategy order {order_id} is attached to a long position"
        elif _short_stop_values(row) is None:
            issue = (
                f"strategy order {order_id} is not a short mark-price market stop"
            )
        else:
            continue
        ok = False
        report.failures.append(
            {
                "symbol": symbol or "*",
                "action": "VERIFY",
                "side": "short" if signed_qty < 0.0 else "-",
                "size": str(row.get("qty") or "-"),
                "error": issue + "; new opens are blocked",
            }
        )
    return ok, [dict(row) for row in rows]


def _leverage_error_from_settings(
    settings: Mapping[str, Any],
    *,
    symbol: str,
    pos_side: str,
    leverage: float,
    margin_mode: str = MARGIN_MODE_ISOLATED,
) -> str | None:
    rows = settings.get("symbolConfigList") or []
    if not isinstance(rows, list):
        return "leverage readback symbolConfigList is not an array"
    candidates = [
        row
        for row in rows
        if isinstance(row, dict)
        and str(row.get("symbol") or "").upper() == symbol.upper()
        and str(row.get("marginMode") or "").lower() == margin_mode
    ]
    if not candidates:
        return f"leverage readback has no {margin_mode} config for {symbol}"
    side_key = "shortLeverage" if pos_side.lower() == "short" else "longLeverage"
    observed: list[float] = []
    for row in candidates:
        raw = row.get(side_key)
        if raw in (None, ""):
            raw = row.get("leverage")
        if raw is None:
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if isfinite(value):
            observed.append(value)
    if not observed:
        return f"leverage readback has no numeric leverage for {symbol}"
    if any(abs(value - float(leverage)) <= 1e-9 for value in observed):
        return None
    return (
        f"leverage readback mismatch for {symbol}: "
        f"expected {leverage:g}x, observed {', '.join(f'{value:g}' for value in observed)}x"
    )


def _leverage_readback_error(
    client: LiveTradingClient,
    *,
    symbol: str,
    pos_side: str,
    leverage: float,
    margin_mode: str = MARGIN_MODE_ISOLATED,
) -> str | None:
    """Verify the venue's symbol config actually contains the requested setup."""

    try:
        settings = client.account_settings()
    except (BitgetAPIError, ValueError, requests.RequestException) as exc:
        return f"leverage readback failed: {_error_text(exc)}"
    return _leverage_error_from_settings(
        settings,
        symbol=symbol,
        pos_side=pos_side,
        leverage=leverage,
        margin_mode=margin_mode,
    )


def _terminal_strategy_order(row: dict[str, Any]) -> bool:
    status = str(row.get("orderStatus") or row.get("status") or "").lower()
    return status in {"cancelled", "canceled", "filled", "triggered", "failed"}


#: Fraction of the expected stop price that the post-fill stop checks accept
#: before declaring the leg unprotected.  The stop attached to an entry order is
#: computed from the *planned* price, while the expected stop is recomputed from
#: the venue's *filled* weighted entry, so a market order legitimately leaves the
#: two a slippage apart.  Both the reconciler and the verifier must use this one
#: constant: they compare the same two numbers, and a narrower verifier tolerance
#: emergency-closed a correctly protected BTC short on 2026-12-06 over a 0.106%
#: gap even after the reconciler had accepted it.
_STOP_NORMALIZATION_TOLERANCE = 0.005


def _short_stop_values(row: dict[str, Any]) -> tuple[float, float] | None:
    """Quantity and trigger price for one valid short-side mark stop."""

    if str(row.get("posSide") or "").lower() not in {"", "short", "net"}:
        return None
    if str(row.get("side") or "").lower() != "buy":
        return None
    trigger = str(row.get("slTriggerBy") or row.get("triggerBy") or "").lower()
    order_type = str(
        row.get("slOrderType") or row.get("orderType") or row.get("type") or ""
    ).lower()
    if trigger != MARK_PRICE_TRIGGER or order_type != "market":
        return None
    try:
        qty = float(row.get("qty") or row.get("quantity") or row.get("size") or 0.0)
        stop = float(
            row.get("stopLoss")
            or row.get("slTriggerPrice")
            or row.get("triggerPrice")
            or 0.0
        )
    except (TypeError, ValueError):
        return None
    if not isfinite(qty) or qty <= 0.0 or not isfinite(stop) or stop <= 0.0:
        return None
    return qty, stop


def short_stop_symbol_issue(
    position: dict[str, Any],
    strategy_orders: list[dict[str, Any]],
    *,
    expected_stop: float | None = None,
) -> str | None:
    """Explain why the live stop orders do not protect one short position."""

    symbol = str(position.get("symbol") or "").upper()
    active = [
        row
        for row in strategy_orders
        if str(row.get("symbol") or "").upper() == symbol
        and not _terminal_strategy_order(row)
    ]
    if not active:
        return "no active strategy stop"

    parsed: list[tuple[float, float]] = []
    for row in active:
        values = _short_stop_values(row)
        if values is None:
            order_id = str(row.get("orderId") or row.get("clientOid") or "<unknown>")
            return f"unexpected strategy order {order_id}"
        parsed.append(values)

    position_qty = abs(_signed_position_qty(position))
    stop_qty = sum(qty for qty, _ in parsed)
    qty_tolerance = max(1e-9, position_qty * 1e-6)
    if stop_qty + qty_tolerance < position_qty:
        return f"stop quantity {stop_qty:.8g} < position {position_qty:.8g}"
    if stop_qty - qty_tolerance > position_qty:
        return f"stop quantity {stop_qty:.8g} > position {position_qty:.8g}"

    if expected_stop is not None and expected_stop > 0.0:
        weighted_stop = (
            parsed[0][1]
            if len({stop for _, stop in parsed}) == 1
            else sum(qty * stop for qty, stop in parsed) / stop_qty
        )
        # Multiple increase orders leave multiple exchange stops, each rounded
        # independently, so compare their quantity-weighted protection to the
        # latest weighted-entry stop.  The allowance must cover entry slippage,
        # not just rounding -- see _STOP_NORMALIZATION_TOLERANCE.
        tolerance = max(1e-9, float(expected_stop) * _STOP_NORMALIZATION_TOLERANCE)
        if abs(weighted_stop - float(expected_stop)) > tolerance:
            return (
                f"weighted stop {weighted_stop:.8g} differs from expected "
                f"{float(expected_stop):.8g}"
            )
    else:
        weighted_stop = (
            parsed[0][1]
            if len({stop for _, stop in parsed}) == 1
            else sum(qty * stop for qty, stop in parsed) / stop_qty
        )
    liquidation_raw = position.get("liquidationPrice")
    if liquidation_raw not in (None, ""):
        liquidation = _to_float(liquidation_raw)
        if not isfinite(liquidation) or liquidation <= 0.0:
            return f"liquidationPrice is invalid: {liquidation_raw!r}"
        if weighted_stop >= liquidation:
            return (
                f"stop {weighted_stop:.8g} is not before liquidation "
                f"{liquidation:.8g}"
            )
    return None


def _venue_stop_protected_symbols(
    strategy_orders: list[dict[str, Any]],
    positions: list[dict[str, Any]],
    *,
    expected_stops: dict[str, float] | None = None,
) -> tuple[set[str], dict[str, str]]:
    wanted = {
        str(symbol).upper(): float(stop)
        for symbol, stop in (expected_stops or {}).items()
    }
    protected: set[str] = set()
    reasons: dict[str, str] = {}
    for position in positions:
        if _signed_position_qty(position) >= 0.0:
            continue
        symbol = str(position.get("symbol") or "").upper()
        issue = short_stop_symbol_issue(
            position,
            strategy_orders,
            expected_stop=wanted.get(symbol),
        )
        if issue is None:
            protected.add(symbol)
        else:
            reasons[symbol] = issue
    return protected, reasons


def _venue_readback_short_stops(
    strategy_orders: list[dict[str, Any]] | None,
    positions: list[dict[str, Any]],
) -> dict[str, float]:
    """Return the actual live stop trigger price read back from the venue."""

    if not strategy_orders:
        return {}
    readback: dict[str, float] = {}
    for position in positions:
        if _signed_position_qty(position) >= 0.0:
            continue
        symbol = str(position.get("symbol") or "").upper()
        if not symbol:
            continue
        parsed: list[tuple[float, float]] = []
        for row in strategy_orders:
            if (
                str(row.get("symbol") or "").upper() != symbol
                or _terminal_strategy_order(row)
            ):
                continue
            values = _short_stop_values(row)
            if values is not None:
                parsed.append(values)
        if not parsed:
            continue
        total_qty = sum(qty for qty, _ in parsed)
        if total_qty > 0.0:
            readback[symbol] = (
                parsed[0][1]
                if len({stop for _, stop in parsed}) == 1
                else sum(qty * stop for qty, stop in parsed) / total_qty
            )
    return readback


def _reconcile_short_stop_orders(
    client: LiveTradingClient,
    report: ExecutionReport,
    positions: list[dict[str, Any]],
    *,
    expected_stops: dict[str, float],
) -> tuple[list[dict[str, Any]] | None, str | None, bool]:
    """Collapse per-order exchange stops into one full-position stop per short."""

    try:
        strategy_orders = client.unfilled_strategy_orders(category=UTA_CATEGORY)
    except (BitgetAPIError, ValueError, requests.RequestException) as exc:
        return None, _error_text(exc), False

    changed = False
    mutated = False
    for position in positions:
        if _signed_position_qty(position) >= 0.0:
            continue
        symbol = str(position.get("symbol") or "").upper()
        expected = expected_stops.get(symbol)
        if expected is None or expected <= 0.0:
            continue
        active = [
            row
            for row in strategy_orders
            if str(row.get("symbol") or "").upper() == symbol
            and not _terminal_strategy_order(row)
        ]
        if not active:
            continue
        parsed: list[tuple[dict[str, Any], float, float]] = []
        invalid = False
        for row in active:
            values = _short_stop_values(row)
            if values is None:
                invalid = True
                break
            parsed.append((row, values[0], values[1]))
        if invalid:
            report.failures.append(
                {
                    "symbol": symbol,
                    "action": "VERIFY",
                    "side": "short",
                    "size": "-",
                    "error": (
                        "unexpected strategy order prevents stop normalization; "
                        "risk-reducing close required"
                    ),
                }
            )
            continue

        keeper, keeper_qty, keeper_stop = min(
            parsed,
            key=lambda item: (
                abs(item[2] - float(expected)),
                -int(item[0].get("createdTime") or 0),
            ),
        )
        keeper_id = str(keeper.get("orderId") or "")
        if not keeper_id:
            report.failures.append(
                {
                    "symbol": symbol,
                    "action": "VERIFY",
                    "side": "short",
                    "size": "-",
                    "error": "stop normalization found no strategy orderId",
                }
            )
            continue
        position_qty = abs(_signed_position_qty(position))
        # Always normalize to the exact weighted-entry 20% stop on the venue
        # grid (never skipping up to 0.5%).  ``_STOP_NORMALIZATION_TOLERANCE``
        # remains in ``short_stop_symbol_issue`` only as the emergency-close
        # fallback tolerance if the venue rejects a tick-rounded modify.
        exact_price_tolerance = max(1e-9, abs(float(expected)) * 1e-8)
        symbol_changed = False
        try:
            if (
                abs(keeper_qty - position_qty) > max(1e-9, position_qty * 1e-8)
                or abs(keeper_stop - float(expected)) > exact_price_tolerance
            ):
                mutated = True
                client.modify_strategy_order(
                    order_id=keeper_id,
                    qty=position_qty,
                    stop_loss=float(expected),
                    sl_trigger_by=MARK_PRICE_TRIGGER,
                    sl_order_type="market",
                )
                changed = True
                symbol_changed = True
            cancelled = 0
            for row, _, _ in parsed:
                order_id = str(row.get("orderId") or "")
                if not order_id or order_id == keeper_id:
                    continue
                mutated = True
                client.cancel_strategy_order(order_id=order_id)
                cancelled += 1
                changed = True
                symbol_changed = True
        except (BitgetAPIError, ValueError, requests.RequestException) as exc:
            if (
                len(parsed) == 1
                and abs(keeper_qty - position_qty) <= max(1e-9, position_qty * 1e-8)
                and short_stop_symbol_issue(
                    position, active, expected_stop=float(expected)
                )
                is None
            ):
                report.margin_notes.append(
                    f"{symbol}: 止损微调被交易所拒绝（{_error_text(exc)}），"
                    f"保留现有保护止损 {keeper_stop:.8g}"
                )
            else:
                report.failures.append(
                    {
                        "symbol": symbol,
                        "action": "VERIFY",
                        "side": "short",
                        "size": f"{position_qty:.12g}",
                        "error": f"could not normalize short stop orders: {_error_text(exc)}",
                    }
                )
            continue
        if symbol_changed:
            report.margin_notes.append(
                f"{symbol}: 止损策略单已归一为 {position_qty:.8g} 张 @ "
                f"{float(expected):.8g}，取消 {cancelled} 张重复单"
            )

    if not changed:
        return strategy_orders, None, mutated
    try:
        return (
            client.unfilled_strategy_orders(category=UTA_CATEGORY),
            None,
            mutated,
        )
    except (BitgetAPIError, ValueError, requests.RequestException) as exc:
        return None, _error_text(exc), mutated


def _cancel_symbol_strategy_orders(
    client: LiveTradingClient,
    report: ExecutionReport,
    *,
    symbol: str,
    strict: bool = True,
    note_label: str = "紧急平仓后",
) -> bool:
    """Best-effort removal of every active strategy order on one closed leg."""

    upper = symbol.upper()
    mutated = False
    try:
        rows = client.unfilled_strategy_orders(category=UTA_CATEGORY)
    except (BitgetAPIError, ValueError, requests.RequestException) as exc:
        if strict:
            report.failures.append(
                {
                    "symbol": upper,
                    "action": "VERIFY",
                    "side": "short",
                    "size": "-",
                    "error": (
                        "could not query strategy orders after emergency close: "
                        f"{_error_text(exc)}"
                    ),
                }
            )
        else:
            report.margin_notes.append(
                f"{upper}: {note_label}查询残余策略单失败（{_error_text(exc)}）"
            )
        return mutated
    for row in rows:
        if str(row.get("symbol") or "").upper() != upper or _terminal_strategy_order(row):
            continue
        order_id = str(row.get("orderId") or "")
        client_oid = str(row.get("clientOid") or "")
        if not order_id and not client_oid:
            if strict:
                report.failures.append(
                    {
                        "symbol": upper,
                        "action": "VERIFY",
                        "side": "short",
                        "size": "-",
                        "error": "active strategy order has neither orderId nor clientOid",
                    }
                )
            continue
        mutated = True
        try:
            client.cancel_strategy_order(
                order_id=order_id or None,
                client_oid=None if order_id else client_oid,
            )
            report.margin_notes.append(
                f"{upper}: {note_label}已撤销策略单 {order_id or client_oid}"
            )
        except (BitgetAPIError, ValueError, requests.RequestException) as exc:
            if strict:
                report.failures.append(
                    {
                        "symbol": upper,
                        "action": "VERIFY",
                        "side": "short",
                        "size": "-",
                        "error": (
                            "could not cancel strategy order after emergency close: "
                            f"{_error_text(exc)}"
                        ),
                    }
                )
            else:
                report.margin_notes.append(
                    f"{upper}: {note_label}撤销策略单失败（{_error_text(exc)}）"
                )
    return mutated


def _short_stop_confirmed(requested: float | None, payload: dict[str, Any]) -> bool:
    if requested is None:
        return False
    attached = _to_float(payload.get("stopLoss"))
    trigger = str(payload.get("slTriggerBy") or "").lower()
    order_type = str(payload.get("slOrderType") or "").lower()
    tolerance = max(1e-9, abs(float(requested)) * 1e-8)
    return (
        attached > 0.0
        and abs(attached - float(requested)) <= tolerance
        and trigger == MARK_PRICE_TRIGGER
        and order_type == "market"
    )


def _short_stop_from_position(
    position: dict[str, Any],
    *,
    short_stop_loss_pct: float | None,
    contract_specs_by_symbol: Mapping[str, ContractSpec] | None,
) -> float | None:
    """Return the stop implied by the venue's actual weighted entry price."""

    if short_stop_loss_pct is None:
        return None
    try:
        entry = float(position.get("avgPrice") or 0.0)
    except (TypeError, ValueError):
        return None
    if not isfinite(entry) or entry <= 0.0:
        return None
    raw_stop = entry * (1.0 + float(short_stop_loss_pct))
    symbol = str(position.get("symbol") or "").upper()
    spec = (contract_specs_by_symbol or {}).get(symbol)
    return spec.round_up_price(raw_stop) if spec is not None else raw_stop


def _positions_funding_signature(
    positions: list[dict[str, Any]],
) -> tuple[tuple[str, str, float, str, str], ...]:
    items: list[tuple[str, str, float, str, str]] = []
    for row in positions:
        qty = _signed_position_qty(row)
        if abs(qty) <= 1e-12:
            continue
        items.append(
            (
                str(row.get("symbol") or "").upper(),
                str(row.get("posSide") or "").lower(),
                round(qty, 12),
                str(row.get("positionId") or ""),
                str(row.get("totalFunding") or ""),
            )
        )
    return tuple(sorted(items))


def _is_transient_margin_error(error: Exception) -> bool:
    if isinstance(error, requests.RequestException) or isinstance(
        error.__cause__, requests.RequestException
    ):
        return True
    text = _error_text(error).lower()
    return any(
        marker in text
        for marker in (
            "request failed:",
            "http 429",
            "http 500",
            "http 502",
            "http 503",
            "http 504",
            "timed out",
            "timeout",
            "connection",
        )
    )


@dataclass(frozen=True)
class MakerExecutionConfig:
    """Configuration for Smart Maker-First (post_only -> IOC collar -> market)."""

    mode: str = "ioc_collar"
    chase_seconds: float = 30.0
    poll_seconds: float = 6.0
    max_reprices: int = 4
    order_poll_seconds: float = 1.0
    adverse_drift_bps: float = 25.0
    max_spread_bps: float = 50.0


@dataclass
class SmartOrderOutcome:
    """Result of executing one logical OrderIntent via Maker-First + Taker sweep."""

    fill: OrderFill | None = None
    notes: list[str] = field(default_factory=list)
    failures: list[dict[str, str]] = field(default_factory=list)
    halt_all_orders: bool = False
    isolated_ok: bool = True


def fetch_single_execution_quote(
    session: requests.Session,
    symbol: str,
    *,
    url: str = BITGET_TICKERS_URL,
    timeout_seconds: float = 5.0,
) -> ExecutionQuote | None:
    """Fetch a low-latency single-symbol BBO quote for Maker chase repricing."""

    upper = str(symbol).strip().upper()
    if not upper:
        return None
    try:
        response = session.get(
            url,
            params={"category": UTA_CATEGORY, "symbol": upper},
            timeout=timeout_seconds,
        )
        if not response.ok:
            return None
        payload = response.json()
    except (requests.RequestException, ValueError):
        return None
    if not isinstance(payload, dict) or str(payload.get("code", "")) not in {"0", "00000"}:
        return None
    try:
        received_at = _timestamp_ms(payload.get("requestTime"))
    except (TypeError, ValueError, OverflowError):
        received_at = _timestamp_ms(int(time.time() * 1000))
    rows = payload.get("data")
    if isinstance(rows, dict):
        rows = [rows]
    if not isinstance(rows, list):
        return None
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        if str(row.get("symbol", "")).strip().upper() != upper:
            continue
        quote = _quote_from_row(row, received_at)
        if quote is not None:
            return quote
    return None


def compute_passive_maker_price(
    side: str,
    bid_price: float,
    ask_price: float,
    spec: ContractSpec,
) -> float:
    """Compute grid-snapped passive post_only price without crossing the book.

    * ``buy``: ``min(bid + tick, ask - tick)`` when ``ask - bid >= 2 * tick``,
      else ``bid`` (strictly ``< ask``).
    * ``sell``: ``max(ask - tick, bid + tick)`` when ``ask - bid >= 2 * tick``,
      else ``ask`` (strictly ``> bid``).
    """

    side_norm = str(side).strip().lower()
    if side_norm not in {"buy", "sell"}:
        raise ValueError(f"side must be 'buy' or 'sell', got {side!r}")
    if (
        not isfinite(float(bid_price))
        or not isfinite(float(ask_price))
        or float(bid_price) <= 0.0
        or float(ask_price) <= 0.0
        or float(ask_price) < float(bid_price)
    ):
        return 0.0
    tick = float(spec.price_multiplier)
    if tick <= 0.0 and spec.price_precision is not None:
        tick = float(10 ** (-int(spec.price_precision)))
    if not isfinite(tick) or tick <= 0.0:
        return 0.0
    best_bid = spec.round_down_price(float(bid_price))
    best_ask = spec.round_up_price(float(ask_price))
    if best_bid <= 0.0 or best_ask <= 0.0:
        return 0.0
    if best_ask <= best_bid + 1e-12:
        return best_bid if side_norm == "buy" else best_ask
    spread = best_ask - best_bid
    if side_norm == "buy":
        candidate = (
            min(best_bid + tick, best_ask - tick)
            if spread >= 2.0 * tick - 1e-12
            else best_bid
        )
        price = spec.round_down_price(candidate)
        if price >= best_ask - 1e-12:
            price = spec.round_down_price(best_ask - tick)
        return max(0.0, price)
    candidate = (
        max(best_ask - tick, best_bid + tick)
        if spread >= 2.0 * tick - 1e-12
        else best_ask
    )
    price = spec.round_up_price(candidate)
    if price <= best_bid + 1e-12:
        price = spec.round_up_price(best_bid + tick)
    return max(0.0, price)


def _minimum_tradeable_qty(spec: ContractSpec, price: float) -> float | None:
    """Smallest exchange-step quantity that clears Bitget's USDT notional floor."""

    if not isfinite(price) or price <= 0.0:
        return None
    step = max(float(spec.quantity_multiplier), float(spec.min_order_qty), 0.0)
    if not isfinite(step) or step <= 0.0:
        return None
    required = max(float(spec.minimum_notional()), step * price) / price
    steps = max(1, int(ceil(required / step - 1e-12)))
    qty = spec.round_down_qty(float(steps) * step)
    if qty <= 0.0 or not spec.is_tradeable(qty, price):
        qty = spec.round_down_qty(qty + step)
    return qty if qty > 0.0 and spec.is_tradeable(qty, price) else None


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


def _child_client_oid(
    prefix: str,
    *,
    tag_char: str,
    attempt: int,
    symbol: str,
    action: str,
    side: str,
    pos_side: str,
    reduce_only: bool,
) -> str:
    identity = "|".join(
        (
            f"child-{tag_char}-{attempt}",
            symbol.upper(),
            action.upper(),
            side.lower(),
            pos_side.lower(),
            "reduce" if reduce_only else "open",
        )
    )
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
    return f"{prefix}{tag_char}{digest}"


def _is_post_only_reject(error: Exception) -> bool:
    text = _error_text(error).lower()
    return any(
        marker in text
        for marker in (
            "post_only",
            "post only",
            "post-only",
            "40768",
            "45110",
            "25204",
            "immediately match",
            "would match",
            "maker only",
        )
    )


def _is_benign_cancel_race_error(error: Exception) -> bool:
    text = _error_text(error).lower()
    return any(
        marker in text
        for marker in (
            "43001",
            "40768",
            "25207",
            "order does not exist",
            "order not exist",
            "already filled",
            "already canceled",
            "already cancelled",
            "filled or cancelled",
            "cannot cancel",
        )
    )


def _extract_child_fill_record(
    payload: Mapping[str, Any],
    *,
    order_id: str,
    client_oid: str,
    leg_type: str,
) -> tuple[float, dict[str, Any] | None]:
    filled = _required_float(payload.get("cumExecQty"), "order cumExecQty")
    if filled < 0.0:
        raise ValueError("order cumExecQty must be non-negative")
    fee, fee_coin = _fee_from_detail(payload)
    if filled <= 1e-12:
        return 0.0, None
    avg_price = _required_float(
        payload.get("avgPrice"), "order avgPrice", positive=True
    )
    if payload.get("cumExecValue") not in (None, ""):
        notional = _required_float(
            payload.get("cumExecValue"), "order cumExecValue", positive=True
        )
    else:
        notional = filled * avg_price
    status = str(payload.get("orderStatus") or _FILLED)
    return filled, {
        "order_id": order_id,
        "client_oid": client_oid,
        "leg_type": leg_type,
        "qty": filled,
        "avg_price": avg_price,
        "notional": notional,
        "fee": fee,
        "fee_coin": fee_coin or "USDT",
        "status": status,
    }


def _size_remainder_for_sweep(
    *,
    symbol: str,
    order: OrderIntent,
    filled_so_far: float,
    initial_leg_qty: float,
    spec: ContractSpec | None,
    ref_price: float,
    notes: list[str],
) -> tuple[float, float, str]:
    """Resolve sub-$5 partial-fill remainder per _minimum_trade_would_improve."""

    raw_remaining = max(0.0, float(order.size) - float(filled_so_far))
    remaining_qty = (
        spec.round_down_qty(raw_remaining)
        if spec is not None and raw_remaining > 1e-12
        else raw_remaining
    )
    if remaining_qty <= 1e-12:
        return 0.0, float(filled_so_far), ""
    if filled_so_far <= 1e-12 or order.action == "CLOSE" or spec is None:
        return remaining_qty, float(order.size), ""
    if not isfinite(ref_price) or ref_price <= 0.0 or spec.is_tradeable(remaining_qty, ref_price):
        return remaining_qty, float(order.size), ""

    min_qty = _minimum_tradeable_qty(spec, ref_price)
    if min_qty is not None and _minimum_trade_would_improve(
        filled_so_far, float(order.size), min_qty
    ):
        sweep_qty = min_qty
        if order.reduce_only and initial_leg_qty > 0.0:
            max_reducible = spec.round_down_qty(max(0.0, initial_leg_qty - filled_so_far))
            if max_reducible + 1e-12 < min_qty:
                notes.append(
                    f"{symbol}: 部分减仓后剩余尾差 {remaining_qty:.8g} 低于最小单阈值且不足补手，保留微尘"
                )
                return 0.0, float(filled_so_far), "maker_sub_min_dust_skipped"
            sweep_qty = min(min_qty, max_reducible)
        notes.append(
            f"{symbol}: 部分成交后尾差 {remaining_qty:.8g} 小于最小下单额，"
            f"按最小可交易手数 {sweep_qty:.8g} 扫单对齐"
        )
        return sweep_qty, float(filled_so_far) + sweep_qty, "maker_sub_min_min_lot_swept"

    notes.append(
        f"{symbol}: 已成交 {filled_so_far:.8g}/{order.size:.8g}，"
        f"剩余微尘 {remaining_qty:.8g} 低于半手最小单阈值，无需补单"
    )
    return 0.0, float(filled_so_far), "maker_sub_min_dust_skipped"


def execute_smart_maker_or_ioc(
    client: LiveTradingClient,
    order: OrderIntent,
    *,
    pos_side: str,
    hedging: bool,
    margin_mode: str | None,
    require_isolated: bool,
    isolated_ok: bool,
    spec: ContractSpec | None,
    initial_quote: Any | None,
    quote_fetcher: Callable[[str], Any | None] | None,
    maker_config: MakerExecutionConfig,
    ioc_collar_bps: float | None,
    initial_leg_qty: float = 0.0,
    fill_timeout_seconds: float = 20.0,
    poll_interval_seconds: float = 1.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    prefix: str = "atlas20",
) -> SmartOrderOutcome:
    """Execute one OrderIntent via Smart Maker-First (post_only -> IOC -> market)."""

    outcome = SmartOrderOutcome(isolated_ok=isolated_ok)
    symbol = order.symbol
    order_pos_side = str(pos_side).lower()
    active_margin_mode = margin_mode

    def _place_with_recovery(
        *,
        qty: float,
        order_type: str,
        price: float | None,
        time_in_force: str | None,
        client_oid: str,
        fallback_attempt: int,
        allow_post_only_reject: bool = False,
    ) -> tuple[dict[str, Any] | None, str, bool]:
        """Place one child order; returns (placed_payload, final_coid, post_only_rejected)."""

        nonlocal active_margin_mode
        body: dict[str, Any] = {
            "symbol": symbol,
            "qty": qty,
            "side": order.side,
            "order_type": order_type,
            "pos_side": order_pos_side if hedging else None,
            "reduce_only": order.reduce_only and not hedging,
            "client_oid": client_oid,
        }
        if active_margin_mode:
            body["margin_mode"] = active_margin_mode
        if order_type == "limit" and price is not None:
            body["price"] = price
        if time_in_force is not None:
            body["time_in_force"] = time_in_force

        try:
            placed = client.place_order(**body)
            return placed, str(body["client_oid"]), False
        except (BitgetAPIError, requests.RequestException) as exc:
            if "margin_mode" in body and is_isolated_unsupported(exc):
                if require_isolated:
                    raise BitgetAPIError(
                        f"isolated margin is required but order setup failed: {exc}"
                    ) from exc
                outcome.isolated_ok = False
                active_margin_mode = None
                outcome.notes.append(
                    "逐仓不可用（venue 拒绝 25200 fixedMargin）→ 已按全仓执行"
                )
                body.pop("margin_mode", None)
                body["client_oid"] = _child_client_oid(
                    prefix,
                    tag_char="f",
                    attempt=fallback_attempt,
                    symbol=symbol,
                    action=order.action,
                    side=order.side,
                    pos_side=order_pos_side,
                    reduce_only=order.reduce_only,
                )
                try:
                    placed = client.place_order(**body)
                    return placed, str(body["client_oid"]), False
                except (BitgetAPIError, requests.RequestException) as retry_exc:
                    recovered = _lookup_order_by_client_oid(
                        client, str(body["client_oid"])
                    )
                    if _recovered_order_matches(
                        recovered,
                        symbol=symbol,
                        side=order.side,
                        pos_side=order_pos_side,
                    ):
                        outcome.notes.append(
                            f"{symbol}: 下单响应不明确，已按 clientOid 回查确认"
                        )
                        return recovered, str(body["client_oid"]), False
                    if allow_post_only_reject and _is_post_only_reject(retry_exc):
                        return None, str(body["client_oid"]), True
                    raise retry_exc

            recovered = _lookup_order_by_client_oid(client, str(body["client_oid"]))
            if _recovered_order_matches(
                recovered,
                symbol=symbol,
                side=order.side,
                pos_side=order_pos_side,
            ):
                outcome.notes.append(
                    f"{symbol}: 下单响应不明确，已按 clientOid 回查确认"
                )
                return recovered, str(body["client_oid"]), False
            if allow_post_only_reject and _is_post_only_reject(exc):
                return None, str(body["client_oid"]), True
            raise

    def _resolve_order_id(placed: dict[str, Any], coid: str) -> str:
        oid = str(placed.get("orderId") or "")
        if oid:
            return oid
        recovered = _lookup_order_by_client_oid(client, coid)
        if _recovered_order_matches(
            recovered,
            symbol=symbol,
            side=order.side,
            pos_side=order_pos_side,
        ):
            resolved = str(recovered.get("orderId") or "")
            if resolved:
                outcome.notes.append(
                    f"{symbol}: 下单响应缺少 orderId，已按 clientOid 回查确认"
                )
                return resolved
        return ""

    def _cancel_and_confirm_terminal(order_id: str) -> tuple[dict[str, Any], str]:
        cancel_err = ""
        try:
            client.cancel_order(category=UTA_CATEGORY, order_id=order_id)
        except (BitgetAPIError, ValueError, requests.RequestException) as exc:
            if not _is_benign_cancel_race_error(exc):
                cancel_err = _error_text(exc)
        try:
            after = wait_for_fill(
                client,
                order_id=order_id,
                timeout_seconds=min(max(fill_timeout_seconds, 1.0), 5.0),
                poll_interval_seconds=min(max(poll_interval_seconds, 0.2), 1.0),
                sleep=sleep,
                clock=clock,
            )
        except (BitgetAPIError, ValueError, requests.RequestException) as exc:
            after = {}
            cancel_err = f"{cancel_err}; {_error_text(exc)}".strip("; ")
        final_status = str(after.get("orderStatus") or "")
        if _is_terminal_order_status(final_status):
            return after, ""
        return after, cancel_err or f"non-terminal status={final_status or 'unknown'}"

    filled_children: list[dict[str, Any]] = []
    last_order_id = ""
    last_client_oid = ""
    last_status = ""
    current_quote = initial_quote

    def _refresh_quote() -> Any | None:
        nonlocal current_quote
        if quote_fetcher is not None:
            fresh = quote_fetcher(symbol)
            if fresh is not None:
                current_quote = fresh
        return current_quote

    def _quote_prices(q: Any | None) -> tuple[float, float, float, float]:
        if q is None:
            return 0.0, 0.0, 0.0, float("inf")
        bid_p = _to_float(getattr(q, "bid_price", None))
        ask_p = _to_float(getattr(q, "ask_price", None))
        if bid_p <= 0.0 or ask_p <= 0.0 or ask_p < bid_p:
            return 0.0, 0.0, 0.0, float("inf")
        mid_p = 0.5 * (bid_p + ask_p)
        spread_bps = (ask_p - bid_p) / mid_p * 10_000.0 if mid_p > 0.0 else float("inf")
        return bid_p, ask_p, mid_p, spread_bps

    # -- Phase 1: Bounded Passive post_only Maker Chase --------------------
    bid_px, ask_px, initial_mid, spread_bps = _quote_prices(current_quote)
    maker_eligible = (
        maker_config.mode == "maker_first"
        and order.stop_loss is None
        and spec is not None
        and initial_mid > 0.0
        and spread_bps <= float(maker_config.max_spread_bps)
        and (
            order.action == "CLOSE"
            or spec.is_tradeable(float(order.size), initial_mid)
        )
    )

    maker_attempts = 0
    reprices = 0
    chase_deadline = clock() + max(0.0, float(maker_config.chase_seconds))
    slice_seconds = max(0.2, float(maker_config.poll_seconds))
    inner_poll = min(max(0.2, float(maker_config.order_poll_seconds)), slice_seconds)

    try:
        while maker_eligible and clock() < chase_deadline:
            filled_so_far = sum(float(c["qty"]) for c in filled_children)
            raw_rem = max(0.0, float(order.size) - filled_so_far)
            assert spec is not None
            rem_qty = spec.round_down_qty(raw_rem) if raw_rem > 1e-12 else 0.0
            if rem_qty <= 1e-12:
                break
            bid_px, ask_px, cur_mid, cur_spread = _quote_prices(current_quote)
            if cur_mid <= 0.0 or cur_spread > float(maker_config.max_spread_bps):
                break
            adverse_bps = (
                (cur_mid - initial_mid) / initial_mid * 10_000.0
                if order.side == "buy"
                else (initial_mid - cur_mid) / initial_mid * 10_000.0
            )
            if adverse_bps >= float(maker_config.adverse_drift_bps):
                outcome.notes.append(
                    f"{symbol}: 行情逆向偏移 {adverse_bps:.1f} bps >= "
                    f"{maker_config.adverse_drift_bps:g} bps，提前转入 IOC 保护扫单"
                )
                break
            if order.action != "CLOSE" and not spec.is_tradeable(rem_qty, cur_mid):
                break
            passive_price = compute_passive_maker_price(
                order.side, bid_px, ask_px, spec
            )
            if passive_price <= 0.0:
                break

            maker_coid = _child_client_oid(
                prefix,
                tag_char="m",
                attempt=maker_attempts,
                symbol=symbol,
                action=order.action,
                side=order.side,
                pos_side=order_pos_side,
                reduce_only=order.reduce_only,
            )
            maker_attempts += 1
            placed, final_coid, post_only_rejected = _place_with_recovery(
                qty=rem_qty,
                order_type="limit",
                price=passive_price,
                time_in_force="post_only",
                client_oid=maker_coid,
                fallback_attempt=maker_attempts,
                allow_post_only_reject=True,
            )
            last_client_oid = final_coid
            if post_only_rejected or placed is None:
                last_status = _CANCELLED
                if reprices >= int(maker_config.max_reprices) or clock() >= chase_deadline:
                    break
                reprices += 1
                _refresh_quote()
                sleep(min(0.2, max(0.0, chase_deadline - clock())))
                continue

            child_id = _resolve_order_id(placed, final_coid)
            if not child_id:
                outcome.failures.append(
                    {
                        "symbol": symbol,
                        "action": order.action,
                        "side": order.side,
                        "size": f"{order.size:.12g}",
                        "error": "venue did not return orderId for post_only child order",
                    }
                )
                outcome.halt_all_orders = True
                break
            last_order_id = child_id
            resting_price = passive_price
            slice_deadline = min(chase_deadline, clock() + slice_seconds)

            # Poll inside slice; preserve FIFO queue across slices when BBO is unchanged.
            exit_outer_chase = False
            while True:
                try:
                    info = client.order_info(order_id=child_id)
                except (BitgetAPIError, requests.RequestException):
                    info = {}
                status = str(info.get("orderStatus") or "")
                last_status = status or last_status
                if _is_terminal_order_status(status):
                    child_qty, child_rec = _extract_child_fill_record(
                        info,
                        order_id=child_id,
                        client_oid=final_coid,
                        leg_type="post_only",
                    )
                    if child_rec is not None:
                        filled_children.append(child_rec)
                    total_now = sum(float(c["qty"]) for c in filled_children)
                    if status.lower() == _FILLED or total_now + 1e-12 >= float(order.size):
                        exit_outer_chase = True
                        break
                    # Auto-cancelled by matching engine (e.g. post_only crossed BBO).
                    if reprices >= int(maker_config.max_reprices) or clock() >= chase_deadline:
                        exit_outer_chase = True
                        break
                    reprices += 1
                    _refresh_quote()
                    sleep(min(0.2, max(0.0, chase_deadline - clock())))
                    break

                now_val = clock()
                if now_val < slice_deadline:
                    sleep(min(inner_poll, max(0.0, slice_deadline - now_val)))
                    continue

                # Slice boundary reached while resting order is still open.
                _refresh_quote()
                b_px, a_px, c_mid, c_spr = _quote_prices(current_quote)
                adv_now = (
                    (c_mid - initial_mid) / initial_mid * 10_000.0
                    if (c_mid > 0.0 and order.side == "buy")
                    else (
                        (initial_mid - c_mid) / initial_mid * 10_000.0
                        if c_mid > 0.0
                        else float("inf")
                    )
                )
                desired_px = (
                    compute_passive_maker_price(order.side, b_px, a_px, spec)
                    if c_mid > 0.0 and c_spr <= float(maker_config.max_spread_bps)
                    else 0.0
                )
                if (
                    clock() < chase_deadline
                    and adv_now < float(maker_config.adverse_drift_bps)
                    and desired_px > 0.0
                    and abs(desired_px - resting_price) <= 1e-12
                ):
                    # Preserve FIFO queue priority when BBO passive price is unchanged!
                    slice_deadline = min(chase_deadline, clock() + slice_seconds)
                    sleep(min(inner_poll, max(0.0, slice_deadline - clock())))
                    continue

                # Cancel unfilled remainder and verify terminal state before any new order!
                term_info, cancel_err = _cancel_and_confirm_terminal(child_id)
                if cancel_err:
                    outcome.halt_all_orders = True
                    outcome.failures.append(
                        {
                            "symbol": symbol,
                            "action": order.action,
                            "side": order.side,
                            "size": f"{order.size:.12g}",
                            "error": (
                                "post_only child order could not be proven terminal "
                                f"({cancel_err})"
                            ),
                        }
                    )
                    exit_outer_chase = True
                    break

                last_status = str(term_info.get("orderStatus") or _CANCELLED)
                _, child_rec = _extract_child_fill_record(
                    term_info,
                    order_id=child_id,
                    client_oid=final_coid,
                    leg_type="post_only",
                )
                if child_rec is not None:
                    filled_children.append(child_rec)
                total_now = sum(float(c["qty"]) for c in filled_children)
                if total_now + 1e-12 >= float(order.size):
                    exit_outer_chase = True
                    break
                if (
                    clock() < chase_deadline
                    and reprices < int(maker_config.max_reprices)
                    and adv_now < float(maker_config.adverse_drift_bps)
                    and c_mid > 0.0
                ):
                    reprices += 1
                    break
                exit_outer_chase = True
                break

            if exit_outer_chase or outcome.halt_all_orders:
                break

        # -- Phase 2: Remainder Sizing (Bug b) + IOC Collar -> Market Sweep ---
        dust_reason = ""
        expected_final_qty = float(order.size)
        if not outcome.halt_all_orders and not outcome.failures:
            filled_so_far = sum(float(c["qty"]) for c in filled_children)
            if filled_so_far + 1e-12 < float(order.size):
                if maker_attempts > 0:
                    _refresh_quote()
                _, _, sweep_mid, _ = _quote_prices(current_quote)
                ref_price = sweep_mid if sweep_mid > 0.0 else float(order.price)
                sweep_qty, expected_final_qty, dust_reason = _size_remainder_for_sweep(
                    symbol=symbol,
                    order=order,
                    filled_so_far=filled_so_far,
                    initial_leg_qty=initial_leg_qty,
                    spec=spec,
                    ref_price=ref_price,
                    notes=outcome.notes,
                )

                # Step 2a: ±15 bps IOC Limit Collar
                if (
                    sweep_qty > 1e-12
                    and ioc_collar_bps is not None
                    and float(ioc_collar_bps) > 0.0
                    and current_quote is not None
                    and spec is not None
                ):
                    collar = float(ioc_collar_bps) / 10_000.0
                    if order.side == "buy":
                        ask_val = _to_float(getattr(current_quote, "ask_price", None))
                        collar_px = (
                            spec.round_up_price(ask_val * (1.0 + collar))
                            if ask_val > 0.0
                            else 0.0
                        )
                    else:
                        bid_val = _to_float(getattr(current_quote, "bid_price", None))
                        collar_px = (
                            spec.round_down_price(bid_val * (1.0 - collar))
                            if bid_val > 0.0
                            else 0.0
                        )
                    if collar_px > 0.0:
                        ioc_coid = _child_client_oid(
                            prefix,
                            tag_char="c",
                            attempt=0,
                            symbol=symbol,
                            action=order.action,
                            side=order.side,
                            pos_side=order_pos_side,
                            reduce_only=order.reduce_only,
                        )
                        ioc_placed, ioc_final_coid, _ = _place_with_recovery(
                            qty=sweep_qty,
                            order_type="limit",
                            price=collar_px,
                            time_in_force="ioc",
                            client_oid=ioc_coid,
                            fallback_attempt=maker_attempts + 1,
                        )
                        last_client_oid = ioc_final_coid
                        assert ioc_placed is not None
                        ioc_id = _resolve_order_id(ioc_placed, ioc_final_coid)
                        if not ioc_id:
                            outcome.halt_all_orders = True
                            outcome.failures.append(
                                {
                                    "symbol": symbol,
                                    "action": order.action,
                                    "side": order.side,
                                    "size": f"{order.size:.12g}",
                                    "error": "venue did not return orderId for IOC collar child",
                                }
                            )
                        else:
                            last_order_id = ioc_id
                            ioc_info = wait_for_fill(
                                client,
                                order_id=ioc_id,
                                timeout_seconds=fill_timeout_seconds,
                                poll_interval_seconds=poll_interval_seconds,
                                sleep=sleep,
                                clock=clock,
                            )
                            if not _is_terminal_order_status(
                                str(ioc_info.get("orderStatus") or "")
                            ):
                                ioc_info, ioc_cancel_err = _cancel_and_confirm_terminal(
                                    ioc_id
                                )
                                if ioc_cancel_err:
                                    outcome.halt_all_orders = True
                                    outcome.failures.append(
                                        {
                                            "symbol": symbol,
                                            "action": order.action,
                                            "side": order.side,
                                            "size": f"{order.size:.12g}",
                                            "error": (
                                                "IOC collar child remained non-terminal "
                                                f"({ioc_cancel_err})"
                                            ),
                                        }
                                    )
                            if not outcome.halt_all_orders:
                                last_status = str(
                                    ioc_info.get("orderStatus") or _CANCELLED
                                )
                                ioc_filled, ioc_rec = _extract_child_fill_record(
                                    ioc_info,
                                    order_id=ioc_id,
                                    client_oid=ioc_final_coid,
                                    leg_type="ioc_collar",
                                )
                                if ioc_rec is not None:
                                    filled_children.append(ioc_rec)
                                rem_after_ioc = max(0.0, sweep_qty - ioc_filled)
                                if ioc_filled > 1e-12 and rem_after_ioc > 1e-12:
                                    total_after_ioc = sum(
                                        float(c["qty"]) for c in filled_children
                                    )
                                    sweep_qty, expected_final_qty, dust_reason = (
                                        _size_remainder_for_sweep(
                                            symbol=symbol,
                                            order=order,
                                            filled_so_far=total_after_ioc,
                                            initial_leg_qty=initial_leg_qty,
                                            spec=spec,
                                            ref_price=ref_price,
                                            notes=outcome.notes,
                                        )
                                    )
                                else:
                                    sweep_qty = (
                                        spec.round_down_qty(rem_after_ioc)
                                        if spec is not None and rem_after_ioc > 1e-12
                                        else rem_after_ioc
                                    )

                # Step 2b: Market Final Fallback
                if (
                    sweep_qty > 1e-12
                    and not outcome.halt_all_orders
                    and not outcome.failures
                ):
                    mkt_coid = _child_client_oid(
                        prefix,
                        tag_char="k",
                        attempt=0,
                        symbol=symbol,
                        action=order.action,
                        side=order.side,
                        pos_side=order_pos_side,
                        reduce_only=order.reduce_only,
                    )
                    mkt_placed, mkt_final_coid, _ = _place_with_recovery(
                        qty=sweep_qty,
                        order_type="market",
                        price=None,
                        time_in_force=None,
                        client_oid=mkt_coid,
                        fallback_attempt=maker_attempts + 2,
                    )
                    last_client_oid = mkt_final_coid
                    assert mkt_placed is not None
                    mkt_id = _resolve_order_id(mkt_placed, mkt_final_coid)
                    if not mkt_id:
                        outcome.halt_all_orders = True
                        outcome.failures.append(
                            {
                                "symbol": symbol,
                                "action": order.action,
                                "side": order.side,
                                "size": f"{order.size:.12g}",
                                "error": "venue did not return orderId for market fallback child",
                            }
                        )
                    else:
                        last_order_id = mkt_id
                        mkt_info = wait_for_fill(
                            client,
                            order_id=mkt_id,
                            timeout_seconds=fill_timeout_seconds,
                            poll_interval_seconds=poll_interval_seconds,
                            sleep=sleep,
                            clock=clock,
                        )
                        if not _is_terminal_order_status(
                            str(mkt_info.get("orderStatus") or "")
                        ):
                            mkt_info, mkt_cancel_err = _cancel_and_confirm_terminal(
                                mkt_id
                            )
                            if mkt_cancel_err:
                                outcome.halt_all_orders = True
                                outcome.failures.append(
                                    {
                                        "symbol": symbol,
                                        "action": order.action,
                                        "side": order.side,
                                        "size": f"{order.size:.12g}",
                                        "error": (
                                            "market fallback child remained non-terminal "
                                            f"({mkt_cancel_err})"
                                        ),
                                    }
                                )
                        if not outcome.halt_all_orders:
                            last_status = str(mkt_info.get("orderStatus") or _CANCELLED)
                            _, mkt_rec = _extract_child_fill_record(
                                mkt_info,
                                order_id=mkt_id,
                                client_oid=mkt_final_coid,
                                leg_type="market",
                            )
                            if mkt_rec is not None:
                                filled_children.append(mkt_rec)
    except (BitgetAPIError, ValueError, requests.RequestException) as exc:
        outcome.failures.append(
            {
                "symbol": symbol,
                "action": order.action,
                "side": order.side,
                "size": f"{order.size:.12g}",
                "error": _error_text(exc),
            }
        )
        if is_isolated_unsupported(exc):
            outcome.notes.append(f"{symbol}: {exc}")

    # -- Aggregate Conservation Parent OrderFill ---------------------------
    total_qty = sum(float(c["qty"]) for c in filled_children)
    if total_qty > 1e-12:
        total_notional = sum(float(c["notional"]) for c in filled_children)
        weighted_avg_price = (
            sum(float(c["qty"]) * float(c["avg_price"]) for c in filled_children)
            / total_qty
        )
        total_fee = sum(float(c["fee"]) for c in filled_children)
        maker_qty = sum(
            float(c["qty"])
            for c in filled_children
            if str(c.get("leg_type")) == "post_only"
        )
        taker_qty = sum(
            float(c["qty"])
            for c in filled_children
            if str(c.get("leg_type")) != "post_only"
        )
        child_ids = tuple(
            str(c["order_id"]) for c in filled_children if str(c.get("order_id") or "")
        )
        child_coids = tuple(
            str(c["client_oid"])
            for c in filled_children
            if str(c.get("client_oid") or "")
        )
        tol = max(1e-9, abs(expected_final_qty) * 1e-8)
        complete = (
            not outcome.failures
            and not outcome.halt_all_orders
            and abs(total_qty - expected_final_qty) <= tol
        )
        parent_status = _FILLED if complete else "partially_filled"
        if not complete and not outcome.failures:
            outcome.failures.append(
                {
                    "symbol": symbol,
                    "action": order.action,
                    "side": order.side,
                    "size": f"{order.size:.12g}",
                    "error": (
                        f"maker_first order incomplete "
                        f"(filled {total_qty:.8g}/{expected_final_qty:.8g})"
                    ),
                }
            )
        if maker_qty > 1e-12:
            realized_bps = (
                total_fee / total_notional * 10_000.0 if total_notional > 0.0 else 0.0
            )
            outcome.notes.append(
                f"{symbol}: Maker-First 成交 {total_qty:.8g} 枚"
                f"（Maker {maker_qty:.8g} / Taker {taker_qty:.8g}，"
                f"综合费率 {realized_bps:.2f} bps，{len(filled_children)} 笔子单）"
            )
        outcome.fill = OrderFill(
            asset=order.asset,
            symbol=symbol,
            action=order.action,
            side=order.side,
            stop_loss=None,
            requested_size=order.size,
            filled_size=total_qty,
            avg_price=weighted_avg_price,
            notional=total_notional,
            fee=total_fee,
            fee_coin="USDT",
            order_id=str(filled_children[-1]["order_id"]),
            status=parent_status,
            position_side=order_pos_side,
            client_oid=str(filled_children[-1]["client_oid"]),
            reason=dust_reason,
            execution_mode="maker_first",
            maker_filled_qty=maker_qty,
            taker_filled_qty=taker_qty,
            child_order_ids=child_ids,
            child_client_oids=child_coids,
            child_fills=tuple(dict(c) for c in filled_children),
        )
        return outcome

    # Zero fill across all attempted legs.
    if last_order_id and not outcome.failures:
        outcome.fill = OrderFill(
            asset=order.asset,
            symbol=symbol,
            action=order.action,
            side=order.side,
            stop_loss=None,
            requested_size=order.size,
            filled_size=0.0,
            avg_price=0.0,
            notional=0.0,
            fee=0.0,
            fee_coin="",
            order_id=last_order_id,
            status=last_status or _CANCELLED,
            position_side=order_pos_side,
            client_oid=last_client_oid,
            execution_mode="maker_first",
        )
        outcome.failures.append(
            {
                "symbol": symbol,
                "action": order.action,
                "side": order.side,
                "size": f"{order.size:.12g}",
                "error": (
                    "order cancelled by the venue"
                    if (last_status or _CANCELLED).lower() in {_CANCELLED, "canceled"}
                    else f"order not filled (status={last_status or 'unknown'}, filled 0/{order.size:.8g})"
                ),
            }
        )
    elif not outcome.failures:
        outcome.failures.append(
            {
                "symbol": symbol,
                "action": order.action,
                "side": order.side,
                "size": f"{order.size:.12g}",
                "error": "maker_first execution produced no venue order",
            }
        )
    return outcome


def execute_plan(
    client: LiveTradingClient,
    plan: ExecutionPlan,
    *,
    signal_date: str,
    pos_side: str = "long",
    leverage: float = 2.0,
    margin_mode: str = MARGIN_MODE_ISOLATED,
    require_isolated: bool = False,
    known_protected_short_symbols: set[str] | None = None,
    known_protected_short_stops: dict[str, float] | None = None,
    symbol_assets: Mapping[str, str] | None = None,
    short_stop_loss_pct: float | None = None,
    contract_specs_by_symbol: Mapping[str, ContractSpec] | None = None,
    quotes_by_symbol: Mapping[str, Any] | None = None,
    marketable_limit_collar_bps: float | None = None,
    maker_config: MakerExecutionConfig | None = None,
    quote_fetcher: Callable[[str], Any | None] | None = None,
    hold_mode: str | None = None,
    fill_timeout_seconds: float = 20.0,
    poll_interval_seconds: float = 1.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    client_oid_prefix: str | None = None,
) -> ExecutionReport:
    """Trade ``plan`` on the live account and report the real outcome.

    Orders are attempted in plan order (reductions first, as the planner emits
    them).  A rejected or non-terminal order blocks every following
    OPEN/INCREASE in the same run; reductions and closes may still proceed.
    The next daily plan re-reads the account, so a missed leg self-corrects.
    """

    if require_isolated and margin_mode != MARGIN_MODE_ISOLATED:
        raise ValueError("require_isolated conflicts with a non-isolated margin_mode")
    if not isfinite(float(leverage)) or float(leverage) <= 0.0:
        raise ValueError("leverage must be positive and finite")
    if short_stop_loss_pct is not None and not 0.0 < short_stop_loss_pct < 1.0:
        raise ValueError("short_stop_loss_pct must be in (0, 1) when set")
    if marketable_limit_collar_bps is not None and (
        not isfinite(float(marketable_limit_collar_bps))
        or float(marketable_limit_collar_bps) < 0.0
    ):
        raise ValueError("marketable_limit_collar_bps must be finite and non-negative")

    report = ExecutionReport(signal_date=signal_date)
    assets = client.account_assets()
    report.equity_before = _account_equity(assets)

    mode = hold_mode if hold_mode is not None else client.hold_mode()
    hedging = str(mode).lower() == "hedge_mode"

    initial_positions = [dict(row) for row in client.current_positions()]
    initial_short_qty = {
        str(row.get("symbol") or "").upper(): abs(_signed_position_qty(row))
        for row in initial_positions
        if _signed_position_qty(row) < 0.0
    }
    has_open_orders = any(not order.reduce_only for order in plan.orders)
    prefix = client_oid_prefix or f"atlas20{int(time.time() * 1000):x}"
    strategy_preflight_ok, preflight_strategy_rows = _preflight_strategy_orders(
        client,
        positions=initial_positions,
        report=report,
        required_for_opens=has_open_orders,
    )
    preflight_ok, preflight_mutated = _preflight_unfilled_orders(client, report=report)
    venue_mutated = bool(preflight_mutated)
    nonpositive_equity_blocks_opens = has_open_orders and report.equity_before <= 0.0
    if nonpositive_equity_blocks_opens:
        report.failures.append(
            {
                "symbol": "*",
                "action": "VERIFY",
                "side": "-",
                "size": "-",
                "error": (
                    f"account equity {report.equity_before:.2f} USDT is non-positive; "
                    "new opens are blocked and only risk-reducing orders may proceed"
                ),
            }
        )
    blocked_all_opens = not strategy_preflight_ok or nonpositive_equity_blocks_opens
    if require_isolated:
        initial_invalid_modes = _invalid_margin_modes(initial_positions)
        if initial_invalid_modes:
            blocked_all_opens = True
            report.failures.append(
                {
                    "symbol": "*",
                    "action": "VERIFY",
                    "side": "-",
                    "size": "-",
                    "error": (
                        "isolated margin required but preflight venue reports "
                        + ",".join(initial_invalid_modes)
                        + "; only risk-reducing orders are allowed"
                    ),
                }
            )
        try:
            capability_error = isolated_margin_capability_error(client.account_info())
        except (BitgetAPIError, ValueError, requests.RequestException) as exc:
            capability_error = f"could not verify isolated-margin capability: {exc}"
        if capability_error is not None:
            blocked_all_opens = True
            if has_open_orders:
                report.failures.append(
                    {
                        "symbol": "*",
                        "action": "VERIFY",
                        "side": "-",
                        "size": "-",
                        "error": capability_error + "; only risk-reducing orders are allowed",
                    }
                )
            else:
                report.margin_notes.append(capability_error + "; risk-reducing close remains allowed")

    isolated_ok = margin_mode == MARGIN_MODE_ISOLATED
    leverage_done: set[tuple[str, str]] = set()
    blocked_open_keys: set[tuple[str, str]] = set()
    blocked_open_assets: set[str] = set()
    blocked_all_opens_by_failure = False
    stop_emergency_attempted: set[str] = set()
    emergency_closed_confirmed: set[str] = set()
    short_stops_placed_symbols: set[str] = set()
    applied_margin_intent_indices: set[int] = set()
    pre_open_margin_released = False
    halt_all_orders = not preflight_ok

    def _position_balance_for(
        rows: list[dict[str, Any]], symbol_name: str, side_name: str
    ) -> float:
        upper = str(symbol_name).upper()
        want_side = str(side_name).lower()
        for row in rows:
            if str(row.get("symbol") or "").upper() != upper:
                continue
            qty_val = _signed_position_qty(row)
            if abs(qty_val) <= 1e-12:
                continue
            row_side = str(row.get("posSide") or "").lower()
            if row_side not in {"", "net", want_side}:
                continue
            return _to_float(
                row.get("positionBalance")
                or row.get("marginSize")
                or row.get("isolatedMargin")
            )
        return 0.0

    def _apply_margin(
        symbol: str,
        amount: float,
        side: str,
        operation: str,
        *,
        before_balance: float | None = None,
    ) -> bool:
        nonlocal venue_mutated
        venue_mutated = True
        try:
            client.set_margin(
                symbol,
                amount,
                pos_side=side,
                operation=operation,
            )
        except (BitgetAPIError, requests.RequestException) as exc:
            final_exc: Exception = exc
            if before_balance is not None and before_balance > 0.0:
                expected_balance = (
                    before_balance + amount
                    if operation == "add"
                    else max(0.0, before_balance - amount)
                )
                balance_tol = max(0.02, abs(amount) * 0.01)
                unchanged_tol = max(1e-6, before_balance * 1e-6)
                try:
                    readback_rows = client.current_positions()
                except (BitgetAPIError, ValueError, requests.RequestException):
                    readback_rows = []
                observed_balance = _position_balance_for(readback_rows, symbol, side)
                if (
                    observed_balance > 0.0
                    and abs(observed_balance - expected_balance) <= balance_tol
                ):
                    report.margin_notes.append(
                        f"{symbol}: 保证金{operation}响应异常但仓位回读已生效"
                        f"（{observed_balance:.4f} USDT）"
                    )
                    return True
                if (
                    _is_transient_margin_error(exc)
                    and observed_balance > 0.0
                    and abs(observed_balance - before_balance) <= unchanged_tol
                ):
                    try:
                        client.set_margin(
                            symbol,
                            amount,
                            pos_side=side,
                            operation=operation,
                        )
                        return True
                    except (BitgetAPIError, requests.RequestException) as retry_exc:
                        final_exc = retry_exc
                        try:
                            retry_rows = client.current_positions()
                        except (BitgetAPIError, ValueError, requests.RequestException):
                            retry_rows = []
                        retry_observed = _position_balance_for(
                            retry_rows, symbol, side
                        )
                        if (
                            retry_observed > 0.0
                            and abs(retry_observed - expected_balance) <= balance_tol
                        ):
                            report.margin_notes.append(
                                f"{symbol}: 保证金{operation}重试响应异常但仓位回读已生效"
                                f"（{retry_observed:.4f} USDT）"
                            )
                            return True
            report.margin_notes.append(
                f"{symbol}: 保证金{operation} {amount:.2f} USDT 失败（{final_exc}）"
            )
            report.failures.append(
                {
                    "symbol": symbol,
                    "action": "MARGIN",
                    "side": side,
                    "size": f"{amount:.12g}",
                    "error": (
                        f"isolated margin {operation} failed: {_error_text(final_exc)}"
                    ),
                }
            )
            return False
        except ValueError as exc:
            report.margin_notes.append(
                f"{symbol}: 保证金调整参数错误（{exc}）"
            )
            report.failures.append(
                {
                    "symbol": symbol,
                    "action": "MARGIN",
                    "side": side,
                    "size": f"{amount:.12g}",
                    "error": f"isolated margin {operation} is invalid: {exc}",
                }
            )
            return False
        return True

    def _position_leverage_matches_preflight(symbol: str, side: str) -> bool:
        upper = symbol.upper()
        want_side = side.lower()
        for row in initial_positions:
            if str(row.get("symbol") or "").upper() != upper:
                continue
            qty_val = _signed_position_qty(row)
            if abs(qty_val) <= 1e-12:
                continue
            row_side = str(row.get("posSide") or "").lower()
            if row_side not in {"", "net", want_side}:
                continue
            if str(row.get("marginMode") or "").strip().lower() != MARGIN_MODE_ISOLATED:
                return False
            raw_lev = row.get("leverage")
            if raw_lev in (None, ""):
                raw_lev = (
                    row.get("shortLeverage")
                    if want_side == "short"
                    else row.get("longLeverage")
                )
            if raw_lev not in (None, ""):
                observed_lev = _to_float(raw_lev)
                if observed_lev <= 0.0 or abs(observed_lev - float(leverage)) > 1e-9:
                    return False
        return True

    if require_isolated:
        # Existing positions are already at risk before today's plan.  Normalize
        # their venue leverage first; waiting for a future OPEN/INCREASE would
        # leave unchanged legs on the old profile indefinitely.
        required_leverage_keys: list[tuple[str, str]] = []
        for row in initial_positions:
            if abs(_signed_position_qty(row)) <= 1e-12:
                continue
            symbol = str(row.get("symbol") or "").upper()
            side = str(row.get("posSide") or "").lower()
            if side not in {"long", "short"}:
                side = "long" if _signed_position_qty(row) > 0.0 else "short"
            if symbol:
                required_leverage_keys.append((symbol, side))
        for order in plan.orders:
            if order.reduce_only:
                continue
            required_leverage_keys.append(
                (order.symbol.upper(), str(order.pos_side or pos_side).lower())
            )

        unique_leverage_keys: list[tuple[str, str]] = []
        seen_leverage_keys: set[tuple[str, str]] = set()
        for symbol, side in required_leverage_keys:
            key = (symbol, side)
            if key not in seen_leverage_keys:
                seen_leverage_keys.add(key)
                unique_leverage_keys.append(key)

        preflight_settings: Mapping[str, Any] | None = None
        if unique_leverage_keys:
            try:
                preflight_settings = client.account_settings()
            except (BitgetAPIError, ValueError, requests.RequestException):
                preflight_settings = None

        pending_leverage_readbacks: list[tuple[str, str]] = []
        leverage_errors: dict[tuple[str, str], str] = {}
        for symbol, side in unique_leverage_keys:
            key = (symbol, side)
            if (
                preflight_settings is not None
                and _leverage_error_from_settings(
                    preflight_settings,
                    symbol=symbol,
                    pos_side=side,
                    leverage=leverage,
                )
                is None
                and _position_leverage_matches_preflight(symbol, side)
            ):
                leverage_done.add(key)
                continue
            venue_mutated = True
            try:
                client.set_leverage(
                    symbol,
                    leverage,
                    pos_side=side,
                    margin_mode=MARGIN_MODE_ISOLATED,
                    long_leverage=leverage,
                    short_leverage=leverage,
                )
            except (BitgetAPIError, ValueError, requests.RequestException) as exc:
                leverage_errors[key] = (
                    f"isolated leverage setup failed: {_error_text(exc)}"
                )
                report.margin_notes.append(
                    f"{symbol}: 逐仓杠杆设置被拒绝，规格要求逐仓（{exc}）"
                )
                continue
            pending_leverage_readbacks.append(key)

        if pending_leverage_readbacks:
            try:
                post_leverage_settings = client.account_settings()
                batch_readback_error: str | None = None
            except (BitgetAPIError, ValueError, requests.RequestException) as exc:
                post_leverage_settings = {}
                batch_readback_error = f"leverage readback failed: {_error_text(exc)}"
            for symbol, side in pending_leverage_readbacks:
                key = (symbol, side)
                readback_error = (
                    batch_readback_error
                    if batch_readback_error is not None
                    else _leverage_error_from_settings(
                        post_leverage_settings,
                        symbol=symbol,
                        pos_side=side,
                        leverage=leverage,
                    )
                )
                if readback_error is not None:
                    leverage_errors[key] = readback_error
                    report.margin_notes.append(
                        f"{symbol}: 杠杆/逐仓配置回读不符，规格要求逐仓"
                    )
                else:
                    leverage_done.add(key)

        for symbol, side in unique_leverage_keys:
            key = (symbol, side)
            error = leverage_errors.get(key)
            if error is None:
                continue
            has_open_order = any(
                not order.reduce_only
                and str(order.symbol).upper() == symbol
                and str(order.pos_side or pos_side).lower() == side
                for order in plan.orders
            )
            has_reduce_order = any(
                order.reduce_only
                and str(order.symbol).upper() == symbol
                and str(order.pos_side or pos_side).lower() == side
                for order in plan.orders
            )
            if has_open_order:
                blocked_open_keys.add(key)
            if has_open_order or not has_reduce_order:
                report.failures.append(
                    {
                        "symbol": symbol,
                        "action": "VERIFY",
                        "side": side,
                        "size": "-",
                        "error": error,
                    }
                )
            else:
                report.margin_notes.append(
                    f"{symbol}: 风险降低订单仍允许执行，但当前逐仓杠杆未达到规格"
                )

    for order in plan.orders:
        if (
            not order.reduce_only
            and not pre_open_margin_released
            and plan.margin_intents
            and not halt_all_orders
            and not blocked_all_opens
            and not report.failures
            and isolated_ok
            and not _invalid_margin_modes(initial_positions)
        ):
            pre_open_margin_released = True
            remove_intents = [
                (idx, intent)
                for idx, intent in enumerate(plan.margin_intents)
                if intent.operation == "remove"
            ]
            if remove_intents:
                pre_open_positions = (
                    client.current_positions() if venue_mutated else initial_positions
                )
                pre_open_symbols = {
                    str(row.get("symbol") or "").upper()
                    for row in pre_open_positions
                    if abs(_signed_position_qty(row)) > 1e-12
                }
                for idx, intent in remove_intents:
                    sym_upper = intent.symbol.upper()
                    if sym_upper not in pre_open_symbols:
                        continue
                    before_bal = _position_balance_for(
                        pre_open_positions, sym_upper, intent.pos_side
                    )
                    _apply_margin(
                        sym_upper,
                        intent.amount,
                        intent.pos_side,
                        "remove",
                        before_balance=before_bal if before_bal > 0.0 else None,
                    )
                    applied_margin_intent_indices.add(idx)

        if halt_all_orders:
            report.failures.append(
                {
                    "symbol": order.symbol,
                    "action": order.action,
                    "side": order.side,
                    "size": f"{order.size:.12g}",
                    "error": "order blocked because open-order reconciliation did not pass",
                }
            )
            continue
        symbol = order.symbol
        if not order.reduce_only and order.asset in blocked_open_assets:
            report.failures.append(
                {
                    "symbol": symbol,
                    "action": order.action,
                    "side": order.side,
                    "size": f"{order.size:.12g}",
                    "error": (
                        "opposite-side open was blocked because the prior close failed"
                    ),
                }
            )
            continue
        if blocked_all_opens and not order.reduce_only:
            reason = (
                "open blocked because a prior reduction/close failed"
                if blocked_all_opens_by_failure
                else "open blocked because the account is not fully isolated"
            )
            report.failures.append(
                {
                    "symbol": symbol,
                    "action": order.action,
                    "side": order.side,
                    "size": f"{order.size:.12g}",
                    "error": reason,
                }
            )
            continue
        order_pos_side = str(order.pos_side or pos_side).lower()
        leverage_key = (symbol.upper(), order_pos_side)
        if not order.reduce_only and (
            leverage_key in blocked_open_keys
            or (symbol, order_pos_side) in blocked_open_keys
        ):
            report.margin_notes.append(
                f"{symbol}: 杠杆/逐仓配置未通过，OPEN/INCREASE 已跳过"
            )
            continue
        if not order.reduce_only and leverage_key not in leverage_done:
            if require_isolated:
                venue_mutated = True
                try:
                    client.set_leverage(
                        symbol,
                        leverage,
                        pos_side=order_pos_side,
                        margin_mode=MARGIN_MODE_ISOLATED,
                        long_leverage=leverage,
                        short_leverage=leverage,
                    )
                except (BitgetAPIError, requests.RequestException) as exc:
                    report.failures.append(
                        {
                            "symbol": symbol,
                            "action": order.action,
                            "side": order.side,
                            "size": f"{order.size:.12g}",
                            "error": f"isolated margin is required but setup failed: {exc}",
                        }
                    )
                    report.margin_notes.append(
                        f"{symbol}: 逐仓杠杆设置被拒绝，规格要求逐仓，已跳过该腿（{exc}）"
                    )
                    continue
                readback_error = _leverage_readback_error(
                    client,
                    symbol=symbol,
                    pos_side=order_pos_side,
                    leverage=leverage,
                )
                if readback_error is not None:
                    report.failures.append(
                        {
                            "symbol": symbol,
                            "action": order.action,
                            "side": order.side,
                            "size": f"{order.size:.12g}",
                            "error": readback_error,
                        }
                    )
                    report.margin_notes.append(
                        f"{symbol}: 杠杆/逐仓配置回读不符，已跳过该腿"
                    )
                    continue
                leverage_done.add(leverage_key)
            else:
                # Cap the fallback configuration first: this venue can accept an
                # isolated config and still fill the order in crossed mode.
                venue_mutated = True
                try:
                    client.set_leverage(
                        symbol,
                        leverage,
                        pos_side=order_pos_side,
                        margin_mode=MARGIN_MODE_CROSSED,
                        long_leverage=leverage,
                        short_leverage=leverage,
                    )
                except (BitgetAPIError, ValueError, requests.RequestException) as exc:
                    report.failures.append(
                        {
                            "symbol": symbol,
                            "action": order.action,
                            "side": order.side,
                            "size": f"{order.size:.12g}",
                            "error": f"could not set crossed leverage: {exc}",
                        }
                    )
                    report.margin_notes.append(f"{symbol}: 全仓杠杆设置失败（{exc}）")
                    continue
                leverage_done.add(leverage_key)
                if isolated_ok:
                    try:
                        client.set_leverage(
                            symbol,
                            leverage,
                            pos_side=order_pos_side,
                            margin_mode=MARGIN_MODE_ISOLATED,
                            long_leverage=leverage,
                            short_leverage=leverage,
                        )
                    except (BitgetAPIError, requests.RequestException) as exc:
                        isolated_ok = False
                        report.margin_notes.append(
                            f"{symbol}: 逐仓杠杆设置被拒绝（{exc}）→ 按全仓执行"
                        )

        if (
            maker_config is not None
            and maker_config.mode == "maker_first"
            and order.stop_loss is None
        ):
            if order.reduce_only:
                live_margin_mode = _live_position_margin_mode(
                    initial_positions,
                    symbol=symbol,
                    pos_side=order_pos_side,
                )
                if not live_margin_mode:
                    failure = (
                        f"{symbol}: cannot prove the live {order_pos_side} leg margin mode; "
                        "refusing to place a close"
                    )
                    blocked_all_opens = True
                    blocked_all_opens_by_failure = True
                    if order.action == "CLOSE":
                        blocked_open_assets.add(order.asset)
                    report.failures.append(
                        {
                            "symbol": symbol,
                            "action": order.action,
                            "side": order.side,
                            "size": f"{order.size:.12g}",
                            "error": failure,
                        }
                    )
                    continue
                maker_margin_mode: str | None = live_margin_mode
            else:
                maker_margin_mode = MARGIN_MODE_ISOLATED if isolated_ok else None

            initial_leg_qty = sum(
                abs(_signed_position_qty(row))
                for row in initial_positions
                if str(row.get("symbol") or "").strip().upper() == symbol.upper()
                and str(row.get("posSide") or "").strip().lower()
                in {"", "net", order_pos_side}
                and abs(_signed_position_qty(row)) > 1e-12
            )
            venue_mutated = True
            outcome = execute_smart_maker_or_ioc(
                client,
                order,
                pos_side=order_pos_side,
                hedging=hedging,
                margin_mode=maker_margin_mode,
                require_isolated=require_isolated,
                isolated_ok=isolated_ok,
                spec=(contract_specs_by_symbol or {}).get(symbol.upper()),
                initial_quote=(quotes_by_symbol or {}).get(symbol.upper()),
                quote_fetcher=quote_fetcher,
                maker_config=maker_config,
                ioc_collar_bps=marketable_limit_collar_bps,
                initial_leg_qty=initial_leg_qty,
                fill_timeout_seconds=fill_timeout_seconds,
                poll_interval_seconds=poll_interval_seconds,
                sleep=sleep,
                clock=clock,
                prefix=prefix,
            )
            isolated_ok = outcome.isolated_ok
            report.margin_notes.extend(outcome.notes)
            if outcome.fill is not None:
                report.fills.append(outcome.fill)
                report.traded = True
            if outcome.halt_all_orders:
                halt_all_orders = True
            if outcome.failures:
                blocked_all_opens = True
                blocked_all_opens_by_failure = True
                if order.action == "CLOSE":
                    blocked_open_assets.add(order.asset)
                report.failures.extend(outcome.failures)
            elif (
                outcome.fill is not None
                and order.action == "CLOSE"
                and outcome.fill.filled_size + 1e-12 >= order.size
            ):
                had_preflight_strategy = preflight_strategy_rows is None or any(
                    str(row.get("symbol") or "").upper() == symbol.upper()
                    and not _terminal_strategy_order(row)
                    for row in preflight_strategy_rows
                )
                if (
                    had_preflight_strategy
                    or symbol.upper() in short_stops_placed_symbols
                ):
                    if _cancel_symbol_strategy_orders(
                        client,
                        report,
                        symbol=symbol,
                        strict=False,
                        note_label="平仓后",
                    ):
                        venue_mutated = True
            continue

        body: dict[str, Any] = {
            "symbol": symbol,
            "qty": order.size,
            "side": order.side,
            "order_type": "market",
            "pos_side": order_pos_side if hedging else None,
            "reduce_only": order.reduce_only and not hedging,
            "client_oid": _client_oid(
                prefix,
                purpose="order",
                symbol=symbol,
                action=order.action,
                side=order.side,
                pos_side=order_pos_side,
                reduce_only=order.reduce_only,
            ),
        }
        if (
            marketable_limit_collar_bps is not None
            and float(marketable_limit_collar_bps) > 0.0
        ):
            quote = (quotes_by_symbol or {}).get(symbol.upper())
            spec = (contract_specs_by_symbol or {}).get(symbol.upper())
            if quote is not None and spec is not None:
                collar = float(marketable_limit_collar_bps) / 10_000.0
                if order.side == "buy":
                    ask_price = _to_float(getattr(quote, "ask_price", None))
                    limit_price = (
                        spec.round_up_price(ask_price * (1.0 + collar))
                        if ask_price > 0.0
                        else 0.0
                    )
                else:
                    bid_price = _to_float(getattr(quote, "bid_price", None))
                    limit_price = (
                        spec.round_down_price(bid_price * (1.0 - collar))
                        if bid_price > 0.0
                        else 0.0
                    )
                if limit_price > 0.0 and (
                    order.stop_loss is None
                    or order.reduce_only
                    or limit_price < float(order.stop_loss)
                ):
                    body["order_type"] = "limit"
                    body["price"] = limit_price
                    body["time_in_force"] = "ioc"
        if order.reduce_only:
            live_margin_mode = _live_position_margin_mode(
                initial_positions,
                symbol=symbol,
                pos_side=order_pos_side,
            )
            if not live_margin_mode:
                failure = (
                    f"{symbol}: cannot prove the live {order_pos_side} leg margin mode; "
                    "refusing to place a close"
                )
                blocked_all_opens = True
                blocked_all_opens_by_failure = True
                if order.action == "CLOSE":
                    blocked_open_assets.add(order.asset)
                report.failures.append(
                    {
                        "symbol": symbol,
                        "action": order.action,
                        "side": order.side,
                        "size": f"{order.size:.12g}",
                        "error": failure,
                    }
                )
                continue
            body["margin_mode"] = live_margin_mode
        else:
            # Record the mode that was actually sent with this open before the
            # fill is processed.  The stop-loss path below runs immediately
            # after the fill and must be able to close an unprotected increase
            # without re-reading a position book that has not been refreshed.
            close_body_margin_mode = (
                MARGIN_MODE_ISOLATED if isolated_ok else ""
            )
            if isolated_ok:
                body["margin_mode"] = MARGIN_MODE_ISOLATED
        if order.stop_loss is not None and not order.reduce_only:
            body["stop_loss"] = order.stop_loss
            body["sl_trigger_by"] = MARK_PRICE_TRIGGER
            body["sl_order_type"] = "market"
            short_stops_placed_symbols.add(symbol.upper())

        venue_mutated = True
        try:
            try:
                placed = client.place_order(**body)
            except (BitgetAPIError, requests.RequestException) as exc:
                if "margin_mode" in body and is_isolated_unsupported(exc):
                    if require_isolated:
                        raise BitgetAPIError(
                            f"isolated margin is required but order setup failed: {exc}"
                        ) from exc
                    isolated_ok = False
                    report.margin_notes.append(
                        "逐仓不可用（venue 拒绝 25200 fixedMargin）→ 已按全仓执行"
                    )
                    body.pop("margin_mode", None)
                    # fresh clientOid: the rejected attempt never reached the
                    # matching engine, but a reused id would be refused
                    body["client_oid"] = _client_oid(
                        prefix,
                        purpose="fallback",
                        symbol=symbol,
                        action=order.action,
                        side=order.side,
                        pos_side=order_pos_side,
                        reduce_only=order.reduce_only,
                    )
                    try:
                        placed = client.place_order(**body)
                    except (BitgetAPIError, requests.RequestException) as retry_exc:
                        recovered = _lookup_order_by_client_oid(
                            client, str(body["client_oid"])
                        )
                        if not _recovered_order_matches(
                            recovered,
                            symbol=symbol,
                            side=order.side,
                            pos_side=order_pos_side,
                        ):
                            raise retry_exc
                        placed = recovered
                        report.margin_notes.append(
                            f"{symbol}: 下单响应不明确，已按 clientOid 回查确认"
                        )
                else:
                    recovered = _lookup_order_by_client_oid(
                        client, str(body["client_oid"])
                    )
                    if not _recovered_order_matches(
                        recovered,
                        symbol=symbol,
                        side=order.side,
                        pos_side=order_pos_side,
                    ):
                        raise
                    placed = recovered
                    report.margin_notes.append(
                        f"{symbol}: 下单响应不明确，已按 clientOid 回查确认"
                    )
        except (BitgetAPIError, ValueError, requests.RequestException) as exc:
            # A failed order leaves the account different from the plan.  Do
            # not let a later OPEN/INCREASE compound that residual state in the
            # same run.
            blocked_all_opens = True
            blocked_all_opens_by_failure = True
            if order.action == "CLOSE":
                blocked_open_assets.add(order.asset)
            report.failures.append(
                {
                    "symbol": symbol,
                    "action": order.action,
                    "side": order.side,
                    "size": f"{order.size:.12g}",
                    "error": _error_text(exc),
                }
            )
            if is_isolated_unsupported(exc):
                report.margin_notes.append(f"{symbol}: {exc}")
            continue

        order_id = str(placed.get("orderId") or "")
        if not order_id:
            recovered = _lookup_order_by_client_oid(client, str(body["client_oid"]))
            if _recovered_order_matches(
                recovered,
                symbol=symbol,
                side=order.side,
                pos_side=order_pos_side,
            ):
                placed = recovered
                order_id = str(placed.get("orderId") or "")
                report.margin_notes.append(
                    f"{symbol}: 下单响应缺少 orderId，已按 clientOid 回查确认"
                )
        if not order_id:
            report.traded = True
            blocked_all_opens = True
            blocked_all_opens_by_failure = True
            if order.action == "CLOSE":
                blocked_open_assets.add(order.asset)
            report.failures.append(
                {
                    "symbol": symbol,
                    "action": order.action,
                    "side": order.side,
                    "size": f"{order.size:.12g}",
                    "error": "venue did not return orderId",
                }
            )
            continue
        payload = wait_for_fill(
            client,
            order_id=order_id,
            timeout_seconds=fill_timeout_seconds,
            poll_interval_seconds=poll_interval_seconds,
            sleep=sleep,
            clock=clock,
        )
        initial_status = str(payload.get("orderStatus") or "")
        if not _is_terminal_order_status(initial_status):
            cancel_error = ""
            try:
                client.cancel_order(category=UTA_CATEGORY, order_id=order_id)
            except (BitgetAPIError, ValueError, requests.RequestException) as exc:
                cancel_error = _error_text(exc)
            try:
                payload = wait_for_fill(
                    client,
                    order_id=order_id,
                    timeout_seconds=min(max(fill_timeout_seconds, 0.0), 5.0),
                    poll_interval_seconds=poll_interval_seconds,
                    sleep=sleep,
                    clock=clock,
                )
            except (BitgetAPIError, ValueError, requests.RequestException) as exc:
                cancel_error = f"{cancel_error}; {_error_text(exc)}".strip("; ")
            final_status = str(payload.get("orderStatus") or initial_status)
            if not _is_terminal_order_status(final_status):
                halt_all_orders = True
                report.failures.append(
                    {
                        "symbol": symbol,
                        "action": order.action,
                        "side": order.side,
                        "size": f"{order.size:.12g}",
                        "error": (
                            "order did not reach a terminal status and could not be "
                            f"proven cancelled (status={final_status or 'unknown'}"
                            + (f", cancel error={cancel_error}" if cancel_error else "")
                            + ")"
                        ),
                    }
                )
            elif cancel_error:
                halt_all_orders = True
                report.failures.append(
                    {
                        "symbol": symbol,
                        "action": order.action,
                        "side": order.side,
                        "size": f"{order.size:.12g}",
                        "error": f"order cancellation response was ambiguous: {cancel_error}",
                    }
                )
            else:
                report.margin_notes.append(
                    f"{symbol}: 市价单超时未终态，已撤单并核对"
                )
        try:
            filled = _required_float(payload.get("cumExecQty"), "order cumExecQty")
        except ValueError as exc:
            halt_all_orders = True
            if order.action == "CLOSE":
                blocked_open_assets.add(order.asset)
            report.traded = True
            report.failures.append(
                {
                    "symbol": symbol,
                    "action": order.action,
                    "side": order.side,
                    "size": f"{order.size:.12g}",
                    "error": str(exc),
                }
            )
            continue
        try:
            avg_price = (
                _required_float(
                    payload.get("avgPrice"),
                    "order avgPrice",
                    positive=True,
                )
                if filled > 0.0
                else 0.0
            )
            if filled <= 0.0:
                # A cancelled or rejected order legitimately reports
                # cumExecValue=0.  It still has to reach the status/stop
                # cleanup path below; treating zero as an invalid positive
                # fill value used to skip that cleanup entirely.
                notional = 0.0
            elif payload.get("cumExecValue") not in (None, ""):
                notional = _required_float(
                    payload.get("cumExecValue"),
                    "order cumExecValue",
                    positive=True,
                )
            else:
                notional = filled * avg_price
        except ValueError as exc:
            halt_all_orders = True
            if order.action == "CLOSE":
                blocked_open_assets.add(order.asset)
            report.traded = True
            report.failures.append(
                {
                    "symbol": symbol,
                    "action": order.action,
                    "side": order.side,
                    "size": f"{order.size:.12g}",
                    "error": f"venue fill values are invalid: {exc}",
                }
            )
            continue
        try:
            fee, fee_coin = _fee_from_detail(payload)
        except ValueError as exc:
            halt_all_orders = True
            blocked_all_opens = True
            blocked_all_opens_by_failure = True
            if order.action == "CLOSE":
                blocked_open_assets.add(order.asset)
            report.failures.append(
                {
                    "symbol": symbol,
                    "action": order.action,
                    "side": order.side,
                    "size": f"{order.size:.12g}",
                    "error": f"venue fee could not be reconciled: {exc}",
                }
            )
            fee, fee_coin = 0.0, ""
        attached_stop = _to_float(payload.get("stopLoss"))
        status = str(payload.get("orderStatus") or "")
        stop_confirmed = _short_stop_confirmed(order.stop_loss, payload)
        report.fills.append(
            OrderFill(
                asset=order.asset,
                symbol=symbol,
                action=order.action,
                side=order.side,
                stop_loss=attached_stop if attached_stop > 0.0 else None,
                requested_size=order.size,
                filled_size=filled,
                avg_price=avg_price,
                notional=notional,
                fee=fee,
                fee_coin=fee_coin,
                order_id=order_id,
                status=status or "unknown",
                position_side=order_pos_side,
                client_oid=str(body.get("client_oid") or ""),
                requested_stop_loss=order.stop_loss,
                stop_trigger_by=str(payload.get("slTriggerBy") or ""),
                stop_order_type=str(payload.get("slOrderType") or ""),
            )
        )
        report.traded = True
        tolerance = max(1e-9, abs(order.size) * 1e-8)
        if status == _FILLED and abs(filled - order.size) > tolerance:
            halt_all_orders = True
            if order.action == "CLOSE":
                blocked_open_assets.add(order.asset)
            report.failures.append(
                {
                    "symbol": symbol,
                    "action": order.action,
                    "side": order.side,
                    "size": f"{order.size:.12g}",
                    "error": (
                        "venue reported filled with a different quantity "
                        f"({filled:.8g} vs requested {order.size:.8g})"
                    ),
                }
            )
        if order.stop_loss is not None and not stop_confirmed and filled > 0.0:
            blocked_all_opens = True
            blocked_all_opens_by_failure = True
            report.failures.append(
                {
                    "symbol": symbol,
                    "action": order.action,
                    "side": order.side,
                    "size": f"{order.size:.12g}",
                    "error": "short stop loss was not confirmed by the venue",
                }
            )
            if filled > 0.0:
                # Only a filled increase introduced new unprotected risk.  If
                # the order filled zero, the pre-existing short still needs the
                # normal post-run stop verification; excluding it here would
                # hide an unprotected legacy leg.
                upper_symbol = symbol.upper()
                stop_emergency_attempted.add(upper_symbol)
                init_qty = initial_short_qty.get(upper_symbol, 0.0)
                live_positions_now: list[dict[str, Any]] = []
                live_short_qty = 0.0
                try:
                    live_positions_now = [
                        dict(row) for row in client.current_positions()
                    ]
                    for pos_row in live_positions_now:
                        if str(pos_row.get("symbol") or "").upper() != upper_symbol:
                            continue
                        signed_q = _signed_position_qty(pos_row)
                        if signed_q < -1e-12:
                            live_short_qty += abs(signed_q)
                except (BitgetAPIError, ValueError, requests.RequestException):
                    live_short_qty = init_qty + filled

                close_complete = False
                if live_short_qty > 1e-12:
                    if abs(live_short_qty - init_qty) <= 1e-12:
                        # Static test mock did not mutate positions on place_order.
                        close_qty = init_qty + filled
                    else:
                        close_qty = live_short_qty
                elif init_qty > 1e-12:
                    # Previously open short leg is already flat on the venue.
                    close_qty = 0.0
                    close_complete = True
                    emergency_closed_confirmed.add(upper_symbol)
                else:
                    close_qty = filled

                if close_qty > 1e-12:
                    close_client_oid = _client_oid(
                        prefix,
                        purpose="stop-close",
                        symbol=symbol,
                        action="EMERGENCY_CLOSE",
                        side="buy",
                        pos_side=order_pos_side,
                        reduce_only=not hedging,
                    )
                    close_body: dict[str, Any] = {
                        "symbol": symbol,
                        "qty": close_qty,
                        "side": "buy",
                        "order_type": "market",
                        "pos_side": order_pos_side if hedging else None,
                        "reduce_only": not hedging,
                        "margin_mode": (
                            _live_position_margin_mode(
                                live_positions_now or report.positions_after,
                                symbol=symbol,
                                pos_side=order_pos_side,
                            )
                            or close_body_margin_mode
                        ),
                        "client_oid": close_client_oid,
                    }
                    if not close_body["margin_mode"]:
                        raise BitgetAPIError(
                            f"{symbol}: cannot prove the live {order_pos_side} leg margin mode; "
                            "refusing the emergency close"
                        )
                    try:
                        try:
                            closed = client.place_order(**close_body)
                        except (BitgetAPIError, requests.RequestException):
                            recovered_close = _lookup_order_by_client_oid(
                                client, close_client_oid
                            )
                            if not _recovered_order_matches(
                                recovered_close,
                                symbol=symbol,
                                side="buy",
                                pos_side=order_pos_side,
                            ):
                                raise
                            closed = recovered_close
                        close_id = str(closed.get("orderId") or "")
                        if not close_id:
                            recovered_close = _lookup_order_by_client_oid(
                                client, close_client_oid
                            )
                            if _recovered_order_matches(
                                recovered_close,
                                symbol=symbol,
                                side="buy",
                                pos_side=order_pos_side,
                            ):
                                closed = recovered_close
                                close_id = str(closed.get("orderId") or "")
                        if not close_id:
                            raise BitgetAPIError(
                                "venue did not return orderId for emergency close"
                            )
                        close_payload = wait_for_fill(
                            client,
                            order_id=close_id,
                            timeout_seconds=fill_timeout_seconds,
                            poll_interval_seconds=poll_interval_seconds,
                            sleep=sleep,
                            clock=clock,
                        )
                        close_status = str(
                            close_payload.get("orderStatus") or "unknown"
                        )
                        if not _is_terminal_order_status(close_status):
                            with_cancel_err = ""
                            try:
                                client.cancel_order(
                                    category=UTA_CATEGORY, order_id=close_id
                                )
                            except (
                                BitgetAPIError,
                                ValueError,
                                requests.RequestException,
                            ) as cancel_exc:
                                with_cancel_err = _error_text(cancel_exc)
                            try:
                                close_payload = wait_for_fill(
                                    client,
                                    order_id=close_id,
                                    timeout_seconds=min(
                                        max(fill_timeout_seconds, 0.0), 5.0
                                    ),
                                    poll_interval_seconds=poll_interval_seconds,
                                    sleep=sleep,
                                    clock=clock,
                                )
                            except (
                                BitgetAPIError,
                                ValueError,
                                requests.RequestException,
                            ):
                                pass
                            close_status = str(
                                close_payload.get("orderStatus") or close_status
                            )
                            if with_cancel_err and not _is_terminal_order_status(
                                close_status
                            ):
                                report.failures.append(
                                    {
                                        "symbol": symbol,
                                        "action": "EMERGENCY_CLOSE",
                                        "side": "buy",
                                        "size": f"{close_qty:.12g}",
                                        "error": (
                                            "emergency close remained non-terminal: "
                                            f"{with_cancel_err}"
                                        ),
                                    }
                                )
                        close_filled = _to_float(close_payload.get("cumExecQty"))
                        close_avg = _to_float(close_payload.get("avgPrice"))
                        close_notional = _to_float(
                            close_payload.get("cumExecValue")
                        ) or (close_filled * close_avg)
                        close_value_error = ""
                        try:
                            close_fee, close_fee_coin = _fee_from_detail(close_payload)
                        except ValueError as exc:
                            close_fee, close_fee_coin = 0.0, ""
                            report.failures.append(
                                {
                                    "symbol": symbol,
                                    "action": "EMERGENCY_CLOSE",
                                    "side": "buy",
                                    "size": f"{close_qty:.12g}",
                                    "error": f"emergency close fee could not be reconciled: {exc}",
                                }
                            )
                        if close_filled > 0.0 and close_avg <= 0.0:
                            close_value_error = (
                                "emergency close returned no positive avgPrice"
                            )
                        elif close_filled > 0.0 and close_notional <= 0.0:
                            close_value_error = (
                                "emergency close returned no positive value"
                            )
                        report.fills.append(
                            OrderFill(
                                asset=order.asset,
                                symbol=symbol,
                                action="EMERGENCY_CLOSE",
                                side="buy",
                                stop_loss=None,
                                requested_size=close_qty,
                                filled_size=close_filled,
                                avg_price=close_avg,
                                notional=close_notional,
                                fee=close_fee,
                                fee_coin=close_fee_coin,
                                order_id=close_id,
                                status=close_status,
                                position_side=order_pos_side,
                                client_oid=close_client_oid,
                            )
                        )
                        if close_value_error:
                            report.failures.append(
                                {
                                    "symbol": symbol,
                                    "action": "EMERGENCY_CLOSE",
                                    "side": "buy",
                                    "size": f"{close_qty:.12g}",
                                    "error": close_value_error,
                                }
                            )
                        if close_status != _FILLED or close_filled + 1e-12 < close_qty:
                            report.failures.append(
                                {
                                    "symbol": symbol,
                                    "action": "EMERGENCY_CLOSE",
                                    "side": "buy",
                                    "size": f"{close_qty:.12g}",
                                    "error": (
                                        "emergency close did not fully fill "
                                        f"(status={close_status}, filled {close_filled:.8g}/{close_qty:.8g})"
                                    ),
                                }
                            )
                        else:
                            close_complete = True
                            emergency_closed_confirmed.add(upper_symbol)
                    except (
                        BitgetAPIError,
                        ValueError,
                        requests.RequestException,
                    ) as exc:
                        report.failures.append(
                            {
                                "symbol": symbol,
                                "action": "EMERGENCY_CLOSE",
                                "side": "buy",
                                "size": f"{close_qty:.12g}",
                                "error": f"emergency close failed: {_error_text(exc)}",
                            }
                        )
                # Keep the old stop alive until the emergency close is proven
                # complete.  The close is reduce-only (or hedge-side buy), so a
                # stop firing during the attempt cannot flip the position; if
                # the close fails, canceling the stop first would leave the
                # remaining short unprotected.
                if close_complete:
                    if _cancel_symbol_strategy_orders(
                        client, report, symbol=symbol, strict=True
                    ):
                        venue_mutated = True
        if status != _FILLED:
            blocked_all_opens = True
            blocked_all_opens_by_failure = True
            if order.action == "CLOSE":
                blocked_open_assets.add(order.asset)
            error = (
                "order cancelled by the venue"
                if status == _CANCELLED
                else f"order not filled (status={status or 'unknown'}, "
                f"filled {filled:.8g}/{order.size:.8g})"
            )
            report.failures.append(
                {
                    "symbol": symbol,
                    "action": order.action,
                    "side": order.side,
                    "size": f"{order.size:.12g}",
                    "error": error,
                }
            )
        elif order.action == "CLOSE" and filled + 1e-12 >= order.size:
            had_preflight_strategy = preflight_strategy_rows is None or any(
                str(row.get("symbol") or "").upper() == symbol.upper()
                and not _terminal_strategy_order(row)
                for row in preflight_strategy_rows
            )
            if had_preflight_strategy or symbol.upper() in short_stops_placed_symbols:
                if _cancel_symbol_strategy_orders(
                    client,
                    report,
                    symbol=symbol,
                    strict=False,
                    note_label="平仓后",
                ):
                    venue_mutated = True

    positions = (
        client.current_positions()
        if venue_mutated
        else [dict(row) for row in initial_positions]
    )
    report.positions_after = [dict(row) for row in positions]
    fills_before_recovery = len(report.fills)
    _recover_fills_from_order_history(
        client,
        client_oid_prefix=prefix,
        report=report,
        positions=report.positions_after,
        symbol_assets=symbol_assets,
    )
    if len(report.fills) > fills_before_recovery:
        venue_mutated = True
    open_short_symbols = {
        str(row.get("symbol") or "").upper()
        for row in report.positions_after
        if _signed_position_qty(row) < 0.0
        and str(row.get("symbol") or "")
        and str(row.get("symbol") or "").upper() not in stop_emergency_attempted
    }
    if open_short_symbols:
        journal_protected = {
            str(symbol).upper()
            for symbol in (known_protected_short_symbols or set())
        }
        journal_expected_stops = {
            str(symbol).upper(): float(stop)
            for symbol, stop in (known_protected_short_stops or {}).items()
            if isfinite(float(stop)) and float(stop) > 0.0
        }
        journal_protected.update(journal_expected_stops)
        recent_confirmed = {
            fill.symbol.upper()
            for fill in report.fills
            if fill.short_stop_confirmed and fill.filled_size > 0.0
        }
        recent_expected_stops = {
            fill.symbol.upper(): float(fill.stop_loss)
            for fill in report.fills
            if fill.short_stop_confirmed
            and fill.filled_size > 0.0
            and fill.stop_loss is not None
        }
        touched_short_symbols = {
            fill.symbol.upper()
            for fill in report.fills
            if fill.filled_size > 0.0
            and (
                fill.position_side == "short"
                or (fill.side == "sell" and fill.action in {"OPEN", "INCREASE"})
                or (fill.side == "buy" and fill.action in {"REDUCE", "CLOSE"})
            )
        }
        for row in report.positions_after:
            signed_qty = _signed_position_qty(row)
            if signed_qty >= 0.0:
                continue
            sym_upper = str(row.get("symbol") or "").upper()
            if sym_upper and abs(signed_qty) > initial_short_qty.get(sym_upper, 0.0) + 1e-12:
                touched_short_symbols.add(sym_upper)

        actual_expected_stops = {
            str(row.get("symbol") or "").upper(): stop
            for row in report.positions_after
            if _signed_position_qty(row) < 0.0
            and (stop := _short_stop_from_position(
                row,
                short_stop_loss_pct=short_stop_loss_pct,
                contract_specs_by_symbol=contract_specs_by_symbol,
            )) is not None
        }
        expected_stops = {
            **journal_expected_stops,
            **recent_expected_stops,
            **actual_expected_stops,
        }
        strategy_orders, strategy_error, stop_mutated = _reconcile_short_stop_orders(
            client,
            report,
            report.positions_after,
            expected_stops=expected_stops,
        )
        if stop_mutated:
            venue_mutated = True
        if strategy_error is not None:
            preserved_journal_shorts = (
                open_short_symbols & journal_protected
            ) - touched_short_symbols
            venue_protected = set(preserved_journal_shorts)
            venue_reasons = {
                symbol: "strategy order query failed"
                for symbol in open_short_symbols
                if symbol not in preserved_journal_shorts
            }
            report.failures.append(
                {
                    "symbol": "*",
                    "action": "VERIFY",
                    "side": "short",
                    "size": "-",
                    "error": f"could not verify live short stop orders: {strategy_error}",
                }
            )
            for sym_preserved in sorted(preserved_journal_shorts):
                report.margin_notes.append(
                    f"{sym_preserved}: 策略单查询暂时异常，保留既有已确认止损空头不强平"
                )
        else:
            venue_protected, venue_reasons = _venue_stop_protected_symbols(
                strategy_orders or [],
                report.positions_after,
                expected_stops=expected_stops,
            )
        protected = venue_protected & (recent_confirmed | journal_protected)
        readback_stops = _venue_readback_short_stops(
            strategy_orders, report.positions_after
        )
        normalized_stops: dict[str, float] = {}
        for symbol in protected:
            if symbol in readback_stops and readback_stops[symbol] > 0.0:
                normalized_stops[symbol] = readback_stops[symbol]
            elif strategy_error is not None and symbol in journal_expected_stops:
                normalized_stops[symbol] = journal_expected_stops[symbol]
        report.normalized_short_stops = normalized_stops
        if report.normalized_short_stops:
            report.fills = [
                replace(
                    fill,
                    normalized_stop_loss=report.normalized_short_stops.get(
                        fill.symbol.upper()
                    ),
                )
                if fill.symbol.upper() in report.normalized_short_stops
                and fill.position_side == "short"
                and fill.action in {"OPEN", "INCREASE"}
                else fill
                for fill in report.fills
            ]
        unprotected = [
            dict(row)
            for row in report.positions_after
            if _signed_position_qty(row) < 0.0
            and str(row.get("symbol") or "").upper() not in protected
        ]
        for index, row in enumerate(unprotected):
            symbol = str(row.get("symbol") or "").upper()
            qty = abs(_signed_position_qty(row))
            report.failures.append(
                {
                    "symbol": symbol,
                    "action": "VERIFY",
                    "side": "short",
                    "size": f"{qty:.12g}",
                    "error": (
                        "existing short has no live venue stop: "
                        f"{venue_reasons.get(symbol, 'stop coverage not proven')}; "
                        "emergency close attempted"
                    ),
                }
            )
            if qty <= 0.0:
                continue
            stop_emergency_attempted.add(symbol)
            venue_mutated = True
            gap_close_complete = False
            gap_client_oid = _client_oid(
                prefix,
                purpose="gap-close",
                symbol=symbol,
                action="EMERGENCY_CLOSE",
                side="buy",
                pos_side="short" if hedging else "",
                reduce_only=not hedging,
            )
            try:
                live_margin_mode = _live_position_margin_mode(
                    report.positions_after,
                    symbol=symbol,
                    pos_side="short",
                )
                if not live_margin_mode:
                    raise BitgetAPIError(
                        f"{symbol}: cannot prove the live short leg margin mode; "
                        "refusing the stop-gap close"
                    )
                try:
                    closed = client.place_order(
                        symbol=symbol,
                        qty=qty,
                        side="buy",
                        order_type="market",
                        pos_side="short" if hedging else None,
                        reduce_only=not hedging,
                        margin_mode=live_margin_mode,
                        client_oid=gap_client_oid,
                    )
                except (BitgetAPIError, requests.RequestException):
                    recovered_gap = _lookup_order_by_client_oid(
                        client, gap_client_oid
                    )
                    if not _recovered_order_matches(
                        recovered_gap,
                        symbol=symbol,
                        side="buy",
                        pos_side="short",
                    ):
                        raise
                    closed = recovered_gap
                close_id = str(closed.get("orderId") or "")
                if not close_id:
                    recovered_gap = _lookup_order_by_client_oid(
                        client, gap_client_oid
                    )
                    if _recovered_order_matches(
                        recovered_gap,
                        symbol=symbol,
                        side="buy",
                        pos_side="short",
                    ):
                        closed = recovered_gap
                        close_id = str(closed.get("orderId") or "")
                if not close_id:
                    raise BitgetAPIError("venue did not return orderId for stop-gap close")
                close_payload = wait_for_fill(
                    client,
                    order_id=close_id,
                    timeout_seconds=fill_timeout_seconds,
                    poll_interval_seconds=poll_interval_seconds,
                    sleep=sleep,
                    clock=clock,
                )
                close_status = str(close_payload.get("orderStatus") or "unknown")
                if not _is_terminal_order_status(close_status):
                    gap_cancel_err = ""
                    try:
                        client.cancel_order(
                            category=UTA_CATEGORY, order_id=close_id
                        )
                    except (
                        BitgetAPIError,
                        ValueError,
                        requests.RequestException,
                    ) as cancel_exc:
                        gap_cancel_err = _error_text(cancel_exc)
                    try:
                        close_payload = wait_for_fill(
                            client,
                            order_id=close_id,
                            timeout_seconds=min(max(fill_timeout_seconds, 0.0), 5.0),
                            poll_interval_seconds=poll_interval_seconds,
                            sleep=sleep,
                            clock=clock,
                        )
                    except (BitgetAPIError, ValueError, requests.RequestException):
                        pass
                    close_status = str(
                        close_payload.get("orderStatus") or close_status
                    )
                    if gap_cancel_err and not _is_terminal_order_status(close_status):
                        report.failures.append(
                            {
                                "symbol": symbol,
                                "action": "EMERGENCY_CLOSE",
                                "side": "buy",
                                "size": f"{qty:.12g}",
                                "error": (
                                    "stop-gap close remained non-terminal: "
                                    f"{gap_cancel_err}"
                                ),
                            }
                        )
                close_filled = _to_float(close_payload.get("cumExecQty"))
                close_avg = _to_float(close_payload.get("avgPrice"))
                close_notional = _to_float(close_payload.get("cumExecValue")) or (
                    close_filled * close_avg
                )
                close_value_error = ""
                try:
                    close_fee, close_fee_coin = _fee_from_detail(close_payload)
                except ValueError as exc:
                    close_fee, close_fee_coin = 0.0, ""
                    report.failures.append(
                        {
                            "symbol": symbol,
                            "action": "EMERGENCY_CLOSE",
                            "side": "buy",
                            "size": f"{qty:.12g}",
                            "error": f"stop-gap close fee could not be reconciled: {exc}",
                        }
                    )
                if close_filled > 0.0 and close_avg <= 0.0:
                    close_value_error = "stop-gap close returned no positive avgPrice"
                elif close_filled > 0.0 and close_notional <= 0.0:
                    close_value_error = "stop-gap close returned no positive value"
                report.fills.append(
                    OrderFill(
                        asset=str(
                            row.get("asset") or _asset_for_symbol(symbol, symbol_assets)
                        ).lower(),
                        symbol=symbol,
                        action="EMERGENCY_CLOSE",
                        side="buy",
                        stop_loss=None,
                        requested_size=qty,
                        filled_size=close_filled,
                        avg_price=close_avg,
                        notional=close_notional,
                        fee=close_fee,
                        fee_coin=close_fee_coin,
                        order_id=close_id,
                        status=close_status,
                        position_side="short",
                        client_oid=str(closed.get("clientOid") or gap_client_oid),
                    )
                )
                if close_value_error:
                    report.failures.append(
                        {
                            "symbol": symbol,
                            "action": "EMERGENCY_CLOSE",
                            "side": "buy",
                            "size": f"{qty:.12g}",
                            "error": close_value_error,
                        }
                    )
                if close_status != _FILLED or close_filled + 1e-12 < qty:
                    report.failures.append(
                        {
                            "symbol": symbol,
                            "action": "EMERGENCY_CLOSE",
                            "side": "buy",
                            "size": f"{qty:.12g}",
                            "error": (
                                "stop-gap close did not fully fill "
                                f"(status={close_status}, filled {close_filled:.8g}/{qty:.8g})"
                            ),
                        }
                    )
                else:
                    gap_close_complete = True
                    emergency_closed_confirmed.add(symbol)
            except (BitgetAPIError, ValueError, requests.RequestException) as exc:
                report.failures.append(
                    {
                        "symbol": symbol,
                        "action": "EMERGENCY_CLOSE",
                        "side": "buy",
                        "size": f"{qty:.12g}",
                        "error": f"stop-gap close failed: {_error_text(exc)}",
                    }
                )
            if gap_close_complete:
                _cancel_symbol_strategy_orders(
                    client, report, symbol=symbol, strict=True
                )
        if unprotected:
            positions = client.current_positions()
            report.positions_after = [dict(item) for item in positions]
    position_modes = {
        str(row.get("marginMode") or "").strip().lower() or "<missing>"
        for row in report.positions_after
        if abs(_signed_position_qty(row)) > 1e-12
    }
    if len(position_modes) == 1:
        report.margin_mode = next(iter(position_modes))
    elif position_modes:
        report.margin_mode = "mixed:" + ",".join(sorted(position_modes))
    invalid_modes = sorted(
        mode for mode in position_modes if mode != MARGIN_MODE_ISOLATED
    )
    if require_isolated and invalid_modes:
        report.failures.append(
            {
                "symbol": "*",
                "action": "VERIFY",
                "side": "-",
                "size": "-",
                "error": (
                    "isolated margin required but venue reports "
                    + ",".join(invalid_modes)
                ),
            }
        )

    margin_positions = [dict(row) for row in report.positions_after]
    open_margin_symbols = {
        str(row.get("symbol") or "").upper()
        for row in margin_positions
        if abs(_signed_position_qty(row)) > 1e-12
    }
    # A leg opened and then proven flattened inside this run must not receive
    # margin (Bitget returns 40725 on a flat leg).  Conversely, if an emergency
    # close failed and left residual short quantity open on the venue, keep it
    # eligible for its 51.5% isolated margin top-up!
    emergency_closed_symbols = set(emergency_closed_confirmed) | {
        str(symbol).upper()
        for symbol in stop_emergency_attempted
        if str(symbol).upper() not in open_margin_symbols
    }
    filled_open_symbols = {
        fill.symbol.upper()
        for fill in report.fills
        if fill.filled_size > 0.0
        and fill.action in {"OPEN", "INCREASE"}
        and fill.symbol.upper() not in emergency_closed_symbols
    }
    margin_pass1_mutated = False
    if plan.margin_intents:
        if report.margin_mode and report.margin_mode != MARGIN_MODE_ISOLATED:
            report.margin_notes.append(
                f"持仓为{report.margin_mode}：跳过 {len(plan.margin_intents)} 笔逐仓保证金调整"
            )
        else:
            # Release excess margin before topping up new/increased legs so tight
            # rotations (near the 0.90 margin-utilization cap) do not fail an add
            # before available balance is freed by a remove.
            ordered_intents = sorted(
                enumerate(plan.margin_intents),
                key=lambda item: 0 if item[1].operation == "remove" else 1,
            )
            for idx, intent in ordered_intents:
                if idx in applied_margin_intent_indices:
                    continue
                symbol = intent.symbol.upper()
                if symbol in emergency_closed_symbols:
                    report.margin_notes.append(
                        f"{symbol}: 本轮已紧急平仓，跳过保证金调整"
                    )
                    continue
                position_exists = symbol in open_margin_symbols
                if intent.operation == "add" and not (
                    position_exists or symbol in filled_open_symbols
                ):
                    report.margin_notes.append(
                        f"{symbol}: 没有已成交持仓，跳过保证金加仓"
                    )
                    continue
                if intent.operation == "remove" and (
                    report.failures or not position_exists
                ):
                    report.margin_notes.append(
                        f"{symbol}: 本轮存在未解决风险或没有持仓，跳过保证金释放"
                    )
                    continue
                before_bal = _position_balance_for(
                    margin_positions, symbol, intent.pos_side
                )
                margin_pass1_mutated = True
                _apply_margin(
                    symbol,
                    intent.amount,
                    intent.pos_side,
                    intent.operation,
                    before_balance=before_bal if before_bal > 0.0 else None,
                )

    # Re-read the venue after leverage changes and fills.  Some venues update
    # the isolated position balance when leverage changes; a static pre-trade
    # delta is therefore insufficient.  Reconcile the *actual* open leg to the
    # profile's explicit uPnL-aware 51.5% isolated margin formula.
    reconciled_margin_positions = (
        client.current_positions()
        if (margin_pass1_mutated or venue_mutated)
        else margin_positions
    )
    reconcile_removes: list[tuple[str, float, str, float]] = []
    reconcile_adds: list[tuple[str, float, str, float]] = []
    for row in reconciled_margin_positions:
        qty = _signed_position_qty(row)
        if abs(qty) <= 1e-12:
            continue
        mode = str(row.get("marginMode") or "").strip().lower()
        if mode != MARGIN_MODE_ISOLATED:
            continue
        symbol = str(row.get("symbol") or "").upper()
        if symbol in emergency_closed_symbols:
            # The venue may still echo a stale row for a leg this run just
            # flattened; topping it up is what produced 40725 on 2026-12-06.
            continue
        side = str(row.get("posSide") or "").lower()
        if side not in {"long", "short"}:
            side = "long" if qty > 0.0 else "short"
        mark = _to_float(row.get("markPrice") or row.get("avgPrice"))
        entry_price = _to_float(row.get("avgPrice"))
        margin = _to_float(
            row.get("positionBalance")
            or row.get("marginSize")
            or row.get("isolatedMargin")
        )
        if mark <= 0.0 or margin <= 0.0:
            continue
        target_margin = isolated_target_margin(
            qty=abs(qty),
            mark_price=mark,
            entry_price=entry_price,
            margin_ratio=plan.target_margin_ratio,
            side=side,
        )
        delta = target_margin - margin
        if delta > 0.01:
            reconcile_adds.append((symbol, delta, side, margin))
        elif delta < -0.01 and not report.failures:
            asset = _asset_for_symbol(symbol, symbol_assets)
            target_signed = float(plan.signed_target_notional.get(asset, 0.0))
            same_side = target_signed != 0.0 and (target_signed > 0.0) == (qty > 0.0)
            if same_side:
                reconcile_removes.append((symbol, abs(delta), side, margin))
    margin_pass2_mutated = False
    for symbol, amount, side, before_bal in reconcile_removes:
        margin_pass2_mutated = True
        _apply_margin(
            symbol, amount, side, "remove", before_balance=before_bal
        )
    for symbol, amount, side, before_bal in reconcile_adds:
        margin_pass2_mutated = True
        _apply_margin(symbol, amount, side, "add", before_balance=before_bal)

    if margin_pass2_mutated:
        positions_after_margin = client.current_positions()
    elif venue_mutated:
        positions_after_margin = reconciled_margin_positions
    else:
        positions_after_margin = [dict(row) for row in initial_positions]
    report.positions_after = [dict(row) for row in positions_after_margin]
    if require_isolated:
        for row in positions_after_margin:
            qty = _signed_position_qty(row)
            if abs(qty) <= 1e-12:
                continue
            symbol = str(row.get("symbol") or "").upper()
            mark = _to_float(row.get("markPrice") or row.get("avgPrice"))
            margin = _to_float(
                row.get("positionBalance")
                or row.get("marginSize")
                or row.get("isolatedMargin")
            )
            if mark <= 0.0 or margin <= 0.0:
                report.failures.append(
                    {
                        "symbol": symbol,
                        "action": "VERIFY",
                        "side": str(row.get("posSide") or "-"),
                        "size": "-",
                        "error": "post-execution position margin is missing or invalid",
                    }
                )
                continue
            ratio = margin / (abs(qty) * mark)
            if ratio + 1e-9 < 0.45:
                report.failures.append(
                    {
                        "symbol": symbol,
                        "action": "VERIFY",
                        "side": str(row.get("posSide") or "-"),
                        "size": "-",
                        "error": (
                            f"post-execution margin buffer {ratio:.3%} is below 45%"
                        ),
                    }
                )
            raw_leverage = row.get("leverage")
            pos_side = str(row.get("posSide") or "").lower()
            if raw_leverage in (None, ""):
                raw_leverage = (
                    row.get("shortLeverage")
                    if pos_side == "short"
                    else row.get("longLeverage")
                )
            observed = _to_float(raw_leverage)
            if observed <= 0.0 or abs(observed - leverage) > 1e-9:
                report.failures.append(
                    {
                        "symbol": symbol,
                        "action": "VERIFY",
                        "side": pos_side or "-",
                        "size": "-",
                        "error": (
                            f"post-execution leverage={observed:g}, "
                            f"expected {leverage:g}x isolated"
                        ),
                    }
                )

    if venue_mutated:
        sig_before_assets = _positions_funding_signature(report.positions_after)
        assets_after = client.account_assets()
        if sig_before_assets:
            try:
                positions_post_assets = [
                    dict(row) for row in client.current_positions()
                ]
            except (BitgetAPIError, ValueError, requests.RequestException):
                positions_post_assets = report.positions_after
            if (
                _positions_funding_signature(positions_post_assets)
                != sig_before_assets
            ):
                assets_after = client.account_assets()
                report.positions_after = [
                    dict(row) for row in client.current_positions()
                ]
    else:
        assets_after = assets
    report.equity_after = _account_equity(assets_after)
    usdt_row = next(
        (
            row
            for row in assets_after.get("assets") or []
            if isinstance(row, dict) and str(row.get("coin", "")).upper() == "USDT"
        ),
        {},
    )
    report.available_after = _required_float(
        usdt_row.get("available"), "USDT available after execution"
    )
    report.balance_after = _required_float(
        usdt_row.get("balance"), "USDT balance after execution"
    )
    return report


def _money(value: float) -> str:
    return f"{value:,.2f}"


def _qty(value: float) -> str:
    return f"{value:.8g}"


def _compact_execution_note(note: object) -> str | None:
    """Translate known operational notes and drop internal repetition."""

    text = " ".join(str(note or "").split())
    if not text:
        return None
    if text.startswith("no new target event:"):
        return None
    if "同向持仓漂移" in text or "只执行风险降低、止损和逐仓保证金维护" in text:
        return None
    if text.startswith("protect-only：只允许"):
        return None
    if text.startswith("数据管线:"):
        return None
    if "copy-trading/elite trader" in text:
        return "当前 API Key 不支持逐仓，本轮仅允许减仓"
    if text.startswith("DRY RUN"):
        return "模拟运行，未下单"
    if text.startswith("正在按最近目标事件冻结的币数量"):
        return "正在补齐未完成仓位"
    if text.startswith("止损成交历史未能完整对账"):
        return "止损成交记录未完全对上，本轮仅减仓"
    return text if len(text) <= 120 else text[:117].rstrip() + "..."


def _compact_execution_notes(notes: list[str]) -> list[str]:
    compact: list[str] = []
    for note in notes:
        rendered = _compact_execution_note(note)
        if rendered is not None and rendered not in compact:
            compact.append(rendered)
    return compact


def _compact_target_status_note(note: str | None) -> str:
    text = " ".join(str(note or "").split())
    replacements = {
        "今日无新目标事件，不做权重再平衡": "今日无新目标，维持现有仓位",
        "按冻结事件数量补齐未完成仓位，不按今日权益重算": "按冻结数量补齐仓位",
        "延迟应用最新目标事件：按当前权益执行冻结权重，不沿用旧 active 数量": "延迟执行最新目标",
        "最新目标事件已完整应用，不做旧权重再平衡": "最新目标已执行",
        "DRY RUN：以下为按当前计划应达到的目标，未回读为已成交仓位": "模拟运行，未下单",
        "保护性维护：只降低风险并维护止损，不开仓": "保护性维护，未开仓",
    }
    return replacements.get(text, text or "维持现有仓位")


def format_execution_report(
    report: ExecutionReport,
    *,
    signal_date: str,
    spec: str,
    execution_hint: str = "",
    targets: dict[str, float] | None = None,
    lot_notional: dict[str, float] | None = None,
    planned_orders: list[Any] | None = None,
    warnings: list[str] | None = None,
    prev_equity: float | None = None,
    prev_day_pnl: float | None = None,
    capital_flow: float = 0.0,
    run_at: datetime | None = None,
    event_age_days: int | None = None,
    target_rebalance_enabled: bool = True,
    target_status_note: str | None = None,
) -> str:
    """Render the daily Telegram message: short, and all venue numbers.

    Total equity, position value, today's PnL (against the previous ledger
    row), yesterday's PnL, what was traded, what is held.  Anything that went
    wrong is appended; nothing else.
    """

    moment = run_at or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    beijing = moment.astimezone(timezone(timedelta(hours=8)))

    positions = [
        row for row in report.positions_after if abs(_to_float(row.get("total"))) > 0.0
    ]
    # Reconcile by the stamped coin-id asset, never by rebuilding a symbol from
    # that id: CMC's ``tron`` trades as ``TRXUSDT``, not ``TRONUSDT``.
    notional_by_asset: dict[str, float] = {}
    signed_notional_by_asset: dict[str, float] = {}
    ticker_by_asset: dict[str, str] = {}
    position_notionals: list[tuple[dict[str, Any], str, float]] = []
    for row in positions:
        symbol = str(row.get("symbol") or "")
        asset = str(row.get("asset") or symbol.upper().removesuffix("USDT")).lower()
        mark = _to_float(row.get("markPrice") or row.get("avgPrice"))
        notional = abs(_to_float(row.get("total"))) * mark
        notional_by_asset[asset] = notional_by_asset.get(asset, 0.0) + notional
        signed_notional_by_asset[asset] = (
            signed_notional_by_asset.get(asset, 0.0) + _signed_position_qty(row) * mark
        )
        ticker_by_asset[asset] = symbol.upper().removesuffix("USDT") or asset.upper()
        position_notionals.append((row, asset, notional))
    total_notional = sum(notional_by_asset.values())
    equity = (
        report.equity_after
        if report.equity_after is not None
        else report.equity_before
    )
    day_pnl = (
        None
        if prev_equity is None
        else equity - float(prev_equity) - float(capital_flow)
    )

    title = (
        "🧪 Atlas20 模拟执行"
        if "DRY RUN" in str(target_status_note or "")
        else "✅ Atlas20 每日执行"
    )
    lines = [f"{title} · {beijing.strftime('%Y-%m-%d %H:%M')} 北京", ""]
    lines.append(f"总权益 {_money(equity)} USDT")
    share = f"（{total_notional / equity:.1%}）" if equity > 0 else ""
    lines.append(f"仓位价值 {_money(total_notional)} USDT{share}")
    capital_base = None if prev_equity is None else float(prev_equity) + float(capital_flow)
    if day_pnl is None or not capital_base or capital_base <= 0:
        lines.append("今日盈亏 —（首个记录日）")
    else:
        lines.append(f"今日盈亏 {day_pnl:+.2f} USDT（{day_pnl / capital_base:+.2%}）")
    if prev_day_pnl is None:
        lines.append("昨日盈亏 —")
    else:
        lines.append(f"昨日盈亏 {float(prev_day_pnl):+.2f} USDT")
    if abs(float(capital_flow)) > 0.005:
        lines.append(f"外部资金流 {float(capital_flow):+.2f} USDT（不计入盈亏）")

    lines.append("")
    if not report.fills:
        lines.append("成交：无")
    else:
        lines.append("成交：")
    for fill in report.fills:
        verb = "买入" if fill.side == "buy" else "卖出"
        note = "" if fill.status == _FILLED else f"（{fill.status}）"
        if fill.reason == "venue_strategy_stop":
            note += " · 交易所止损触发"
        displayed_stop = fill.normalized_stop_loss or fill.stop_loss
        stop_note = (
            f" · 止损 {displayed_stop:.8g}" if displayed_stop is not None else ""
        )
        lines.append(
            f"  {verb} {fill.asset.upper()} {_qty(fill.filled_size)} 枚 @ {fill.avg_price:.8g}"
            f" · {_money(fill.notional)} USDT · 费 {fill.fee:.4f}{stop_note}{note}"
        )
    for order in planned_orders or []:
        verb = {
            "OPEN": "开仓",
            "INCREASE": "加仓",
            "REDUCE": "减仓",
            "CLOSE": "平仓",
        }.get(str(order.action), str(order.action))
        lines.append(
            f"  [未执行] {verb} {str(order.asset).upper()} {order.side} {order.size:.8g} 枚"
            f" · {_money(order.notional)} USDT"
        )

    lines += ["", "持仓："]
    if not positions:
        lines.append("  空仓")
    for row, asset, notional in position_notionals:
        symbol = str(row.get("symbol") or "")
        signed_size = _signed_position_qty(row)
        size = abs(signed_size)
        entry = _to_float(row.get("avgPrice"))
        mark = _to_float(row.get("markPrice") or row.get("avgPrice"))
        upnl = _to_float(row.get("unrealisedPnl"))
        if not upnl:
            upnl = (mark - entry) * signed_size
        weight = notional / equity if equity > 0 else 0.0
        side = "空" if signed_size < 0.0 else "多"
        ticker = ticker_by_asset.get(asset, asset.upper())
        lines.append(
            f"  {ticker} {side} {_qty(size)} 枚 · "
            f"{_money(notional)} USDT · {weight:.1%} · 盈亏 {upnl:+.2f}"
        )

    if targets is not None:
        checks = []
        if target_rebalance_enabled:
            for asset in sorted(targets):
                target_weight = float(targets.get(asset, 0.0))
                target_notional = target_weight * equity
                actual = signed_notional_by_asset.get(asset.lower(), 0.0)
                gap = actual - target_notional
                lot = float((lot_notional or {}).get(asset, 0.0))
                tolerance = max(1.0, 0.01 * abs(target_notional), 1.5 * lot)
                flag = "" if abs(gap) <= tolerance else " ⚠️"
                checks.append(
                    f"{asset.upper()} 目标 {_money(target_notional)} / "
                    f"实际 {_money(actual)}{flag}"
                )
        orphans = sorted(set(notional_by_asset) - {asset.lower() for asset in targets})
        if orphans:
            orphan_labels = [ticker_by_asset.get(asset, asset.upper()) for asset in orphans]
            checks.append(f"⚠️ 计划外持仓: {', '.join(orphan_labels)}")
        if checks or not target_rebalance_enabled:
            age = (
                ""
                if event_age_days is None
                else ("（今天）" if event_age_days <= 0 else f"（{event_age_days} 天前）")
            )
            prefix = f"信号：{signal_date}{age}"
            if not target_rebalance_enabled:
                prefix += f" · {_compact_target_status_note(target_status_note)}"
            suffix = " · ".join(checks)
            lines += ["", prefix + (f" · {suffix}" if suffix else "")]

    if report.failures:
        lines += ["", "⚠️ 未完成:"]
        for failure in report.failures:
            lines.append(
                f"  {failure['symbol']} {failure['action']} {failure['side']}"
                f" {failure['size']}: {failure['error'][:100]}"
            )
    notes = _compact_execution_notes(
        [*report.margin_notes, *(warnings or [])]
    )
    if notes:
        lines += ["", "提示："]
        lines += [f"  - {note}" for note in notes]
    return "\n".join(lines)
