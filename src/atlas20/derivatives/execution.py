"""Live execution planning for the frozen derivatives specification.

The research engine trades ideal notionals on mark candles.  A real Bitget
account differs in three ways that this module makes explicit:

1. the balance is whatever the account holds today, so every target is sized
   from live equity (1000 USDT is only the research reference);
2. orders must be a multiple of the contract's ``quantityMultiplier`` and at
   least ``minOrderQty`` / ``minOrderAmount``;
3. isolated margin is posted by the exchange from the leverage, so reaching
   the specification's 51.5% margin ratio needs an explicit
   ``add``/``remove`` margin adjustment afterwards.

``build_execution_plan`` mirrors the engine's rebalance semantics exactly -
reduce/close before open/increase, cap gross margin at
``max_margin_utilization`` of equity, and scale an order down rather than
attempting to post margin the account does not have.  The replay harness
(``scripts/replay_live_execution.py``) checks the planner against the engine's
full historical trade ledger; the failure drills live in
``tests/test_derivatives_execution.py``.
"""

from __future__ import annotations

from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import math
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any

import pandas as pd

from atlas20.derivatives.mapping import is_rwa_contract
from atlas20.derivatives.margin import initial_margin_ratio

_EPS = 1e-12
_DEC_EPS = Decimal("1e-9")
# Also bounds the client ID search when recovering delayed venue receipts.
MAX_ORDER_SLICES = 256
BITGET_TAKER_FEE_RATE = 0.0006


def _to_decimal(value: object) -> Decimal:
    try:
        numeric = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return Decimal("0")
    if not math.isfinite(numeric):
        return Decimal("0")
    return Decimal(repr(numeric))


def isolated_target_margin(
    *,
    qty: float,
    mark_price: float,
    entry_price: float = 0.0,
    margin_ratio: float,
    side: str | int,
    current_locked: float | None = None,
    leverage: float = 4.0,
) -> float:
    """Compute uPnL-aware isolated margin target for an open leg.

    With a posted balance this returns the mandatory reserve. Positive long
    uPnL contributes to the effective buffer but cannot finance another leg.
    Without a posted balance return the fully funded target for a new fill
    or an optional post-trade profit ratchet. Short entry protection is mandatory.
    """

    abs_qty = abs(float(qty))
    mark = float(mark_price)
    ratio = float(margin_ratio)
    if abs_qty <= _EPS or mark <= 0.0 or ratio <= 0.0:
        return 0.0
    entry = (
        float(entry_price)
        if math.isfinite(float(entry_price)) and float(entry_price) > 0.0
        else mark
    )
    is_short = (
        (isinstance(side, str) and side.strip().lower() == "short")
        or (not isinstance(side, str) and float(side) < 0.0)
    )
    side_sign = -1.0 if is_short else 1.0
    notional = abs_qty * mark
    upnl = side_sign * abs_qty * (mark - entry)
    short_entry_floor = ratio * abs_qty * entry if is_short and entry > 0.0 else 0.0
    if current_locked is None:
        return max(ratio * notional, ratio * notional - upnl, short_entry_floor)
    if not math.isfinite(leverage) or leverage <= 0 or not math.isfinite(current_locked) or current_locked < 0:
        raise ValueError("invalid isolated leverage or posted balance")
    protected = short_entry_floor if is_short else min(current_locked, ratio * notional)
    return max(ratio * notional - upnl, protected, notional / leverage)


def retained_margin(target: float, posted: float, minimum_delta: float) -> float:
    """Budget a full buffer and any excess too small to release at the venue."""

    return target if posted - target > minimum_delta else max(target, posted)


def margin_retention_scale(
    *, equity: float, margin: float, utilization: float, full_exit_cost: float,
    scale: float = 1.0, minimum_delta: float = 0.0,
    releases: tuple[
        tuple[float, float, ContractSpec | None] | tuple[float, float, ContractSpec | None, float], ...
    ] = (),
) -> float:
    """Largest fraction s with s*M <= u*(E - (1-s)*exit_cost).

    Equity has already been marked. Only the fill-to-mark difference and
    trading costs change it when a position is reduced.
    """

    while True:
        if margin > utilization * equity + _EPS:
            if equity <= full_exit_cost:
                return 0.0
            scale = min(scale, utilization * (equity - full_exit_cost) / (
                margin - utilization * full_exit_cost
            ))
        if scale >= 1.0 or not releases:
            return scale
        # A partial reduction can cause an otherwise releasable excess to
        # fall below the transfer threshold. Each leg enters this reserve at
        # most once, even when it forces a further proportional reduction.
        pending = []
        for release in releases:
            size, excess, spec = release[:3]
            fixed_excess = release[3] if len(release) == 4 else 0.0
            retained = size * scale
            if spec is not None:
                retained = spec.round_down_qty(retained)
            if fixed_excess + excess * retained / size <= minimum_delta + _EPS:
                margin += excess
                equity -= fixed_excess / utilization
            else:
                pending.append(release)
        if len(pending) == len(releases):
            return scale
        releases = tuple(pending)


def opening_equity_cost(*, price: float, mark: float, side: int, fee_rate: float) -> float:
    """Per-unit debit to marked equity, without pre-spending favorable fills."""

    return max(0.0, (price - mark) * side + price * fee_rate)


