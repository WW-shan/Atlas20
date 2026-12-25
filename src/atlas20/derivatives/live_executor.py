"""Submit a derivatives plan to Bitget and reconcile its actual fills.

The live profile requires isolated margin. L106 normally works a passive
order at the best quote, then routes the remaining quantity through a
collared IOC and a market fallback. Check order finality and exposure before
sending another child. The report includes child receipts, fees, isolated
margin adjustments and the venue position snapshot after trading.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import inspect
import json
import re
from math import ceil, fsum, isfinite, ulp
import time
from typing import Any, Callable, Protocol

import requests

from atlas20.derivatives.account import (
    BitgetPrivateClient,
    MARK_PRICE_TRIGGER,
    UTA_CATEGORY,
    isolated_margin_capability_error,
    parse_uta_order_fee,
    native_order_fees,
)
from atlas20.derivatives.bitget import BitgetAPIError
from atlas20.derivatives.execution import (
    MAX_ORDER_SLICES,
    ContractSpec,
    ExecutionPlan,
    OrderIntent,
    isolated_target_margin,
    opening_reserve,
    settled_dust_quantity,
)
from atlas20.derivatives.live_journal import OrderKey, order_key, trade_key
from atlas20.derivatives.quotes import (
    BITGET_TICKERS_URL,
    ExecutionQuote,
    QuoteError,
    _quote_from_row,
    _timestamp_ms,
    require_fresh_quotes,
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
    unvalued_fees: dict[str, float] = field(default_factory=dict)
    dust_adjustment: dict[str, Any] = field(default_factory=dict)
    venue: str = ""
    order_kind: str = "order"
    cumulative_qty: float | None = None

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
            **({"venue": self.venue, "order_kind": self.order_kind} if self.venue else {}),
            "action": self.action,
            "side": self.side,
            "stop_loss": self.stop_loss,
            "requested_size": self.requested_size,
            "filled_size": self.filled_size,
            **({"cumulative_qty": self.cumulative_qty} if self.cumulative_qty is not None else {}),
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
            **(
                {"unvalued_fees": dict(self.unvalued_fees)}
                if self.unvalued_fees
                else {}
            ),
            **(
                {"dust_adjustment": self.dust_adjustment}
                if self.dust_adjustment
                else {}
            ),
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
    # Includes attempts that have no fill receipt yet. Only wire-ID adapters need this.
    submitted_client_oids: list[str] = field(default_factory=list, repr=False)
    strategy_receipts: list[dict[str, str]] = field(default_factory=list, repr=False)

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


def _symbol_scope(method: Callable[..., Any], symbol: str) -> dict[str, str]:
    """Pass the instrument whenever supported, including on ambiguous retries.

    Bitget UTA's legacy detail/cancel methods don't accept a symbol. Never
    retry a mutation on TypeError to discover a method's signature.
    """
    if symbol and any(
        p.name == "symbol" or p.kind == inspect.Parameter.VAR_KEYWORD
        for p in inspect.signature(method).parameters.values()
    ):
        return {"symbol": symbol.upper()}
    return {}

def _margin_release_amount(client: LiveTradingClient, amount: float) -> float:
    step = getattr(client, "margin_release_step", None)
    if not isinstance(step, (int, float, str, Decimal)):
        step = "0.0001" if getattr(client, "venue", "") == "bybit" else None
    if step is None:
        return amount
    quantum = Decimal(str(step))
    if not quantum.is_finite() or quantum <= 0:
        raise ValueError("invalid venue margin release step")
    return float((Decimal(str(amount)) // quantum) * quantum)


def _wire_oid(client: LiveTradingClient, logical: str) -> str:
    convert = getattr(client, "wire_client_oid", lambda x: x)
    value = convert(logical) if callable(convert) else logical
    return value if isinstance(value, str) and value else logical


def _fee_from_detail(payload: Mapping[str, Any]) -> tuple[float, str]:
    if payload.get("fee_pending"):
        raise ValueError(
            f"incomplete execution fees for cumExecQty={payload.get('cumExecQty')}"
        )
    return parse_uta_order_fee(payload)


def _execution_fee(row: Mapping[str, Any]) -> tuple[float, str]:
    """Preserve the valued component separately from native fee evidence."""
    if row.get("fee_pending") or not native_order_fees(row):
        return _fee_from_detail(row)
    quote_rows = [r for r in row.get("feeDetail") or [] if isinstance(r, Mapping)
                  and str(r.get("feeCoin") or "").upper() == "USDT"]
    quote: dict[str, Any] = {"cumExecQty": row.get("cumExecQty"), "feeDetail": quote_rows}
    if row.get("fee") not in (None, "") and (
        str(row.get("feeCoin") or "").upper() == "USDT"
        or (not row.get("feeCoin") and row.get("fee_valuation_incomplete"))
    ):
        quote.update(fee=row["fee"], feeCoin="USDT")
    if not quote_rows and "fee" not in quote:
        return 0.0, ""
    return _fee_from_detail(quote)


def _reconcile_fill_fee(row: Mapping[str, Any]) -> tuple[float, str, dict[str, float], str]:
    """Keep the USDT subtotal even when native fees prevent final accounting."""
    unvalued = native_order_fees(row)
    issue = f"unvalued fee {unvalued}" if unvalued else ""
    try:
        fee, fee_coin = _execution_fee(row)
    except ValueError as exc:
        return 0.0, "", unvalued, f"{exc}, {issue}" if issue else str(exc)
    return fee, fee_coin, unvalued, issue


def hydrate_execution_fee(
    client: LiveTradingClient, row: dict[str, Any], *, symbol: str = "", order_id: str = ""
) -> dict[str, Any]:
    """Bounded detail reads for lagging execution fees, never another submission."""
    symbol = str(row.get("symbol") or symbol).upper()
    oid = str(row.get("orderId") or order_id)
    qty = _to_float(row.get("cumExecQty"))
    if not symbol or not oid or qty <= 0:
        return row
    try:
        fee, _ = _execution_fee(row)
        if fee or native_order_fees(row):
            return row
        # Some history endpoints emit a provisional explicit zero before the
        # execution ledger catches up. A zero remains valid if confirmed.
    except ValueError:
        pass
    lookup = getattr(client, "order_info", None)
    if not callable(lookup):
        return row
    best = row
    for _ in range(2):
        try:
            detail = lookup(order_id=oid, **_symbol_scope(lookup, symbol))
            if not isinstance(detail, dict) or (
                str(detail.get("orderId") or oid) != oid
                or str(detail.get("symbol") or symbol).upper() != symbol
                or _to_float(detail.get("cumExecQty")) != qty
                or any(row.get(k) and detail.get(k) and row[k] != detail[k]
                       for k in ("side", "clientOid"))
            ):
                continue
            fee, _ = _execution_fee(detail)
            keys = {"feeDetail", "fee", "feeCoin", "unvalued_fees", "fee_pending", "fee_valuation_incomplete"}
            best = {**{k: v for k, v in row.items() if k not in keys},
                    **{k: v for k, v in detail.items() if k in keys}}
            if fee or native_order_fees(detail) or row.get("fee_pending"):
                return best
        except (BitgetAPIError, ValueError, requests.RequestException):
            continue
    return best


def known_order_identities(
    source: Any, *, filled_only: bool = False, venue: str | None = None
) -> tuple[set[Any], set[Any]]:
    """Collect receipts, inheriting the parent's instrument for every child.

    Raw aliases are for registering the adapter's wire map and legacy callers.
    Reconciliation always supplies the bound venue to obtain scoped keys.
    """
    order_ids: set[Any] = set()
    client_oids: set[Any] = set()

    def collect(item: Any, parent: Mapping[str, Any] | None = None) -> None:
        if isinstance(item, OrderFill):
            item = item.as_dict()
        if not isinstance(item, Mapping):
            return
        scope = parent or item
        children = item.get("child_fills") or []
        if isinstance(children, (list, tuple)):
            for child in children:
                collect(child, scope)
        if filled_only:
            qty = item.get("qty", item.get("filled_size"))
            if children or isinstance(qty, bool) or _to_float(qty) <= 0:
                return
        for key, target in (("order_id", order_ids), ("client_oid", client_oids)):
            aliases = [item.get(key)]
            extra = item.get(f"child_{key}s")
            if not filled_only and isinstance(extra, (list, tuple)):
                aliases.extend(extra)
            for alias in aliases:
                value = str(alias or "").strip()
                if not value:
                    continue
                if venue is None:
                    target.add(value)
                else:
                    identity = trade_key(scope, value, venue)
                    if not identity[1] or identity[0] != venue:
                        raise ValueError("unscoped or wrong-venue journal order identity")
                    target.add(identity)

    if hasattr(source, "columns"):
        for cell in source.get("trades", []):
            for trade in json.loads(str(cell or "[]")):
                collect(trade)
    elif isinstance(source, Iterable) and not isinstance(source, (str, bytes, Mapping)):
        for item in source:
            collect(item)
    else:
        collect(source)
    return order_ids, client_oids


def _to_float(value: Any) -> float:
    try:
        number = float(value or 0.0)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return number if isfinite(number) else 0.0


def _required_float(value: Any, field: str, *, positive: bool = False) -> float:
    """Parse one required exchange field; invalid data must stop trading."""

    if value is None or value == "":
        raise ValueError(f"{field} is missing")
    if isinstance(value, bool):
        raise ValueError(f"{field} is not numeric: {value!r}")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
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


def _available_usdt(assets: dict[str, Any]) -> float:
    rows = [
        row
        for row in assets.get("assets") or []
        if isinstance(row, dict) and str(row.get("coin", "")).strip().upper() == "USDT"
    ]
    if len(rows) != 1:
        raise ValueError("account assets must have exactly one available USDT balance")
    return max(0.0, _required_float(rows[0].get("available"), "available USDT"))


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


def _latched_kill_switch(check: Callable[[], bool] | None) -> Callable[[], bool]:
    """Keep a stop in effect for the rest of this run, even if the file disappears."""

    stopped = False

    def active() -> bool:
        nonlocal stopped
        if not stopped and check is not None:
            try:
                stopped = bool(check())
            except OSError:
                stopped = True
        return stopped

    return active


@dataclass
class _FillProgress:
    """Remember fills across polls and cancellation readbacks of the same order."""

    qty: float = 0.0

    def observe(self, payload: Mapping[str, Any]) -> None:
        self.qty = max(self.qty, _to_float(payload.get("cumExecQty")))


def wait_for_fill(
    client: LiveTradingClient,
    *,
    order_id: str,
    symbol: str = "",
    timeout_seconds: float,
    poll_interval_seconds: float,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
    kill_switch: Callable[[], bool] | None = None,
    progress: _FillProgress | None = None,
) -> dict[str, Any]:
    """Poll ``order-info`` until the order is filled (or time runs out)."""

    deadline = clock() + max(timeout_seconds, 0.0)
    last: dict[str, Any] = {}
    while True:
        try:
            last = client.order_info(order_id=order_id, **_symbol_scope(client.order_info, symbol))
        except (BitgetAPIError, requests.RequestException):
            last = last or {}
        if progress is not None:
            progress.observe(last)
        status = str(last.get("orderStatus") or "")
        if _is_terminal_order_status(status):
            return last
        if clock() >= deadline or (kill_switch is not None and kill_switch()):
            return last
        sleep(poll_interval_seconds)


def _lookup_order_by_client_oid(
    client: LiveTradingClient,
    client_oid: str,
    symbol: str,
) -> dict[str, Any]:
    """Best-effort recovery after an ambiguous placement response."""

    if not client_oid:
        return {}
    try:
        payload = client.order_info(client_oid=client_oid, **_symbol_scope(client.order_info, symbol))
    except (BitgetAPIError, ValueError, requests.RequestException):
        return {}
    return dict(payload) if isinstance(payload, dict) else {}


def _recovered_order_matches(
    payload: Mapping[str, Any],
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


def _check_order_echo(
    payload: Mapping[str, Any],
    *,
    order_id: str,
    client_oid: str,
    symbol: str,
    side: str,
    pos_side: str,
    requested_qty: float,
) -> None:
    """Do not poll, cancel or account for an order with conflicting identity."""

    if not _recovered_order_matches(
        payload, symbol=symbol, side=side, pos_side=pos_side
    ):
        raise ValueError("order detail conflicts with intended symbol or side")
    for key, expected in (("orderId", order_id), ("clientOid", client_oid)):
        actual = str(payload.get(key) or "").strip()
        if actual and expected and actual != expected:
            raise ValueError(f"order detail has a different {key}")
    if payload.get("qty") not in (None, ""):
        qty = _required_float(payload["qty"], "order qty", positive=True)
        if abs(qty - requested_qty) > 1e-12:
            raise ValueError("order detail has a different quantity")


def _confirmed_placement(
    client: LiveTradingClient,
    placed: dict[str, Any],
    *,
    client_oid: str,
    order: OrderIntent,
    pos_side: str,
    requested_qty: float,
    notes: list[str],
) -> tuple[str, dict[str, Any]]:
    """Bind both the initial acknowledgement and any lookup to this submission."""
    for attempt in range(2):
        if placed:
            _check_order_echo(
                placed,
                order_id="",
                client_oid=client_oid,
                symbol=order.symbol,
                side=order.side,
                pos_side=pos_side,
                requested_qty=requested_qty,
            )
            oid = str(placed.get("orderId") or "").strip()
            if oid:
                if attempt:
                    notes.append(
                        f"{order.symbol}: 下单响应缺少 orderId，已按 clientOid 回查确认"
                    )
                return oid, placed
        if not attempt:
            placed = _lookup_order_by_client_oid(client, client_oid, order.symbol)
    raise ValueError("venue did not return orderId")


def _checked_filled_qty(
    payload: Mapping[str, Any],
    *,
    order_id: str,
    client_oid: str,
    symbol: str,
    side: str,
    pos_side: str,
    requested_qty: float,
    observed_qty: float = 0.0,
) -> float:
    """Reject contradictory venue echoes before counting a fill or replacing it."""
    _check_order_echo(
        payload,
        order_id=order_id,
        client_oid=client_oid,
        symbol=symbol,
        side=side,
        pos_side=pos_side,
        requested_qty=requested_qty,
    )
    filled = _required_float(payload.get("cumExecQty"), "order cumExecQty")
    if filled < 0.0 or filled > requested_qty + 1e-12:
        raise ValueError(
            "venue reported a different quantity outside the requested range"
        )
    if filled + 1e-12 < observed_qty:
        raise ValueError("terminal order cumExecQty decreased from a previous fill")
    return filled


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
    return mode if mode in {MARGIN_MODE_ISOLATED, MARGIN_MODE_CROSSED, "cross"} else ""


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
    symbol = str(row.get("symbol") or "").upper()
    reduce_only = str(row.get("reduceOnly") or "").upper() in {"YES", "TRUE", "1"}
    if reduce_only or (pos_side, side) in {("long", "sell"), ("short", "buy")}:
        direction = -1 if side == "buy" else 1
        remains = any(
            str(p.get("symbol") or "").upper() == symbol and direction * _signed_position_qty(p) > 0
            for p in positions
        )
        return "REDUCE" if remains else "CLOSE"
    if pos_side in {"long", "short"}:
        return "OPEN"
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
    long_only: bool = False,
    submitted: Mapping[tuple[str, str], dict[str, Any]] | None = None,
    legacy_local_history: bool = False,
) -> None:
    """Recover fills that landed before a crash or lost response reached the CSV."""

    end = datetime.now(timezone.utc)
    start = end - timedelta(days=2)
    try:
        history = getattr(client, "order_history_all", None) or client.order_history
        rows = history(
            start_time_ms=int(start.timestamp() * 1000),
            end_time_ms=int(end.timestamp() * 1000),
            limit=100,
        )
        if getattr(rows, "truncated", False) is True or getattr(rows, "complete", True) is False:
            raise ValueError("current-run order history is truncated")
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

    venue = str(getattr(client, "venue", "bitget"))
    # Direct legacy Bitget callers have no submission registry. An empty
    # registry from a bound execution still requires an exact match.
    allow_prefix = venue == "bitget" and bool(client_oid_prefix) and (
        submitted is None or legacy_local_history
    )
    known_order_ids, known_client_oids = known_order_identities(report.fills, venue=venue)
    for row in rows:
        client_oid = str(row.get("clientOid") or "")
        symbol = str(row.get("symbol") or "").upper()
        intent = (submitted or {}).get((symbol, client_oid))
        if intent:
            client_oid = intent["logical_oid"]
            row = {**row, "clientOid": client_oid}
        elif not (allow_prefix and client_oid.startswith(client_oid_prefix)):
            continue
        order_id = str(row.get("orderId") or "")
        oid_key = order_key(venue, symbol, order_id)
        client_key = order_key(venue, symbol, client_oid)
        if (
            not order_id
            or oid_key in known_order_ids
            or (client_oid and client_key in known_client_oids)
        ):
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
            avg_price = _required_float(
                row.get("avgPrice"), "recovered avgPrice", positive=True
            )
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
        row = hydrate_execution_fee(client, row)
        fee, fee_coin, unvalued, fee_issue = _reconcile_fill_fee(row)
        if fee_issue:
            report.failures.append(
                {
                    "symbol": symbol,
                    "action": "VERIFY",
                    "side": str(row.get("side") or "-"),
                    "size": f"{filled:.12g}",
                    "error": f"order-history fee could not be reconciled: {fee_issue}",
                }
            )
            if long_only and not unvalued:
                report.traded = True
                continue
        status = str(row.get("orderStatus") or "unknown")
        action = _history_fill_action(row, positions)
        requested_raw = row.get("qty")
        try:
            requested = _required_float(
                requested_raw, "recovered requested qty", positive=True
            )
        except ValueError as exc:
            if long_only:
                report.failures.append(
                    {
                        "symbol": symbol,
                        "action": action,
                        "side": str(row.get("side") or "-"),
                        "size": f"{filled:.12g}",
                        "error": f"invalid order-history quantity: {exc}",
                    }
                )
                continue
            requested = filled
        if long_only and filled > requested + 1e-12:
            report.failures.append(
                {
                    "symbol": symbol,
                    "action": action,
                    "side": str(row.get("side") or "-"),
                    "size": f"{filled:.12g}",
                    "error": "order-history fill exceeds requested quantity",
                }
            )
            continue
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
                unvalued_fees=unvalued,
                order_id=order_id,
                status=status,
                position_side=str(row.get("posSide") or "").lower(),
                client_oid=client_oid,
                requested_stop_loss=stop if stop > 0.0 else None,
                stop_trigger_by=str(row.get("slTriggerBy") or ""),
                stop_order_type=str(row.get("slOrderType") or ""),
            )
        )
        known_order_ids.add(oid_key)
        if client_oid:
            known_client_oids.add(client_key)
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
    known_order_ids: set[Any],
    venue: str = "bitget",
    symbol_assets: Mapping[str, str] | None = None,
    match_window_ms: int = 10_000,
    short_quantities: Mapping[str, float] | None = None,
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
    consumed: set[OrderKey] = set()
    seen_strategy: set[OrderKey] = set()
    known = set(known_order_ids)
    fills: list[OrderFill] = []
    errors: list[dict[str, Any]] = []
    for strategy in strategy_rows:
        status = str(strategy.get("status") or strategy.get("orderStatus") or "").lower()
        execute_id = str(strategy.get("executeOrderId") or "").strip()
        if status not in {"success", "triggered", "filled"} and not (
            execute_id and status.replace("_", "") in {"partiallyfilledcanceled", "partiallyfilledcancelled", "cancelled", "canceled"}
        ):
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
        strategy_key = order_key(venue, symbol, strategy_id, "strategy")
        if strategy_key in seen_strategy:
            continue
        seen_strategy.add(strategy_key)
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
            if execute_id and order_id != execute_id:
                continue
            terminal = str(order.get("orderStatus") or "").lower().replace("_", "")
            if terminal not in {"filled", "canceled", "cancelled", "partiallyfilledcanceled", "partiallyfilledcancelled"}:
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
            if str(order.get("reduceOnly", True)).lower() in {"false", "0", "no"}:
                continue
            if execute_id:
                candidates.append(order)
                continue
            try:
                order_qty = _required_float(
                    order.get("qty"),
                    "executed stop qty",
                    positive=True,
                )
            except ValueError:
                continue
            if abs(order_qty - strategy_qty) > _stop_qty_tolerance(strategy_qty):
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
        identity = order_key(venue, symbol, order_id)
        if identity in consumed:
            errors.append({"symbol": symbol, "action": "VERIFY", "side": "buy", "size": str(strategy_qty),
                           "error": "multiple strategy stops reference the same executed child"})
            continue
        consumed.add(identity)
        if identity in known or order_id in known:
            if order_id in known and len({r.get("symbol") for r in order_rows
                                         if str(r.get("orderId")) == order_id}) > 1:
                errors.append({"symbol": symbol, "action": "VERIFY", "side": "buy", "size": "-",
                               "error": "ambiguous legacy order id requires scoped migration"})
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
        for receipt in (strategy, order):
            for field_name in ("qty", "origQty", "requestedQty", "positionQty"):
                requested = _to_float(receipt.get(field_name))
                if isfinite(requested) and requested > strategy_qty:
                    strategy_qty = requested
        if any("cancel" in str(r.get("orderStatus") or r.get("status") or "").lower()
               for r in (strategy, order)):
            strategy_qty = max(strategy_qty, (short_quantities or {}).get(symbol, 0.0))
        partial = strategy_qty - filled > _stop_qty_tolerance(strategy_qty)
        if partial or filled - strategy_qty > _stop_qty_tolerance(strategy_qty):
            errors.append(
                {
                    "symbol": symbol,
                    "action": "VERIFY",
                    "side": "buy",
                    "size": f"{strategy_qty:.12g}",
                    "error": (
                        "executed strategy stop quantity differs from the strategy "
                        f"row ({filled:.8g} vs {strategy_qty:.8g})"
                        + ("; residual short requires protection or reduction" if partial else "")
                    ),
                }
            )
        try:
            fee, fee_coin = _execution_fee(order)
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
                action="REDUCE" if partial else "CLOSE",
                side="buy",
                stop_loss=stop if stop > 0.0 else None,
                requested_size=strategy_qty,
                filled_size=filled,
                avg_price=avg_price,
                notional=notional,
                fee=fee,
                fee_coin=fee_coin,
                unvalued_fees=native_order_fees(order),
                order_id=order_id,
                status="partially_filled" if partial else _FILLED,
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
    order_ids: set[tuple[str, str]] | None = None,
    client_ids: set[tuple[str, str]] | None = None,
    local_receipts: set[tuple[str, str, str]] | None = None,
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
        own_order = bool(
            (order_id and (symbol, order_id) in (order_ids or ()))
            or (client_oid and (symbol, client_oid) in (client_ids or ()))
            or (symbol, order_id, client_oid) in (local_receipts or ())
        )
        if not own_order:
            report.failures.append(
                {
                    "symbol": symbol,
                    "action": "VERIFY",
                    "side": str(row.get("side") or "-"),
                    "size": str(row.get("qty") or "-"),
                    "error": (
                        "an unrelated unfilled order exists on this symbol; "
                        + ("fill could not be proven flat; " if fill_error else "") +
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
                    **_symbol_scope(client.cancel_order, symbol),
                )
            except (BitgetAPIError, ValueError, requests.RequestException) as exc:
                cancel_error = _error_text(exc)
        else:
            cancel_error = "unfilled order has neither orderId nor clientOid"

        final_status = ""
        if order_id or client_oid:
            try:
                after = client.order_info(
                    **({"order_id": order_id} if order_id else {"client_oid": client_oid}),
                    **_symbol_scope(client.order_info, symbol),
                )
                final_status = str(after.get("orderStatus") or "").lower()
                for key in ("orderId", "clientOid", "symbol", "side", "posSide"):
                    if (
                        row.get(key)
                        and after.get(key)
                        and str(row[key]) != str(after[key])
                    ):
                        raise ValueError(f"unfilled order {key} mismatch")
                final_filled = _required_float(
                    after.get("cumExecQty"), "unfilled order cumExecQty"
                )
                if final_filled < 0 or final_filled < filled:
                    raise ValueError(
                        "unfilled order cumExecQty is negative or decreased"
                    )
                filled = final_filled
            except (BitgetAPIError, ValueError, requests.RequestException) as exc:
                cancel_error = f"{cancel_error}; {_error_text(exc)}".strip("; ")
        fill_unknown = not isfinite(filled)
        if (
            cancel_error
            or fill_unknown
            or fill_error
            or filled > 1e-12
            or final_status not in {_CANCELLED, "canceled"}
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


@dataclass
class _StrategyOwnership:
    # IDs are scoped by symbol. Do not infer ownership from the symbol, side,
    # an Atlas-looking prefix, or the mere existence of a short position.
    order_ids: set[tuple[str, str]] = field(default_factory=set)
    client_ids: set[tuple[str, str]] = field(default_factory=set)
    legacy_attached: set[str] = field(default_factory=set)
    legacy_exits: dict[str, float] = field(default_factory=dict)
    bitget_cutover: bool = False
    confirmed: dict[tuple[str, str], str] = field(default_factory=dict)
    rejected_presets: dict[tuple[str, str], float] = field(default_factory=dict)
    require_liquidation: bool = True
    hedging: bool | None = None
    parent_links: set[tuple[str, str]] = field(default_factory=set)

    def capture(self, client: LiveTradingClient, symbols: set[str]) -> None:
        """Import exact child receipts bound by the adapter during placement.

        Some venues assign a separate, opaque client ID to the conditional
        order. A prefix or the generic atlas20_owned flag proves nothing.
        """
        receipts = getattr(client, "_owned_stops", None)
        if isinstance(receipts, Mapping):
            for (symbol, order_id), client_oid in receipts.items():
                if symbol in symbols and order_id and client_oid:
                    self.confirmed[(symbol, str(order_id))] = str(client_oid)

    def owns(self, row: dict[str, Any]) -> bool:
        symbol = str(row.get("symbol") or "").upper()
        oid = str(row.get("orderId") or "")
        coid = str(row.get("clientOid") or "")
        parent = str(row.get("parentOrderLinkId") or "")
        if parent and oid and (symbol, parent) in self.parent_links:
            return _short_stop_values(row, legacy=False) is not None
        if (symbol, oid) in self.confirmed:
            return not coid or coid == self.confirmed[(symbol, oid)]
        if (symbol, oid) in self.order_ids or (symbol, coid) in self.client_ids:
            return True
        # Legacy Bitget position TPSL rows have no client identity. Preserve
        # only verified attached mark-market loss stops on tracked short legs.
        return bool(
            oid
            and not coid
            and symbol in self.legacy_attached
            and not row.get("takeProfit")
            and _short_stop_values(row) is not None
        )


def _preflight_strategy_orders(
    client: LiveTradingClient,
    *,
    positions: list[dict[str, Any]],
    report: ExecutionReport,
    required_for_opens: bool,
    ownership: _StrategyOwnership,
) -> tuple[bool, list[dict[str, Any]] | None]:
    """Verify that pending TPSL orders cannot ambush a new entry.

    An active strategy order is only expected as a mark-price market stop for
    an open short.  Anything else blocks *new risk* but must not prevent a
    risk-reducing close from being attempted.
    """

    try:
        rows = client.unfilled_strategy_orders(category=UTA_CATEGORY)
    except (BitgetAPIError, ValueError, requests.RequestException, TimeoutError) as exc:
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
    # Bind a single Bitget attached TPSL to the exact short being fully
    # unwound. No legacy name or anonymous stop is trusted account-wide.
    if getattr(client, "venue", "bitget") == "bitget":
        for sym, qty in ownership.legacy_exits.items():
            attached = [r for r in rows if str(r.get("symbol") or "").upper() == sym
                        and not _terminal_strategy_order(r)]
            if len(attached) != 1:
                continue
            stop = attached[0]
            coid = str(stop.get("clientOid") or "")
            values = _short_stop_values(stop)
            if (stop.get("orderId") and values
                    and abs(values[0] - qty) <= _stop_qty_tolerance(qty)
                    and (not coid or (ownership.bitget_cutover and re.fullmatch(r"ls104stop[1-9]\d*", coid)))):
                ownership.order_ids.add((sym, str(stop["orderId"])))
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
        elif _short_stop_values(row, legacy=getattr(client, "venue", "bitget") == "bitget") is None:
            issue = f"strategy order {order_id} is not a short mark-price market stop"
        elif not ownership.owns(row):
            issue = (
                f"foreign strategy order {order_id} is not recorded Atlas protection"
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


def _leverage_settings(client: LiveTradingClient) -> Mapping[str, Any]:
    """Read either UTA symbol configs or a client's per-position settings."""
    settings = client.account_settings()
    if isinstance(settings, Mapping):
        return settings
    read_positions = getattr(client, "position_settings", None)
    rows = read_positions() if callable(read_positions) else None
    if not isinstance(rows, list) or any(
        not isinstance(row, dict)
        or str(row.get("posSide")).lower() not in {"long", "short"}
        for row in rows
    ):
        raise ValueError("invalid leverage settings readback")
    return {"symbolConfigList": rows}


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
    def scope(row: Mapping[str, Any]) -> str:
        return str(row.get("configSide", row.get("posSide")) or "").lower()

    if any(scope(row) in {"long", "short"} for row in candidates):
        candidates = [row for row in candidates if scope(row) == pos_side.lower()]
    else:
        candidates = [row for row in candidates if scope(row) in {"", "net", "both"}]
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
    if len(observed) == len(candidates) and all(
        abs(value - float(leverage)) <= 1e-9 for value in observed
    ):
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
        settings = _leverage_settings(client)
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
    return any(
        str(row.get(key) or "").strip().lower() in {
            "cancelled", "canceled", "filled", "triggered", "failed", "inactive", "deactivated",
            "rejected", "expired", "success", "partiallyfilledcanceled", "partiallyfilledcancelled",
        }
        for key in ("orderStatus", "status")
    )


