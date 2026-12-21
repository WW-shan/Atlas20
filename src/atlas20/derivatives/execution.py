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
from dataclasses import dataclass, field
from typing import Any

import pandas as pd

from atlas20.derivatives.margin import initial_margin_ratio

_EPS = 1e-12
_DEC_EPS = Decimal("1e-9")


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
) -> float:
    """Compute uPnL-aware isolated margin target for an open leg.

    Bitget's isolated ``effective_margin = positionBalance + uPnL``.
    Setting ``target_margin = max(r * notional, r * notional - uPnL,
    r * abs(qty) * entry_price if short)`` preserves both the static 45%
    margin-buffer floor and the effective liquidation buffer when underwater
    or when a profitable short rallies back toward its +20% stop.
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
    return max(ratio * notional, ratio * notional - upnl, short_entry_floor)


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

    @classmethod
    def from_bitget_instrument(cls, row: Mapping[str, Any]) -> "ContractSpec":
        def _float(key: str) -> float:
            value = row.get(key, 0.0)
            try:
                return float(value)
            except (TypeError, ValueError):
                return 0.0

        precision_value = row.get("quantityPrecision")
        try:
            precision = int(precision_value) if precision_value not in (None, "") else None
        except (TypeError, ValueError):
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
        except (TypeError, ValueError):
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
            min_order_qty=_float("minOrderQty"),
            quantity_multiplier=_float("quantityMultiplier"),
            min_order_usdt=_float("minOrderAmount"),
            quantity_precision=precision,
            price_multiplier=price_multiplier,
            price_precision=price_precision,
        )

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

    def is_tradeable(self, qty: float, price: float, *, floor_usdt: float = 0.0) -> bool:
        if qty <= 0.0 or price <= 0.0:
            return False
        if self.min_order_qty > 0.0 and qty + 1e-12 < self.min_order_qty:
            return False
        return qty * price + 1e-9 >= self.minimum_notional(floor_usdt=floor_usdt)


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
    short_stop_loss_pct: float | None = None,
    taker_fee_rate: float = 0.0006,
    min_rebalance_usdt: float = 0.0,
    min_margin_delta: float = 0.01,
    mirror_engine: bool = False,
    rebalance_to_target: bool = True,
    target_quantities: Mapping[str, float] | None = None,
) -> ExecutionPlan:
    """Build signed long/short orders that move the account to the target.

    Target weights are signed relative to account equity.  Positive weights
    open or increase longs; negative weights open or increase shorts.  A
    direction flip is always expressed as close-first, then open, so the
    planner never relies on a venue's netting behaviour.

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
    if not math.isfinite(taker_fee_rate) or taker_fee_rate < 0.0:
        raise ValueError("taker_fee_rate must be finite and non-negative")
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
    # Conservative portfolio margin ratio for a mixed book.  The live track
    # currently uses the same 50% buffer on both sides, but keeping the maximum
    # here means a future asymmetric book cannot exceed the margin cap through
    # the maintenance-only gross guard.
    portfolio_margin_ratio = max(long_margin_ratio, short_margin_ratio)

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
            if abs(weight) <= _EPS:
                continue
            if asset not in prices or not (float(prices[asset]) > 0.0):
                warnings.append(f"{asset}: no usable price; target dropped")
                continue
            if asset not in specs and not mirror_engine:
                warnings.append(f"{asset}: no contract spec; target dropped")
                continue
            desired_signed[str(asset)] = weight * account.equity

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
    if required_margin > max_margin_utilization * account.equity:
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

    def _spec(asset: str) -> ContractSpec:
        if asset in specs:
            return specs[asset]
        if mirror_engine:
            return ContractSpec(symbol=str(asset).upper())
        raise KeyError(asset)

    def _side(position: PositionState) -> str:
        return "short" if str(position.side).lower() == "short" else "long"

    maintenance_target_sizes: dict[str, float] = {}
    if not rebalance_to_target and max_gross_exposure is not None:
        actual_gross = sum(
            position.size * float(prices_all.get(asset, 0.0))
            for asset, position in positions.items()
            if float(prices_all.get(asset, 0.0)) > 0.0
        )
        gross_cap_notional = float(max_gross_exposure)
        # A gross cap of 1.75x and a portfolio margin cap of 0.90 are not
        # independent when every leg carries a 51.5% isolated buffer:
        # 0.90 / 0.515 = 1.74757x is the actual executable gross ceiling.
        # Using only the gross multiple would leave a day's book between those
        # two numbers untouched and then fail the independent live audit.
        if account.equity > 0.0 and portfolio_margin_ratio > 0.0:
            gross_cap_notional = min(
                gross_cap_notional,
                max_margin_utilization * account.equity / portfolio_margin_ratio,
            )
        if actual_gross > gross_cap_notional + _EPS:
            maintenance_scale = gross_cap_notional / actual_gross
            warnings.append(
                "actual gross risk reduced to the "
                f"{gross_cap_notional:,.2f} USDT hard cap "
                f"(scale {maintenance_scale:.4f}x)"
            )
            for asset, position in positions.items():
                price = float(prices_all.get(asset, 0.0))
                if price <= 0.0:
                    continue
                raw_target_size = position.size * maintenance_scale
                maintenance_target_sizes[asset] = (
                    raw_target_size
                    if mirror_engine
                    else _spec(asset).round_down_qty(raw_target_size)
                )

    orders: list[OrderIntent] = []
    available = float(account.available_margin)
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
        cap_target_size = maintenance_target_sizes.get(asset)
        cap_forced = False
        if same_side and not rebalance_to_target:
            if cap_target_size is None or cap_target_size >= position.size - 1e-12:
                continue
            target_signed = float(cap_target_size) * price
            cap_forced = True
        if same_side and abs(target_signed) / price >= position.size - 1e-12:
            continue
        action = "REDUCE" if same_side else "CLOSE"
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
            if action == "REDUCE" and not spec.is_tradeable(
                size, price, floor_usdt=min_rebalance_usdt
            ):
                if cap_forced:
                    step = max(
                        float(spec.quantity_multiplier),
                        float(spec.min_order_qty),
                        0.0,
                    )
                    required_notional = max(
                        float(spec.minimum_notional(floor_usdt=min_rebalance_usdt)),
                        float(spec.min_order_qty) * price,
                    )
                    if math.isfinite(step) and step > 0.0:
                        steps = max(1, int(math.ceil(required_notional / price / step - 1e-12)))
                        minimum_size = spec.round_down_qty(steps * step)
                        if not spec.is_tradeable(
                            minimum_size, price, floor_usdt=min_rebalance_usdt
                        ):
                            minimum_size = spec.round_down_qty(minimum_size + step)
                        if minimum_size > 0.0:
                            size = min(position.size, minimum_size)
                    else:
                        size = position.size
                        warnings.append(
                            f"{asset}: no valid quantity step for a gross-cap reduction; "
                            "closing the full leg"
                        )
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
    for held_asset, held_size in final_sizes.items():
        held_side = final_sides.get(held_asset)
        held_price = float(prices_all.get(held_asset, 0.0))
        if held_side not in {"long", "short"} or held_size <= _EPS or held_price <= 0.0:
            continue
        leg_notional = float(held_size) * held_price
        held_pos = positions.get(held_asset)
        held_entry = (
            held_pos.entry_price
            if held_pos is not None and _side(held_pos) == held_side
            else held_price
        )
        surviving_target_margin = isolated_target_margin(
            qty=held_size,
            mark_price=held_price,
            entry_price=held_entry,
            margin_ratio=margin_ratio_for_side(held_side),
            side=held_side,
        )
        projected_gross += leg_notional
        projected_margin += surviving_target_margin
        if not mirror_engine and held_pos is not None and _side(held_pos) == held_side:
            remaining_leg_margin = (
                held_pos.margin * (held_size / held_pos.size)
                if held_pos.size > 0.0
                else held_pos.margin
            )
            release_floor = max(
                surviving_target_margin,
                leg_notional * exchange_margin_ratio,
            )
            excess_margin = remaining_leg_margin - release_floor
            if excess_margin > min_margin_delta:
                available += excess_margin

    gross_limit = float(max_gross_exposure) if max_gross_exposure is not None else None
    margin_limit = (
        float(max_margin_utilization) * float(account.equity)
        if account.equity > 0.0
        else 0.0
    )

    # Open or increase only after reductions have settled.  A flip is already
    # represented as CLOSE then OPEN, never as a negative-size order.  On a
    # day without a new target event, an absent leg is deliberately not
    # re-created from the stale book.
    open_candidates: list[tuple[str, str, float, float, float, float]] = []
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
        open_candidates.append(
            (
                asset,
                target_side,
                price,
                current_size,
                raw_size,
                margin_ratio_for_side(target_side),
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
            raw_size * price for _, _, price, _, raw_size, _ in open_candidates
        )
        pending_margin = sum(
            raw_size * price * side_ratio
            for _, _, price, _, raw_size, side_ratio in open_candidates
        )
        if gross_headroom <= _EPS or margin_headroom <= _EPS:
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
        side_margin_ratio,
    ) in open_candidates:
        action = "OPEN" if current_size <= _EPS else "INCREASE"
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
            max_allowed_notional = min(
                rem_gross,
                rem_margin / side_margin_ratio if side_margin_ratio > 0.0 else math.inf,
            )
            if size * price > max_allowed_notional + _EPS:
                size = spec.round_down_qty(max_allowed_notional / price)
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
        notional = size * price
        margin_needed = notional * side_margin_ratio
        fee = notional * taker_fee_rate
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
            margin_needed = notional * side_margin_ratio
            fee = notional * taker_fee_rate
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
        projected_gross += notional
        projected_margin += margin_needed
        final_sides[asset] = target_side

    # Isolated-margin top-ups: the exchange posts notional / leverage, while
    # the track wants the side-specific buffer (51.5% by default for both sides).
    margin_intents: list[MarginIntent] = []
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
        final_notional = abs(signed_notional)
        side_margin_ratio = margin_ratio_for_side(side)
        held_position = positions.get(asset)
        position_side = _side(held_position) if held_position is not None else None
        if held_position is None or position_side != side:
            effective_entry = price
            effective_mark = price
            projected_margin = final_notional * exchange_margin_ratio
        else:
            added_qty = max(0.0, float(size) - held_position.size)
            reduced_qty = max(0.0, held_position.size - float(size))
            if added_qty > _EPS and held_position.size > 0.0:
                effective_entry = (
                    held_position.size * held_position.entry_price + added_qty * price
                ) / float(size)
            else:
                effective_entry = held_position.entry_price
            effective_mark = (
                held_position.mark_price
                if added_qty <= _EPS
                and reduced_qty <= _EPS
                and held_position.mark_price > 0.0
                else price
            )
            projected_margin = (
                held_position.margin
                + added_qty * price * exchange_margin_ratio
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
            margin_ratio=side_margin_ratio,
            side=side,
        )
        delta = target_margin - projected_margin
        expected_gross += final_notional
        expected_margin += target_margin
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
                    f"{final_notional:,.2f} USDT notional"
                ),
            )
        )

    desired_target_notional = dict(effective_signed)
    if rebalance_to_target:
        for asset, unstarved_signed in desired_unstarved.items():
            desired_target_notional[asset] = unstarved_signed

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