@dataclass(frozen=True)
class ContractSpec:
    """The Bitget instrument fields the order planner rounds against."""

    symbol: str
    min_order_qty: float = 0.0
    quantity_multiplier: float = 0.0
    min_order_usdt: float = 0.0
    quantity_precision: int | None = None
    price_multiplier: float = 0.0
    price_precision: int | None = None
    max_market_order_qty: float | None = None
    max_order_qty: float | None = None
    close_only: bool = False

    @classmethod
    def from_bitget_instrument(cls, row: Mapping[str, Any]) -> "ContractSpec":
        def _float(key: str) -> float:
            value = row.get(key, 0.0)
            try:
                number = float(value)
            except (TypeError, ValueError, OverflowError):
                return 0.0
            return number if not isinstance(value, bool) and math.isfinite(number) and number > 0 else 0.0

        def _cap(primary: str, alias: str) -> float | None:
            if row.get(primary) not in (None, ""):
                return _float(primary)
            if alias in row:
                return _float(alias)
            return 0.0 if primary in row else None

        precision_value = row.get("quantityPrecision", row.get("volumePlace"))
        try:
            precision = int(precision_value) if precision_value not in (None, "") else None
        except (TypeError, ValueError, OverflowError):
            precision = None
        if precision is not None and precision < 0:
            precision = None
        # Bitget's contract rows carry the price grid as ``pricePlace`` (decimal
        # places) and ``priceEndStep``; ``pricePrecision``/``priceMultiplier`` do
        # not exist there.  Reading only the latter left the step at zero and the
        # precision unset, so ``round_up_price`` returned the raw stop and the
        # venue rejected it with code 45115.  Read the real fields first and keep
        # the legacy names as a fallback for other instrument sources.
        price_precision_value = row.get("pricePlace")
        if price_precision_value in (None, ""):
            price_precision_value = row.get("pricePrecision")
        try:
            price_precision = (
                int(price_precision_value)
                if price_precision_value not in (None, "")
                else None
            )
        except (TypeError, ValueError, OverflowError):
            price_precision = None
        if price_precision is not None and price_precision < 0:
            price_precision = None
        # ``priceEndStep`` is the increment of the last decimal place, not an
        # absolute step: with pricePlace=1 and priceEndStep=1 (BTCUSDT) the real
        # grid is 1 * 10^-1 = 0.1.  Treating it as an absolute step rounded a
        # 1.2345 XRP stop up to 2.0.
        end_step = _float("priceEndStep")
        if end_step > 0.0 and price_precision is not None:
            price_multiplier = float(
                _to_decimal(row.get("priceEndStep", 0.0))
                * (Decimal(10) ** (-int(price_precision)))
            )
        else:
            price_multiplier = _float("priceMultiplier")
        return cls(
            symbol=str(row.get("symbol", "")),
            min_order_qty=_float("minOrderQty" if "minOrderQty" in row else "minTradeNum"),
            quantity_multiplier=_float("quantityMultiplier" if "quantityMultiplier" in row else "sizeMultiplier"),
            min_order_usdt=_float("minOrderAmount" if "minOrderAmount" in row else "minTradeUSDT"),
            quantity_precision=precision,
            price_multiplier=price_multiplier,
            price_precision=price_precision,
            # Absent on older snapshots. An advertised but invalid cap stays
            # zero so that live preflight rejects the contract.
            max_market_order_qty=_cap("maxMarketOrderQty", "maxMktSz"),
            max_order_qty=min(
                (cap for cap in (_cap("maxOrderQty", "maxSz"),
                                 _float("maxLimitOrderQty") if "maxLimitOrderQty" in row else None)
                 if cap is not None), default=None,
            ),
            close_only=is_rwa_contract(row),
        )

    @property
    def child_qty_cap(self) -> float | None:
        """Keep a limit child small enough to sweep at market if necessary."""
        caps = (self.max_market_order_qty, self.max_order_qty)
        return min((cap for cap in caps if cap is not None), default=None)

    def order_slices(self, qty: float, price: float, *, closing: bool = False) -> tuple[float, ...]:
        """Balance whole lots across the fewest children, avoiding a dust tail."""
        cap = self.child_qty_cap
        if cap is None or qty <= cap:
            if not closing and not self.is_tradeable(qty, price):
                raise ValueError(f"{self.symbol}: quantity below venue minimum at the current price")
            return (qty,)
        step = _to_decimal(self.quantity_multiplier)
        if self.quantity_precision is not None:
            step = max(step, Decimal(10) ** -self.quantity_precision)
        if step <= 0 or self.round_down_qty(qty) != qty:
            raise ValueError(f"{self.symbol}: cannot split quantity off the contract grid")
        units = int(_to_decimal(qty) / step)
        per_order = int(_to_decimal(cap) / step)
        if per_order <= 0 or units > per_order * MAX_ORDER_SLICES:
            raise ValueError(f"{self.symbol}: invalid order cap or too many order slices")
        count = (units + per_order - 1) // per_order
        small, extra = divmod(units, count)
        smallest = float(step * small)
        if not self.is_tradeable(smallest, price):
            # Only the order that flattens the position can rely on the
            # venue accepting a below-minimum close. Front-load whole lots.
            largest = float(step * per_order)
            if not closing or not self.is_tradeable(largest, price):
                raise ValueError(f"{self.symbol}: order cap and minimum trade size cannot both be met")
            last = float(step * (units - (count - 1) * per_order))
            return (largest,) * (count - 1) + (last,)
        return tuple(float(step * (small + (index < extra))) for index in range(count))

    def round_down_qty(self, qty: float) -> float:
        """Floor a quantity to the exchange step and decimal precision."""

        if not math.isfinite(qty) or qty <= 0.0:
            return 0.0
        d_qty = _to_decimal(qty)
        if self.quantity_multiplier > 0.0:
            d_step = _to_decimal(self.quantity_multiplier)
            if d_step > 0:
                d_qty = (
                    ((d_qty / d_step) + _DEC_EPS).to_integral_value(rounding=ROUND_FLOOR)
                    * d_step
                )
        if self.quantity_precision is not None:
            quantum = Decimal(10) ** (-int(self.quantity_precision))
            d_qty = (
                ((d_qty / quantum) + _DEC_EPS).to_integral_value(rounding=ROUND_FLOOR)
                * quantum
            )
        return max(0.0, float(d_qty))

    def round_up_price(self, price: float) -> float:
        """Round an adverse stop or buy-collar price up to the venue price grid."""

        if not math.isfinite(price) or price <= 0.0:
            return 0.0
        d_price = _to_decimal(price)
        if self.price_multiplier > 0.0:
            d_step = _to_decimal(self.price_multiplier)
            if d_step > 0:
                d_price = (
                    ((d_price / d_step) - _DEC_EPS).to_integral_value(
                        rounding=ROUND_CEILING
                    )
                    * d_step
                )
        if self.price_precision is not None:
            quantum = Decimal(10) ** (-int(self.price_precision))
            d_price = (
                ((d_price / quantum) - _DEC_EPS).to_integral_value(
                    rounding=ROUND_CEILING
                )
                * quantum
            )
        return float(d_price)

    def round_down_price(self, price: float) -> float:
        """Floor a sell-collar limit price down to the venue price grid."""

        if not math.isfinite(price) or price <= 0.0:
            return 0.0
        d_price = _to_decimal(price)
        if self.price_multiplier > 0.0:
            d_step = _to_decimal(self.price_multiplier)
            if d_step > 0:
                d_price = (
                    ((d_price / d_step) + _DEC_EPS).to_integral_value(
                        rounding=ROUND_FLOOR
                    )
                    * d_step
                )
        if self.price_precision is not None:
            quantum = Decimal(10) ** (-int(self.price_precision))
            d_price = (
                ((d_price / quantum) + _DEC_EPS).to_integral_value(
                    rounding=ROUND_FLOOR
                )
                * quantum
            )
        return max(0.0, float(d_price))

    def minimum_notional(self, *, floor_usdt: float = 0.0) -> float:
        """Smallest order the venue accepts, expressed in USDT."""

        return max(self.min_order_usdt, floor_usdt)

    def minimum_tradeable_qty(self, price: float, *, floor_usdt: float = 0.0) -> float | None:
        """Round both exchange minima up to the quantity grid."""

        if not math.isfinite(price) or price <= 0.0:
            return None
        step = _to_decimal(self.quantity_multiplier)
        if self.quantity_precision is not None:
            step = max(step, Decimal(10) ** -self.quantity_precision)
        if step <= 0:
            return None
        required = max(
            step,
            _to_decimal(self.min_order_qty),
            _to_decimal(self.minimum_notional(floor_usdt=floor_usdt)) / _to_decimal(price),
        )
        steps = (required / step - _DEC_EPS).to_integral_value(rounding=ROUND_CEILING)
        quantity = self.round_down_qty(float(steps * step))
        return quantity if self.is_tradeable(quantity, price, floor_usdt=floor_usdt) else None

    def is_tradeable(self, qty: float, price: float, *, floor_usdt: float = 0.0) -> bool:
        if not math.isfinite(qty) or not math.isfinite(price) or qty <= 0.0 or price <= 0.0:
            return False
        if self.min_order_qty > 0.0 and qty + 1e-12 < self.min_order_qty:
            return False
        return qty * price + 1e-9 >= self.minimum_notional(floor_usdt=floor_usdt)