_STOP_NORMALIZATION_TOLERANCE = 0.005


def _short_stop_values(
    row: dict[str, Any], *, legacy: bool = True
) -> tuple[float, float] | None:
    """Return only the unexecuted quantity of a reducing mark-market stop."""
    if _terminal_strategy_order(row) or row.get("expiring"):
        return None
    statuses = {str(row[k]).lower() for k in ("orderStatus", "status") if row.get(k)}
    if not statuses and not legacy:
        return None
    if statuses - {"live", "normal", "active", "new", "untriggered", "not_trigger", "not_triggered", "pending"}:
        return None
    if not legacy and statuses - {"live", "active", "new", "untriggered"}:
        return None
    if row.get("positionIdx") not in (None, "") and str(row["positionIdx"]) not in {"0", "2"}:
        return None
    reducing = row.get("reduceOnly", legacy)
    if str(reducing).lower() not in {"true", "yes", "1"} or row.get("takeProfit"):
        return None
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
        executed = float(row.get("cumExecQty") or 0)
        if not isfinite(executed) or executed < 0 or not isfinite(qty):
            return None
        qty = float(Decimal(str(qty)) - Decimal(str(executed)))
        for field in ("leavesQty", "remainingQty"):
            if row.get(field) not in (None, ""):
                leaves = float(row[field])
                if not isfinite(leaves):
                    return None
                qty = min(qty, leaves)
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


def _stop_qty_tolerance(qty: float, spec: ContractSpec | None = None) -> float:
    # Decimal lot sizes can acquire a few ulps in a sum. Never forgive a lot.
    step = getattr(spec, "quantity_multiplier", 0.0)
    return min(4 * ulp(qty), step / 4) if step > 0 else 4 * ulp(qty)


def _matches_short_leg(
    position: Mapping[str, Any], row: Mapping[str, Any], ownership: _StrategyOwnership | None,
) -> bool:
    expected = position.get("positionIdx")
    actual = row.get("positionIdx")
    if (str(expected) == "2" or str(actual) == "2") and str(row.get("posSide") or "").lower() != "short":
        return False
    if expected not in (None, ""):
        return str(expected) in {"0", "2"} and str(actual) == str(expected)
    if actual not in (None, "") and ownership and ownership.hedging is not None:
        return str(actual) == ("2" if ownership.hedging else "0")
    return True


def _stop_coverage(
    position: dict[str, Any],
    strategy_orders: list[dict[str, Any]],
    *,
    expected_stop: float | None = None,
    ownership: _StrategyOwnership | None = None,
    spec: ContractSpec | None = None,
    legacy: bool = True,
    allow_missing_order_ids: bool = False,
) -> tuple[list[tuple[float, float]], str | None]:
    symbol = str(position.get("symbol") or "").upper()
    raw_liquidation = position.get("liquidationPrice")
    liquidation = _to_float(raw_liquidation)
    require_liquidation = ownership.require_liquidation if ownership else not legacy
    if require_liquidation and raw_liquidation in (None, ""):
        return [], "liquidationPrice is missing; cannot verify stop protection"
    if raw_liquidation not in (None, "") and (not isfinite(liquidation) or liquidation <= 0):
        return [], f"liquidationPrice is invalid: {raw_liquidation!r}"
    if expected_stop is not None and (not isfinite(expected_stop) or expected_stop <= 0):
        return [], "expected stop is invalid"
    valid: list[tuple[float, float]] = []
    seen: set[tuple[str, str]] = set()
    require_ids = not (allow_missing_order_ids and legacy and ownership is None)
    issue = None
    for row in strategy_orders:
        if str(row.get("symbol") or "").upper() != symbol or _terminal_strategy_order(row):
            continue
        ids = {(k, str(row[k])) for k in ("orderId", "clientOid") if row.get(k)}
        values = _short_stop_values(row, legacy=legacy)
        if (
            (require_ids and not ids)
            or seen.intersection(ids)
            or not _matches_short_leg(position, row, ownership)
            or not values
            or (ownership and not ownership.owns(row))
        ):
            issue = f"unexpected strategy order {row.get('orderId') or '<unknown>'}"
            continue
        seen.update(ids)
        qty, stop = values
        if raw_liquidation not in (None, "") and stop >= liquidation:
            issue = f"stop {stop:.8g} is not before liquidation {liquidation:.8g}"
            continue
        if expected_stop is not None:
            tick = getattr(spec, "price_multiplier", 0.0)
            tolerance = tick / 2 if tick > 0 else 0.0
            # Bitget may explicitly reject replacing a single legacy preset
            # (45115). Only its exact original trigger survives that rejection.
            retained = ownership and ownership.rejected_presets.get(
                (symbol, str(row.get("orderId") or ""))
            ) == stop
            if (legacy and not row.get("clientOid") and "reduceOnly" not in row
                    and (retained or (not tick and ownership is None))):
                tolerance = max(tolerance, expected_stop * _STOP_NORMALIZATION_TOLERANCE)
            if abs(stop - expected_stop) > max(tolerance, 4 * ulp(expected_stop)):
                issue = f"stop {stop:.8g} differs from expected {expected_stop:.8g}"
                continue
        valid.append((qty, stop))
    return valid, issue


def short_stop_symbol_issue(
    position: dict[str, Any],
    strategy_orders: list[dict[str, Any]],
    *,
    expected_stop: float | None = None,
    ownership: _StrategyOwnership | None = None,
    spec: ContractSpec | None = None,
    legacy: bool = True,
    coverage_only: bool = False,
    allow_missing_order_ids: bool = False,
) -> str | None:
    """Check each trigger independently before summing active protection."""
    valid, issue = _stop_coverage(
        position, strategy_orders, expected_stop=expected_stop, ownership=ownership,
        spec=spec, legacy=legacy, allow_missing_order_ids=allow_missing_order_ids,
    )
    if not valid:
        return issue or "no active strategy stop"
    position_qty = abs(_signed_position_qty(position))
    stop_qty = fsum(qty for qty, _ in valid)
    tolerance = _stop_qty_tolerance(position_qty, spec)
    if position_qty - stop_qty > tolerance:
        return issue or f"stop quantity {stop_qty:.8g} < position {position_qty:.8g}"
    if coverage_only:
        return issue if legacy and issue and issue.startswith("unexpected") else None
    if stop_qty - position_qty > tolerance:
        return f"stop quantity {stop_qty:.8g} > position {position_qty:.8g}"
    return issue


def _venue_stop_protected_symbols(
    strategy_orders: list[dict[str, Any]],
    positions: list[dict[str, Any]],
    *,
    expected_stops: dict[str, float] | None = None,
    ownership: _StrategyOwnership | None = None,
    specs: Mapping[str, ContractSpec] | None = None,
    legacy: bool = True,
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
            ownership=ownership, spec=(specs or {}).get(symbol), legacy=legacy, coverage_only=True,
        )
        if issue is None:
            protected.add(symbol)
        else:
            reasons[symbol] = issue
    return protected, reasons


def _venue_readback_short_stops(
    strategy_orders: list[dict[str, Any]] | None,
    positions: list[dict[str, Any]],
    *,
    ownership: _StrategyOwnership | None = None,
    expected_stops: Mapping[str, float] | None = None,
    specs: Mapping[str, ContractSpec] | None = None,
    legacy: bool = True,
) -> dict[str, float]:
    """Only persist a real, individually verified trigger covering the full leg."""
    readback: dict[str, float] = {}
    for position in positions:
        symbol = str(position.get("symbol") or "").upper()
        if not symbol or _signed_position_qty(position) >= 0:
            continue
        spec = (specs or {}).get(symbol)
        valid, _ = _stop_coverage(
            position, strategy_orders or [], ownership=ownership, legacy=legacy,
            expected_stop=(expected_stops or {}).get(symbol), spec=spec,
        )
        size = abs(_signed_position_qty(position))
        if valid and size - fsum(q for q, _ in valid) <= _stop_qty_tolerance(size, spec):
            readback[symbol] = max(trigger for _, trigger in valid)
    return readback