def settled_dust_quantity(receipt: Mapping[str, Any], *, frozen_size: float) -> float:
    """Validate one bounded minimum-lot adjustment, preserving its event anchor."""
    def number(value: Any) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            raise ValueError("invalid dust quantity")
        return float(value)

    action = receipt.get("action")
    if action not in ("OPEN", "INCREASE", "REDUCE"):
        raise ValueError("invalid dust action")
    initial = number(receipt.get("initial_size"))
    target = number(receipt.get("frozen_size"))
    settled = number(receipt.get("settled_size"))
    minimum = number(receipt.get("minimum_qty"))
    cap = number(receipt.get("max_qty"))
    reason = receipt.get("dust_reason")
    children = receipt.get("child_fills")
    if not isinstance(children, list) or not children or not all(isinstance(c, dict) for c in children):
        raise ValueError("missing dust child fills")
    ids = [c.get("order_id") for c in children]
    if (any(not isinstance(oid, str) or not oid.strip() for oid in ids) or len(set(ids)) != len(ids)
            or any(not number(c.get("qty")) for c in children)):
        raise ValueError("invalid dust child fills")
    filled = math.fsum(number(c["qty"]) for c in children)
    sign = -1 if action == "REDUCE" else 1
    requested = sign * (target - initial)
    tolerance = max(_EPS, 4 * math.ulp(target), 4 * math.ulp(initial))
    if (abs(target - number(frozen_size)) > tolerance or target <= 0 or settled <= 0
            or abs(initial + sign * filled - settled) > tolerance or filled > cap + tolerance
            or requested <= 0 or minimum <= 0 or (action == "OPEN" and initial != 0)
            or (action == "REDUCE" and cap > initial + tolerance)):
        raise ValueError("dust receipt conflicts with frozen size or risk allowance")
    swept = reason == "maker_sub_min_min_lot_swept"
    before = filled - minimum if swept else filled
    residual = requested - before
    if before <= tolerance or residual <= tolerance or residual >= minimum - tolerance:
        raise ValueError("dust residual is not below the venue minimum")
    improves = minimum - residual < residual - tolerance
    if swept:
        if not improves or abs(number(children[-1]["qty"]) - minimum) > tolerance or len(children) < 2:
            raise ValueError("dust minimum lot did not improve the position")
    elif reason == "maker_sub_min_risk_cap":
        if not improves or filled + minimum <= cap + tolerance:
            raise ValueError("dust risk cap does not bind")
    elif reason != "maker_sub_min_dust_skipped" or (improves and filled + minimum <= cap + tolerance):
        raise ValueError("invalid dust skip")
    return settled


@dataclass(frozen=True)
class OpeningReserve:
    """Per-unit entry used for margin, spendable fee reserve and marked loss."""

    entry: float
    fee: float
    debit: float


def opening_reserve(
    *, price: float, mark: float, side: int, fee_rate: float,
    ask: float | None = None, bid: float | None = None, spec: ContractSpec | None = None, ioc_collar_bps: float = 0.0,
) -> OpeningReserve:
    """Value a buy at the available ask, retaining the last print for sizing.

    Compare the all-in execution cost allowance with a worst-price IOC plus
    the venue taker fee. Adding both slippage allowances would count the
    same price move twice. Isolated margin must cover the full entry loss.
    """

    if side > 0 and ask is not None:
        if not math.isfinite(ask) or ask <= 0.0:
            raise ValueError("long entry requires a positive finite ask")
        price = max(price, ask)
    fee = price * fee_rate
    debit = opening_equity_cost(price=price, mark=mark, side=side, fee_rate=fee_rate)
    if side > 0 and ask is not None and spec is not None and ioc_collar_bps > 0.0:
        limit = spec.round_up_price(ask * (1.0 + ioc_collar_bps / 10_000.0))
        if not math.isfinite(limit) or limit <= 0.0:
            raise ValueError("invalid buy IOC limit price")
        limit_fee = limit * BITGET_TAKER_FEE_RATE
        return OpeningReserve(max(price, limit), max(fee, limit_fee), max(debit, limit - mark + limit_fee))
    if side < 0 and bid is not None:
        if not math.isfinite(bid) or bid <= 0:
            raise ValueError("short entry requires a positive finite bid")
        limit = bid
        if spec is not None and ioc_collar_bps > 0:
            limit = spec.round_down_price(bid * (1.0 - ioc_collar_bps / 10_000.0))
        if not math.isfinite(limit) or limit <= 0:
            raise ValueError("invalid sell IOC limit price")
        limit_fee = bid * BITGET_TAKER_FEE_RATE
        return OpeningReserve(min(price, limit), max(fee, limit_fee), max(debit, mark - limit + limit_fee))
    return OpeningReserve(price, fee, debit)


@dataclass(frozen=True)
class PositionState:
    """One live leg as the exchange reports it."""

    asset: str
    symbol: str
    side: str
    size: float
    entry_price: float
    mark_price: float
    margin: float

    @property
    def notional(self) -> float:
        return self.size * self.mark_price

    @property
    def margin_ratio(self) -> float:
        notional = self.notional
        return self.margin / notional if notional > 0.0 else 0.0


@dataclass(frozen=True)
class AccountState:
    """Live account snapshot used for one daily rebalance plan."""

    equity: float
    available_margin: float
    positions: Mapping[str, PositionState] = field(default_factory=dict)
    as_of: pd.Timestamp | None = None


@dataclass(frozen=True)
class OrderIntent:
    asset: str
    symbol: str
    action: str  # OPEN / INCREASE / REDUCE / CLOSE
    side: str  # buy / sell
    size: float
    price: float
    notional: float
    reduce_only: bool
    reason: str
    pos_side: str = "long"
    stop_loss: float | None = None
    max_size: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "asset": self.asset,
            "symbol": self.symbol,
            "action": self.action,
            "side": self.side,
            "size": self.size,
            "price": self.price,
            "notional": self.notional,
            "reduce_only": self.reduce_only,
            "reason": self.reason,
            "pos_side": self.pos_side,
            "stop_loss": self.stop_loss,
            "max_size": self.max_size,
        }