def _reconcile_short_stop_orders(
    client: LiveTradingClient,
    report: ExecutionReport,
    positions: list[dict[str, Any]],
    *,
    expected_stops: dict[str, float],
    ownership: _StrategyOwnership | None = None,
    specs: Mapping[str, ContractSpec] | None = None,
) -> tuple[list[dict[str, Any]] | None, str | None, bool]:
    """Collapse per-order exchange stops into one full-position stop per short."""

    try:
        strategy_orders = client.unfilled_strategy_orders(category=UTA_CATEGORY)
    except (BitgetAPIError, ValueError, requests.RequestException, TimeoutError) as exc:
        return None, _error_text(exc), False

    legacy = getattr(client, "venue", "bitget") == "bitget"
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
            values = _short_stop_values(row, legacy=legacy)
            # Standalone Bitget normalization historically receives just one
            # full-leg attached stop and its committed price, without a ledger.
            legacy_match = (
                ownership is None
                and getattr(client, "venue", "bitget") == "bitget"
                and not row.get("clientOid")
                and len(active) == 1
                and values is not None
                and abs(values[0] - abs(_signed_position_qty(position))) <= _stop_qty_tolerance(values[0])
                and abs(values[1] - expected)
                <= expected * _STOP_NORMALIZATION_TOLERANCE
            )
            if values is None or not _matches_short_leg(position, row, ownership) or not (
                legacy_match or ownership and ownership.owns(row)
            ):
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
        spec = (specs or {}).get(symbol)
        tolerance = _stop_qty_tolerance(position_qty, spec)
        cancelled = 0
        error = ""
        needs_amend = (
            abs(keeper_qty - position_qty) > tolerance
            or abs(keeper_stop - float(expected)) > 4 * ulp(float(expected))
        )
        if not needs_amend and len(parsed) == 1:
            continue

        def verified_keeper() -> bool:
            current = [
                r for r in strategy_orders
                if str(r.get("symbol") or "").upper() == symbol
                and str(r.get("orderId") or "") == keeper_id
                and not _terminal_strategy_order(r)
            ]
            return len(current) == 1 and short_stop_symbol_issue(
                position, current, expected_stop=expected, ownership=ownership,
                spec=spec, legacy=legacy,
            ) is None

        # An acknowledgement is not execution evidence. Re-read after every
        # attempted mutation, including timeouts and explicit rejections.
        if needs_amend:
            mutated = True
            try:
                ack = client.modify_strategy_order(
                    order_id=keeper_id, qty=position_qty, stop_loss=float(expected),
                    sl_trigger_by=MARK_PRICE_TRIGGER, sl_order_type="market",
                    **_symbol_scope(client.modify_strategy_order, symbol),
                )
                if ownership:
                    ownership.capture(client, {symbol})
                    replacement = str(ack.get("orderId") or "") if isinstance(ack, dict) else ""
                    if replacement and (symbol, replacement) in ownership.confirmed:
                        keeper_id = replacement
            except (BitgetAPIError, ValueError, requests.RequestException) as exc:
                error = _error_text(exc)
                if (
                    legacy and ownership and len(parsed) == 1
                    and isinstance(exc, BitgetAPIError) and re.search(r"\b45115\b", error)
                    and symbol in ownership.legacy_attached and not keeper.get("clientOid")
                    and "reduceOnly" not in keeper and abs(keeper_qty - position_qty) <= tolerance
                    and position.get("liquidationPrice") not in (None, "")
                ):
                    ownership.rejected_presets[symbol, keeper_id] = keeper_stop
            try:
                strategy_orders = client.unfilled_strategy_orders(category=UTA_CATEGORY)
            except (BitgetAPIError, ValueError, requests.RequestException) as exc:
                return None, _error_text(exc), mutated
            if error and len(parsed) == 1 and verified_keeper():
                report.margin_notes.append(
                    f"{symbol}: 止损微调被交易所拒绝（{error}），保留现有保护止损 {keeper_stop:.8g}"
                )
                continue
        for row, _, _ in parsed:
            if error or not verified_keeper():
                error = error or "amended keeper coverage not confirmed"
                break
            order_id = str(row.get("orderId") or "")
            if not order_id or order_id == keeper_id:
                continue
            if not any(
                str(r.get("symbol") or "").upper() == symbol
                and str(r.get("orderId") or "") == order_id
                and not _terminal_strategy_order(r) and ownership and ownership.owns(r)
                for r in strategy_orders
            ):
                continue
            mutated = True
            try:
                client.cancel_strategy_order(
                    order_id=order_id, **_symbol_scope(client.cancel_strategy_order, symbol)
                )
            except (BitgetAPIError, ValueError, requests.RequestException) as exc:
                error = _error_text(exc)
            try:
                strategy_orders = client.unfilled_strategy_orders(category=UTA_CATEGORY)
            except (BitgetAPIError, ValueError, requests.RequestException) as exc:
                return None, _error_text(exc), mutated
            if any(str(r.get("symbol") or "").upper() == symbol and
                   str(r.get("orderId") or "") == order_id and not _terminal_strategy_order(r)
                   for r in strategy_orders):
                error = error or "sibling cancellation not confirmed"
                break
            cancelled += 1
        if error or not verified_keeper():
            report.failures.append({
                "symbol": symbol, "action": "VERIFY", "side": "short",
                "size": f"{position_qty:.12g}",
                "error": f"could not normalize short stop orders: {error or 'keeper missing'}",
            })
        else:
            report.margin_notes.append(
                f"{symbol}: 止损策略单已归一为 {position_qty:.8g} 张 @ "
                f"{float(expected):.8g}，取消 {cancelled} 张重复单"
            )
    return strategy_orders, None, mutated


def _cancel_symbol_strategy_orders(
    client: LiveTradingClient,
    report: ExecutionReport,
    *,
    symbol: str,
    strict: bool = True,
    note_label: str = "紧急平仓后",
    ownership: _StrategyOwnership | None = None,
) -> bool:
    """Cancel residual strategy orders only after the leg has been flattened."""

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
        if str(row.get("symbol") or "").upper() != upper or _terminal_strategy_order(
            row
        ):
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
        if ownership is None or not ownership.owns(row):
            report.failures.append(
                {
                    "symbol": upper,
                    "action": "VERIFY",
                    "side": "-",
                    "size": "-",
                    "error": f"foreign strategy order {order_id or client_oid} left untouched; new opens are blocked",
                }
            )
            continue
        mutated = True
        try:
            client.cancel_strategy_order(
                order_id=order_id or None,
                client_oid=None if order_id else client_oid,
                **_symbol_scope(client.cancel_strategy_order, upper),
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
    if strict:
        _verify_no_strategy_orders(client, report, {upper})
    return mutated


def _verify_no_strategy_orders(
    client: LiveTradingClient,
    report: ExecutionReport,
    symbols: set[str] | None = None,
) -> None:
    """A cancellation acknowledgement is insufficient for a cutover commit."""
    try:
        rows = client.unfilled_strategy_orders(category=UTA_CATEGORY)
        for row in rows:
            symbol = str(row.get("symbol") or "").upper()
            if _terminal_strategy_order(row) or (
                symbols is not None and symbol not in symbols
            ):
                continue
            report.failures.append(
                {
                    "symbol": symbol or "*",
                    "action": "VERIFY",
                    "side": "-",
                    "size": "-",
                    "error": "active strategy order remains after close or long-only execution",
                }
            )
    except (BitgetAPIError, ValueError, requests.RequestException) as exc:
        report.failures.append(
            {
                "symbol": "*",
                "action": "VERIFY",
                "side": "-",
                "size": "-",
                "error": f"final strategy order readback failed: {_error_text(exc)}",
            }
        )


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
                # A venue snapshot is an observation. Any change warrants
                # refreshing the balance, even inside a rounding interval.
                qty,
                str(row.get("positionId") or ""),
                str(row.get("totalFunding") or ""),
            )
        )
    return tuple(sorted(items))


def _live_margin_delta(
    row: dict[str, Any],
    margin_ratio: float,
    *,
    leverage: float | None = None,
) -> tuple[str, float, float] | None:
    """Get side, starting balance and signed adjustment for one live leg."""

    qty = _signed_position_qty(row)
    if (
        abs(qty) <= 1e-12
        or str(row.get("marginMode") or "").lower() != MARGIN_MODE_ISOLATED
    ):
        return None
    mark = _to_float(row.get("markPrice"))
    entry = _to_float(row.get("avgPrice"))
    balance = _to_float(
        row.get("positionBalance") or row.get("marginSize") or row.get("isolatedMargin")
    )
    if min(mark, entry, balance) <= 0.0:
        return None
    side = "long" if qty > 0.0 else "short"
    target = isolated_target_margin(
        qty=abs(qty),
        mark_price=mark,
        entry_price=entry,
        margin_ratio=margin_ratio,
        side=side,
        current_locked=balance,
        leverage=leverage
        or _to_float(row.get("leverage") or row.get(f"{side}Leverage"))
        or 4.0,
    )
    return side, balance, target - balance


def _release_position(
    rows: list[dict[str, Any]],
    symbol: str,
    side: str,
    ratio: float,
) -> tuple[float, float, float]:
    """Require one isolated position on the intended side for a margin release."""

    matches = [
        row
        for row in rows
        if str(row.get("symbol") or "").upper() == symbol
        and _signed_position_qty(row) * (1 if side == "long" else -1) > 0.0
    ]
    adjustment = _live_margin_delta(matches[0], ratio) if len(matches) == 1 else None
    if adjustment is None or adjustment[0] != side:
        raise ValueError(f"cannot verify {symbol} {side} for pre-open margin release")
    return _signed_position_qty(matches[0]), adjustment[1], adjustment[2]


def _portfolio_margin(
    rows: list[dict[str, Any]],
    *,
    reserve_ratio: float | None = None,
    leverage: float | None = None,
) -> float:
    """Sum posted balances, reserving any outstanding buffer before buying."""

    total = 0.0
    for row in rows:
        if abs(_signed_position_qty(row)) <= 1e-12:
            continue
        symbol = str(row.get("symbol") or "<unknown>")
        balance = _required_float(
            row.get("positionBalance"),
            f"{symbol} positionBalance",
            positive=True,
        )
        if reserve_ratio is not None:
            adjustment = _live_margin_delta(row, reserve_ratio, leverage=leverage)
            if adjustment is None:
                raise ValueError(
                    f"cannot verify isolated margin utilization for {symbol}"
                )
            balance += max(0.0, adjustment[2])
        total += balance
    return total


def _marked_gross(rows: list[dict[str, Any]]) -> float:
    gross = 0.0
    for row in rows:
        qty = abs(_signed_position_qty(row))
        if qty > 1e-12:
            mark = _required_float(
                row.get("markPrice"), "gross exposure markPrice", positive=True
            )
            gross += qty * mark
    return gross


def _read_consistent_positions(
    client: LiveTradingClient,
    check_fn: Callable[[list[dict[str, Any]]], None],
    *,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
    timeout_seconds: float = 2.0,
    poll_seconds: float = 0.25,
) -> list[dict[str, Any]]:
    """Retry a read-only consistency check, never an order or margin mutation."""
    if (
        not isfinite(timeout_seconds)
        or timeout_seconds < 0
        or not isfinite(poll_seconds)
        or poll_seconds <= 0
    ):
        raise ValueError("invalid position polling parameters")
    deadline = clock() + timeout_seconds
    # Bound attempts independently of the clock (including frozen test clocks).
    retries = ceil(timeout_seconds / poll_seconds)
    while True:
        try:
            rows = client.current_positions()
            check_fn(rows)
            return rows
        except (BitgetAPIError, ValueError, requests.RequestException):
            remaining = deadline - clock()
            if retries <= 0 or remaining <= 0:
                raise
            retries -= 1
            sleep(min(poll_seconds, remaining))


def _utc_now(clock: Callable[[], float]) -> datetime:
    """Production deadlines use monotonic time. Injected clocks use UNIX seconds."""
    if clock is time.monotonic:
        return datetime.now(timezone.utc)
    return datetime.fromtimestamp(clock(), timezone.utc)


def _check_planned_positions(
    baseline: Mapping[str, float],
    rows: list[dict[str, Any]],
    fills: list[OrderFill],
    *,
    order: OrderIntent | None = None,
    partial: float = 0.0,
) -> None:
    """Reconcile the plan snapshot plus only the fills made by this process."""

    expected: dict[str, float] = {}
    actual: dict[str, float] = {}
    rounding: dict[str, float] = {}
    for raw_symbol, qty in baseline.items():
        symbol = str(raw_symbol).strip().upper()
        if not symbol or symbol in expected:
            raise ValueError(f"invalid or duplicate planned position {symbol!r}")
        expected[symbol] = _required_float(qty, f"{symbol} planned quantity")
        rounding[symbol] = ulp(expected[symbol])
    for row in rows:
        qty = _signed_position_qty(row)
        if abs(qty) <= 1e-12:
            continue
        symbol = str(row.get("symbol") or "").strip().upper()
        if not symbol or symbol in actual:
            raise ValueError(f"invalid or duplicate venue position {symbol!r}")
        actual[symbol] = qty
    for fill in fills:
        symbol = fill.symbol.upper()
        delta = fill.filled_size if fill.side == "buy" else -fill.filled_size
        expected[symbol] = expected.get(symbol, 0.0) + delta
        rounding[symbol] = rounding.get(symbol, 0.0) + ulp(delta)
    if order is not None and partial > 0.0:
        symbol = order.symbol.upper()
        expected[symbol] = expected.get(symbol, 0.0) + (
            partial if order.side == "buy" else -partial
        )
    for symbol in sorted(actual.keys() | expected.keys()):
        want = expected.get(symbol, 0.0)
        got = actual.get(symbol, 0.0)
        # A large sale can leave a tiny remainder. Include the precision of
        # both operands, since subtraction can lose significant digits.
        if abs(want - got) > max(
            1e-12, 4 * ulp(want), 4 * ulp(got), rounding.get(symbol, 0.0)
        ):
            raise ValueError(
                f"{symbol} position changed since planning "
                f"(expected={want:.12g}, observed={got:.12g})"
            )


def _allocate_margin_adds(
    rows: list[dict[str, Any]],
    adjustments: list[tuple[str, float, str, float]],
    headroom: float,
) -> list[tuple[str, float, str, float]]:
    """Share scarce collateral across minimum buffers before funding the rest."""

    minimums: dict[tuple[str, str], float] = {}
    for row in rows:
        adjustment = _live_margin_delta(row, 0.45)
        if adjustment is not None:
            side, _, delta = adjustment
            minimums[(str(row.get("symbol") or "").upper(), side)] = max(0.0, delta)
    required = [
        min(amount, minimums.get((symbol, side), 0.0))
        for symbol, amount, side, _ in adjustments
    ]
    minimum = sum(required)
    extra = sum(amount for _, amount, _, _ in adjustments) - minimum
    floor_scale = min(1.0, headroom / minimum) if minimum > 0 else 0.0
    extra_scale = min(1.0, max(0.0, headroom - minimum) / extra) if extra > 0 else 0.0
    funded = []
    for (symbol, amount, side, balance), floor in zip(
        adjustments, required, strict=True
    ):
        amount = floor * floor_scale + (amount - floor) * extra_scale
        if amount > 0.01:
            funded.append((symbol, amount, side, balance))
    return funded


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
    submitted_client_oids: list[str] = field(default_factory=list, repr=False)


@dataclass
class _PendingChild:
    order_id: str
    client_oid: str
    qty: float
    leg: str
    progress: _FillProgress = field(default_factory=_FillProgress)
    wire_oid: str = ""