@dataclass(frozen=True)
class MarginIntent:
    asset: str
    symbol: str
    pos_side: str
    operation: str  # add / remove
    amount: float
    reason: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "asset": self.asset,
            "symbol": self.symbol,
            "pos_side": self.pos_side,
            "operation": self.operation,
            "amount": self.amount,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ExecutionPlan:
    equity: float
    leverage: float
    target_margin_ratio: float
    orders: list[OrderIntent]
    margin_intents: list[MarginIntent]
    warnings: list[str]
    target_notional: dict[str, float]
    expected_gross_notional: float
    expected_margin: float
    signed_target_notional: dict[str, float] = field(default_factory=dict)
    desired_target_notional: dict[str, float] = field(default_factory=dict)
    # Absolute quantities after hard caps, before any available-cash shortfall.
    risk_cap_quantities: dict[str, float] = field(default_factory=dict)
    taker_fee_rate: float = 0.0006

    def as_dict(self) -> dict[str, Any]:
        return {
            "equity": self.equity,
            "leverage": self.leverage,
            "target_margin_ratio": self.target_margin_ratio,
            "orders": [order.as_dict() for order in self.orders],
            "margin_intents": [intent.as_dict() for intent in self.margin_intents],
            "warnings": list(self.warnings),
            "target_notional": dict(self.target_notional),
            "signed_target_notional": dict(self.signed_target_notional),
            "desired_target_notional": dict(self.desired_target_notional),
            "risk_cap_quantities": dict(self.risk_cap_quantities),
            "taker_fee_rate": self.taker_fee_rate,
            "expected_gross_notional": self.expected_gross_notional,
            "expected_margin": self.expected_margin,
        }


def build_execution_plan(
    account: AccountState,
    targets: Mapping[str, float],
    specs: Mapping[str, ContractSpec],
    prices: Mapping[str, float],
    *,
    leverage: float = 2.0,
    long_buffer: float = 0.50,
    short_buffer: float = 0.50,
    fee_buffer: float = 0.005,
    maintenance_margin_rate: float = 0.01,
    max_margin_utilization: float = 0.85,
    max_gross_exposure: float | None = None,
    max_gross_multiple: float | None = None,
    short_stop_loss_pct: float | None = None,
    taker_fee_rate: float = 0.0006,
    min_rebalance_usdt: float = 0.0,
    min_margin_delta: float = 0.01,
    mirror_engine: bool = False,
    rebalance_to_target: bool = True,
    block_new_risk: bool = False,
    target_quantities: Mapping[str, float] | None = None,
    mark_prices: Mapping[str, float] | None = None,
    long_ask_prices: Mapping[str, float] | None = None,
    ioc_collar_bps: float = 0.0,
) -> ExecutionPlan:
    """Build signed long/short orders that move the account to the target.

    Target weights are signed relative to account equity.  Positive weights
    open or increase longs; negative weights open or increase shorts.  A
    direction flip is always expressed as close-first, then open, so the
    planner never relies on a venue's netting behaviour.

    The absolute gross limit is in USDT. A live equity multiple additionally
    reserves the estimated fill-to-mark loss and fees on the new book.

    A reconciliation failure can block purchases without changing the new
    event's desired quantities. Only executable orders affect margin intents.

    ``mirror_engine=True`` reproduces the research engine's exact behaviour
    (no venue minimums, no rounding floor beyond the step) and is what the
    replay harness compares against the historical trade ledger.
    """

    if not math.isfinite(account.equity):
        raise ValueError("account equity must be finite")
    if not math.isfinite(account.available_margin) or account.available_margin < 0.0:
        raise ValueError("available margin must be finite and non-negative")
    if not math.isfinite(leverage) or leverage <= 0.0:
        raise ValueError("leverage must be positive")
    if (
        not math.isfinite(max_margin_utilization)
        or not 0.0 < max_margin_utilization <= 1.0
    ):
        raise ValueError("max_margin_utilization must be in (0, 1]")
    if max_gross_exposure is not None and (
        not math.isfinite(max_gross_exposure) or max_gross_exposure < 0.0
    ):
        raise ValueError("max_gross_exposure must be finite and non-negative when set")
    if max_gross_multiple is not None and (
        not math.isfinite(max_gross_multiple) or max_gross_multiple <= 0.0
    ):
        raise ValueError("max_gross_multiple must be finite and positive when set")
    gross_multiple = max_gross_multiple or 0.0
    if not math.isfinite(taker_fee_rate) or taker_fee_rate < 0.0:
        raise ValueError("taker_fee_rate must be finite and non-negative")
    if not math.isfinite(ioc_collar_bps) or ioc_collar_bps < 0.0:
        raise ValueError("ioc_collar_bps must be finite and non-negative")
    if not math.isfinite(min_rebalance_usdt) or min_rebalance_usdt < 0.0:
        raise ValueError("min_rebalance_usdt must be finite and non-negative")
    if short_stop_loss_pct is not None and not 0.0 < short_stop_loss_pct < 1.0:
        raise ValueError("short_stop_loss_pct must be in (0, 1) when set")

    warnings: list[str] = []
    if not rebalance_to_target:
        warnings.append(
            "no new target event: same-side position drift is preserved; "
            "only risk-reducing closes and account maintenance are enabled"
        )
    risk_reducing_only = account.equity <= 0.0
    if risk_reducing_only:
        warnings.append(
            "account equity is non-positive: new target exposure is suppressed; "
            "risk-reducing closes remain enabled"
        )
    long_margin_ratio = initial_margin_ratio(
        "long",
        maintenance_margin_rate=maintenance_margin_rate,
        fee_buffer=fee_buffer,
        long_buffer=long_buffer,
    )
    short_margin_ratio = initial_margin_ratio(
        "short",
        maintenance_margin_rate=maintenance_margin_rate,
        fee_buffer=fee_buffer,
        short_buffer=short_buffer,
    )
    exchange_margin_ratio = 1.0 / leverage

    def margin_ratio_for_side(side: str) -> float:
        return long_margin_ratio if side == "long" else short_margin_ratio

    desired_signed: dict[str, float] = {}
    if target_quantities is not None:
        for asset, raw_quantity in target_quantities.items():
            if risk_reducing_only:
                break
            quantity = float(raw_quantity)
            if not math.isfinite(quantity):
                raise ValueError(f"target quantity for {asset!r} must be finite")
            if abs(quantity) <= _EPS:
                continue
            if asset not in prices or not (float(prices[asset]) > 0.0):
                warnings.append(f"{asset}: no usable price; target dropped")
                continue
            if asset not in specs and not mirror_engine:
                warnings.append(f"{asset}: no contract spec; target dropped")
                continue
            desired_signed[str(asset)] = quantity * float(prices[asset])
    else:
        for asset, raw_weight in targets.items():
            if risk_reducing_only:
                break
            weight = float(raw_weight)
            if not math.isfinite(weight):
                raise ValueError(f"target weight for {asset!r} must be finite")
            if abs(weight) <= _EPS:
                continue
            if asset not in prices or not (float(prices[asset]) > 0.0):
                warnings.append(f"{asset}: no usable price; target dropped")
                continue
            if asset not in specs and not mirror_engine:
                warnings.append(f"{asset}: no contract spec; target dropped")
                continue
            desired_signed[str(asset)] = weight * account.equity

    for asset in desired_signed:
        if asset in specs and specs[asset].close_only:
            raise ValueError(f"{asset}: RWA contract is restricted to CLOSE")
    gross_requested = sum(abs(value) for value in desired_signed.values())
    gross_scale = 1.0
    if max_gross_exposure is not None and gross_requested > float(max_gross_exposure) + _EPS:
        gross_scale = float(max_gross_exposure) / gross_requested
        warnings.append(
            f"gross exposure scaled to {gross_scale:.4f}x by the "
            f"{float(max_gross_exposure):,.2f} USDT cap"
        )

    desired_signed = {asset: value * gross_scale for asset, value in desired_signed.items()}
    required_margin = sum(
        abs(value) * margin_ratio_for_side("long" if value > 0.0 else "short")
        for value in desired_signed.values()
    )
    margin_scale = 1.0
    if required_margin > 0 and required_margin > max_margin_utilization * account.equity:
        margin_scale = (max_margin_utilization * account.equity) / required_margin
        warnings.append(
            f"gross margin scaled to {margin_scale:.4f}x by the "
            f"{max_margin_utilization:.0%} margin-utilization cap"
        )

    desired_signed = {asset: value * margin_scale for asset, value in desired_signed.items()}
    positions = dict(account.positions)
    prices_all: dict[str, float] = {asset: float(price) for asset, price in prices.items()}
    for asset, position in positions.items():
        prices_all.setdefault(asset, float(position.mark_price))
    # Quantities are frozen against the execution quote. Risk and margin
    # are valued at the venue mark, including newly opened units.
    marks = dict(prices_all)
    if not mirror_engine:
        marks.update(mark_prices or {})
        marks.update({asset: held.mark_price for asset, held in positions.items()})
        for asset in set(positions) | set(desired_signed):
            if not math.isfinite(marks[asset]) or marks[asset] <= 0.0:
                raise ValueError(f"invalid mark price for {asset}")

    def _spec(asset: str) -> ContractSpec:
        if asset in specs:
            return specs[asset]
        if mirror_engine:
            return ContractSpec(symbol=str(asset).upper())
        raise KeyError(asset)

    def _side(position: PositionState) -> str:
        return "short" if str(position.side).lower() == "short" else "long"

    def _exit_cost(position: PositionState, price: float) -> float:
        sign = 1.0 if _side(position) == "long" else -1.0
        return sign * (position.mark_price - price) + price * taker_fee_rate

    # Apply the hard limits to the book that would survive ordinary exits.
    # Closing an orphan already releases its exposure. A skipped reduction, on
    # the other hand, still consumes gross and the full uPnL-aware buffer.
    cap_sizes: dict[str, float] = {}
    fixed_sizes: dict[str, float] = {}
    if not mirror_engine and account.equity > 0:
        survivors: dict[str, float] = {}
        fixed_gross = 0.0
        fixed_margin = 0.0
        surviving_gross = 0.0
        surviving_margin = 0.0
        releases: list[tuple[float, float, ContractSpec, float]] = []
        after_exits = account.equity
        full_exit_cost = 0.0
        for asset, position in positions.items():
            target = desired_signed.get(asset, 0.0)
            side = _side(position)
            price = prices_all.get(asset, 0.0)
            if price <= 0.0 or position.size <= _EPS:
                continue
            cost = _exit_cost(position, price)
            spec = _spec(asset)
            fixed = 0.0
            if gross_multiple and side == "long":
                # Only the sale must fit today's quantity grid. A legacy
                # fractional remainder stays in the account even at scale 0.
                # A full on-grid close is exempt from the amount minimum.
                sellable = spec.round_down_qty(position.size)
                if sellable < position.size - _EPS:
                    if not spec.is_tradeable(sellable, price, floor_usdt=min_rebalance_usdt):
                        sellable = 0.0
                    fixed = position.size - sellable
                    fixed_sizes[asset] = fixed
            if not target or (target > 0.0) != (side == "long"):
                if not fixed:
                    after_exits -= spec.round_down_qty(position.size) * cost
                    continue
                size = fixed
            else:
                size = position.size
                if rebalance_to_target:
                    reduction = spec.round_down_qty(size - abs(target) / price)
                    if spec.is_tradeable(reduction, price, floor_usdt=min_rebalance_usdt):
                        size -= reduction
            after_exits -= (position.size - size) * cost
            if size <= _EPS:
                continue
            # Test the transfer minimum once for the combined balance, then
            # separate the untradeable part for the proportional reduction.
            target_margin = isolated_target_margin(
                qty=size, mark_price=position.mark_price, entry_price=position.entry_price,
                margin_ratio=margin_ratio_for_side(side), side=side,
                current_locked=position.margin * size / position.size, leverage=leverage,
            )
            posted = position.margin * size / position.size
            locked = retained_margin(target_margin, posted, min_margin_delta)
            fixed_fraction = fixed / size
            fixed_gross += fixed * position.mark_price
            fixed_margin += locked * fixed_fraction
            size -= fixed
            if size <= _EPS:
                continue
            survivors[asset] = size
            full_exit_cost += size * cost
            surviving_gross += size * position.mark_price
            surviving_margin += locked * (1.0 - fixed_fraction)
            if min_margin_delta > 0 and posted - target_margin > min_margin_delta:
                excess = posted - target_margin
                releases.append((size, excess * (1.0 - fixed_fraction), spec, excess * fixed_fraction))
        cap_scale = 1.0
        if max_gross_exposure is not None and surviving_gross > _EPS:
            available_gross = max(0.0, max_gross_exposure - fixed_gross)
            if surviving_gross > available_gross + _EPS:
                cap_scale = available_gross / surviving_gross
        if gross_multiple:
            cap_scale = margin_retention_scale(
                equity=after_exits - fixed_gross / gross_multiple, margin=surviving_gross,
                utilization=gross_multiple, full_exit_cost=full_exit_cost, scale=cap_scale,
            )
        cap_scale = margin_retention_scale(
            equity=after_exits - fixed_margin / max_margin_utilization,
            margin=surviving_margin,
            utilization=max_margin_utilization, full_exit_cost=full_exit_cost,
            scale=cap_scale, minimum_delta=min_margin_delta, releases=tuple(releases),
        )
        if cap_scale < 1.0 and survivors:
            warnings.append(
                "actual gross risk reduced to the "
                f"{fixed_gross + surviving_gross * cap_scale:,.2f} USDT hard cap "
                f"(scale {cap_scale:.4f}x)"
            )
            cap_sizes = {
                asset: fixed_sizes.get(asset, 0.0) + _spec(asset).round_down_qty(size * cap_scale)
                for asset, size in survivors.items()
            }

    orders: list[OrderIntent] = []
    available = float(account.available_margin)
    marked_equity = float(account.equity)
    final_sizes: dict[str, float] = {
        asset: position.size for asset, position in positions.items()
    }
    final_sides: dict[str, str | None] = {
        asset: _side(position) for asset, position in positions.items()
    }
    skipped_reduce_assets: set[str] = set()
    unclosed_flip_assets: set[str] = set()

    def _register_trade(
        *,
        asset: str,
        price: float,
        size_delta: float,
        margin_delta: float,
        fee: float,
        pnl: float,
    ) -> None:
        nonlocal available
        available += margin_delta + pnl - fee
        final_sizes[asset] = max(0.0, final_sizes.get(asset, 0.0) + size_delta)

    # Reduce / close first so released margin can fund opposite-side opens.
    # The iteration order mirrors the engine: positions in open order.
    for asset, position in positions.items():
        pos_price = prices_all.get(asset)
        if pos_price is None or pos_price <= 0.0:
            warnings.append(f"{asset}: held leg has no price; left untouched")
            continue
        price = pos_price
        target_signed = float(desired_signed.get(asset, 0.0))
        current_side = _side(position)
        same_side = (
            abs(target_signed) > _EPS
            and ((target_signed > 0.0) == (current_side == "long"))
        )
        cap_forced = asset in cap_sizes
        if cap_forced:
            target_signed = cap_sizes[asset] * price
        elif same_side and not rebalance_to_target:
            continue
        if not same_side and asset in fixed_sizes:
            block_new_risk = True
            warnings.append(
                f"{asset}: cannot fully close on the current quantity grid; "
                f"{fixed_sizes[asset]:.8g} remains and new risk is blocked"
            )
        if same_side and abs(target_signed) / price >= position.size - 1e-12:
            continue
        action = "REDUCE" if same_side and abs(target_signed) > _EPS else "CLOSE"
        size = (
            position.size - abs(target_signed) / price
            if same_side
            else position.size
        )
        if size <= _EPS:
            continue
        spec = _spec(asset)
        if not mirror_engine:
            size = spec.round_down_qty(size)
            if action == "CLOSE" and 0 < size < position.size - _EPS:
                # A venue grid change can leave an untradeable residual. Never
                # erase it from the simulated book or open the opposite side.
                action = "REDUCE"
                unclosed_flip_assets.add(asset)
                warnings.append(f"{asset}: close leaves a residual below the quantity step")
            if action == "REDUCE" and not spec.is_tradeable(
                size, price, floor_usdt=min_rebalance_usdt
            ):
                if cap_forced:
                    minimum_size = spec.minimum_tradeable_qty(
                        price, floor_usdt=min_rebalance_usdt
                    )
                    size = min(position.size, minimum_size or position.size)
                    warnings.append(
                        f"{asset}: gross-cap reduction below venue minimum; "
                        f"using the minimum tradeable reduction {size:.8g}"
                    )
                    action = "REDUCE" if size < position.size - 1e-12 else "CLOSE"
                else:
                    skipped_reduce_assets.add(asset)
                    warnings.append(
                        f"{asset}: reduce of {size:.8g} below venue minimum; kept for now"
                    )
                    continue
            if size <= 0.0:
                if action == "CLOSE":
                    unclosed_flip_assets.add(asset)
                    warnings.append(
                        f"{asset}: close of {position.size:.8g} below venue minimum; kept for now"
                    )
                else:
                    skipped_reduce_assets.add(asset)
                    warnings.append(
                        f"{asset}: reduce below venue minimum; kept for now"
                    )
                continue
        side = "sell" if current_side == "long" else "buy"
        fee = size * price * taker_fee_rate
        marked_equity -= size * _exit_cost(position, price)
        margin_delta = (
            position.margin * (size / position.size)
            if position.size > 0.0
            else position.margin
        )
        pnl = (
            size * (price - position.entry_price)
            if current_side == "long"
            else size * (position.entry_price - price)
        )
        orders.append(
            OrderIntent(
                asset=asset,
                symbol=spec.symbol,
                action=action,
                side=side,
                size=size,
                price=price,
                notional=size * price,
                reduce_only=True,
                reason=(
                    "gross cap risk reduction"
                    if cap_forced
                    else (
                        "not in target book"
                        if action == "CLOSE"
                        else "rebalance to target"
                    )
                ),
                pos_side=current_side,
            )
        )
        _register_trade(
            asset=asset,
            price=price,
            size_delta=-size,
            margin_delta=margin_delta,
            fee=fee,
            pnl=pnl,
        )
        if action == "CLOSE":
            final_sides[asset] = None

    projected_gross = 0.0
    projected_margin = 0.0
    releasable_margin: dict[str, float] = {}
    for held_asset, held_size in final_sizes.items():
        held_side = final_sides.get(held_asset)
        held_price = float(prices_all.get(held_asset, 0.0))
        if held_side not in {"long", "short"} or held_size <= _EPS or held_price <= 0.0:
            continue
        held_pos = positions.get(held_asset)
        if held_pos is not None and not mirror_engine:
            held_price = held_pos.mark_price
        leg_notional = float(held_size) * held_price
        held_entry = (
            held_pos.entry_price
            if held_pos is not None and _side(held_pos) == held_side
            else held_price
        )
        remaining_leg_margin = (
            held_pos.margin * held_size / held_pos.size
            if held_pos is not None and held_pos.size > 0 and _side(held_pos) == held_side else 0.0
        )
        surviving_target_margin = isolated_target_margin(
            qty=held_size,
            mark_price=held_price,
            entry_price=held_entry,
            margin_ratio=margin_ratio_for_side(held_side),
            side=held_side, current_locked=remaining_leg_margin, leverage=leverage,
        )
        projected_gross += leg_notional
        if not mirror_engine and held_pos is not None and _side(held_pos) == held_side:
            release_floor = max(
                surviving_target_margin,
                leg_notional * exchange_margin_ratio,
            )
            excess_margin = remaining_leg_margin - release_floor
            if excess_margin < 0 or excess_margin > min_margin_delta:
                available += excess_margin
                if excess_margin > 0.0:
                    releasable_margin[held_asset] = excess_margin
            surviving_target_margin = retained_margin(
                surviving_target_margin, remaining_leg_margin, min_margin_delta,
            )
        projected_margin += surviving_target_margin

    gross_limit = float(max_gross_exposure) if max_gross_exposure is not None else None
    if gross_multiple:
        gross_limit = min(
            gross_limit if gross_limit is not None else math.inf,
            gross_multiple * max(0.0, marked_equity),
        )
    margin_limit = max_margin_utilization * max(0.0, marked_equity)
    if fixed_sizes and (
        (gross_limit is not None and projected_gross > gross_limit + _EPS)
        or projected_margin > margin_limit + _EPS
    ):
        block_new_risk = True
        warnings.append(
            "existing positions still exceed the risk limits after all tradeable reductions "
            "on the current quantity grid; new risk is blocked"
        )

    # Open or increase only after reductions have settled.  A flip is already
    # represented as CLOSE then OPEN, never as a negative-size order.  On a
    # day without a new target event, an absent leg is deliberately not
    # re-created from the stale book.
    open_candidates: list[tuple[str, str, float, float, float, float]] = []
    reserves: dict[str, OpeningReserve] = {}
    for asset, target_signed in (desired_signed if rebalance_to_target else {}).items():
        cand_price = prices_all.get(asset)
        if cand_price is None or cand_price <= 0.0:
            continue
        price = cand_price
        target_side = "long" if target_signed > 0.0 else "short"
        cand_current_side = final_sides.get(asset)
        if asset in unclosed_flip_assets and cand_current_side != target_side:
            warnings.append(
                f"{asset}: open skipped because a prior opposite-side close was below the venue minimum"
            )
            continue
        current_size = final_sizes.get(asset, 0.0) if cand_current_side == target_side else 0.0
        target_size = abs(target_signed) / price
        raw_size = target_size - current_size
        if raw_size <= _EPS:
            continue
        reserves[asset] = opening_reserve(
            price=price, mark=marks[asset], side=1 if target_side == "long" else -1,
            fee_rate=taker_fee_rate, spec=_spec(asset), ioc_collar_bps=ioc_collar_bps,
            ask=None if mirror_engine else (long_ask_prices or {}).get(asset),
        )
        open_candidates.append(
            (
                asset,
                target_side,
                price,
                current_size,
                raw_size,
                isolated_target_margin(
                    qty=1, mark_price=marks[asset], entry_price=reserves[asset].entry,
                    side=target_side, margin_ratio=margin_ratio_for_side(target_side),
                ),
            )
        )

    open_scale = 1.0
    open_blocked_by_cap = False
    if not mirror_engine and open_candidates:
        gross_headroom = (
            gross_limit - projected_gross if gross_limit is not None else math.inf
        )
        margin_headroom = margin_limit - projected_margin
        pending_gross = sum(
            raw_size * (marks[asset] + gross_multiple * reserves[asset].debit)
            for asset, _, _, _, raw_size, _ in open_candidates
        )
        pending_margin = sum(
            raw_size * (unit_margin + max_margin_utilization * reserves[asset].debit)
            for asset, _, _, _, raw_size, unit_margin in open_candidates
        )
        if cap_sizes or gross_headroom <= _EPS or margin_headroom <= _EPS:
            open_blocked_by_cap = True
        else:
            if gross_limit is not None and pending_gross > gross_headroom + _EPS:
                gross_open_scale = gross_headroom / pending_gross
                open_scale *= gross_open_scale
                pending_margin *= gross_open_scale
                warnings.append(
                    f"gross exposure scaled to {gross_open_scale:.4f}x for remaining opens "
                    f"to respect the {gross_limit:,.2f} USDT cap"
                )
            if pending_margin > margin_headroom + _EPS:
                margin_open_scale = margin_headroom / pending_margin
                open_scale *= margin_open_scale
                warnings.append(
                    f"gross margin scaled to {margin_open_scale:.4f}x for remaining opens "
                    f"to respect the {max_margin_utilization:.0%} margin-utilization cap"
                )

    if open_blocked_by_cap:
        for asset, *_ in open_candidates:
            if skipped_reduce_assets:
                warnings.append(
                    f"{asset}: open skipped because a prior reduce was below the venue minimum "
                    "and left no remaining risk cap headroom"
                )
            else:
                warnings.append(
                    f"{asset}: open skipped because existing exposure already reached the risk cap"
                )
        open_candidates = []

    desired_unstarved: dict[str, float] = {}
    for (
        asset,
        target_side,
        price,
        current_size,
        raw_size,
        unit_margin,
    ) in open_candidates:
        action = "OPEN" if current_size <= _EPS else "INCREASE"
        equity_debit = reserves[asset].debit
        budget_per_unit = unit_margin + max_margin_utilization * equity_debit
        scaled_raw_size = raw_size * open_scale
        spec = _spec(asset)
        size = scaled_raw_size if mirror_engine else spec.round_down_qty(scaled_raw_size)
        if not mirror_engine:
            if size <= 0.0:
                if open_scale < 1.0:
                    warnings.append(
                        f"{asset}: {action.lower()} skipped after risk-cap scaling "
                        "(below venue minimum)"
                    )
                continue
            rem_gross = (
                max(0.0, gross_limit - projected_gross)
                if gross_limit is not None
                else math.inf
            )
            rem_margin = max(0.0, margin_limit - projected_margin)
            max_allowed_size = min(
                rem_gross / (marks[asset] + gross_multiple * equity_debit),
                rem_margin / budget_per_unit if budget_per_unit > 0.0 else math.inf,
            )
            if size > max_allowed_size + _EPS:
                size = spec.round_down_qty(max_allowed_size)
                if size <= 0.0:
                    warnings.append(
                        f"{asset}: {action.lower()} skipped because remaining risk cap "
                        "headroom is below the venue minimum"
                    )
                    continue
            if not spec.is_tradeable(size, price, floor_usdt=min_rebalance_usdt):
                warnings.append(
                    f"{asset}: {action.lower()} of {size:.8g} below venue minimum "
                    f"({size * price:.2f} USDT); skipped"
                )
                continue
        desired_unstarved[asset] = (
            (current_size + size) * price * (1.0 if target_side == "long" else -1.0)
        )
        if block_new_risk:
            continue
        notional = size * price
        margin_needed = size * unit_margin
        fee = size * reserves[asset].fee
        if margin_needed + fee > available + _EPS:
            allowed = max(0.0, available)
            if allowed <= 0.0:
                warnings.append(f"{asset}: no available margin; {action.lower()} skipped")
                continue
            shrink = allowed / (margin_needed + fee)
            scaled_raw_size = size * shrink
            size = scaled_raw_size if mirror_engine else spec.round_down_qty(scaled_raw_size)
            if size <= 0.0:
                warnings.append(f"{asset}: no available margin; {action.lower()} skipped")
                continue
            if not mirror_engine and not spec.is_tradeable(
                size, price, floor_usdt=min_rebalance_usdt
            ):
                warnings.append(
                    f"{asset}: {action.lower()} scaled by available margin to "
                    f"{size:.8g} ({size * price:.2f} USDT) below venue minimum; skipped"
                )
                continue
            warnings.append(
                f"{asset}: {action.lower()} scaled to {size:.8g} by available margin"
            )
            notional = size * price
            margin_needed = size * unit_margin
            fee = size * reserves[asset].fee
        stop_loss: float | None = None
        if target_side == "short" and short_stop_loss_pct is not None:
            existing = positions.get(asset)
            existing_size = (
                existing.size
                if existing is not None and _side(existing) == "short"
                else 0.0
            )
            existing_entry = (
                existing.entry_price
                if existing is not None and existing_size > 0.0
                else 0.0
            )
            projected_size = existing_size + size
            projected_entry = (
                (existing_size * existing_entry + size * price) / projected_size
                if projected_size > _EPS
                else price
            )
            stop_loss = spec.round_up_price(
                projected_entry * (1.0 + float(short_stop_loss_pct))
            )
        orders.append(
            OrderIntent(
                asset=asset,
                symbol=spec.symbol,
                action=action,
                side="buy" if target_side == "long" else "sell",
                size=size,
                price=price,
                notional=notional,
                reduce_only=False,
                reason="rebalance to target",
                pos_side=target_side,
                stop_loss=stop_loss,
            )
        )
        _register_trade(
            asset=asset,
            price=price,
            size_delta=size,
            margin_delta=-(margin_needed + fee),
            fee=0.0,
            pnl=0.0,
        )
        projected_gross += size * marks[asset]
        projected_margin += margin_needed
        if gross_limit is not None:
            gross_limit -= size * gross_multiple * equity_debit
        margin_limit -= size * max_margin_utilization * equity_debit
        final_sides[asset] = target_side

    # Isolated-margin top-ups: the exchange posts notional / leverage, while
    # the track wants the side-specific buffer (51.5% by default for both sides).
    margin_intents: list[MarginIntent] = []
    ratchet_budget = max(0.0, min(available, margin_limit - projected_margin))
    expected_gross = 0.0
    expected_margin = 0.0
    # Use the simulated post-order sizes, not the pre-trade target weights.
    # This matters on maintenance-only days: same-side drift is deliberately
    # preserved, and a venue-minimum or gross-cap reduction may leave the
    # actual leg at a different notional than the frozen event.  Computing
    # margin from the frozen number would preview a top-up/removal that the
    # executor cannot safely apply to the actual position.
    effective_signed: dict[str, float] = {}
    for asset, size in final_sizes.items():
        eff_side = final_sides.get(asset)
        price = float(prices_all.get(asset, 0.0))
        if eff_side not in {"long", "short"} or size <= _EPS or price <= 0.0:
            continue
        assert eff_side is not None
        side = eff_side
        signed_notional = float(size) * price * (1.0 if side == "long" else -1.0)
        effective_signed[asset] = signed_notional
        entry_price = reserves[asset].entry if asset in reserves else price
        side_margin_ratio = margin_ratio_for_side(side)
        held_position = positions.get(asset)
        position_side = _side(held_position) if held_position is not None else None
        effective_mark = marks[asset]
        if held_position is None or position_side != side:
            effective_entry = entry_price
            projected_margin = size * entry_price * exchange_margin_ratio
        else:
            added_qty = max(0.0, float(size) - held_position.size)
            reduced_qty = max(0.0, held_position.size - float(size))
            if added_qty > _EPS and held_position.size > 0.0:
                effective_entry = (
                    held_position.size * held_position.entry_price + added_qty * entry_price
                ) / float(size)
            else:
                effective_entry = held_position.entry_price
            projected_margin = (
                held_position.margin
                + added_qty * entry_price * exchange_margin_ratio
                - (
                    held_position.margin * (reduced_qty / held_position.size)
                    if held_position.size > 0.0 and reduced_qty > _EPS
                    else 0.0
                )
            )
        target_margin = isolated_target_margin(
            qty=float(size),
            mark_price=effective_mark,
            entry_price=effective_entry,
            margin_ratio=side_margin_ratio, side=side,
            current_locked=projected_margin, leverage=leverage,
        )
        if side == "long" and effective_mark > effective_entry:
            optional = min(ratchet_budget, max(0.0, side_margin_ratio * size * effective_mark - target_margin))
            if optional > min_margin_delta:
                target_margin += optional
                ratchet_budget -= optional
                available -= optional
        # The opening budget credits the old leg's releasable surplus. Netting
        # it with the new deposit can hide the release or leave a sub-cent
        # excess locked. Show both transfers only for an actual increase.
        release = releasable_margin.get(asset, 0.0)
        if release > 0 and held_position is not None and size > held_position.size + _EPS:
            margin_intents.append(MarginIntent(
                asset=asset, symbol=specs[asset].symbol, pos_side=side,
                operation="remove", amount=release,
                reason="release existing isolated surplus before increase",
            ))
            projected_margin -= release
            # The executor never withdraws twice from a pre-released leg.
            # A very favorable fill may leave more posted than the new target.
            target_margin = max(target_margin, projected_margin)
        delta = target_margin - projected_margin
        expected_gross += size * effective_mark
        expected_margin += retained_margin(target_margin, projected_margin, min_margin_delta)
        if abs(delta) <= min_margin_delta:
            continue
        margin_intents.append(
            MarginIntent(
                asset=asset,
                symbol=specs[asset].symbol if asset in specs else str(asset).upper(),
                pos_side=side,
                operation="add" if delta > 0.0 else "remove",
                amount=abs(delta),
                reason=(
                    f"isolated margin to {side_margin_ratio:.1%} of "
                    f"{size * effective_mark:,.2f} USDT marked notional"
                ),
            )
        )

    # Partial maker fills can leave a remainder smaller than the venue minimum.
    # Rounding up is useful only when the overshoot is below half a lot. Reserve
    # that allowance once across the book, after funding all ordinary orders.
    if not mirror_engine:
        gross_left = math.inf if gross_limit is None else max(0.0, gross_limit - expected_gross)
        margin_left = max(0.0, margin_limit - expected_margin)
        for index, order in enumerate(orders):
            if order.reduce_only or order.stop_loss is not None:
                continue
            mark = marks[order.asset]
            opening = reserves[order.asset]
            unit_margin = isolated_target_margin(
                qty=1, mark_price=mark, entry_price=opening.entry, side=order.pos_side,
                margin_ratio=margin_ratio_for_side(order.pos_side),
            )
            unit_cost = unit_margin + opening.fee
            unit_debit = opening.debit
            unit_budget = unit_margin + max_margin_utilization * unit_debit
            unit_gross = mark + gross_multiple * unit_debit
            minimum = _spec(order.asset).minimum_tradeable_qty(order.price) or 0.0
            reserve = max(0.0, min(
                minimum / 2, gross_left / unit_gross, margin_left / unit_budget, available / unit_cost,
            ))
            orders[index] = replace(order, max_size=order.size + reserve)
            gross_left -= reserve * unit_gross
            margin_left -= reserve * unit_budget
            available -= reserve * unit_cost

    desired_target_notional = dict(effective_signed)
    if rebalance_to_target:
        for asset, unstarved_signed in desired_unstarved.items():
            desired_target_notional[asset] = unstarved_signed

    # A warning about book-level scaling is not evidence that every leg was
    # reduced. Preserve any missing/blocked leg's original event quantity.
    capped_assets = {
        order.asset for order in orders
        if order.asset in cap_sizes
        or (rebalance_to_target and min(gross_scale, margin_scale) < 1.0
            and order.asset in desired_signed and order.action != "CLOSE")
    }
    if open_scale < 1.0 or min(gross_scale, margin_scale) < 1.0:
        capped_assets.update(desired_unstarved)
    risk_cap_quantities = {
        asset: abs(desired_target_notional.get(asset, 0.0)) / prices_all[asset]
        for asset in sorted(capped_assets)
    }

    return ExecutionPlan(
        equity=float(account.equity),
        leverage=float(leverage),
        target_margin_ratio=float(max(long_margin_ratio, short_margin_ratio)),
        orders=orders,
        margin_intents=margin_intents,
        warnings=warnings,
        target_notional={asset: abs(value) for asset, value in effective_signed.items()},
        expected_gross_notional=float(expected_gross),
        expected_margin=float(expected_margin),
        signed_target_notional=dict(effective_signed),
        desired_target_notional=desired_target_notional,
        risk_cap_quantities=risk_cap_quantities,
        taker_fee_rate=taker_fee_rate,
    )


__all__ = [
    "AccountState",
    "ContractSpec",
    "ExecutionPlan",
    "MarginIntent",
    "OrderIntent",
    "PositionState",
    "build_execution_plan",
    "isolated_target_margin",
]