def _cancel_and_verify_order(
    client: LiveTradingClient,
    child: _PendingChild,
    *,
    order: OrderIntent,
    pos_side: str,
    notes: list[str],
    fill_timeout_seconds: float,
    poll_interval_seconds: float,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> tuple[dict[str, Any], str]:
    cancel_err = ""
    try:
        if child.order_id:
            client.cancel_order(category=UTA_CATEGORY, order_id=child.order_id, **_symbol_scope(client.cancel_order, order.symbol))
        else:
            client.cancel_order(category=UTA_CATEGORY, client_oid=child.client_oid, **_symbol_scope(client.cancel_order, order.symbol))
    except Exception as exc:
        if not _is_benign_cancel_race_error(exc):
            cancel_err = _error_text(exc)
    try:
        if not child.order_id:
            detail = client.order_info(client_oid=child.client_oid, **_symbol_scope(client.order_info, order.symbol))
            child.order_id, detail = _confirmed_placement(
                client,
                detail,
                client_oid=child.client_oid,
                order=order,
                pos_side=pos_side,
                requested_qty=child.qty,
                notes=notes,
            )
            if _is_terminal_order_status(str(detail.get("orderStatus") or "")):
                return detail, ""
            child.progress.observe(detail)
        after = wait_for_fill(
            client,
            order_id=child.order_id,
            symbol=order.symbol,
            progress=child.progress,
            timeout_seconds=min(max(fill_timeout_seconds, 1.0), 5.0),
            poll_interval_seconds=min(max(poll_interval_seconds, 0.2), 1.0),
            sleep=sleep,
            clock=clock,
        )
        _check_order_echo(
            after,
            order_id=child.order_id,
            client_oid=child.client_oid,
            symbol=order.symbol,
            side=order.side,
            pos_side=pos_side,
            requested_qty=child.qty,
        )
    except Exception as exc:
        after = {}
        cancel_err = f"{cancel_err}; {_error_text(exc)}".strip("; ")
    final_status = str(after.get("orderStatus") or "")
    if _is_terminal_order_status(final_status):
        return after, ""
    return after, cancel_err or f"non-terminal status={final_status or 'unknown'}"


class _LocalOrderBlocked(ValueError):
    """A sizing or budget check refused a child without sending it to the venue."""


def fetch_single_execution_quote(
    session: requests.Session,
    symbol: str,
    *,
    url: str = BITGET_TICKERS_URL,
    timeout_seconds: float = 5.0,
    clock: Callable[[], float] = time.monotonic,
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
    if not isinstance(payload, dict) or str(payload.get("code", "")) not in {
        "0",
        "00000",
    }:
        return None
    try:
        received_at = _timestamp_ms(payload.get("requestTime"))
    except (TypeError, ValueError, OverflowError):
        return None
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
            try:
                require_fresh_quotes({upper: quote}, [upper], now=_utc_now(clock))
            except QuoteError:
                return None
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

    return spec.minimum_tradeable_qty(price)


def _sell_collar_price(
    spec: ContractSpec,
    bid: float,
    collar: float,
    qty: float,
    *,
    closing: bool,
) -> float:
    """Keep the sell limit marketable and above the minimum amount if possible."""

    limit = spec.round_down_price(bid * (1.0 - collar))
    if closing or spec.is_tradeable(qty, limit):
        return limit
    # The normal collar can fall just below the notional minimum even
    # when an IOC at the best bid would meet it. Never widen the collar.
    return spec.round_down_price(bid)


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


def recover_long_order_action(
    client_oid: str,
    *,
    prefix: str,
    symbol: str,
    side: str,
    max_reprices: int,
    pos_side: str = "long",
) -> str:
    """Recover long intents and the one permitted legacy short unwind by exact client ID."""

    if side not in {"buy", "sell"}:
        raise ValueError("invalid order side")
    tag = client_oid[len(prefix) : len(prefix) + 1]
    if pos_side not in {"long", "short"} or (pos_side == "short" and side != "buy"):
        raise ValueError("invalid long-only cutover position side")
    actions: tuple[str, ...] = (
        ("OPEN", "INCREASE") if side == "buy" else ("REDUCE", "CLOSE")
    )
    # Hedge-mode short unwinds have also been encoded with the wire flag
    # (false), while earlier IDs used the logical reduce-only intent (true).
    intents = [(action, action in {"CLOSE", "REDUCE"}) for action in actions]
    if pos_side == "short":
        intents = [("CLOSE", True), ("CLOSE", False)]
    for action, reduce_only in intents:
        if tag in {"o", "f"}:
            expected = _client_oid(
                prefix,
                purpose="order" if tag == "o" else "fallback",
                symbol=symbol,
                action=action,
                side=side,
                pos_side=pos_side,
                reduce_only=reduce_only,
            )
            if expected == client_oid:
                return action
        if tag not in {"m", "c", "k", "f"}:
            continue
        # IOC and market attempts are numbered separately for capped orders.
        attempts = {
            "m": max_reprices + 1,
            "f": max_reprices + 2 * MAX_ORDER_SLICES + 2,
        }.get(tag, MAX_ORDER_SLICES)
        for attempt in range(attempts):
            expected = _child_client_oid(
                prefix,
                tag_char=tag,
                attempt=attempt,
                symbol=symbol,
                action=action,
                side=side,
                pos_side=pos_side,
                reduce_only=reduce_only,
            )
            if expected == client_oid:
                return action
    raise ValueError("prior execution clientOid conflicts with the reported long order")


def _is_post_only_reject(error: Exception) -> bool:
    # A timeout or duplicate clientOid may mention the order type while the
    # original is still working. Only an explicit maker rejection allows a
    # fresh clientOid. Unclassified codes must be reconciled first.
    if not isinstance(error, BitgetAPIError):
        return False
    text = _error_text(error).lower().replace("_", " ").replace("-", " ")
    if any(
        marker in text
        for marker in ("timeout", "timed out", "request failed", "duplicate")
    ):
        return False
    return any(
        marker in text
        for marker in (
            "immediately match",
            "would match",
            "would execute immediately",
            "would take liquidity",
            "post only order rejected",
            "post only order was rejected",
            "maker only order rejected",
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


def _is_ioc_size_rejection(exc: BitgetAPIError) -> bool:
    """Only a confirmed size rejection proves a hedge close did not execute."""
    text = str(exc).strip()
    if re.match(r"^(?:Bitget \S+ error )?45110\b", text):
        return True
    # The private client also surfaces JSON rejections in HTTP 400 bodies.
    match = re.fullmatch(r"Bitget \S+ HTTP 400: (.+)", text, flags=re.DOTALL)
    if not match:
        return False
    try:
        data = json.loads(match[1])
    except ValueError:
        return False
    return isinstance(data, dict) and str(data.get("code")) == "45110"


def _extract_child_fill_record(
    payload: Mapping[str, Any],
    *,
    order_id: str,
    client_oid: str,
    leg_type: str,
    order: OrderIntent,
    requested_qty: float,
    observed_qty: float = 0.0,
) -> tuple[float, dict[str, Any] | None]:
    status = str(payload.get("orderStatus") or "").lower()
    observed_oid = str(payload.get("clientOid") or "").strip()
    # An acknowledged venue ID and a fully identified terminal fill are
    # independent evidence. Retain both client IDs for audit and stop trading.
    disputed = (
        status == _FILLED
        and bool(order_id and observed_oid and client_oid)
        and observed_oid != client_oid
        and str(payload.get("orderId") or "").strip() == order_id
        and str(payload.get("posSide") or "").lower() == order.pos_side.lower()
        and all(payload.get(key) not in (None, "") for key in ("symbol", "side", "qty"))
    )
    filled = _checked_filled_qty(
        payload,
        order_id=order_id,
        client_oid=observed_oid if disputed else client_oid,
        symbol=order.symbol,
        side=order.side,
        pos_side=order.pos_side,
        requested_qty=requested_qty,
        observed_qty=observed_qty,
    )
    if status == _FILLED and abs(filled - requested_qty) > 1e-12:
        raise ValueError("order cumExecQty conflicts with child order size and status")
    unvalued = native_order_fees(payload)
    try:
        fee, fee_coin = _execution_fee(payload)
    except ValueError:
        if not unvalued and order.action != "EMERGENCY_CLOSE":
            raise
        fee, fee_coin = 0.0, ""
    if filled <= 1e-12:
        return 0.0, None
    avg_price = _to_float(payload.get("avgPrice"))
    if avg_price <= 0 and order.action != "EMERGENCY_CLOSE":
        raise ValueError("order avgPrice must be positive")
    if payload.get("cumExecValue") not in (None, ""):
        notional = _required_float(
            payload.get("cumExecValue"), "order cumExecValue", positive=True
        )
    else:
        notional = filled * avg_price
    return filled, {
        "order_id": order_id,
        "client_oid": client_oid,
        **({"observed_client_oid": observed_oid} if disputed else {}),
        "leg_type": leg_type,
        "qty": filled,
        "avg_price": avg_price,
        "notional": notional,
        "fee": fee,
        "fee_coin": fee_coin,
        **({"unvalued_fees": unvalued} if unvalued else {}),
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

    raw_remaining = max(
        0.0, float(Decimal(str(order.size)) - Decimal(str(filled_so_far)))
    )
    remaining_qty = (
        spec.round_down_qty(raw_remaining)
        if spec is not None and raw_remaining > 1e-12
        else raw_remaining
    )
    if remaining_qty <= 1e-12:
        return 0.0, float(filled_so_far), ""
    if (
        filled_so_far <= 1e-12
        or order.action in {"CLOSE", "EMERGENCY_CLOSE"}
        or spec is None
    ):
        return remaining_qty, float(order.size), ""
    if (
        not isfinite(ref_price)
        or ref_price <= 0.0
        or spec.is_tradeable(remaining_qty, ref_price)
    ):
        return remaining_qty, float(order.size), ""

    min_qty = _minimum_tradeable_qty(spec, ref_price)
    if min_qty is not None and _minimum_trade_would_improve(
        filled_so_far, float(order.size), min_qty
    ):
        if (
            order.max_size is not None
            and filled_so_far + min_qty > order.max_size + 1e-12
        ):
            notes.append(f"{symbol}: 最小补单将超过组合风险上限，保留尾差")
            return 0.0, float(filled_so_far), "maker_sub_min_risk_cap"
        sweep_qty = min_qty
        if order.reduce_only and initial_leg_qty > 0.0:
            max_reducible = spec.round_down_qty(
                max(0.0, initial_leg_qty - filled_so_far)
            )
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
        return (
            sweep_qty,
            float(filled_so_far) + sweep_qty,
            "maker_sub_min_min_lot_swept",
        )

    notes.append(
        f"{symbol}: 已成交 {filled_so_far:.8g}/{order.size:.8g}，"
        f"剩余微尘 {remaining_qty:.8g} 低于半手最小单阈值，无需补单"
    )
    return 0.0, float(filled_so_far), "maker_sub_min_dust_skipped"


def _executable_quote(
    quote: Any,
    symbol: str,
    *,
    clock: Callable[[], float],
    max_age_seconds: float,
) -> bool:
    if not isinstance(quote, ExecutionQuote) or quote.symbol.upper() != symbol.upper():
        return False
    if not (
        0 < _to_float(quote.bid_price) <= _to_float(quote.ask_price) < float("inf")
        and 0 < _to_float(quote.bid_size) < float("inf")
        and 0 < _to_float(quote.ask_size) < float("inf")
    ):
        return False
    now = _utc_now(clock)
    try:
        require_fresh_quotes(
            {symbol: quote}, [symbol], max_age_seconds=max_age_seconds, now=now
        )
    except (QuoteError, TypeError, ValueError):
        return False
    return True


def _require_open_quote(
    quote: Any,
    symbol: str,
    fetcher: Callable[[str], Any | None] | None,
    *,
    clock: Callable[[], float],
    max_age_seconds: float,
) -> ExecutionQuote:
    if isinstance(quote, ExecutionQuote) and _executable_quote(
        quote, symbol, clock=clock, max_age_seconds=max_age_seconds
    ):
        return quote
    if fetcher:
        try:
            quote = fetcher(symbol)
        except Exception as exc:
            raise ValueError(
                f"{symbol}: no fresh quote for an opening order: {exc}"
            ) from exc
    if not isinstance(quote, ExecutionQuote) or not _executable_quote(
        quote,
        symbol,
        clock=clock,
        max_age_seconds=max_age_seconds,
    ):
        raise ValueError(f"{symbol}: no fresh quote for an opening order")
    return quote


SubmissionRecorder = Callable[[dict[str, Any]], None]


def _pending_identity(logical: str, wire: str) -> dict[str, str]:
    return {"pending_oid": logical, "logical_oid": logical, "wire_oid": wire}


def _submission_intent(
    client: LiveTradingClient, order: OrderIntent, body: Mapping[str, Any], position_side: str
) -> dict[str, Any]:
    logical = str(body["client_oid"])
    return {
        "symbol": order.symbol.upper(), "asset": order.asset, "order_kind": "order",
        "action": order.action, "side": order.side, "position_side": position_side,
        "reduce_only": order.reduce_only, "qty": body["qty"],
        "expected_stop": order.stop_loss, "logical_oid": logical,
        "wire_oid": _wire_oid(client, logical), "time_in_force": body.get("time_in_force"),
    }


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
    max_quote_age_seconds: float = 120.0,
    initial_leg_qty: float = 0.0,
    max_qty: float | None = None,
    fill_timeout_seconds: float = 20.0,
    poll_interval_seconds: float = 1.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    prefix: str = "atlas20",
    before_submit: SubmissionRecorder | None = None,
    used_client_ids: set[tuple[str, str]] | None = None,
    kill_switch: Callable[[], bool] | None = None,
    check_open: Callable[[float, float, Any | None], None] | None = None,
) -> SmartOrderOutcome:
    """Execute one OrderIntent via Smart Maker-First (post_only -> IOC -> market)."""

    outcome = SmartOrderOutcome(isolated_ok=isolated_ok)
    if max_qty is not None and not order.reduce_only:
        if not isfinite(max_qty) or max_qty < 0.0:
            raise ValueError("max_qty must be finite and non-negative")
        limit = max_qty if order.max_size is None else min(max_qty, order.max_size)
        if order.size > limit + 1e-12:
            raise ValueError("opening order exceeds max_qty")
        order = replace(order, max_size=limit)
    symbol = order.symbol
    order_pos_side = str(pos_side).lower()
    active_margin_mode = margin_mode
    stopped = _latched_kill_switch(kill_switch)
    collared_open = not order.reduce_only and (ioc_collar_bps or 0.0) > 0
    current_quote = initial_quote
    pending: _PendingChild | None = None
    slice_spec = spec
    closing = order.action in {"CLOSE", "EMERGENCY_CLOSE"}
    stop_confirmed = True

    def _next_qty(remaining: float, price: float, *, limit: bool = False) -> float:
        if slice_spec is None:
            return remaining
        try:
            qty = slice_spec.order_slices(remaining, price, closing=closing)[0]
            cap = getattr(slice_spec, "max_limit_notional_usd", None) if limit else None
            if cap is not None and qty * price > cap:
                qty = slice_spec.round_down_qty(float(cap) / price)
                if qty <= 0 or not slice_spec.is_tradeable(qty, price):
                    raise ValueError("limit notional cap below minimum order")
            return qty
        except ValueError as exc:
            raise _LocalOrderBlocked(str(exc)) from exc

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

        nonlocal active_margin_mode, pending
        if slice_spec is not None and slice_spec.child_qty_cap is not None:
            if qty > slice_spec.child_qty_cap:
                raise ValueError(f"{symbol}: child exceeds venue quantity limit")
        body: dict[str, Any] = {
            "symbol": symbol,
            "qty": qty,
            "side": order.side,
            "order_type": order_type,
            "pos_side": order_pos_side if hedging else None,
            "reduce_only": order.reduce_only and (not hedging or getattr(client, "venue", "bitget") != "bitget"),
            "client_oid": client_oid,
        }
        if active_margin_mode:
            body["margin_mode"] = active_margin_mode
        if order.stop_loss is not None and not order.reduce_only:
            body.update(
                stop_loss=order.stop_loss,
                sl_trigger_by=MARK_PRICE_TRIGGER,
                sl_order_type="market",
            )
        if order_type == "limit" and price is not None:
            body["price"] = price
        if time_in_force is not None:
            body["time_in_force"] = time_in_force

        if stopped():
            raise ValueError("kill switch active before child order")
        if (
            order.reduce_only
            and slice_spec is not None
            and slice_spec.child_qty_cap is not None
            and order.size > slice_spec.child_qty_cap
        ):

            def check_reduction(rows: list[dict[str, Any]]) -> None:
                sign = 1 if order_pos_side == "long" else -1
                observed = [
                    row
                    for row in rows
                    if str(row.get("symbol") or "").upper() == symbol.upper()
                    and _signed_position_qty(row) * sign > 0
                ]
                _check_planned_positions(
                    {symbol: sign * initial_leg_qty},
                    observed,
                    [],
                    order=order,
                    partial=float(filled_total),
                )
                if not observed or qty > abs(_signed_position_qty(observed[0])) + 1e-12:
                    raise ValueError(
                        f"{symbol}: reduction exceeds remaining {order_pos_side} position"
                    )

            _read_consistent_positions(
                client,
                check_reduction,
                sleep=sleep,
                clock=clock,
                timeout_seconds=2.0 if filled_total else 0.0,
            )
            if stopped():
                raise ValueError("kill switch active before child order")
        if check_open is not None and not order.reduce_only:
            try:
                check_open(qty, float(filled_total), current_quote)
            except ValueError as exc:
                raise _LocalOrderBlocked(str(exc)) from exc
            if stopped():
                raise ValueError("kill switch active before child order")

        def submit_child() -> dict[str, Any]:
            nonlocal current_quote, pending
            if collared_open and not _usable_quote(current_quote):
                current_quote = _require_open_quote(
                    current_quote,
                    symbol,
                    quote_fetcher,
                    clock=clock,
                    max_age_seconds=max_quote_age_seconds,
                )
                if time_in_force == "post_only":
                    raise _LocalOrderBlocked(
                        f"{symbol}: maker quote expired during preflight"
                    )
                if time_in_force == "ioc" and spec is not None:
                    collar = float(ioc_collar_bps or 0) / 10_000
                    body["price"] = (
                        spec.round_up_price(current_quote.ask_price * (1 + collar))
                        if order.side == "buy"
                        else _sell_collar_price(
                            spec, current_quote.bid_price, collar, qty, closing=False
                        )
                    )
                    if body["price"] <= 0:
                        raise _LocalOrderBlocked(
                            f"{symbol}: opening IOC collar is not executable"
                        )
                if check_open:
                    check_open(qty, float(filled_total), current_quote)
                if stopped() or not _usable_quote(current_quote):
                    raise _LocalOrderBlocked(
                        f"{symbol}: opening order blocked after quote refresh"
                    )
            # A transport timeout can hide a successful placement. Take cleanup
            # responsibility before the wire call, including the client-ID lookup.
            logical_id = str(body["client_oid"])
            leg = {"ioc": "ioc_collar", "post_only": "post_only"}.get(
                time_in_force or "", "market"
            )
            if before_submit:
                intent = _submission_intent(client, order, body, order_pos_side)
                before_submit(intent)
                wire = intent["wire_oid"]
            else:
                from atlas20.derivatives.venues_private import wire_client_oid

                venue_name = getattr(client, "venue", "bitget")
                wire = wire_client_oid(venue_name, logical_id) if isinstance(venue_name, str) else logical_id
            pending = _PendingChild("", logical_id, qty, leg, wire_oid=wire)
            outcome.submitted_client_oids.append(logical_id)
            return client.place_order(**body)

        try:
            placed = submit_child()
            return placed, str(body["client_oid"]), False
        except (BitgetAPIError, requests.RequestException) as exc:
            if "margin_mode" in body and is_isolated_unsupported(exc):
                pending = None  # explicit venue rejection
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
                    if stopped():
                        raise ValueError("kill switch active before fallback order")
                    placed = submit_child()
                    return placed, str(body["client_oid"]), False
                except (BitgetAPIError, requests.RequestException) as retry_exc:
                    recovered = _lookup_order_by_client_oid(
                        client, str(body["client_oid"]), symbol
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
                    if recovered:
                        raise ValueError(
                            f"{symbol}: conflicting recovered child identity"
                        ) from retry_exc
                    if allow_post_only_reject and _is_post_only_reject(retry_exc):
                        return None, str(body["client_oid"]), True
                    raise retry_exc

            recovered = _lookup_order_by_client_oid(client, str(body["client_oid"]), symbol)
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
            if recovered:
                raise ValueError(
                    f"{symbol}: conflicting recovered child identity"
                ) from exc
            if allow_post_only_reject and _is_post_only_reject(exc):
                return None, str(body["client_oid"]), True
            raise

    def _resolve_child(placed: dict[str, Any], child: _PendingChild) -> str:
        # Only trust a venue ID that belongs to our submission. If validation
        # fails before that binding, cleanup can still use our own client ID.
        if _recovered_order_matches(
            placed, symbol=symbol, side=order.side, pos_side=order_pos_side
        ) and (not placed.get("clientOid") or placed["clientOid"] == child.client_oid):
            child.order_id = str(placed.get("orderId") or "").strip()
        oid, confirmed = _confirmed_placement(
            client,
            placed,
            client_oid=child.client_oid,
            order=order,
            pos_side=order_pos_side,
            requested_qty=child.qty,
            notes=outcome.notes,
        )
        if oid in submitted_ids:
            child.order_id = ""
            raise ValueError(f"{symbol}: venue reused orderId {oid} for another child")
        child.order_id = oid
        submitted_ids.add(oid)
        child.progress.observe(placed)
        child.progress.observe(confirmed)
        return oid

    unresolved_child: dict[str, str] = {}

    def _cancel_and_confirm_terminal(
        child: _PendingChild,
    ) -> tuple[dict[str, Any], str]:
        return _cancel_and_verify_order(
            client,
            child,
            order=order,
            pos_side=order_pos_side,
            notes=outcome.notes,
            fill_timeout_seconds=fill_timeout_seconds,
            poll_interval_seconds=poll_interval_seconds,
            sleep=sleep,
            clock=clock,
        )

    submitted_ids: set[str] = set()
    filled_children: list[dict[str, Any]] = []
    filled_total = Decimal(0)

    def _record_child(child: dict[str, Any] | None) -> None:
        nonlocal filled_total
        if child is not None:
            filled_children.append(child)
            if spec and spec.price_multiplier > 0:
                child["price_tick"] = spec.price_multiplier
            if child.get("observed_client_oid"):
                outcome.halt_all_orders = True
                outcome.failures.append(
                    {
                        "symbol": symbol,
                        "action": "VERIFY",
                        "side": order.side,
                        "size": str(child["qty"]),
                        "error": f"{child['order_id']}: order detail has a different clientOid",
                    }
                )
            if child["avg_price"] <= 0 or not child.get("fee_coin"):
                issue = (
                    "invalid avgPrice"
                    if child["avg_price"] <= 0
                    else f"unvalued fee {child.get('unvalued_fees', {})}"
                )
                outcome.failures.append(
                    {
                        "symbol": symbol,
                        "action": "VERIFY",
                        "side": order.side,
                        "size": str(child["qty"]),
                        "error": f"{child['order_id']}: {issue}",
                    }
                )
            # Subtract exact decimal lots before putting the remainder back
            # on the grid. Binary subtraction can lose a lot on large books.
            filled_total += Decimal(str(child["qty"]))

    last_order_id = ""
    last_client_oid = ""
    last_status = ""
    expected_final_qty = float(order.size)
    dust_reason = ""
    minimum_qty = 0.0

    def _usable_quote(quote: Any | None) -> bool:
        if not collared_open and not isinstance(quote, ExecutionQuote):
            return quote is not None
        return _executable_quote(
            quote, symbol, clock=clock, max_age_seconds=max_quote_age_seconds
        )

    def _refresh_quote() -> Any | None:
        nonlocal current_quote
        if quote_fetcher is not None:
            try:
                current_quote = quote_fetcher(symbol)
            except Exception:
                current_quote = None
        if not _usable_quote(current_quote):
            current_quote = None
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
    if not _usable_quote(current_quote):
        _refresh_quote()
    bid_px, ask_px, initial_mid, spread_bps = _quote_prices(current_quote)
    maker_eligible = (
        maker_config.mode == "maker_first"
        and order.stop_loss is None
        and order.action != "EMERGENCY_CLOSE"
        and spec is not None
        and initial_mid > 0.0
        and spread_bps <= float(maker_config.max_spread_bps)
        and (
            order.action == "CLOSE" or spec.is_tradeable(float(order.size), initial_mid)
        )
    )

    maker_attempts = 0
    reprices = 0
    chase_deadline = clock() + max(0.0, float(maker_config.chase_seconds))
    slice_seconds = max(0.2, float(maker_config.poll_seconds))
    inner_poll = min(max(0.2, float(maker_config.order_poll_seconds)), slice_seconds)

    try:
        while (
            maker_eligible
            and (closing or not outcome.failures)
            and clock() < chase_deadline
        ):
            raw_rem = max(0.0, float(Decimal(str(order.size)) - filled_total))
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
            if not spec.is_tradeable(rem_qty, cur_mid) and (hedging or not closing):
                break
            passive_price = compute_passive_maker_price(
                order.side, bid_px, ask_px, spec
            )
            if passive_price <= 0.0:
                break
            try:
                rem_qty = _next_qty(rem_qty, passive_price, limit=True)
            except _LocalOrderBlocked:
                # A split just under the minimum at the passive bid may
                # still be feasible at the ask. Recheck the entire remainder
                # in the sweep below before sending any child.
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
            if (symbol.upper(), maker_coid) in (used_client_ids or ()):
                if maker_attempts >= MAX_ORDER_SLICES:
                    raise ValueError("maker client id namespace exhausted")
                continue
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
            if post_only_rejected:
                pending = None
                last_status = _CANCELLED
                if (
                    reprices >= int(maker_config.max_reprices)
                    or clock() >= chase_deadline
                ):
                    break
                reprices += 1
                _refresh_quote()
                sleep(min(0.2, max(0.0, chase_deadline - clock())))
                continue

            if pending is None or placed is None:
                raise ValueError("missing maker order acknowledgement")
            child_id = _resolve_child(placed, pending)
            progress = pending.progress
            last_order_id = child_id
            resting_price = passive_price
            slice_deadline = min(chase_deadline, clock() + slice_seconds)

            # Poll inside slice; preserve FIFO queue across slices when BBO is unchanged.
            exit_outer_chase = False
            while True:
                info = client.order_info(order_id=child_id, **_symbol_scope(client.order_info, symbol))
                status = str(info.get("orderStatus") or "")
                last_status = status or last_status
                if _is_terminal_order_status(status):
                    child_qty, child_rec = _extract_child_fill_record(
                        hydrate_execution_fee(client, info, symbol=symbol, order_id=child_id),
                        order_id=child_id,
                        client_oid=final_coid,
                        leg_type="post_only",
                        order=order,
                        requested_qty=rem_qty,
                        observed_qty=progress.qty,
                    )
                    pending = None
                    _record_child(child_rec)
                    if float(filled_total) + 1e-12 >= float(order.size):
                        exit_outer_chase = True
                        break
                    # A filled slice may leave more to work. Stay inside the
                    # original repricing and time budget for the whole order.
                    if (
                        reprices >= int(maker_config.max_reprices)
                        or clock() >= chase_deadline
                    ):
                        exit_outer_chase = True
                        break
                    reprices += 1
                    _refresh_quote()
                    if status.lower() != _FILLED:
                        sleep(min(0.2, max(0.0, chase_deadline - clock())))
                    break

                progress.observe(info)
                if info.get("fee_pending"):
                    # The adapter has execution evidence but cannot yet value the
                    # fill. Stop resting immediately and reconcile after cancel.
                    raise ValueError(
                        f"incomplete execution fees for cumExecQty={progress.qty}"
                    )
                now_val = clock()
                if not stopped() and now_val < slice_deadline:
                    sleep(min(inner_poll, max(0.0, slice_deadline - now_val)))
                    continue

                # Slice boundary reached while resting order is still open.
                if not stopped():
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
                    not stopped()
                    and clock() < chase_deadline
                    and adv_now < float(maker_config.adverse_drift_bps)
                    and desired_px > 0.0
                    and abs(desired_px - resting_price) <= 1e-12
                ):
                    # Preserve FIFO queue priority when BBO passive price is unchanged!
                    slice_deadline = min(chase_deadline, clock() + slice_seconds)
                    sleep(min(inner_poll, max(0.0, slice_deadline - clock())))
                    continue

                # Cancel unfilled remainder and verify terminal state before any new order!
                term_info, cancel_err = _cancel_and_confirm_terminal(pending)
                cancelled_child = pending
                pending = None
                if cancel_err:
                    outcome.halt_all_orders = True
                    outcome.failures.append(
                        {
                            "symbol": symbol,
                            "action": order.action,
                            "side": order.side,
                            "size": f"{order.size:.12g}",
                            **_pending_identity(cancelled_child.client_oid, cancelled_child.wire_oid),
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
                    hydrate_execution_fee(client, term_info, symbol=symbol, order_id=child_id),
                    order_id=child_id,
                    client_oid=final_coid,
                    leg_type="post_only",
                    order=order,
                    requested_qty=rem_qty,
                    observed_qty=progress.qty,
                )
                _record_child(child_rec)
                if stopped():
                    raise ValueError("kill switch active during post_only order")
                if float(filled_total) + 1e-12 >= float(order.size):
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

        # -- Phase 2: IOC collar, then market for a missed or partial IOC. --
        # Slice the remaining parent, never just the unfilled part of the last
        # child. A new order is permitted only after proving the prior terminal.
        attempts = {"c": 0, "k": 0}
        try_ioc = ioc_collar_bps is not None and ioc_collar_bps > 0.0
        while not outcome.halt_all_orders and (closing or not outcome.failures):
            filled_so_far = float(filled_total)
            if filled_so_far + 1e-12 >= float(order.size):
                break
            if maker_attempts or any(attempts.values()):
                _refresh_quote()
            bid_px, ask_px, sweep_mid, _ = _quote_prices(current_quote)
            if (
                sweep_mid <= 0.0
                and not order.reduce_only
                and (
                    collared_open
                    or quote_fetcher is not None
                    or initial_quote is not None
                )
            ):
                raise ValueError("no fresh quote for an opening order")
            ref_price = (ask_px if order.side == "buy" else bid_px) or float(
                order.price
            )
            remaining, expected_final_qty, dust_reason = _size_remainder_for_sweep(
                symbol=symbol,
                order=order,
                filled_so_far=filled_so_far,
                initial_leg_qty=initial_leg_qty,
                spec=spec,
                ref_price=ref_price,
                notes=outcome.notes,
            )
            if dust_reason and spec:
                minimum_qty = spec.minimum_tradeable_qty(ref_price) or 0.0
            if remaining <= 1e-12:
                break
            sweep_qty = _next_qty(remaining, ref_price, limit=try_ioc)
            final_close = closing and sweep_qty == remaining
            collar_px = 0.0
            if try_ioc and sweep_mid > 0.0 and spec is not None:
                collar = float(ioc_collar_bps or 0.0) / 10_000.0
                collar_px = (
                    spec.round_up_price(ask_px * (1.0 + collar))
                    if order.side == "buy"
                    else _sell_collar_price(
                        spec,
                        bid_px,
                        collar,
                        sweep_qty,
                        closing=final_close,
                    )
                )
            if collar_px > 0 and getattr(spec, "max_limit_notional_usd", None) is not None:
                sweep_qty = min(sweep_qty, _next_qty(remaining, collar_px, limit=True))
                final_close = closing and sweep_qty == remaining
            if (
                final_close
                and hedging
                and spec
                and not spec.is_tradeable(sweep_qty, ref_price)
            ):
                collar_px = 0.0
            is_ioc = collar_px > 0.0
            if collared_open and try_ioc and not is_ioc:
                raise ValueError(f"{symbol}: opening IOC collar is not executable")
            tag = "c" if is_ioc else "k"
            label = "IOC collar" if is_ioc else "market fallback"
            if attempts[tag] >= MAX_ORDER_SLICES:
                raise ValueError(f"{symbol}: too many {label} children")
            coid = _child_client_oid(
                prefix,
                tag_char=tag,
                attempt=attempts[tag],
                symbol=symbol,
                action=order.action,
                side=order.side,
                pos_side=order_pos_side,
                reduce_only=order.reduce_only,
            )
            attempts[tag] += 1
            try:
                placed, last_client_oid, _ = _place_with_recovery(
                    qty=sweep_qty,
                    order_type="limit" if is_ioc else "market",
                    price=collar_px if is_ioc else None,
                    time_in_force="ioc" if is_ioc else None,
                    client_oid=coid,
                    fallback_attempt=maker_attempts + sum(attempts.values()),
                )
            except BitgetAPIError as exc:
                # A placement rejection has no child fill. Never replace a timeout,
                # ambiguous request, or an accepted order with uncertain finality.
                if not (is_ioc and closing and hedging and _is_ioc_size_rejection(exc)):
                    raise
                outcome.notes.append(
                    f"{symbol}: zero-fill IOC close rejected, using market ({exc})"
                )
                pending = None  # explicit IOC quantity rejection
                try_ioc = False
                continue
            if pending is None or placed is None:
                raise ValueError("missing sweep order acknowledgement")
            last_order_id = _resolve_child(placed, pending)
            progress = pending.progress
            info = wait_for_fill(
                client,
                order_id=last_order_id,
                    symbol=symbol,
                progress=progress,
                kill_switch=stopped,
                timeout_seconds=fill_timeout_seconds,
                poll_interval_seconds=poll_interval_seconds,
                sleep=sleep,
                clock=clock,
            )
            if not _is_terminal_order_status(str(info.get("orderStatus") or "")):
                info, cancel_err = _cancel_and_confirm_terminal(pending)
                if cancel_err:
                    unresolved_child = _pending_identity(pending.client_oid, pending.wire_oid)
                    pending = None
                    raise ValueError(
                        f"{label} child remained non-terminal ({cancel_err})"
                    )
            last_status = str(info.get("orderStatus") or _CANCELLED)
            child_qty, child_rec = _extract_child_fill_record(
                hydrate_execution_fee(client, info, symbol=symbol, order_id=last_order_id),
                order_id=last_order_id,
                client_oid=last_client_oid,
                leg_type="ioc_collar" if is_ioc else "market",
                order=order,
                requested_qty=sweep_qty,
                observed_qty=progress.qty,
            )
            pending = None
            _record_child(child_rec)
            if (
                child_qty > 0
                and order.stop_loss is not None
                and not _short_stop_confirmed(order.stop_loss, info)
            ):
                stop_confirmed = False
                raise ValueError("short stop loss was not confirmed by the venue")
            if child_qty + 1e-12 < sweep_qty:
                if not is_ioc:
                    # The market order is terminal. Preserve all receipts and
                    # leave the unfilled quantity for reconciliation.
                    break
                # Only the legacy Bitget route explicitly sweeps a confirmed
                # IOC miss. A missing quote never authorizes a market entry.
                if collared_open:
                    if getattr(client, "venue", "bitget") != "bitget":
                        break
                    outcome.notes.append(
                        f"{symbol}: confirmed partial or missed Bitget IOC, rechecking the quote before the legacy market sweep"
                    )
                try_ioc = False
            elif sweep_qty == remaining:
                break
    except BaseException as exc:
        # The acknowledgement is the boundary of our responsibility. Polling,
        # fee enrichment, repricing, clocks and callbacks can all fail here.
        failure_index = len(outcome.failures)
        if pending is not None:
            outcome.halt_all_orders = True
            terminal, cleanup_error = _cancel_and_confirm_terminal(pending)
            if not cleanup_error:
                try:
                    if any(
                        rec["order_id"] == pending.order_id for rec in filled_children
                    ):
                        raise ValueError(f"duplicate child orderId {pending.order_id}")
                    _, recovered_child = _extract_child_fill_record(
                        terminal,
                        order_id=pending.order_id,
                        client_oid=pending.client_oid,
                        leg_type=pending.leg,
                        order=order,
                        requested_qty=pending.qty,
                        observed_qty=pending.progress.qty,
                    )
                    _record_child(recovered_child)
                    if recovered_child and order.stop_loss is not None:
                        stop_confirmed = _short_stop_confirmed(
                            order.stop_loss, terminal
                        )
                except Exception as accounting_error:
                    cleanup_error = f"terminal fill could not be reconciled: {_error_text(accounting_error)}"
            else:
                cleanup_error = f"child could not be proven terminal: {cleanup_error}"
            if cleanup_error:
                unresolved_child = _pending_identity(pending.client_oid, pending.wire_oid)
                outcome.failures.append(
                    {
                        "symbol": symbol,
                        "action": "VERIFY",
                        "side": order.side,
                        "size": str(pending.qty),
                        **unresolved_child,
                        "error": f"{pending.client_oid}: {cleanup_error}",
                    }
                )
        if not isinstance(exc, Exception):
            raise
        if not isinstance(exc, _LocalOrderBlocked):
            outcome.halt_all_orders = True
        outcome.failures.insert(
            failure_index,
            {
                "symbol": symbol,
                "action": order.action,
                "side": order.side,
                "size": f"{order.size:.12g}",
                "error": _error_text(exc),
                **unresolved_child,
            },
        )
        if is_isolated_unsupported(exc):
            outcome.notes.append(f"{symbol}: {exc}")

    # -- Aggregate Conservation Parent OrderFill ---------------------------
    total_qty = float(filled_total)
    if total_qty > 1e-12:
        total_notional = fsum(float(c["notional"]) for c in filled_children)
        weighted_avg_price = (
            fsum(float(c["qty"]) * float(c["avg_price"]) for c in filled_children)
            / total_qty
        )
        total_fee = fsum(float(c["fee"]) for c in filled_children)
        maker_qty = fsum(
            float(c["qty"])
            for c in filled_children
            if str(c.get("leg_type")) == "post_only"
        )
        taker_qty = fsum(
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
        tol = max(1e-12, 4 * ulp(expected_final_qty))
        complete = (
            not outcome.failures
            and not outcome.halt_all_orders
            and abs(total_qty - expected_final_qty) <= tol
        )
        adjustment: dict[str, Any] = {}
        if complete and dust_reason:
            sign = -1 if order.reduce_only else 1
            adjustment = {
                "symbol": symbol.upper(),
                "action": order.action,
                "initial_size": initial_leg_qty,
                "frozen_size": initial_leg_qty + sign * order.size,
                "settled_size": initial_leg_qty + sign * total_qty,
                "dust_reason": dust_reason,
                "minimum_qty": minimum_qty,
                "child_fills": [dict(c) for c in filled_children],
                "max_qty": initial_leg_qty
                if order.reduce_only
                else (
                    order.max_size
                    if order.max_size is not None
                    else order.size + minimum_qty / 2
                ),
            }
            try:
                settled_dust_quantity(adjustment, frozen_size=adjustment["frozen_size"])
            except ValueError as exc:
                adjustment = {}
                complete = False
                outcome.failures.append(
                    {
                        "symbol": symbol,
                        "action": "VERIFY",
                        "side": order.side,
                        "size": str(total_qty),
                        "error": str(exc),
                    }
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
                        f"{maker_config.mode} order incomplete "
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
            stop_loss=order.stop_loss if stop_confirmed else None,
            requested_stop_loss=order.stop_loss,
            stop_trigger_by=MARK_PRICE_TRIGGER
            if order.stop_loss is not None and stop_confirmed
            else "",
            stop_order_type="market"
            if order.stop_loss is not None and stop_confirmed
            else "",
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
            dust_adjustment=adjustment,
            execution_mode=maker_config.mode,
            maker_filled_qty=maker_qty,
            taker_filled_qty=taker_qty,
            child_order_ids=child_ids,
            child_client_oids=child_coids,
            child_fills=tuple(dict(c) for c in filled_children),
            unvalued_fees={
                coin: fsum(
                    c.get("unvalued_fees", {}).get(coin, 0.0) for c in filled_children
                )
                for coin in {
                    key for c in filled_children for key in c.get("unvalued_fees", {})
                }
            },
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
            execution_mode=maker_config.mode,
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


def _record_assets_after(report: ExecutionReport, assets_after: dict[str, Any]) -> None:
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


def _record_position_modes(report: ExecutionReport) -> set[str]:
    position_modes = {
        str(row.get("marginMode") or "").strip().lower() or "<missing>"
        for row in report.positions_after
        if abs(_signed_position_qty(row)) > 1e-12
    }
    if len(position_modes) == 1:
        report.margin_mode = next(iter(position_modes))
    elif position_modes:
        report.margin_mode = "mixed:" + ",".join(sorted(position_modes))
    return position_modes


def execute_plan(
    client: LiveTradingClient,
    plan: ExecutionPlan,
    *,
    signal_date: str,
    pos_side: str = "long",
    leverage: float = 2.0,
    margin_mode: str = MARGIN_MODE_ISOLATED,
    require_isolated: bool = False,
    long_only: bool = False,
    equity_floor: float = 0.0,
    max_margin_utilization: float | None = None,
    max_gross_multiple: float | None = None,
    planned_position_quantities: Mapping[str, float] | None = None,
    known_protected_short_symbols: set[str] | None = None,
    known_protected_short_stops: dict[str, float] | None = None,
    known_strategy_ids: set[tuple[str, str]] | None = None,
    known_strategy_client_ids: set[tuple[str, str]] | None = None,
    known_stop_parent_links: set[tuple[str, str]] | None = None,
    known_order_ids: set[tuple[str, str]] | None = None,
    known_order_client_ids: set[tuple[str, str]] | None = None,
    bitget_cutover: bool = False,
    before_submit: SubmissionRecorder | None = None,
    pending_short_stops: Mapping[str, float] | None = None,
    symbol_assets: Mapping[str, str] | None = None,
    short_stop_loss_pct: float | None = None,
    contract_specs_by_symbol: Mapping[str, ContractSpec] | None = None,
    quotes_by_symbol: Mapping[str, Any] | None = None,
    marketable_limit_collar_bps: float | None = None,
    max_quote_age_seconds: float = 120.0,
    maker_config: MakerExecutionConfig | None = None,
    quote_fetcher: Callable[[str], Any | None] | None = None,
    hold_mode: str | None = None,
    fill_timeout_seconds: float = 20.0,
    poll_interval_seconds: float = 1.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    client_oid_prefix: str | None = None,
    kill_switch: Callable[[], bool] | None = None,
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
    if not isfinite(equity_floor) or equity_floor < 0.0:
        raise ValueError("equity_floor must be finite and non-negative")
    if max_margin_utilization is not None and not 0 < max_margin_utilization <= 1:
        raise ValueError("max_margin_utilization must be in (0, 1]")
    if max_gross_multiple is not None and (
        not isfinite(max_gross_multiple) or max_gross_multiple <= 0.0
    ):
        raise ValueError("max_gross_multiple must be finite and positive")
    if short_stop_loss_pct is not None and not 0.0 < short_stop_loss_pct < 1.0:
        raise ValueError("short_stop_loss_pct must be in (0, 1) when set")
    if marketable_limit_collar_bps is not None and (
        not isfinite(float(marketable_limit_collar_bps))
        or float(marketable_limit_collar_bps) < 0.0
    ):
        raise ValueError("marketable_limit_collar_bps must be finite and non-negative")

    report = ExecutionReport(signal_date=signal_date)
    submitted: dict[tuple[str, str], dict[str, Any]] = {}

    def record_submission(intent: dict[str, Any]) -> None:
        if before_submit is not None:
            before_submit(intent)
        if intent["action"] == "EMERGENCY_CLOSE":
            stop_emergency_attempted.add(intent["symbol"])
        for alias in ("logical_oid", "wire_oid"):
            submitted[(intent["symbol"], intent[alias])] = intent
        if intent.get("expected_stop"):
            ownership.client_ids.update((intent["symbol"], intent[k]) for k in ("logical_oid", "wire_oid"))
            if legacy_tpsl:
                ownership.legacy_attached.add(intent["symbol"])
    stopped = _latched_kill_switch(kill_switch)

    def _stop_requested() -> bool:
        if not stopped():
            return False
        if not any("kill switch" in failure["error"] for failure in report.failures):
            report.failures.append(
                {
                    "symbol": "*",
                    "action": "VERIFY",
                    "side": "-",
                    "size": "-",
                    "error": "kill switch active, further planned orders stopped",
                }
            )
        return True

    _stop_requested()  # Latch before the read-only snapshot used by the daily journal.
    assets = client.account_assets()
    report.equity_before = _account_equity(assets)

    mode = hold_mode if hold_mode is not None else client.hold_mode()
    if str(mode).lower() not in {"hedge_mode", "one_way_mode"}:
        raise ValueError(f"invalid hold mode: {mode!r}")
    hedging = str(mode).lower() == "hedge_mode"

    # In hedge mode a mislabeled reduce_only flag is not sent to Bitget. Check
    # the actual side and position side before changing any venue settings.
    checked_orders: list[OrderIntent] = []
    for order in plan.orders:
        leg = (order.pos_side or pos_side).lower()
        reducing = order.action in {"CLOSE", "REDUCE", "EMERGENCY_CLOSE"}
        expected_side = "buy" if (leg == "long") != reducing else "sell"
        issue = ""
        if (
            leg not in {"long", "short"}
            or order.side != expected_side
            or order.reduce_only != reducing
            or (not reducing and order.action not in {"OPEN", "INCREASE"})
            or not isfinite(order.size)
            or order.size <= 0
        ):
            issue = "invalid order direction, action or size"
        elif long_only and not reducing and leg == "short":
            issue = "long-only profile forbids short opens and increases"
        elif long_only and order.stop_loss is not None:
            issue = "long-only profile forbids attached stops"
        if issue:
            report.failures.append(
                {
                    "symbol": order.symbol,
                    "action": order.action,
                    "side": order.side,
                    "size": f"{order.size:.12g}",
                    "error": issue,
                }
            )
        else:
            checked_orders.append(order)
    if report.failures:
        plan = replace(
            plan,
            orders=[order for order in checked_orders if order.reduce_only],
            margin_intents=[],
        )

    initial_positions = [dict(row) for row in client.current_positions()]
    if _stop_requested():
        report.positions_after = initial_positions
        _record_assets_after(report, assets)
        _record_position_modes(report)
        return report
    initial_short_qty = {
        str(row.get("symbol") or "").upper(): abs(_signed_position_qty(row))
        for row in initial_positions
        if _signed_position_qty(row) < 0.0
    }
    has_open_orders = any(not order.reduce_only for order in plan.orders)
    prefix = client_oid_prefix or f"atlas20{int(time.time() * 1000):x}"
    ownership = _StrategyOwnership(
        set(known_strategy_ids or ()), set(known_strategy_client_ids or ())
    )
    legacy_tpsl = getattr(client, "venue", "bitget") == "bitget"
    # The transport-free simulator and legacy snapshots do not model liquidation.
    # A real venue must supply a liquidation bound for every protected leg.
    if legacy_tpsl:
        ownership.require_liquidation = isinstance(client, BitgetPrivateClient)
    else:
        from atlas20.derivatives.venues_private import DryRunVenueTradingClient

        ownership.require_liquidation = not isinstance(client, DryRunVenueTradingClient)
    if legacy_tpsl:
        ownership.bitget_cutover = bitget_cutover and long_only
        ownership.legacy_exits = {
            order.symbol.upper(): order.size for order in plan.orders
            if order.action == "CLOSE" and order.reduce_only and order.side == "buy"
            and order.pos_side == "short" and abs(
                initial_short_qty.get(order.symbol.upper(), 0.0) - order.size
            ) <= _stop_qty_tolerance(order.size)
        }
        ownership.legacy_attached.update(
            initial_short_qty.keys()
            & (
                set(known_protected_short_symbols or ())
                | set(known_protected_short_stops or {})
            )
        )
        ownership.legacy_attached.update(
            order.symbol.upper()
            for order in plan.orders
            if order.pos_side == "short"
            and order.symbol.upper() in initial_short_qty
            and (short_stop_loss_pct is not None or order.stop_loss is not None)
        )
    pending_shorts = set(pending_short_stops or {}) & initial_short_qty.keys()
    if legacy_tpsl:
        ownership.legacy_attached.update(pending_shorts)
    ownership.hedging = hedging
    ownership.parent_links.update(known_stop_parent_links or ())
    ownership.capture(client, pending_shorts)
    strategy_preflight_ok, preflight_strategy_rows = _preflight_strategy_orders(
        client,
        positions=initial_positions,
        report=report,
        required_for_opens=has_open_orders,
        ownership=ownership,
    )
    # A successful empty read is negative evidence, even if a later read times out.
    unsafe_shorts: dict[str, str] = {}
    if preflight_strategy_rows is not None:
        for position in initial_positions:
            if _signed_position_qty(position) >= 0:
                continue
            sym = str(position["symbol"]).upper()
            expected = _short_stop_from_position(
                position, short_stop_loss_pct=short_stop_loss_pct,
                contract_specs_by_symbol=contract_specs_by_symbol,
            ) or (pending_short_stops or {}).get(sym) or (known_protected_short_stops or {}).get(sym)
            coverage_issue = short_stop_symbol_issue(
                position, preflight_strategy_rows, expected_stop=expected,
                ownership=ownership, spec=(contract_specs_by_symbol or {}).get(sym), legacy=legacy_tpsl,
            )
            # The transport-free legacy Bitget simulator models a same-leg increase
            # and its attached stop as one operation. Bound executions always verify
            # the old leg before the first child, including Bitget UTA.
            legacy_attached_increase = (
                not hasattr(client, "venue") and not hasattr(client, "session")
                and not isinstance(client, BitgetPrivateClient)
                and before_submit is None and known_order_ids is None and known_strategy_ids is None
                and not known_protected_short_stops and not known_protected_short_symbols
                and not pending_shorts and not preflight_strategy_rows and not position.get("liquidationPrice")
                and has_open_orders and all(o.reduce_only or (
                    o.action == "INCREASE" and o.symbol.upper() == sym and o.pos_side == "short" and o.stop_loss
                ) for o in plan.orders)
            )
            if legacy_attached_increase:
                continue
            if coverage_issue:
                unsafe_shorts[sym] = coverage_issue
        if unsafe_shorts:
            strategy_preflight_ok = False
    known_clients = set(known_order_client_ids or ())
    for order in plan.orders:
        for purpose in ("order", "fallback"):
            logical = _client_oid(prefix, purpose=purpose, symbol=order.symbol,
                                  action=order.action, side=order.side,
                                  pos_side=order.pos_side or pos_side, reduce_only=order.reduce_only)
            known_clients.update((order.symbol.upper(), ident)
                                 for ident in (logical, _wire_oid(client, logical)))
    # The original, transport-free Bitget simulator stores its own local
    # receipts instead of a state file. Never derive these from an exchange
    # query or import this compatibility path into a bound execution.
    local_legacy = (
        before_submit is None and known_order_ids is None and known_order_client_ids is None
        and client_oid_prefix is not None and 3 < len(prefix) < 23
        and not hasattr(client, "venue") and not hasattr(client, "session")
    )
    local_receipts: set[tuple[str, str, str]] = set()
    if local_legacy:
        planned = {o.symbol.upper(): f"{prefix}{i:02d}" for i, o in enumerate(plan.orders)}
        for receipt in getattr(client, "pending_orders", ()):
            if not isinstance(receipt, Mapping):
                continue
            symbol = str(receipt.get("symbol") or "").upper()
            oid = str(receipt.get("orderId") or "")
            cid = str(receipt.get("clientOid") or "")
            if not (symbol and oid and receipt.get("orderStatus") == "live" and receipt.get("cumExecQty") == "0"):
                continue
            if symbol in planned:
                if cid != planned[symbol]:
                    continue
            elif not (prefix.startswith("a20") and cid.startswith("a20")
                      and len(cid) == len(prefix) + 2 and cid[-2:].isdigit()):
                continue
            local_receipts.add((symbol, oid, cid))
    preflight_ok, preflight_mutated = _preflight_unfilled_orders(
        client, report=report, order_ids=known_order_ids, client_ids=known_clients,
        local_receipts=local_receipts,
    )
    venue_mutated = bool(preflight_mutated)
    below_equity_floor = (
        report.equity_before <= 0.0 or report.equity_before < equity_floor
    )
    if below_equity_floor and has_open_orders:
        report.failures.append(
            {
                "symbol": "*",
                "action": "VERIFY",
                "side": "-",
                "size": "-",
                "error": (
                    f"account equity {report.equity_before:.2f} USDT is non-positive "
                    f"or below the {equity_floor:.2f} USDT floor; "
                    "new opens are blocked and only risk-reducing orders may proceed"
                ),
            }
        )
    blocked_all_opens = not strategy_preflight_ok or below_equity_floor
    if pending_shorts:
        # Resolve a crashed entry's protection before doing any further opens.
        blocked_all_opens = True
        report.margin_notes.append("recovering pending short protection before new exposure")
    position_mismatch = False
    if has_open_orders and planned_position_quantities is not None:
        try:
            _check_planned_positions(planned_position_quantities, initial_positions, [])
        except ValueError as exc:
            blocked_all_opens = True
            position_mismatch = True
            report.failures.append(
                {
                    "symbol": "*",
                    "action": "VERIFY",
                    "side": "-",
                    "size": "-",
                    "error": _error_text(exc),
                }
            )
    if require_isolated:
        initial_invalid_modes = _invalid_margin_modes(initial_positions)
        reduction_only = bool(plan.orders) and not has_open_orders and not legacy_tpsl
        if initial_invalid_modes and not (reduction_only and set(initial_invalid_modes) <= {"cross", "crossed"}):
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
                        "error": capability_error
                        + "; only risk-reducing orders are allowed",
                    }
                )
            else:
                report.margin_notes.append(
                    capability_error + "; risk-reducing close remains allowed"
                )

    isolated_ok = margin_mode == MARGIN_MODE_ISOLATED
    leverage_done: set[tuple[str, str]] = set()
    blocked_open_keys: set[tuple[str, str]] = set()
    blocked_open_assets: set[str] = set()
    blocked_all_opens_by_failure = False
    stop_emergency_attempted: set[str] = set()
    emergency_closed_confirmed: set[str] = set()
    short_stops_placed_symbols: set[str] = set()
    released_legs: set[tuple[str, str]] = set()
    pre_open_margin_released = False
    halt_all_orders = not preflight_ok
    fills_before_recovery: int | None = None

    def _verify_filled_positions(
        rows: list[dict[str, Any]],
        order: OrderIntent | None = None,
        partial: float = 0.0,
    ) -> None:
        # A stale snapshot after one leg filled cannot be used to spend that
        # leg's collateral again on a different leg or a further child order.
        added: dict[tuple[str, str], float] = {}
        # History recovery can rediscover trades already present in the
        # preflight snapshot. Only this process's fills are incremental.
        for fill in report.fills[:fills_before_recovery]:
            if fill.action in {"OPEN", "INCREASE"} and fill.filled_size > 0.0:
                key = (fill.symbol.upper(), fill.position_side)
                added[key] = added.get(key, 0.0) + fill.filled_size
        if order is not None and partial > 0.0:
            key = (order.symbol.upper(), order.pos_side)
            added[key] = added.get(key, 0.0) + partial
        for (symbol, side), quantity in added.items():
            sign = 1 if side == "long" else -1
            original, visible = (
                sum(
                    max(0.0, _signed_position_qty(row) * sign)
                    for row in snapshot
                    if str(row.get("symbol") or "").upper() == symbol
                )
                for snapshot in (initial_positions, rows)
            )
            if visible + 1e-12 < original + quantity:
                raise ValueError(
                    f"cannot verify margin utilization after {symbol} fill"
                )

    verify_open = any(
        value is not None
        for value in (
            planned_position_quantities,
            max_gross_multiple,
            max_margin_utilization,
        )
    )

    def _check_open(
        order: OrderIntent,
        qty: float,
        partial: float,
        quote: Any | None,
    ) -> None:
        _read_consistent_positions(
            client,
            lambda rows: _check_open_snapshot(rows, order, qty, partial, quote),
            sleep=sleep,
            clock=clock,
            timeout_seconds=2.0 if partial or report.fills or venue_mutated else 0.0,
        )

    def _check_open_snapshot(
        rows: list[dict[str, Any]],
        order: OrderIntent,
        qty: float,
        partial: float,
        quote: Any | None,
    ) -> None:
        current_assets = client.account_assets()
        if planned_position_quantities is not None:
            _check_planned_positions(
                planned_position_quantities,
                rows,
                report.fills,
                order=order,
                partial=partial,
            )
        equity = _account_equity(current_assets)
        _verify_filled_positions(rows, order, partial)
        sign = 1 if order.pos_side == "long" else -1
        price = _to_float(getattr(quote, "last_price", None)) or order.price
        mark = _to_float(getattr(quote, "mark_price", None)) or order.price
        for row in rows:
            if str(row.get("symbol") or "").upper() != order.symbol.upper():
                continue
            if _signed_position_qty(row) * sign > 0:
                mark = _required_float(row.get("markPrice"), "markPrice", positive=True)
        ask = _to_float(getattr(quote, "ask_price", None)) if sign > 0 else 0.0
        reserve = opening_reserve(
            price=price,
            mark=mark,
            side=sign,
            fee_rate=plan.taker_fee_rate,
            ask=ask or None,
            bid=_to_float(getattr(quote, "bid_price", None)) or None,
            spec=(contract_specs_by_symbol or {}).get(order.symbol.upper()),
            ioc_collar_bps=marketable_limit_collar_bps or 0.0,
        )
        equity -= qty * reserve.debit
        if max_gross_multiple is not None:
            gross = _marked_gross(rows) + qty * mark
            if equity <= 0.0 or gross > (max_gross_multiple + 1e-9) * equity:
                raise ValueError(
                    f"projected gross exposure exceeds {max_gross_multiple:g}x "
                    f"(gross={gross:.8g}, equity={equity:.8g})"
                )
        margin = _portfolio_margin(
            rows, reserve_ratio=plan.target_margin_ratio, leverage=leverage
        )
        margin += isolated_target_margin(
            qty=qty,
            mark_price=mark,
            entry_price=reserve.entry,
            margin_ratio=plan.target_margin_ratio,
            side=sign,
        )
        if max_margin_utilization is not None and (
            equity <= 0.0 or margin > (max_margin_utilization + 1e-9) * equity
        ):
            raise ValueError(
                f"projected isolated margin utilization exceeds {max_margin_utilization:.1%} "
                f"(margin={margin:.8g}, equity={equity:.8g})"
            )
        # Equity includes uPnL, which is unavailable for isolated transfers.
        available = _available_usdt(current_assets)
        required = margin - _portfolio_margin(rows) + qty * reserve.fee
        if required > available + 1e-9:
            raise ValueError(
                f"insufficient available USDT for isolated buffers and fees "
                f"(required={required:.8g}, remaining={available:.8g})"
            )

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
            if (qty_val > 0.0) != (want_side == "long"):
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
            # set-margin takes a non-idempotent delta. A lagging response with
            # the old balance cannot prove the first request was never applied.
            if before_balance is not None and before_balance > 0.0:
                expected_balance = (
                    before_balance + amount
                    if operation == "add"
                    else max(0.0, before_balance - amount)
                )
                balance_tol = min(0.01, abs(amount) * 0.01)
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
            report.margin_notes.append(
                f"{symbol}: 保证金{operation} {amount:.2f} USDT 失败（{exc}）"
            )
            report.failures.append(
                {
                    "symbol": symbol,
                    "action": "MARGIN",
                    "side": side,
                    "size": f"{amount:.12g}",
                    "error": (
                        f"isolated margin {operation} failed: {_error_text(exc)}"
                    ),
                }
            )
            return False
        except ValueError as exc:
            report.margin_notes.append(f"{symbol}: 保证金调整参数错误（{exc}）")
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

    def _release_before_open() -> bool:
        rows: list[dict[str, Any]] | None = None
        for intent in plan.margin_intents:
            if intent.operation != "remove":
                continue
            if _stop_requested():
                return False
            symbol, side = intent.symbol.upper(), intent.pos_side
            amount = intent.amount
            try:

                def check_release(snapshot: list[dict[str, Any]]) -> None:
                    if planned_position_quantities is not None:
                        _check_planned_positions(
                            planned_position_quantities, snapshot, report.fills
                        )
                    _release_position(snapshot, symbol, side, plan.target_margin_ratio)

                rows = _read_consistent_positions(
                    client,
                    check_release,
                    sleep=sleep,
                    clock=clock,
                    timeout_seconds=2.0 if venue_mutated or report.fills else 0.0,
                )
                if (symbol, side) in released_legs:
                    raise ValueError("duplicate pre-open margin release")
                before = _release_position(rows, symbol, side, plan.target_margin_ratio)
                qty, balance, delta = before
                amount = _margin_release_amount(client, min(amount, -delta))
                if amount <= 0.01:
                    continue
                if not _apply_margin(
                    symbol, amount, side, "remove", before_balance=balance
                ):
                    return False

                # The API accepts eight decimal places. A sub-cent discrepancy
                # may still consume the entire remaining portfolio allowance.
                def check_removed(snapshot: list[dict[str, Any]]) -> None:
                    check_release(snapshot)
                    live_qty, observed, shortfall = _release_position(
                        snapshot, symbol, side, plan.target_margin_ratio
                    )
                    tolerance = max(1e-8, 4 * ulp(balance))
                    if (
                        live_qty != qty
                        or abs(observed - (balance - amount)) > tolerance
                    ):
                        raise ValueError("pre-open margin release was not confirmed")
                    if shortfall > tolerance:
                        raise ValueError(
                            "pre-open margin release left an insufficient isolated buffer"
                        )

                _read_consistent_positions(
                    client, check_removed, sleep=sleep, clock=clock
                )
                released_legs.add((symbol, side))
            except (BitgetAPIError, ValueError, requests.RequestException) as exc:
                report.failures.append(
                    {
                        "symbol": symbol,
                        "action": "MARGIN",
                        "side": side,
                        "size": f"{amount:.12g}",
                        "error": _error_text(exc),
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

    if require_isolated and not halt_all_orders:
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
                preflight_settings = _leverage_settings(client)
            except (BitgetAPIError, ValueError, requests.RequestException):
                preflight_settings = None

        pending_leverage_readbacks: list[tuple[str, str]] = []
        leverage_errors: dict[tuple[str, str], str] = {}
        for symbol, side in unique_leverage_keys:
            if _stop_requested():
                break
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
                post_leverage_settings = _leverage_settings(client)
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

    closed_shorts: set[str] = set()

    def capture_submitted_stops() -> None:
        symbols = {sym for (sym, _), intent in submitted.items() if intent.get("expected_stop")}
        ownership.capture(client, symbols | pending_shorts)

    def _after_close(symbol: str, side: str) -> None:
        nonlocal venue_mutated, blocked_all_opens, blocked_all_opens_by_failure
        upper = symbol.upper()
        strict = long_only or side == "short"
        before = len(report.failures)
        if strict:

            def check_flat(rows: list[dict[str, Any]]) -> None:
                if any(
                    str(row.get("symbol") or "").upper() == upper
                    and _signed_position_qty(row) * (1 if side == "long" else -1)
                    > 1e-12
                    for row in rows
                ):
                    raise ValueError(f"{upper}: {side} position still open after close")

            try:
                _read_consistent_positions(client, check_flat, sleep=sleep, clock=clock)
            except (BitgetAPIError, ValueError, requests.RequestException) as exc:
                report.failures.append(
                    {
                        "symbol": upper,
                        "action": "VERIFY",
                        "side": side,
                        "size": "-",
                        "error": _error_text(exc),
                    }
                )
                blocked_all_opens = blocked_all_opens_by_failure = True
                return  # Never cancel protection on a position that may still be open.
            if side == "short":
                closed_shorts.add(upper)
        if (
            strict
            or preflight_strategy_rows is None
            or upper in short_stops_placed_symbols
            or any(
                str(row.get("symbol") or "").upper() == upper
                and not _terminal_strategy_order(row)
                for row in preflight_strategy_rows
            )
        ):
            capture_submitted_stops()
            if _cancel_symbol_strategy_orders(
                client,
                report,
                symbol=upper,
                strict=strict,
                note_label="平仓后",
                ownership=ownership,
            ):
                venue_mutated = True
        if len(report.failures) > before:
            blocked_all_opens = blocked_all_opens_by_failure = True

    def _emergency_close(
        symbol: str, asset: str, price: float, expected: float
    ) -> None:
        """Route both a missing attached stop and a later coverage gap through the same market slices."""
        nonlocal venue_mutated
        symbol = symbol.upper()
        if symbol in stop_emergency_attempted:
            return
        venue_mutated = True
        try:

            def check_size(rows: list[dict[str, Any]]) -> None:
                qty = sum(
                    max(0.0, -_signed_position_qty(r))
                    for r in rows
                    if str(r.get("symbol") or "").upper() == symbol
                )
                if abs(qty - expected) > max(1e-12, 4 * ulp(expected)):
                    raise ValueError(
                        f"{symbol}: emergency position readback differs from filled quantity"
                    )

            try:
                rows = _read_consistent_positions(
                    client, check_size, sleep=sleep, clock=clock
                )
            except ValueError:
                # A stop may already have reduced the leg. Only unwind what is still visible.
                rows = client.current_positions()
            qty = sum(
                max(0.0, -_signed_position_qty(r))
                for r in rows
                if str(r.get("symbol") or "").upper() == symbol
            )
            if qty > 0:
                mode = _live_position_margin_mode(rows, symbol=symbol, pos_side="short")
                if not mode:
                    raise ValueError(
                        "cannot prove the live short leg margin mode for emergency close"
                    )
                intent = OrderIntent(
                    asset,
                    symbol,
                    "EMERGENCY_CLOSE",
                    "buy",
                    qty,
                    price,
                    qty * price,
                    True,
                    "unprotected short",
                    pos_side="short",
                )
                outcome = execute_smart_maker_or_ioc(
                    client,
                    intent,
                    pos_side="short",
                    hedging=hedging,
                    margin_mode=mode,
                    require_isolated=require_isolated,
                    isolated_ok=isolated_ok,
                    spec=(contract_specs_by_symbol or {}).get(symbol),
                    initial_quote=None,
                    quote_fetcher=None,
                    maker_config=MakerExecutionConfig(mode="market"),
                    ioc_collar_bps=None,
                    initial_leg_qty=qty,
                    fill_timeout_seconds=fill_timeout_seconds,
                    poll_interval_seconds=poll_interval_seconds,
                    sleep=sleep,
                    clock=clock,
                    prefix=prefix,
                    before_submit=record_submission,
                )
                report.submitted_client_oids.extend(outcome.submitted_client_oids)
                report.margin_notes.extend(outcome.notes)
                report.failures.extend(outcome.failures)
                if outcome.fill is not None:
                    report.fills.append(outcome.fill)
                    report.traded = True
                if outcome.fill is None or outcome.fill.filled_size + 1e-12 < qty:
                    return
            _after_close(symbol, "short")
            if symbol in closed_shorts:
                emergency_closed_confirmed.add(symbol)
        except (BitgetAPIError, ValueError, requests.RequestException) as exc:
            report.failures.append(
                {
                    "symbol": symbol,
                    "action": "EMERGENCY_CLOSE",
                    "side": "buy",
                    "size": f"{expected:.12g}",
                    "error": f"emergency close failed: {_error_text(exc)}",
                }
            )

    if has_open_orders and unsafe_shorts:
        for position in initial_positions:
            sym = str(position.get("symbol") or "").upper()
            if sym not in unsafe_shorts or _signed_position_qty(position) >= 0 or _stop_requested():
                continue
            if any(o.symbol.upper() == sym and o.action == "CLOSE" and o.pos_side == "short"
                   and o.size >= initial_short_qty[sym] for o in plan.orders):
                continue
            report.failures.append({
                "symbol": sym, "action": "VERIFY", "side": "short", "size": str(initial_short_qty[sym]),
                "error": f"existing short has no live venue stop: {unsafe_shorts[sym]}; new opens are blocked",
            })
            _emergency_close(sym, _asset_for_symbol(sym, symbol_assets),
                             _to_float(position.get("markPrice") or position.get("avgPrice")), initial_short_qty[sym])
        # Do not submit a planned buyback on top of an emergency order.
        plan = replace(plan, orders=[o for o in plan.orders if not (
            o.symbol.upper() in stop_emergency_attempted and o.reduce_only and o.side == "buy"
        )])

    for order in plan.orders:
        if _stop_requested():
            break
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
            if not _release_before_open():
                blocked_all_opens = True
                blocked_all_opens_by_failure = True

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
            if unsafe_shorts:
                reason = "open blocked because existing short protection was not verified"
            elif position_mismatch:
                reason = "open blocked because a position changed since planning"
            elif blocked_all_opens_by_failure:
                reason = "open blocked because a prior reduction/close failed"
            else:
                reason = "open blocked because the account is not fully isolated"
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
        contract = (contract_specs_by_symbol or {}).get(symbol.upper())
        if (
            contract is not None
            and contract.close_only
            and order.action not in {"CLOSE", "EMERGENCY_CLOSE"}
        ):
            report.failures.append(
                {
                    "symbol": symbol,
                    "action": order.action,
                    "error": "RWA contract is CLOSE only",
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

        needs_slices = (
            contract is not None
            and ((contract.child_qty_cap is not None and order.size > contract.child_qty_cap)
                 or getattr(contract, "max_limit_notional_usd", None) is not None)
        )
        use_children = needs_slices or (
            order.stop_loss is None
            and maker_config is not None
            and maker_config.mode == "maker_first"
        )
        collared_open = (
            not order.reduce_only and (marketable_limit_collar_bps or 0.0) > 0
        )
        if not use_children:
            quote = (quotes_by_symbol or {}).get(symbol.upper())
            try:
                if collared_open:
                    quote = _require_open_quote(
                        quote,
                        symbol,
                        quote_fetcher,
                        clock=clock,
                        max_age_seconds=max_quote_age_seconds,
                    )
                if long_only and order_pos_side == "long" and contract is not None:
                    book_side = "ask_price" if order.side == "buy" else "bid_price"
                    executable_price = (
                        _to_float(getattr(quote, book_side, None)) or order.price
                    )
                    contract.order_slices(
                        order.size, executable_price, closing=order.action == "CLOSE"
                    )
                if not order.reduce_only and verify_open:
                    _check_open(order, order.size, 0.0, quote)
            except (BitgetAPIError, ValueError, requests.RequestException) as exc:
                report.failures.append(
                    {
                        "symbol": symbol,
                        "action": order.action,
                        "side": order.side,
                        "size": f"{order.size:.12g}",
                        "error": _error_text(exc),
                    }
                )
                blocked_all_opens = True
                blocked_all_opens_by_failure = True
                continue

        if use_children:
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
                spec=contract,
                initial_quote=(quotes_by_symbol or {}).get(symbol.upper()),
                quote_fetcher=quote_fetcher,
                maker_config=maker_config
                or MakerExecutionConfig(
                    mode="ioc_collar" if marketable_limit_collar_bps else "market",
                ),
                ioc_collar_bps=marketable_limit_collar_bps,
                max_quote_age_seconds=max_quote_age_seconds,
                initial_leg_qty=initial_leg_qty,
                fill_timeout_seconds=fill_timeout_seconds,
                poll_interval_seconds=poll_interval_seconds,
                sleep=sleep,
                clock=clock,
                prefix=prefix,
                    before_submit=record_submission, used_client_ids=known_clients,
                kill_switch=stopped,
                check_open=(
                    (
                        lambda qty, partial, quote: _check_open(
                            order, qty, partial, quote
                        )
                    )
                    if verify_open
                    else None
                ),
            )
            isolated_ok = outcome.isolated_ok
            report.submitted_client_oids.extend(outcome.submitted_client_oids)
            report.margin_notes.extend(outcome.notes)
            if outcome.fill is not None:
                report.fills.append(outcome.fill)
                if legacy_tpsl and order.stop_loss and outcome.fill.filled_size > 0:
                    ownership.legacy_attached.add(symbol.upper())
                if order.stop_loss and outcome.fill.filled_size > 0:
                    for oid in outcome.fill.child_client_oids:
                        ownership.client_ids.update((symbol.upper(), value)
                                                    for value in (oid, _wire_oid(client, oid)))
                report.traded = True
            if outcome.halt_all_orders:
                halt_all_orders = True
            if (
                order.stop_loss
                and outcome.fill
                and outcome.fill.filled_size
                and not outcome.fill.short_stop_confirmed
            ):
                _emergency_close(
                    symbol,
                    order.asset,
                    order.price,
                    initial_leg_qty + outcome.fill.filled_size,
                )
            if outcome.failures:
                blocked_all_opens = True
                blocked_all_opens_by_failure = True
                if order.action == "CLOSE":
                    blocked_open_assets.add(order.asset)
                report.failures.extend(outcome.failures)
            if (
                outcome.fill is not None
                and order.action == "CLOSE"
                and outcome.fill.filled_size + 1e-12 >= order.size
            ):
                _after_close(symbol, order_pos_side)
            continue

        body: dict[str, Any] = {
            "symbol": symbol,
            "qty": order.size,
            "side": order.side,
            "order_type": "market",
            "pos_side": order_pos_side if hedging else None,
            "reduce_only": order.reduce_only and (not hedging or getattr(client, "venue", "bitget") != "bitget"),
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
                        _sell_collar_price(
                            spec,
                            bid_price,
                            collar,
                            order.size,
                            closing=order.action != "REDUCE"
                            or order_pos_side != "long",
                        )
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
            if isolated_ok:
                body["margin_mode"] = MARGIN_MODE_ISOLATED
        if order.stop_loss is not None and not order.reduce_only:
            body["stop_loss"] = order.stop_loss
            body["sl_trigger_by"] = MARK_PRICE_TRIGGER
            body["sl_order_type"] = "market"
            short_stops_placed_symbols.add(symbol.upper())

        submission_identity: dict[str, str] = {}

        def submit_order() -> dict[str, Any]:
            nonlocal quote, submission_identity
            if collared_open:
                if body.get("time_in_force") != "ioc" or contract is None:
                    raise _LocalOrderBlocked(
                        f"{symbol}: opening IOC collar is not executable"
                    )
                if not _executable_quote(
                    quote, symbol, clock=clock, max_age_seconds=max_quote_age_seconds
                ):
                    quote = _require_open_quote(
                        quote,
                        symbol,
                        quote_fetcher,
                        clock=clock,
                        max_age_seconds=max_quote_age_seconds,
                    )
                    collar = float(marketable_limit_collar_bps or 0.0) / 10_000
                    price = (
                        contract.round_up_price(quote.ask_price * (1 + collar))
                        if order.side == "buy"
                        else _sell_collar_price(
                            contract, quote.bid_price, collar, order.size, closing=True
                        )
                    )
                    if (
                        price <= 0
                        or order.stop_loss is not None
                        and price >= order.stop_loss
                    ):
                        raise _LocalOrderBlocked(
                            f"{symbol}: refreshed IOC collar is not executable"
                        )
                    body["price"] = price
                    if verify_open:
                        _check_open(order, order.size, 0.0, quote)
                    if _stop_requested() or not _executable_quote(
                        quote,
                        symbol,
                        clock=clock,
                        max_age_seconds=max_quote_age_seconds,
                    ):
                        raise _LocalOrderBlocked(
                            f"{symbol}: opening order blocked after quote refresh"
                        )
            intent = _submission_intent(client, order, body, order_pos_side)
            record_submission(intent)
            submission_identity = _pending_identity(intent["logical_oid"], intent["wire_oid"])
            report.submitted_client_oids.append(str(body["client_oid"]))
            return client.place_order(**body)

        venue_mutated = True
        try:
            try:
                if _stop_requested():
                    break
                placed = submit_order()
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
                        if _stop_requested():
                            break
                        placed = submit_order()
                    except (BitgetAPIError, requests.RequestException) as retry_exc:
                        recovered = _lookup_order_by_client_oid(
                            client, str(body["client_oid"]), symbol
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
                        client, str(body["client_oid"]), symbol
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
            try:
                order_id, confirmed = _confirmed_placement(
                    client,
                    placed,
                    client_oid=str(body["client_oid"]),
                    order=order,
                    pos_side=order_pos_side,
                    requested_qty=order.size,
                    notes=report.margin_notes,
                )
            except BaseException as confirmation_error:
                # The venue ID is not yet trusted. Cancel only our submitted identity.
                halt_all_orders = True
                child = _PendingChild(
                    "", str(body["client_oid"]), order.size, str(body["order_type"])
                )
                _, cleanup_error = _cancel_and_verify_order(
                    client,
                    child,
                    order=order,
                    pos_side=order_pos_side,
                    notes=report.margin_notes,
                    fill_timeout_seconds=fill_timeout_seconds,
                    poll_interval_seconds=poll_interval_seconds,
                    sleep=sleep,
                    clock=clock,
                )
                if not isinstance(confirmation_error, Exception):
                    raise
                issue = _error_text(confirmation_error)
                if cleanup_error:
                    issue += f"; order could not be proven terminal: {cleanup_error}"
                raise ValueError(issue) from confirmation_error
        except (BitgetAPIError, ValueError, requests.RequestException) as exc:
            # A failed order leaves the account different from the plan.  Do
            # not let a later OPEN/INCREASE compound that residual state in the
            # same run.
            blocked_all_opens = True
            blocked_all_opens_by_failure = True
            if long_only:
                halt_all_orders = True
            if isinstance(exc, ValueError) and not isinstance(exc, _LocalOrderBlocked):
                report.traded = True
            if order.action == "CLOSE":
                blocked_open_assets.add(order.asset)
            report.failures.append(
                {
                    "symbol": symbol,
                    "action": order.action,
                    "side": order.side,
                    "size": f"{order.size:.12g}",
                    "error": _error_text(exc),
                    **(submission_identity if not is_isolated_unsupported(exc) else {}),
                }
            )
            if is_isolated_unsupported(exc):
                report.margin_notes.append(f"{symbol}: {exc}")
            continue

        progress = _FillProgress()
        try:
            progress.observe(placed)
            progress.observe(confirmed)
            payload = wait_for_fill(
                client,
                order_id=order_id,
                symbol=symbol,
                progress=progress,
                kill_switch=stopped,
                timeout_seconds=fill_timeout_seconds,
                poll_interval_seconds=poll_interval_seconds,
                sleep=sleep,
                clock=clock,
            )
        except Exception as exc:
            # A failed fee/status read is not evidence of a terminal order.
            # Use the same cancel and independent readback as a timeout.
            payload = {}
            halt_all_orders = True
            report.failures.append(
                {
                    "symbol": symbol,
                    "action": order.action,
                    "side": order.side,
                    "size": str(order.size),
                    "error": f"{order_id}: {_error_text(exc)}",
                }
            )
        initial_status = str(payload.get("orderStatus") or "")
        if not _is_terminal_order_status(initial_status):
            cancel_error = ""
            try:
                client.cancel_order(category=UTA_CATEGORY, order_id=order_id, **_symbol_scope(client.cancel_order, symbol))
            except Exception as exc:
                cancel_error = _error_text(exc)
            try:
                payload = wait_for_fill(
                    client,
                    order_id=order_id,
                    symbol=symbol,
                    progress=progress,
                    timeout_seconds=min(max(fill_timeout_seconds, 0.0), 5.0),
                    poll_interval_seconds=poll_interval_seconds,
                    sleep=sleep,
                    clock=clock,
                )
            except Exception as exc:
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
                        **submission_identity,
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
                report.margin_notes.append(f"{symbol}: 市价单超时未终态，已撤单并核对")
        try:
            filled = _checked_filled_qty(
                payload,
                order_id=order_id,
                client_oid=str(body["client_oid"]),
                symbol=symbol,
                side=order.side,
                pos_side=order_pos_side,
                requested_qty=order.size,
                observed_qty=progress.qty,
            )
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
        payload = hydrate_execution_fee(client, payload, symbol=symbol, order_id=order_id)
        fee, fee_coin, unvalued, fee_issue = _reconcile_fill_fee(payload)
        if fee_issue:
            halt_all_orders = True
            blocked_all_opens = True
            blocked_all_opens_by_failure = True
            if order.action == "CLOSE":
                blocked_open_assets.add(order.asset)
            report.failures.append(
                {
                    "symbol": symbol,
                    "action": "VERIFY",
                    "side": order.side,
                    "size": f"{order.size:.12g}",
                    "error": f"venue fee could not be reconciled: {fee_issue}",
                }
            )
            # Leave the order recoverable by ID until a complete receipt
            # arrives. Recording a zero fee would suppress that recovery.
            if long_only and not unvalued:
                report.traded = True
                continue
        attached_stop = _to_float(payload.get("stopLoss"))
        status = str(payload.get("orderStatus") or "")
        if order.stop_loss is not None and filled > 0.0:
            if legacy_tpsl:
                ownership.legacy_attached.add(symbol.upper())
            ownership.client_ids.add((symbol.upper(), str(body["client_oid"])))
            ownership.client_ids.add((symbol.upper(), _wire_oid(client, str(body["client_oid"]))))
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
                unvalued_fees=unvalued,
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
        # The request and the venue receipt are both expressed in contract
        # lots. A relative tolerance can silently lose whole lots for low prices.
        if status == _FILLED and abs(filled - order.size) > 1e-12:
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
            _emergency_close(
                symbol,
                order.asset,
                order.price,
                initial_short_qty.get(symbol.upper(), 0.0) + filled,
            )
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
            _after_close(symbol, order_pos_side)

    # Reconcile any exposure created before the operator stopped the run.
    _stop_requested()
    positions = (
        _read_consistent_positions(client, lambda _: None, sleep=sleep, clock=clock)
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
        long_only=long_only,
        submitted=submitted,
        legacy_local_history=local_legacy,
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
            str(symbol).upper() for symbol in (known_protected_short_symbols or set())
        }
        journal_expected_stops = {
            str(symbol).upper(): float(stop)
            for symbol, stop in (known_protected_short_stops or {}).items()
            if isfinite(float(stop)) and float(stop) > 0.0
        }
        journal_expected_stops.update(pending_short_stops or {})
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
            if (
                sym_upper
                and abs(signed_qty) > initial_short_qty.get(sym_upper, 0.0) + 1e-12
            ):
                touched_short_symbols.add(sym_upper)

        actual_expected_stops = {
            str(row.get("symbol") or "").upper(): stop
            for row in report.positions_after
            if _signed_position_qty(row) < 0.0
            and (
                stop := _short_stop_from_position(
                    row,
                    short_stop_loss_pct=short_stop_loss_pct,
                    contract_specs_by_symbol=contract_specs_by_symbol,
                )
            )
            is not None
        }
        expected_stops = {
            **journal_expected_stops,
            **recent_expected_stops,
            **actual_expected_stops,
        }
        capture_submitted_stops()
        strategy_orders, strategy_error, stop_mutated = _reconcile_short_stop_orders(
            client,
            report,
            report.positions_after,
            expected_stops=expected_stops,
            ownership=ownership,
            specs=contract_specs_by_symbol,
        )
        report.strategy_receipts = [
            {"venue": getattr(client, "venue", "bitget"), "symbol": str(row["symbol"]).upper(),
             "order_kind": "strategy", "order_id": str(row["orderId"]),
             "client_oid": str(row.get("clientOid") or "")}
            for row in (strategy_orders or [])
            if row.get("symbol") and row.get("orderId") and not _terminal_strategy_order(row)
            and ownership.owns(row) and not legacy_tpsl
        ]
        if stop_mutated:
            venue_mutated = True
        if strategy_error is not None:
            preserved_journal_shorts = (
                set() if stop_mutated else
                (open_short_symbols & journal_protected) - touched_short_symbols - pending_shorts
                - unsafe_shorts.keys()
            )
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
                ownership=ownership, specs=contract_specs_by_symbol, legacy=legacy_tpsl,
            )
        protected = venue_protected & (recent_confirmed | journal_protected)
        readback_stops = _venue_readback_short_stops(
            strategy_orders, report.positions_after, ownership=ownership,
            expected_stops=expected_stops, specs=contract_specs_by_symbol, legacy=legacy_tpsl,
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
            _emergency_close(
                symbol,
                _asset_for_symbol(symbol, symbol_assets),
                _to_float(row.get("markPrice") or row.get("avgPrice")),
                qty,
            )
        if unprotected:
            positions = _read_consistent_positions(client, lambda _: None, sleep=sleep, clock=clock)
            # A GET can fail through an entire polling window. Only an actual
            # submission consumes this symbol's guard against duplicate closes.
            unresolved = {str(r.get("symbol") or "").upper() for r in unprotected} - stop_emergency_attempted
            for residual in positions:
                sym = str(residual.get("symbol") or "").upper()
                if sym in unresolved and _signed_position_qty(residual) < 0:
                    _emergency_close(sym, _asset_for_symbol(sym, symbol_assets),
                                     _to_float(residual.get("markPrice") or residual.get("avgPrice")),
                                     abs(_signed_position_qty(residual)))
            if unresolved & stop_emergency_attempted:
                positions = _read_consistent_positions(client, lambda _: None, sleep=sleep, clock=clock)
            report.positions_after = [dict(item) for item in positions]
    position_modes = _record_position_modes(report)
    invalid_modes = sorted(
        mode for mode in position_modes if mode != MARGIN_MODE_ISOLATED
    )
    if require_isolated and invalid_modes and not (
        reduction_only and set(invalid_modes) <= {"cross", "crossed"}
    ):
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
    # Recompute from the live quantity and mark instead of applying a planned
    # delta and then trying to undo it. A partial fill or leverage change can
    # make even the *direction* of the planned adjustment wrong.
    reconciled_margin_positions = (
        client.current_positions() if venue_mutated else margin_positions
    )
    reconcile_removes: list[tuple[str, float, str, float]] = []
    reconcile_adds: list[tuple[str, float, str, float]] = []
    ratchets: dict[tuple[str, str], tuple[float, float]] = {}
    for row in reconciled_margin_positions:
        symbol = str(row.get("symbol") or "").upper()
        if symbol in emergency_closed_symbols:
            continue
        adjustment = _live_margin_delta(
            row, plan.target_margin_ratio, leverage=leverage
        )
        if adjustment is None:
            continue
        side, margin, delta = adjustment
        if side == "long" and not below_equity_floor and not report.failures:
            full = (
                abs(_signed_position_qty(row))
                * _to_float(row.get("markPrice"))
                * plan.target_margin_ratio
            )
            extra = full - margin - max(delta, 0.0)
            if extra > 0.01:
                ratchets[(symbol, side)] = (extra, margin)
        if delta > 0.01 and not below_equity_floor:
            reconcile_adds.append((symbol, delta, side, margin))
        elif (
            delta < -0.01
            and not report.failures
            and (symbol, side) not in released_legs
        ):
            asset = _asset_for_symbol(symbol, symbol_assets)
            target_signed = float(plan.signed_target_notional.get(asset, 0.0))
            if target_signed != 0.0 and (target_signed > 0.0) == (side == "long"):
                reconcile_removes.append((symbol, abs(delta), side, margin))

    # On venues with delayed position visibility, keep the planned top-up
    # only for a proven full opening fill with no previous leg. An increase or
    # partial fill always needs a fresh venue balance to size it safely.
    visible_symbols = {
        str(row.get("symbol") or "").upper()
        for row in reconciled_margin_positions
        if abs(_signed_position_qty(row)) > 1e-12
    }
    if (
        max_margin_utilization is None
        and not below_equity_floor
        and not report.failures
    ):
        for intent in plan.margin_intents:
            symbol = intent.symbol.upper()
            if (
                intent.operation != "add"
                or symbol in visible_symbols | emergency_closed_symbols
            ):
                continue
            if any(
                fill.action == "OPEN"
                and fill.symbol.upper() == symbol
                and fill.position_side == intent.pos_side
                and fill.status == _FILLED
                and abs(fill.filled_size - fill.requested_size) <= 1e-12
                for fill in report.fills
            ):
                reconcile_adds.append((symbol, intent.amount, intent.pos_side, 0.0))
    expected_balances: dict[tuple[str, str], tuple[float, float]] = {}
    for operation, adjustments in (
        ("remove", reconcile_removes),
        ("add", reconcile_adds),
    ):
        if operation == "add" and (adjustments or ratchets):
            try:
                # Only a venue readback can free the collateral of a preceding
                # removal. Acknowledgements alone are insufficient evidence.
                def check_removed_balances(rows: list[dict[str, Any]]) -> None:
                    if (
                        max_margin_utilization is not None
                        and not stop_emergency_attempted
                    ):
                        _verify_filled_positions(rows)
                    for (sym, leg_side), (_, expected) in expected_balances.items():
                        if (
                            abs(_position_balance_for(rows, sym, leg_side) - expected)
                            > 1e-8
                        ):
                            raise ValueError(f"{sym}: margin release was not confirmed")

                actual = reconciled_margin_positions
                if reconcile_removes or report.fills or venue_mutated:
                    actual = _read_consistent_positions(
                        client, check_removed_balances, sleep=sleep, clock=clock
                    )
                else:
                    check_removed_balances(actual)
                current_assets = client.account_assets()
                equity = _account_equity(current_assets)
                headroom = _available_usdt(current_assets)
                limit = "available USDT balance"
                if max_margin_utilization is not None:
                    room = max(
                        0.0, max_margin_utilization * equity - _portfolio_margin(actual)
                    )
                    if room < headroom:
                        headroom = room
                        limit = "isolated margin utilization limit"
            except (BitgetAPIError, ValueError, requests.RequestException) as exc:
                report.failures.append(
                    {
                        "symbol": "*",
                        "action": "VERIFY",
                        "side": "-",
                        "size": "-",
                        "error": f"cannot verify isolated margin utilization before top-up: {exc}",
                    }
                )
                continue
            required = sum(amount for _, amount, _, _ in adjustments)
            if required > headroom + 1e-9:
                report.failures.append(
                    {
                        "symbol": "*",
                        "action": "VERIFY",
                        "side": "-",
                        "size": f"{required:.12g}",
                        "error": (
                            f"{limit} prevents the full buffer "
                            f"(required={required:.8g}, remaining={headroom:.8g})"
                        ),
                    }
                )
                adjustments = _allocate_margin_adds(actual, adjustments, headroom)
            elif ratchets:
                # Fund all protection first. Combine any optional remainder
                # with the same leg's required transfer for one readback.
                funded = {
                    (sym, side): (amount, balance)
                    for sym, amount, side, balance in adjustments
                }
                left = max(0.0, headroom - required)
                for key, (optional, balance) in ratchets.items():
                    amount = min(optional, left)
                    if amount + 1e-9 < optional:
                        report.margin_notes.append(
                            f"{key[0]}: optional profit ratchet capped by {limit}"
                        )
                    if amount > 0.01:
                        funded[key] = (
                            funded.get(key, (0.0, balance))[0] + amount,
                            balance,
                        )
                        left -= amount
                adjustments = [
                    (sym, amount, side, balance)
                    for (sym, side), (amount, balance) in funded.items()
                ]
        for symbol, amount, side, before_bal in adjustments:
            if operation == "remove":
                amount = _margin_release_amount(client, amount)
                if amount <= 0.01:
                    continue
            applied = _apply_margin(
                symbol, amount, side, operation, before_balance=before_bal
            )
            if applied and before_bal:
                expected = before_bal + (amount if operation == "add" else -amount)
                expected_balances[(symbol, side)] = (amount, expected)

    if reconcile_removes or reconcile_adds or expected_balances:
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
            if reduction_only and row.get("marginMode") in {"cross", "crossed"}:
                continue
            symbol = str(row.get("symbol") or "").upper()
            mark = _to_float(row.get("markPrice"))
            entry = _to_float(row.get("avgPrice"))
            margin = _to_float(
                row.get("positionBalance")
                or row.get("marginSize")
                or row.get("isolatedMargin")
            )
            if min(mark, entry, margin) <= 0.0:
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
            side = "long" if qty > 0 else "short"
            if (symbol, side) in expected_balances:
                amount, expected = expected_balances[(symbol, side)]
                if abs(margin - expected) > 0.01:
                    report.failures.append(
                        {
                            "symbol": symbol,
                            "action": "VERIFY",
                            "side": side,
                            "size": f"{amount:.12g}",
                            "error": "isolated margin adjustment was not confirmed by the venue balance",
                        }
                    )
            required_margin = isolated_target_margin(
                qty=abs(qty),
                mark_price=mark,
                entry_price=entry,
                margin_ratio=0.45,
                side=side,
                current_locked=margin,
                leverage=leverage,
            )
            if (
                not isfinite(required_margin)
                or margin + 1e-9 * abs(qty) * mark < required_margin
            ):
                report.failures.append(
                    {
                        "symbol": symbol,
                        "action": "VERIFY",
                        "side": str(row.get("posSide") or "-"),
                        "size": "-",
                        "error": (
                            f"post-execution margin buffer is below 45% "
                            f"(balance={margin:.8g}, required={required_margin:.8g})"
                        ),
                    }
                )
            raw_leverage = row.get("leverage")
            pos_side = str(row.get("posSide") or "").lower()
            if raw_leverage in (None, ""):
                raw_leverage = (
                    row.get("shortLeverage")
                    if side == "short"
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
        if sig_before_assets or max_gross_multiple is not None:
            try:
                positions_post_assets = [
                    dict(row) for row in client.current_positions()
                ]
            except (BitgetAPIError, ValueError, requests.RequestException) as exc:
                if max_gross_multiple is not None:
                    report.failures.append(
                        {
                            "symbol": "*",
                            "action": "VERIFY",
                            "side": "-",
                            "size": "-",
                            "error": f"cannot verify post-execution gross exposure: {_error_text(exc)}",
                        }
                    )
                positions_post_assets = report.positions_after
            if _positions_funding_signature(positions_post_assets) != sig_before_assets:
                assets_after = client.account_assets()
                report.positions_after = [
                    dict(row) for row in client.current_positions()
                ]
            elif max_gross_multiple is not None:
                # The funding signature deliberately ignores marks and
                # collateral. The last snapshot still determines actual risk.
                report.positions_after = positions_post_assets
    else:
        assets_after = assets
    _record_assets_after(report, assets_after)
    if max_gross_multiple is not None:
        try:
            gross = _marked_gross(report.positions_after)
            equity = _account_equity(assets_after)
            if gross > 0.0 and gross > (max_gross_multiple + 1e-9) * equity:
                raise ValueError(
                    f"post-execution gross exposure exceeds {max_gross_multiple:g}x "
                    f"(gross={gross:.8g}, equity={equity:.8g})"
                )
        except ValueError as exc:
            report.failures.append(
                {
                    "symbol": "*",
                    "action": "VERIFY",
                    "side": "-",
                    "size": "-",
                    "error": _error_text(exc),
                }
            )
    if max_margin_utilization is not None:
        try:
            _verify_filled_positions(report.positions_after)
            posted = _portfolio_margin(report.positions_after)
            equity = _account_equity(assets_after)
            if posted > 0.0 and posted > (max_margin_utilization + 1e-9) * equity:
                raise ValueError(
                    f"post-execution isolated margin utilization exceeds {max_margin_utilization:.1%} "
                    f"(margin={posted:.8g}, equity={equity:.8g})"
                )
        except ValueError as exc:
            report.failures.append(
                {
                    "symbol": "*",
                    "action": "VERIFY",
                    "side": "-",
                    "size": "-",
                    "error": _error_text(exc),
                }
            )
    if long_only or closed_shorts:
        _verify_no_strategy_orders(
            client, report, None if long_only else closed_shorts - open_short_symbols
        )
    # Bind the final readback to the frozen asset IDs for direct report consumers.
    if symbol_assets:
        for row in report.positions_after:
            symbol = str(row.get("symbol") or "").strip().upper()
            if not row.get("asset") and symbol_assets.get(symbol):
                row["asset"] = symbol_assets[symbol]
    venue = getattr(client, "venue", "bitget")
    if isinstance(venue, str) and venue != "bitget":
        report.fills = [replace(fill, venue=venue) for fill in report.fills]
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
        report.equity_after if report.equity_after is not None else report.equity_before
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
    capital_base = (
        None if prev_equity is None else float(prev_equity) + float(capital_flow)
    )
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
            orphan_labels = [
                ticker_by_asset.get(asset, asset.upper()) for asset in orphans
            ]
            checks.append(f"⚠️ 计划外持仓: {', '.join(orphan_labels)}")
        if checks or not target_rebalance_enabled:
            age = (
                ""
                if event_age_days is None
                else (
                    "（今天）" if event_age_days <= 0 else f"（{event_age_days} 天前）"
                )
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
    notes = _compact_execution_notes([*report.margin_notes, *(warnings or [])])
    if notes:
        lines += ["", "提示："]
        lines += [f"  - {note}" for note in notes]
    return "\n".join(lines)
