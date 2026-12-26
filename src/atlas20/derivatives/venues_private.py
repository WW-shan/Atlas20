"""USDT perpetual execution adapters for the Atlas20 live executor.

Use create_live_trading_client with dry_run=True for a local paper book.
Private clients are read-only unless allow_live_orders=True. Bitget uses the
existing UTA implementation. Gate and Binance create separate protective
orders after confirmed fills, so those entries and stops are not atomic.

Pass native instrument rows in contracts, keyed by canonical symbol (e.g.
SHIBUSDT -> {"symbol": "1000SHIBUSDT", ...}). Prices and quantities at the
public boundary are always per base coin and in base coins respectively.
Gate and OKX require instrument metadata. Supply the whole trading universe
for Binance history, which is symbol-scoped. Keep one client per executor.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Mapping, Sequence
from copy import copy, deepcopy
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
from typing import Any, Protocol
from urllib.parse import urlencode, urlsplit

import requests

from atlas20.derivatives.account import (
    MARK_PRICE_TRIGGER,
    UTA_CATEGORY,
    BitgetCredentials,
    BitgetPrivateClient,
    account_fingerprint,
)
from atlas20.derivatives.bitget import BitgetAPIError
from atlas20.derivatives.live_executor import LiveTradingClient
from atlas20.derivatives.mapping import bitget_active
from atlas20.derivatives.venues_public import (
    VenueContractMeta,
    _crypto_contract,
    _gate_decimal,
    _gate_step,
    _limit_notional,
    _lot_rules,
    _multiplier,
    _native_base,
    _symbol,
)

Row = dict[str, Any]


class _Instrument(Protocol):
    """Structural subset of the public VenueContractMeta, without importing its HTTP client."""

    @property
    def venue(self) -> str: ...

    @property
    def symbol(self) -> str: ...

    @property
    def base_asset(self) -> str: ...

    @property
    def price_divisor(self) -> float: ...

    @property
    def contract_multiplier(self) -> float: ...

    @property
    def qty_step(self) -> float: ...

    @property
    def tick_size(self) -> float: ...

    @property
    def min_qty(self) -> float: ...

    @property
    def is_active(self) -> bool: ...

    @property
    def raw(self) -> Row: ...


Contracts = (
    Mapping[str, Mapping[str, Any] | _Instrument]
    | Sequence[Mapping[str, Any] | _Instrument]
)
_URLS = {
    "binance": "https://fapi.binance.com",
    "gate": "https://api.gateio.ws",
    "bybit": "https://api.bybit.com",
    "okx": "https://www.okx.com",
}
_BINANCE_RESTRICTIONS = "/sapi/v1/account/apiRestrictions"


class LiveOrderSafetyError(RuntimeError):
    """A private mutation was attempted without explicit live authorization."""


class VenueAPIError(BitgetAPIError):
    """Keep the executor's ambiguous-submission recovery path intact."""

    def __init__(self, venue: str, path: str, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"{venue} {path} {code} {message}")


def _require_live(enabled: bool) -> None:
    if enabled is not True:
        raise LiveOrderSafetyError("private mutation requires allow_live_orders=True")


def _venue(name: str) -> str:
    name = name.strip().lower()
    if name != "bitget" and name not in _URLS:
        raise ValueError(f"unsupported trading venue {name!r}")
    return name


def _first(row: Mapping[str, Any], *names: str, default: Any = None) -> Any:
    return next((row[k] for k in names if row.get(k) not in (None, "")), default)


def venue_account_fingerprint(venue: str, account_info: Mapping[str, Any]) -> str:
    venue = _venue(venue)
    if venue == "bitget":
        return account_fingerprint(account_info)
    identity = str(
        _first(
            account_info,
            "userId",
            "accountId",
            "uid",
            "userID",
            "user",
            "accountAlias",
            default="",
        )
    ).strip()
    if not identity:
        raise ValueError(f"{venue} account has no stable identifier")
    return f"{venue}:{hashlib.sha256(identity.encode()).hexdigest()[:16]}"


def _number(value: Any) -> Decimal:
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"invalid decimal {value!r}") from exc
    if not number.is_finite():
        raise ValueError("non-finite decimal")
    return number


def _positive(value: Any, field: str) -> Decimal:
    result = _number(value)
    if result <= 0:
        raise ValueError(f"{field} must be positive")
    return result


def _fmt(value: Decimal) -> str:
    raw = format(value, "f")
    return raw.rstrip("0").rstrip(".") if "." in raw else raw


def _flag(value: Any) -> bool:
    if str(value).lower() in {"true", "1", "yes"}:
        return True
    if str(value).lower() in {"false", "0", "no"}:
        return False
    raise ValueError(f"invalid boolean {value!r}")


def _rows(value: Any) -> list[Row]:
    if not isinstance(value, list) or not all(isinstance(r, dict) for r in value):
        raise ValueError("expected an array of objects")
    return value


def _string_list(value: Any) -> bool:
    return isinstance(value, list) and all(
        isinstance(item, str) and item and item.strip() == item for item in value
    )


def _one(rows: Any) -> Row:
    values = _rows(rows)
    if len(values) != 1:
        raise ValueError(f"expected one result, got {len(values)}")
    return values[0]


def _balances(equity: Any, available: Any, balance: Any) -> Row:
    free = _fmt(_number(available))
    return {
        "usdtEquity": _fmt(_number(equity)),
        "available": free,
        "assets": [
            {"coin": "USDT", "available": free, "balance": _fmt(_number(balance))}
        ],
    }


def _account(uid: Any, *, writable: bool | None = None, mode: str = "isolated") -> Row:
    return {
        "userId": str(uid or ""),
        "accountMode": "USDT",
        "marginMode": mode,
        "permissionsKnown": writable is not None,
        "permissions": ["futures"] if writable else ([] if writable is False else None),
        "permType": "read_and_write"
        if writable
        else ("read_only" if writable is False else "unknown"),
    }


def _rates(maker: Any, taker: Any) -> Row:
    return {"makerFeeRate": _fmt(_number(maker)), "takerFeeRate": _fmt(_number(taker))}


def _mode(dual: bool) -> str:
    return "hedge_mode" if dual else "one_way_mode"


def _validate_symbol(symbol: str) -> str:
    symbol = symbol.upper()
    if not re.fullmatch(r"[A-Z0-9]+USDT", symbol):
        raise ValueError(f"invalid USDT symbol {symbol!r}")
    return symbol


@dataclass(frozen=True)
class _Contract:
    symbol: str
    native: str
    unit: Decimal
    price_factor: Decimal
    step: Decimal
    minimum: Decimal
    tick: Decimal
    market_step: Decimal
    market_minimum: Decimal
    active: bool
    maximum: Decimal | None
    market_maximum: Decimal | None
    decimal_size: bool = False
    max_limit_notional_usd: Decimal | None = None
    fee_group: str = ""
    min_notional: Decimal = Decimal(0)

    @classmethod
    def parse(cls, venue: str, key: str, row: Mapping[str, Any]) -> _Contract:
        required = {
            "binance": {
                "contractType": "PERPETUAL",
                "marginAsset": "USDT",
                "quoteAsset": "USDT",
            },
            "bybit": {
                "contractType": "LinearPerpetual",
                "quoteCoin": "USDT",
                "settleCoin": "USDT",
            },
            "okx": {
                "instType": "SWAP",
                "ctType": "linear",
                "settleCcy": "USDT",
                "quoteCcy": "USDT",
            },
            "gate": {"type": "direct", "settle": "USDT"},
            "bitget": {
                "symbolType": "perpetual",
                "quoteCoin": "USDT",
                "settleCoin": "USDT",
                "productType": "USDT-FUTURES",
            },
        }[venue]
        for name, expected in required.items():
            if (
                row.get(name) not in (None, "")
                and str(row[name]).upper() != expected.upper()
            ):
                raise ValueError(f"unsupported {venue} product or settlement: {name}")
        if not key.isascii():
            raise ValueError("unsupported non-ASCII symbol")
        key = key.upper().replace("-USDT-SWAP", "USDT").replace("_USDT", "USDT")
        symbol = _validate_symbol(str(row.get("canonical_symbol", key)))
        default = symbol
        if venue == "gate":
            default = symbol[:-4] + "_USDT"
        if venue == "okx":
            default = symbol[:-4] + "-USDT-SWAP"
        native = str(
            _first(
                row,
                "venue_symbol",
                "instId",
                "contract",
                "name",
                "symbol",
                default=default,
            )
        ).upper()
        native = _symbol(venue, native)
        suffix = {"gate": "_USDT", "okx": "-USDT-SWAP"}.get(venue, "USDT")
        native_base = native.removesuffix(suffix)
        base, divisor = _native_base(venue, native)
        if symbol[:-4] not in {base, native_base}:
            raise ValueError("canonical symbol does not match native asset")
        symbol = _validate_symbol(base + "USDT")
        factor = _positive(divisor, "price divisor")
        for name in ("price_divisor", "base_multiplier", "multiplier"):
            if name in row and _positive(row[name], name) != factor:
                raise ValueError("inconsistent bundle divisor")
        unit = _multiplier(venue, row, 0 if venue in {"gate", "okx"} else 1)
        filters = {r["filterType"]: r for r in _rows(row.get("filters", []))}
        lot = filters.get("LOT_SIZE", row.get("lotSizeFilter", {}))
        price = filters.get("PRICE_FILTER", row.get("priceFilter", {}))
        step = _first(
            lot,
            "stepSize",
            "qtyStep",
            default=_first(
                row,
                "stepSize",
                "qtyStep",
                "qty_step",
                "quantity_multiplier",
                "sizeMultiplier",
                default=0,
            ),
        )
        minimum = _first(
            lot,
            "minQty",
            "minOrderQty",
            default=_first(row, "minQty", "minOrderQty", "min_order_qty", default=0),
        )
        tick = _first(
            price,
            "tickSize",
            default=_first(
                row,
                "tickSize",
                "tickSz",
                "order_price_round",
                "tick_size",
                "price_multiplier",
                default=0,
            ),
        )
        if venue == "gate":
            step = _gate_step(row)
            minimum = row.get("order_size_min", 1)
        elif venue == "okx":
            step = _positive(row.get("lotSz", 1), "lotSz")
            minimum = _positive(row.get("minSz", step), "minSz")
            if row.get("ctValCcy") and row["ctValCcy"] not in {base, native_base}:
                raise ValueError("expected a base-denominated linear OKX contract")
        elif venue == "bitget":
            bundled = native_base != base
            if bundled and not row.get("baseCoin"):
                raise ValueError("Bitget bundled contract is missing baseCoin")
            if row.get("baseCoin") and str(row["baseCoin"]) not in {native_base, base}:
                raise ValueError("Bitget base does not match native symbol")
            if bundled and _multiplier(venue, row, 1) != 1:
                raise ValueError(
                    "Bitget bundle multiplier conflicts with native symbol"
                )
            for name in ("unit", "base_units_per_contract", "baseUnitsPerContract"):
                if name in row and _positive(row[name], name) != factor:
                    raise ValueError("Bitget unit conflicts with native symbol bundle")
            if "priceEndStep" in row or "pricePlace" in row:
                tick = _positive(row.get("priceEndStep", 1), "priceEndStep").scaleb(
                    -int(row.get("pricePlace", 0))
                )
        grid = _lot_rules(venue, row, step, minimum)
        min_filter = filters.get("MIN_NOTIONAL", filters.get("NOTIONAL", {}))
        notional = _number(
            _first(
                min_filter,
                "notional",
                "minNotional",
                default=_first(
                    lot,
                    "minNotionalValue",
                    default=_first(
                        row, "minTradeUSDT", "minNotional", "min_notional", default=0
                    ),
                ),
            )
        )
        if venue == "gate" and "order_value_min" in row:
            notional = max(notional, _number(row["order_value_min"]))
        if notional < 0:
            raise ValueError("negative minimum notional")
        if _number(tick) < 0:
            raise ValueError("negative price tick")
        active = _flag(row.get("is_active", True)) and _crypto_contract(venue, row)
        if venue == "okx":
            active = active and row.get("state", "live") == "live"
        elif venue == "gate":
            active = (
                active
                and row.get("status", "trading") == "trading"
                and not _flag(row.get("in_delisting", False))
            )
        elif venue == "bitget":
            active = active and bitget_active(row)
        elif venue in {"binance", "bybit"}:
            active = (
                active
                and str(row.get("status", "trading")).lower() == "trading"
                and min(grid.step, grid.minimum, _number(tick)) > 0
            )
        return cls(
            symbol,
            native,
            unit * factor,
            factor,
            grid.step,
            grid.minimum,
            _number(tick),
            grid.market_step,
            grid.market_minimum,
            active,
            grid.maximum,
            grid.market_maximum,
            venue == "gate" and _gate_decimal(row),
            _limit_notional(row),
            str(_first(row, "groupId", "feeGroup", default="")),
            notional,
        )

    @property
    def max_market_order_qty(self) -> Decimal | None:
        return (
            self.market_maximum * self.unit if self.market_maximum is not None else None
        )

    def size(self, qty: Any, *, market: bool = False) -> Decimal:
        step = self.market_step if market else self.step
        minimum = self.market_minimum if market else self.minimum
        base = _positive(qty, "quantity")
        if not step:
            raise ValueError(f"missing quantity grid for {self.native}")
        size = (base // (self.unit * step)) * step
        if size <= 0 or size < minimum:
            raise ValueError(f"{self.native} quantity below minimum contract size")
        maximum = self.market_maximum if market else self.maximum
        if maximum is not None and size > maximum:
            raise ValueError(f"{self.native} quantity above maximum contract size")
        return size

    def check_notional(self, size: Decimal, price: Decimal, reducing: bool) -> None:
        value = size * self.unit * price / self.price_factor
        if (
            self.max_limit_notional_usd is not None
            and value > self.max_limit_notional_usd
        ):
            raise ValueError("rounded limit notional above maximum")
        if not reducing and value < self.min_notional:
            raise ValueError("rounded order notional below minimum")

    def stop_size(self, qty: Any) -> Decimal:
        size = self.size(qty, market=True)
        if size * self.unit != _number(qty):
            raise ValueError("protective quantity must cover exact executable lots")
        return size

    def price(self, value: Any, side: str) -> Decimal:
        raw = _positive(value, "price") * self.price_factor
        if self.tick:
            rounding = ROUND_FLOOR if side == "buy" else ROUND_CEILING
            raw = (raw / self.tick).to_integral_value(rounding=rounding) * self.tick
        return _positive(raw, "rounded price")

    def base_price(self, value: Any) -> str:
        return _fmt(_number(value or 0) / self.price_factor)


def _position(
    c: _Contract,
    size: Any,
    *,
    entry: Any,
    mark: Any,
    leverage: Any,
    margin: Any,
    isolated: bool,
    pnl: Any,
    liquidation: Any = None,
    side: str = "",
    funding: Any = None,
    position_id: Any = None,
    created: Any = None,
    updated: Any = None,
) -> Row:
    qty = _number(size) * c.unit
    leg = side if side in {"long", "short"} else ("short" if qty < 0 else "long")
    return {
        "symbol": c.symbol,
        "total": _fmt(abs(qty)),
        "holdSide": leg,
        "posSide": leg,
        "avgPrice": c.base_price(entry),
        "markPrice": c.base_price(mark),
        "liquidationPrice": c.base_price(liquidation)
        if liquidation not in (None, "")
        else None,
        "totalFunding": _funding(funding),
        "positionId": str(position_id) if position_id is not None else None,
        "createdTime": created,
        "updatedTime": updated,
        "quantityMultiplier": _fmt(c.market_step * c.unit),
        "priceMultiplier": _fmt(c.tick / c.price_factor),
        "leverage": leverage,
        "marginMode": "isolated" if isolated else "cross",
        "positionBalance": margin if isolated else None,
        "configSide": side if side in {"long", "short"} else None,
        "unrealizedPL": pnl,
        "unrealisedPnl": pnl,
    }


def _status(value: str, executed: Decimal) -> str:
    state = value.lower().replace("_", "")
    if state == "filled":
        return "filled"
    if state in {
        "expired",
        "expiredinmatch",
        "canceled",
        "cancelled",
        "rejected",
        "deactivated",
        "partiallyfilledcanceled",
        "partiallyfilledcancelled",
        "mcanceled",
        "failed",
    }:
        return "cancelled"
    return "partially_filled" if executed else "live"


def _funding(value: Any) -> str | None:
    return None if value in (None, "") else _fmt(_number(value))


def _gate_ms(row: Row, *names: str) -> int | None:
    for key in names:
        if row.get(key + "_ms") not in (None, "", 0, "0"):
            return int(_number(row[key + "_ms"]))
        if row.get(key) not in (None, "", 0, "0"):
            return int(_number(row[key]) * 1000)
    return None


def _in_window(value: Any, start: int | None, end: int | None) -> bool:
    if start is None and end is None:
        return True
    if value in (None, ""):
        raise ValueError("history timestamp missing")
    return (start is None or int(value) >= start) and (end is None or int(value) <= end)


def _unique_orders(rows: Iterable[Row]) -> list[Row]:
    unique: dict[tuple[str, str], Row] = {}
    for row in rows:
        key = row["symbol"], row["orderId"]
        if unique.setdefault(key, row) != row:
            raise ValueError(f"conflicting order history for {key}")
    return list(unique.values())


@dataclass
class _Fees:
    details: list[Row] = field(default_factory=list)
    pending: bool = False

    def add(
        self, amount: Any, coin: Any, *, invert: bool = False, optional: bool = False
    ) -> None:
        if optional and amount in (None, ""):
            return
        try:
            value = _number(amount)
        except (ValueError, ArithmeticError):
            self.pending = True
            return
        if optional and not value:
            return
        if not isinstance(coin, str) or not coin.strip():
            self.pending = True
            return
        self.details.append(
            {"fee": _fmt(-value if invert else value), "feeCoin": coin.strip().upper()}
        )

    def add_gate(self, row: Row) -> None:
        # Only the ordinary fee on /futures/usdt is in the settlement currency.
        self.add(
            row.get("fee"),
            _first(row, "fee_currency", "fee_asset", "fee_coin", default="USDT"),
        )
        self.add(row.get("point_fee"), "POINT", optional=True)
        self.add(row.get("gt_fee"), "GT", optional=True)


def _trade_fees(
    rows: list[Row],
    order_id: str,
    expected: Decimal,
    *,
    amount: str,
    size: str,
    identity: str = "orderId",
    currency: str = "",
    native: str,
) -> _Fees:
    evidence = _Fees()
    seen: dict[str, Row] = {}
    covered = Decimal(0)
    for trade in rows:
        if (
            str(trade.get(identity) or "") != order_id
            or _first(trade, "symbol", "contract", default=native) != native
        ):
            continue
        execution = str(_first(trade, "execId", "id", "tradeId", default=""))
        if execution and execution in seen:
            if seen[execution] != trade:
                raise ValueError("conflicting duplicate execution")
            continue
        seen[execution] = trade
        try:
            qty = abs(_number(trade.get(size)))
        except (ValueError, ArithmeticError):
            evidence.pending = True
            continue
        if not qty:
            evidence.pending = True
            continue
        covered += qty
        if identity == "order_id":
            evidence.add_gate(trade)
        else:
            evidence.add(trade.get(amount), trade.get(currency))
    if covered > expected:
        return _Fees(pending=True)
    evidence.pending |= covered != expected
    return evidence


def _fee_evidence(load: Callable[[], _Fees]) -> _Fees:
    # A lagging or unavailable execution feed must not hide a working order.
    try:
        return load()
    except (
        VenueAPIError,
        requests.RequestException,
        TimeoutError,
        ValueError,
        TypeError,
        KeyError,
        ArithmeticError,
    ):
        return _Fees(pending=True)


def _fee_summary(fees: _Fees, executed: Decimal) -> Row:
    totals: dict[str, Decimal] = {}
    for item in fees.details:
        coin = item["feeCoin"]
        totals[coin] = totals.get(coin, Decimal(0)) + _number(item["fee"])
    usdt = totals.pop("USDT", None)
    pending = bool(executed and (fees.pending or not fees.details))
    return {
        "feeDetail": fees.details,
        "fee_pending": pending,
        "fee_reconciled": not pending and not totals,
        "fee": None if usdt is None else _fmt(usdt),
        "feeCoin": None if usdt is None else "USDT",
        "fee_usdt": float(usdt) if usdt is not None else None,
        "fee_valuation_incomplete": pending or bool(totals),
        "unvalued_fees": {coin: float(value) for coin, value in totals.items()},
    }


def _strategy(
    c: _Contract,
    oid: Any,
    client: str,
    side: str,
    size: Any,
    trigger: Any,
    *,
    mark: bool = True,
    market: bool = True,
    loss: bool = True,
    reducing: bool = True,
) -> Row:
    if not oid or side not in {"buy", "sell"}:
        raise ValueError("invalid conditional order identity or direction")
    grid = {
        "quantityMultiplier": _fmt(c.market_step * c.unit),
        "priceMultiplier": _fmt(c.tick / c.price_factor),
    }
    # A conditional entry must never count as protection for a short.
    if not reducing:
        return {
            **grid,
            "symbol": c.symbol,
            "orderId": str(oid),
            "clientOid": client,
            "side": side,
            "posSide": "long" if side == "buy" else "short",
            "reduceOnly": False,
            "qty": _fmt(abs(_number(size)) * c.unit),
            "orderStatus": "live",
            "strategyType": "trigger",
            "triggerPrice": c.base_price(trigger),
        }
    return {
        **grid,
        "symbol": c.symbol,
        "orderId": str(oid),
        "clientOid": client,
        "side": side,
        "posSide": "short" if side == "buy" else "long",
        "reduceOnly": True,
        "qty": _fmt(abs(_number(size)) * c.unit),
        "orderStatus": "live",
        "strategyType": "stop_loss" if loss else "take_profit",
        "stopLoss" if loss else "takeProfit": c.base_price(trigger),
        "slTriggerBy": MARK_PRICE_TRIGGER if mark else "last",
        "slOrderType": "market" if market else "limit",
    }


def _check_wire(venue: str, wire: str) -> None:
    pattern = {
        "binance": r"[A-Za-z0-9._:/-]{1,36}",
        "gate": r"t-[A-Za-z0-9_.-]{1,28}",
        "bybit": r"[A-Za-z0-9_-]{1,36}",
        "okx": r"[A-Za-z0-9]{1,32}",
        "bitget": r"[A-Za-z0-9_.-]{1,64}",
    }[venue]
    if not isinstance(wire, str) or not re.fullmatch(pattern, wire):
        raise ValueError(f"invalid persisted client identity for {venue}")


def wire_client_oid(venue: str, logical_oid: str) -> str:
    """Deterministic exchange identity, including Gate's required text prefix."""
    venue = _venue(venue)
    if venue == "bitget":
        return logical_oid
    oid = logical_oid
    if not oid:
        return ""
    prefix, limit, pattern = "", 36, r"[^A-Za-z0-9_-]"
    if venue == "gate":
        prefix, limit = "t-", 26
    elif venue == "okx":
        limit, pattern = 32, r"[^A-Za-z0-9]"
    safe = re.sub(pattern, "", oid)
    if safe != oid or len(safe) > limit:
        safe = safe[: limit - 10] + hashlib.sha256(oid.encode()).hexdigest()[:10]
    return prefix + safe


# Preserve the original adapter entry point for callers replaying old receipts.
_wire_id = wire_client_oid


def _stop_client(venue: str, *parts: object) -> str:
    seed = "|".join(map(str, parts))
    return wire_client_oid(
        venue, "a20sl" + hashlib.sha256(seed.encode()).hexdigest()[:20]
    )


@dataclass(frozen=True)
class _Order:
    contract: _Contract
    side: str
    size: Decimal
    price: Decimal | None
    tif: str
    reduce: bool
    client: str
    stop: Decimal | None
    take_profit: bool = False
    margin_mode: str = "isolated"

    @property
    def opposite(self) -> str:
        return "sell" if self.side == "buy" else "buy"

    @property
    def signed_size(self) -> int | str:
        if self.contract.decimal_size:
            return _fmt(self.size if self.side == "buy" else -self.size)
        if self.size < 1 or self.size != self.size.to_integral_value():
            raise ValueError("Gate requires a positive integer contract count")
        return int(self.size) if self.side == "buy" else -int(self.size)


def _validate_stop(trigger: str, order_type: str) -> None:
    if trigger != MARK_PRICE_TRIGGER or order_type != "market":
        raise ValueError("only mark-price market protection is supported")


class _Catalog:
    venue: str

    def _load_catalog(self, contracts: Contracts | None) -> None:
        self._contracts: dict[str, _Contract] = {}
        self._native: dict[str, _Contract] = {}
        instruments: Mapping[str, Mapping[str, Any] | _Instrument]
        if isinstance(contracts, Mapping):
            instruments = contracts
        else:
            indexed: dict[str, Mapping[str, Any] | _Instrument] = {}
            for meta in contracts or ():
                if isinstance(meta, Mapping):
                    if self.venue != "bitget":
                        raise ValueError(
                            "raw contract lists are only supported for Bitget"
                        )
                    key = str(
                        _first(
                            meta,
                            "canonical_symbol",
                            "symbol",
                            "venue_symbol",
                            "instId",
                            default="",
                        )
                    )
                    if not key:
                        raise ValueError("Bitget contract list row is missing symbol")
                else:
                    key = meta.symbol
                if key in indexed:
                    raise ValueError("ambiguous canonical symbol")
                indexed[key] = meta
            instruments = indexed
        for key, meta in instruments.items():
            row: Mapping[str, Any]
            if isinstance(meta, Mapping):
                row = meta
            else:
                if meta.venue != self.venue:
                    raise ValueError("contract belongs to another venue")
                fields: Row = {
                    "venue_symbol": meta.symbol,
                    "canonical_symbol": meta.base_asset + "USDT",
                    "price_divisor": meta.price_divisor,
                    "contract_multiplier": meta.contract_multiplier,
                    "qty_step": meta.qty_step,
                    "tick_size": meta.tick_size,
                    "min_order_qty": meta.min_qty,
                    "min_notional": getattr(meta, "min_notional", 0),
                    "is_active": meta.is_active,
                }
                if self.venue == "gate":
                    fields.update(
                        quanto_multiplier=meta.contract_multiplier,
                        order_size_min=meta.min_qty,
                        order_size_round=meta.qty_step,
                    )
                elif self.venue == "okx":
                    fields.update(
                        ctVal=meta.contract_multiplier,
                        ctMult=1,
                        lotSz=meta.qty_step,
                        minSz=meta.min_qty,
                    )
                row = {
                    **fields,
                    **meta.raw,
                    "venue_symbol": meta.symbol,
                    "canonical_symbol": meta.base_asset + "USDT",
                    "is_active": meta.is_active,
                    "price_divisor": meta.price_divisor,
                }
            if (
                not key.isascii()
                or not str(
                    _first(
                        row,
                        "venue_symbol",
                        "instId",
                        "contract",
                        "name",
                        "symbol",
                        default=key,
                    )
                ).isascii()
            ):
                continue
            c = _Contract.parse(self.venue, key, row)
            if c.native in self._native:
                raise ValueError("ambiguous instrument metadata")
            previous = self._contracts.get(c.symbol)
            if previous:
                # Delisted Binance bundles can share a ticker with the plain
                # instrument. Retain the bundle under its exact native ID.
                if self.venue != "binance" or (previous.active and c.active):
                    raise ValueError("ambiguous instrument metadata")
                if c.native != c.symbol and not c.active:
                    c = replace(c, symbol=c.native)
                elif previous.native != previous.symbol and not previous.active:
                    bundle = replace(previous, symbol=previous.native)
                    self._contracts[bundle.symbol] = self._native[bundle.native] = (
                        bundle
                    )
                else:
                    raise ValueError("ambiguous Binance instrument metadata")
            self._contracts[c.symbol] = self._native[c.native] = c


class _Trading(_Catalog, ABC):
    def _init_contracts(self, contracts: Contracts | None) -> None:
        self._load_catalog(contracts)
        self._symbols: dict[tuple[str, str], set[str]] = {}
        self._original: dict[str, str] = {}
        self._wire_by_logical: dict[str, str] = {}
        self._registered: set[str] = set()
        self._registered_symbols: dict[str, set[str]] = {}
        self._trigger_intents: dict[tuple[str, str], _Order] = {}
        self._anonymous_triggers: dict[_Order, str] = {}
        self._configured: set[str] = set()
        self._configured_legs: set[tuple[str, str | None]] = set()
        self._dual = False
        self._mode_known = False
        self._held_qty: dict[tuple[str, str], Decimal] = {}
        self._held_modes: dict[tuple[str, str], set[str]] = {}
        self._hedge_qty: dict[tuple[str, str], Decimal] = {}
        self._owned_stops: dict[tuple[str, str], str] = {}

    def wire_client_oid(self, logical_oid: str) -> str:
        """Resolve the exact persisted wire ID, including older adapter formats."""
        return self._wire_by_logical.get(logical_oid) or wire_client_oid(
            self.venue, logical_oid
        )

    def register_client_oid_map(
        self,
        logical_oids: Iterable[str | tuple[str, str]] | Mapping[str, str],
        *,
        symbol: str | None = None,
    ) -> None:
        """Restore an entire batch atomically before reading orders or stops."""
        contract = self._contract(symbol) if symbol else None
        original, forward = dict(self._original), dict(self._wire_by_logical)
        restored: set[str] = set()
        entries = (
            logical_oids.items() if isinstance(logical_oids, Mapping) else logical_oids
        )
        for item in entries:
            if isinstance(item, str):
                if not item:
                    continue
                logical, wire = item, self.wire_client_oid(item)
            else:
                logical, wire = item
            if not isinstance(logical, str) or not logical:
                raise ValueError("invalid persisted client identity")
            _check_wire(self.venue, wire)
            if (
                original.setdefault(wire, logical) != logical
                or forward.setdefault(logical, wire) != wire
            ):
                raise ValueError("client ID collision")
            restored.add(logical)
        self._original, self._wire_by_logical = original, forward
        self._registered.update(restored)
        if contract:
            for logical in restored:
                self._registered_symbols.setdefault(logical, set()).add(contract.symbol)
                self._remember(contract, "", logical)

    def _contract(self, symbol: str) -> _Contract:
        if not symbol.isascii():
            raise ValueError("unsupported non-ASCII symbol")
        key = symbol.upper()
        found = self._contracts.get(key) or self._native.get(key)
        if found:
            return found
        # A holdings read may reveal a new symbol. It is never an entry grid.
        fallback: Mapping[str, Any] = (
            {"symbolStatus": "normal"} if self.venue == "bitget" else {}
        )
        return _Contract.parse(self.venue, key, fallback)

    def _remember(self, c: _Contract, order_id: str, client: str) -> None:
        for key in (("order", order_id), ("client", client)):
            if key[1]:
                self._symbols.setdefault(key, set()).add(c.symbol)

    def _context(
        self, order_id: str | None, client_oid: str | None, symbol: str | None
    ) -> _Contract | None:
        if not order_id and not client_oid:
            raise ValueError("order_id or client_oid is required")
        if client_oid:
            wire = self.wire_client_oid(client_oid)
            if self._original.setdefault(wire, client_oid) != client_oid:
                raise ValueError("client ID collision")
        options = self._symbols.get(("order", order_id or ""), set())
        by_client = self._symbols.get(("client", client_oid or ""), set())
        if symbol and self.venue == "binance":
            # The symbol is part of the exchange key, even on the first read.
            c = self._contract(symbol)
            if by_client and c.symbol not in by_client:
                raise ValueError("order belongs to another symbol")
            return c
        if options and by_client:
            options = options.intersection(by_client)
            if not options:
                raise ValueError("conflicting order identities")
        else:
            options = options or by_client
        if symbol:
            c = self._contract(symbol)
            if options and c.symbol not in options:
                raise ValueError("order belongs to another symbol")
            return c
        if len(options) > 1:
            raise ValueError("ambiguous order ID, specify symbol")
        if options:
            return self._contract(next(iter(options)))
        return (
            next(iter(self._contracts.values())) if len(self._contracts) == 1 else None
        )

    def _client_id(self, raw: Any) -> str:
        value = str(raw or "")
        if self.venue == "gate" and not value.startswith("t-"):
            return ""  # web, api and other origin labels are not client identities.
        default = value.removeprefix("t-") if self.venue == "gate" else value
        return self._original.get(value, default)

    def _ack(
        self, c: _Contract, oid: Any, client: Any, *, strategy: bool = False
    ) -> Row:
        order_id = str(oid or "")
        original = self._client_id(client)
        if not strategy:
            self._remember(c, order_id, original)
        return {"symbol": c.symbol, "orderId": order_id, "clientOid": original}

    def _order(
        self,
        c: _Contract,
        oid: Any,
        client: Any,
        side: str,
        size: Any,
        filled: Any,
        average: Any,
        state: str,
        reduce: bool,
        *,
        value: Any = None,
        fees: _Fees | None = None,
        created: Any = None,
        updated: Any = None,
        price: Any = None,
    ) -> Row:
        qty, executed = abs(_number(size)) * c.unit, abs(_number(filled)) * c.unit
        if executed > qty or not oid or side not in {"buy", "sell"}:
            raise ValueError("invalid order identity, side or fill quantity")
        avg = c.base_price(average)
        notional = (
            _number(value) if value not in (None, "") else executed * _number(avg)
        )
        row = self._ack(c, oid, client)
        row.update(
            wireClientOid=str(client or ""),
            side=side,
            posSide="long" if (side == "buy") != reduce else "short",
            qty=_fmt(qty),
            cumExecQty=_fmt(executed),
            cumExecValue=_fmt(notional),
            avgPrice=avg,
            price=c.base_price(price),
            orderStatus=_status(state, executed),
            reduceOnly=reduce,
            **_fee_summary(fees or _Fees(), executed),
            createdTime=created,
            updatedTime=updated,
        )
        return row

    @abstractmethod
    def _authorize(self) -> None: ...

    @abstractmethod
    def _leverage(self, c: _Contract, leverage: str, side: str | None) -> Any: ...

    @abstractmethod
    def _margin(self, c: _Contract, delta: Decimal, side: str | None) -> Any: ...

    def set_leverage(
        self,
        symbol: str,
        leverage: float,
        *,
        pos_side: str | None = None,
        margin_mode: str = "isolated",
        category: str = UTA_CATEGORY,
        long_leverage: float | None = None,
        short_leverage: float | None = None,
    ) -> Any:
        self._authorize()
        lev = _positive(leverage, "leverage")
        if margin_mode != "isolated" or category != UTA_CATEGORY:
            raise ValueError("expected isolated USDT futures")
        if any(
            v is not None and _number(v) != lev for v in (short_leverage, long_leverage)
        ):
            raise ValueError("expected equal long and short leverage")
        c = self._contract(symbol)
        response = self._leverage(c, _fmt(lev), pos_side)
        self._configured.add(c.symbol)
        self._configured_legs.add((c.symbol, pos_side if self._dual else None))
        return response

    def quantize_margin_amount(self, amount: Decimal | float) -> Decimal:
        step = Decimal("0.0001" if self.venue == "bybit" else "0.00000001")
        return _positive(amount, "amount").quantize(step, rounding=ROUND_FLOOR)

    def set_margin(
        self,
        symbol: str,
        amount: float,
        *,
        pos_side: str | None = None,
        operation: str = "add",
        category: str = UTA_CATEGORY,
    ) -> Any:
        self._authorize()
        if category != UTA_CATEGORY or operation not in {"add", "remove"}:
            raise ValueError("invalid margin operation")
        delta = self.quantize_margin_amount(amount)
        if not delta:
            raise ValueError("amount below margin precision")
        return self._margin(
            self._contract(symbol), delta if operation == "add" else -delta, pos_side
        )

    @abstractmethod
    def _submit(self, order: _Order) -> Row: ...

    @abstractmethod
    def _trigger(self, order: _Order) -> Row: ...

    def place_order(
        self,
        *,
        symbol: str,
        qty: float | Decimal,
        side: str,
        order_type: str = "market",
        pos_side: str | None = None,
        reduce_only: bool = False,
        close_only: bool = False,
        client_oid: str | None = None,
        margin_mode: str | None = None,
        price: float | Decimal | None = None,
        time_in_force: str | None = None,
        stop_loss: float | Decimal | None = None,
        sl_trigger_by: str = MARK_PRICE_TRIGGER,
        sl_order_type: str = "market",
        category: str = UTA_CATEGORY,
    ) -> Row:
        self._authorize()
        if category != UTA_CATEGORY or not all(
            type(flag) is bool for flag in (reduce_only, close_only)
        ):
            raise ValueError("expected USDT futures and explicit reduce-only flag")
        reduce_only = reduce_only or close_only
        if side not in {"buy", "sell"} or pos_side not in {None, "long", "short"}:
            raise ValueError("invalid order direction")
        kind = order_type.lower()
        conditional = kind in {"stop_market", "take_profit_market"}
        if kind not in {"limit", "market"} and not conditional:
            raise ValueError("unsupported order type")
        tif = (time_in_force or "gtc").lower()
        if tif not in {"gtc", "post_only", "ioc"} or (
            kind != "limit" and time_in_force
        ):
            raise ValueError("invalid time in force")
        c = self._contract(symbol)
        size = c.stop_size(qty) if conditional else c.size(qty, market=kind != "limit")
        limit = c.price(price, side) if kind == "limit" else None
        reducing = (
            reduce_only
            or conditional
            or (pos_side is not None and (side == "buy") != (pos_side == "long"))
        )
        if limit is not None:
            c.check_notional(size, limit, reducing)
        leg = "long" if (side == "buy") != reducing else "short"
        if pos_side and pos_side != leg:
            raise ValueError("reduce-only side conflicts with position")
        held_modes = self._held_modes.get((c.symbol, leg), set())
        held_mode = next(iter(held_modes)) if len(held_modes) == 1 else None
        if reducing and len(held_modes) > 1:
            raise ValueError("ambiguous held position margin mode")
        mode = margin_mode or (held_mode if reducing else None) or "isolated"
        if mode == "crossed":
            mode = "cross"
        # A net account has one shared margin mode across both directions.
        net_cross = not self._dual and any(
            "cross" in self._held_modes.get((c.symbol, side_key), set())
            for side_key in ("long", "short")
        )
        if net_cross and (
            not reducing
            or held_mode != "cross"
            or size * c.unit > self._held_qty[c.symbol, leg]
        ):
            raise ValueError(
                "cannot increase or reverse non-isolated cross exposure on an inactive or held contract"
            )
        if mode == "cross":
            if self._dual:
                # Binance and OKX suppress reduceOnly in hedge mode. Even an
                # explicit close must fit the positively identified held leg.
                if not (
                    reducing
                    and pos_side == leg
                    and held_mode == "cross"
                    and size * c.unit
                    <= self._hedge_qty.get((c.symbol, leg), Decimal(0))
                ):
                    raise ValueError(
                        "expected isolated order or a bounded held cross leg exit"
                    )
            elif not (reduce_only or conditional):
                raise ValueError("expected isolated USDT futures")
        elif mode != "isolated":
            raise ValueError("expected isolated USDT futures")
        if not reducing and (not c.active or held_mode == "cross"):
            raise ValueError(
                "cannot open an inactive contract or increase non-isolated exposure"
            )
        if reducing and held_mode and mode != held_mode:
            raise ValueError("close margin mode conflicts with held position")
        stop = None
        if conditional or stop_loss is not None:
            _validate_stop(sl_trigger_by, sl_order_type)
            if reducing and not conditional:
                raise ValueError("cannot attach a stop to a reduction")
            trigger_side = side if conditional else ("sell" if side == "buy" else "buy")
            stop = c.price(stop_loss if stop_loss is not None else price, trigger_side)
        wire = self.wire_client_oid(client_oid or "")
        if client_oid:
            _check_wire(self.venue, wire)
            if self._original.setdefault(wire, client_oid) != client_oid:
                raise ValueError("client ID collision")
            self._wire_by_logical[client_oid] = wire
            if not conditional:
                self._remember(c, "", client_oid)
        order = _Order(
            c,
            side,
            size,
            limit,
            tif,
            reducing,
            wire,
            stop,
            kind == "take_profit_market",
            mode,
        )
        if conditional:
            return self._place_trigger(order)
        if stop is not None:
            c.stop_size(size * c.unit)
            if client_oid and isinstance(self, _Private):
                # Retain the obligation even if the parent acknowledgement is lost.
                self.register_protection_intent(
                    symbol=c.symbol,
                    client_oid=client_oid,
                    wire_oid=wire,
                    side=side,
                    qty=size * c.unit,
                    stop_loss=stop / c.price_factor,
                )
        return self._submit(order)

    def close_position(
        self,
        *,
        symbol: str,
        qty: float | Decimal,
        pos_side: str = "long",
        hold_mode: str | None = None,
        order_type: str = "market",
        price: float | Decimal | None = None,
        client_oid: str | None = None,
        category: str = UTA_CATEGORY,
    ) -> Row:
        self._authorize()
        if pos_side not in {"long", "short"} or hold_mode not in {
            None,
            "one_way_mode",
            "hedge_mode",
        }:
            raise ValueError("invalid close direction or mode")
        requested_mode = self._dual
        if hold_mode is not None:
            hedge = hold_mode == "hedge_mode"
            if (self._mode_known and self._dual != hedge) or (
                hedge
                and (self.venue == "gate" or isinstance(self, DryRunVenueTradingClient))
            ):
                raise ValueError("close conflicts with position mode")
            requested_mode = hedge
        previous_mode = self._dual
        self._dual = requested_mode
        try:
            return self.place_order(
                symbol=symbol,
                qty=qty,
                side="sell" if pos_side == "long" else "buy",
                pos_side=pos_side,
                reduce_only=True,
                order_type=order_type,
                price=price,
                client_oid=client_oid,
                category=category,
            )
        finally:
            self._dual = previous_mode

    @abstractmethod
    def _lookup(
        self, c: _Contract | None, oid: str, client: str, *, cancel: bool
    ) -> Row: ...

    def order_info(
        self,
        *,
        order_id: str | None = None,
        client_oid: str | None = None,
        symbol: str | None = None,
    ) -> Row:
        c = self._context(order_id, client_oid, symbol)
        row = self._lookup(
            c, order_id or "", self.wire_client_oid(client_oid or ""), cancel=False
        )
        if (order_id and row.get("orderId") != order_id) or (
            c and row.get("symbol") != c.symbol
        ):
            raise ValueError("unexpected order detail identity")
        if client_oid and (
            row.get("clientOid") != client_oid
            or (
                row.get("wireClientOid")
                and row["wireClientOid"] != self.wire_client_oid(client_oid)
            )
        ):
            raise ValueError("unexpected client order identity")
        if isinstance(self, (BinancePrivateClient, GatePrivateClient)):
            return self._read_protection(row)
        return row

    def cancel_order(
        self,
        *,
        order_id: str | None = None,
        client_oid: str | None = None,
        category: str = UTA_CATEGORY,
        symbol: str | None = None,
    ) -> Row:
        self._authorize()
        if category != UTA_CATEGORY or bool(order_id) == bool(client_oid):
            raise ValueError(
                "expected USDT futures and exactly one cancellation identity"
            )
        c = self._context(order_id, client_oid, symbol)
        return self._lookup(
            c, order_id or "", self.wire_client_oid(client_oid or ""), cancel=True
        )

    @abstractmethod
    def _orders(
        self,
        c: _Contract | None,
        pending: bool,
        start: int | None,
        end: int | None,
        limit: int,
    ) -> list[Row]: ...

    def unfilled_orders(
        self,
        *,
        category: str = UTA_CATEGORY,
        symbol: str | None = None,
        start_time_ms: int | None = None,
        end_time_ms: int | None = None,
        limit: int = 100,
    ) -> list[Row]:
        if category != UTA_CATEGORY or limit <= 0:
            raise ValueError("expected USDT futures and a positive order limit")
        if (
            start_time_ms is not None or end_time_ms is not None
        ) and self.venue != "bitget":
            raise ValueError("time bounds are unsupported for pending orders")
        return _unique_orders(
            self._orders(
                self._contract(symbol) if symbol else None,
                True,
                start_time_ms,
                end_time_ms,
                limit,
            )
        )

    def order_history(
        self,
        *,
        category: str = UTA_CATEGORY,
        symbol: str | None = None,
        start_time_ms: int | None = None,
        end_time_ms: int | None = None,
        limit: int = 100,
    ) -> list[Row]:
        if category != UTA_CATEGORY or limit <= 0:
            raise ValueError("expected USDT futures and a positive order limit")
        rows = self._orders(
            self._contract(symbol) if symbol else None,
            False,
            start_time_ms,
            end_time_ms,
            limit,
        )
        return _unique_orders(rows)

    def order_history_all(
        self,
        *,
        category: str = UTA_CATEGORY,
        symbol: str | None = None,
        start_time_ms: int | None = None,
        end_time_ms: int | None = None,
        limit: int = 100,
    ) -> list[Row]:
        """Return all pages or fail closed. The limit selects the native page size."""
        return self.order_history(
            category=category,
            symbol=symbol,
            start_time_ms=start_time_ms,
            end_time_ms=end_time_ms,
            limit=limit,
        )

    def _owned(self, row: Row) -> bool:
        client = row.get("clientOid") or ""
        known = self._owned_stops.get((row["symbol"], row["orderId"]))
        if known is not None:
            return (not client or client == known) and (
                not row.get("wireClientOid")
                or row["wireClientOid"] == self.wire_client_oid(known)
            )
        if not client or client not in self._registered:
            return False
        symbols = self._registered_symbols.get(client)
        return (not symbols or row["symbol"] in symbols) and (
            not row.get("wireClientOid")
            or row["wireClientOid"] == self.wire_client_oid(client)
        )

    def _matches_trigger(self, order: _Order, stop: Row) -> bool:
        if isinstance(self, OKXPrivateClient):
            leg = "short" if order.side == "buy" else "long"
            if stop.get("tdMode") != order.margin_mode or stop.get(
                "positionSide"
            ) not in {"net", leg}:
                return False
            if self._mode_known and (stop["positionSide"] != "net") != self._dual:
                return False
        c = order.contract
        key = "takeProfit" if order.take_profit else "stopLoss"
        return bool(
            stop["symbol"] == c.symbol
            and stop.get("orderStatus") == "live"
            and stop.get("reduceOnly")
            and stop["side"] == order.side
            and stop.get("slTriggerBy") == MARK_PRICE_TRIGGER
            and stop.get("slOrderType") == "market"
            and not stop.get("expiring")
            and stop.get(key)
            and _number(stop["qty"]) == order.size * c.unit
            and _number(stop[key]) * c.price_factor == order.stop
        )

    def _recover_trigger(self, order: _Order) -> Row | None:
        """Use the complete native identity, never a client-ID prefix or a price match."""

        def linked(row: Row) -> bool:
            return (
                row["symbol"] == order.contract.symbol
                and row.get("wireClientOid", row.get("clientOid")) == order.client
            )

        matches = [s for s in self._strategies() if linked(s)]
        if matches:
            stop = _one(matches)
            if not self._matches_trigger(order, stop):
                raise ValueError("existing stop conflicts with protection intent")
            self._owned_stops[stop["symbol"], stop["orderId"]] = stop["clientOid"]
            return stop
        if isinstance(self, _Private):
            history = self.strategy_order_history(symbol=order.contract.symbol)
            if any(linked(s) for s in history):
                raise ValueError(
                    "stop already terminal, reconcile exposure before replacement"
                )
            if self.venue == "bybit":
                # A restored ID carries no creation timestamp. The 24h
                # cancellation horizon cannot prove this ID was never used.
                raise ValueError("incomplete Bybit history for restored stop identity")
        return None

    def _place_trigger(
        self, order: _Order, *, verify: bool = True, recovering: bool = False
    ) -> Row:
        anonymous = order if not order.client else None
        if anonymous:
            wire = self._anonymous_triggers.setdefault(
                anonymous,
                _stop_client(
                    self.venue,
                    order.contract.symbol,
                    order.side,
                    order.stop,
                    time.time_ns(),
                ),
            )
            order = replace(order, client=wire)
        key = order.contract.symbol, order.client
        prior = self._trigger_intents.get(key)
        logical = self._client_id(order.client)
        if prior is not None and prior != order:
            raise ValueError("conflicting stop intent")
        if prior or recovering or logical in self._registered:
            existing = self._recover_trigger(order)
            if existing:
                if anonymous:
                    self._anonymous_triggers.pop(anonymous, None)
                return existing
            # An empty read immediately after a timeout is not proof of absence.
            if prior:
                raise ValueError("previous stop submission is still unconfirmed")
        self._authorize()
        self._trigger_intents[key] = order
        try:
            ack = self._trigger(order)
        except ValueError:
            if isinstance(self, DryRunVenueTradingClient):
                self._trigger_intents.pop(key, None)
            raise
        oid = ack.get("orderId")
        if not oid or (ack.get("clientOid") and ack["clientOid"] != logical):
            raise ValueError("missing or conflicting strategy acknowledgement")
        self._owned_stops[order.contract.symbol, oid] = logical
        if verify and self.venue in {"binance", "gate"}:
            if not self._confirmed_trigger(order, oid):
                raise ValueError("protective order creation unconfirmed")
        if anonymous:
            self._anonymous_triggers.pop(anonymous, None)
        return ack

    def _confirmed_trigger(self, order: _Order, oid: str) -> Row | None:
        for stop in self._strategies():
            if (
                stop["orderId"] == oid
                and self._owned(stop)
                and self._matches_trigger(order, stop)
            ):
                return stop
        return None

    @abstractmethod
    def _strategies(self) -> list[Row]: ...

    def unfilled_strategy_orders(
        self,
        *,
        category: str = UTA_CATEGORY,
        strategy_type: str | None = None,
        symbol: str | None = None,
    ) -> list[Row]:
        if category != UTA_CATEGORY:
            raise ValueError("expected USDT futures")
        rows = self._strategies()
        if symbol:
            canonical = self._contract(symbol).symbol
            rows = [r for r in rows if r["symbol"] == canonical]
        for row in rows:
            row["atlas20_owned"] = self._owned(row)
        return [
            r for r in rows if not strategy_type or r["strategyType"] == strategy_type
        ]

    def _find_strategy(
        self, oid: str | None, client: str | None, symbol: str | None = None
    ) -> Row:
        if not oid and not client:
            raise ValueError("strategy order ID required")
        row = _one(
            [
                r
                for r in self._strategies()
                if (not symbol or r["symbol"] == self._contract(symbol).symbol)
                and (not oid or oid == r["orderId"])
                and (not client or client == r["clientOid"])
            ]
        )
        if not self._owned(row):
            raise ValueError("cannot mutate foreign strategy order")
        return row

    @abstractmethod
    def _cancel_trigger(self, c: _Contract, oid: str) -> Row: ...

    def cancel_strategy_order(
        self,
        *,
        order_id: str | None = None,
        client_oid: str | None = None,
        symbol: str | None = None,
    ) -> Row:
        self._authorize()
        row = self._find_strategy(order_id, client_oid, symbol)
        return self._cancel_trigger(self._contract(row["symbol"]), row["orderId"])

    def modify_strategy_order(
        self,
        *,
        order_id: str | None = None,
        client_oid: str | None = None,
        symbol: str | None = None,
        qty: float | None = None,
        stop_loss: float | None = None,
        sl_trigger_by: str = MARK_PRICE_TRIGGER,
        sl_order_type: str = "market",
    ) -> Row:
        self._authorize()
        _validate_stop(sl_trigger_by, sl_order_type)
        if qty is None and stop_loss is None:
            raise ValueError("expected quantity or stop loss")
        row = self._find_strategy(order_id, client_oid, symbol)
        if row["strategyType"] != "stop_loss" or not row["reduceOnly"]:
            raise ValueError("only protective stop losses may be amended")
        c = self._contract(row["symbol"])
        size = c.stop_size(qty if qty is not None else row["qty"])
        stop = c.price(
            stop_loss if stop_loss is not None else row["stopLoss"], row["side"]
        )
        return self._amend(c, row, size, stop)

    def _amend(self, c: _Contract, row: Row, size: Decimal, stop: Decimal) -> Row:
        # Binance and Gate conditional orders do not support in-place amendments.
        # Install the replacement reduce-only stop before removing protection.
        new = self._place_trigger(
            _Order(c, row["side"], size, None, "gtc", True, "", stop)
        )
        self._cancel_trigger(c, row["orderId"])
        return new


@dataclass
class _Protection:
    entry: _Order
    size: Decimal = Decimal(0)
    stop_id: str = ""
    predecessors: set[str] = field(default_factory=set)
    attempted_clients: set[str] = field(default_factory=set)
    needs_reconcile: bool = False
    recovering: bool = False


class _Private(_Trading):
    @abstractmethod
    def account_assets(self) -> Row: ...

    @abstractmethod
    def account_info(self) -> Row: ...

    @abstractmethod
    def hold_mode(self) -> str: ...

    def __init__(
        self,
        api_key: str | None = None,
        api_secret: str | None = None,
        *,
        passphrase: str | None = None,
        contracts: Contracts | None = None,
        allow_live_orders: bool = False,
        session: requests.Session | None = None,
        timeout_seconds: float = 10.0,
        now_seconds: float | None = None,
        environ: Mapping[str, str] | None = None,
        sapi_base_url: str | None = None,
    ) -> None:
        self._sapi_base_url = "https://api.binance.com"
        if sapi_base_url is not None:
            origin = urlsplit(sapi_base_url)
            if (
                origin.scheme != "https"
                or not origin.hostname
                or origin.username is not None
                or origin.path not in {"", "/"}
                or origin.query
                or origin.fragment
            ):
                raise ValueError("Binance SAPI base URL must be an HTTPS origin")
            self._sapi_base_url = "https://" + origin.netloc
        env = os.environ if environ is None else environ
        prefix = self.venue.upper() + "_API_"
        self._key = api_key or env.get(prefix + "KEY", "")
        self._secret = (api_secret or env.get(prefix + "SECRET", "")).encode()
        self._passphrase = passphrase or env.get(prefix + "PASSPHRASE", "")
        self._enabled = allow_live_orders is True
        self._session = session if session is not None else requests.Session()
        self._timeout = timeout_seconds
        self._now = now_seconds
        self._init_contracts(contracts)
        self._protection: dict[tuple[str, str], _Protection] = {}
        self._entry_ids: dict[tuple[str, str], str] = {}
        self._entry_clients: dict[tuple[str, str], str] = {}
        self._entry_intents: dict[tuple[str, str], _Order] = {}
        self._attached: dict[tuple[str, str], tuple[Decimal, str]] = {}

    def _authorize(self) -> None:
        _require_live(self._enabled)

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Row | None = None,
        body: Row | list[Row] | None = None,
    ) -> Any:
        if method != "GET":
            self._authorize()
        if (
            not self._key
            or not self._secret
            or (self.venue == "okx" and not self._passphrase)
        ):
            raise ValueError(f"missing {self.venue} credentials")
        now = time.time() if self._now is None else self._now
        ms = str(int(now * 1000))
        data = json.dumps(body, separators=(",", ":")) if body is not None else ""
        headers = {"Content-Type": "application/json"}
        fields = {k: v for k, v in (params or {}).items() if v is not None}
        query = urlencode(fields)
        base_url = _URLS[self.venue]
        if self.venue == "binance":
            if path == _BINANCE_RESTRICTIONS:
                base_url = self._sapi_base_url
            query = urlencode({**fields, "timestamp": ms, "recvWindow": "5000"})
            query += (
                "&signature="
                + hmac.new(self._secret, query.encode(), "sha256").hexdigest()
            )
            headers["X-MBX-APIKEY"] = self._key
        elif self.venue == "gate":
            headers.update({"X-Gate-Size-Decimal": "1"})
            path = "/api/v4" + path
            stamp = str(int(now))
            digest = hashlib.sha512(data.encode()).hexdigest()
            signing_query = "&".join(f"{key}={value}" for key, value in fields.items())
            payload = "\n".join((method, path, signing_query, digest, stamp))
            headers.update(
                KEY=self._key,
                Timestamp=stamp,
                SIGN=hmac.new(self._secret, payload.encode(), "sha512").hexdigest(),
            )
        elif self.venue == "bybit":
            payload = ms + self._key + "5000" + (query if method == "GET" else data)
            headers.update(
                {
                    "X-BAPI-API-KEY": self._key,
                    "X-BAPI-TIMESTAMP": ms,
                    "X-BAPI-RECV-WINDOW": "5000",
                    "X-BAPI-SIGN": hmac.new(
                        self._secret, payload.encode(), "sha256"
                    ).hexdigest(),
                }
            )
        request_path = path + ("?" + query if query else "")
        if self.venue == "okx":
            stamp = (
                datetime.fromtimestamp(now, timezone.utc)
                .isoformat(timespec="milliseconds")
                .replace("+00:00", "Z")
            )
            signature = hmac.digest(
                self._secret, (stamp + method + request_path + data).encode(), "sha256"
            )
            headers.update(
                {
                    "OK-ACCESS-KEY": self._key,
                    "OK-ACCESS-PASSPHRASE": self._passphrase,
                    "OK-ACCESS-TIMESTAMP": stamp,
                    "OK-ACCESS-SIGN": base64.b64encode(signature).decode(),
                }
            )
        try:
            response = self._session.request(
                method,
                base_url + request_path,
                data=data or None,
                headers=headers,
                timeout=self._timeout,
                allow_redirects=False,
            )
        except (requests.RequestException, TimeoutError) as exc:
            # Avoid leaking a signed URL into reports. Never retry a mutation.
            raise VenueAPIError(
                self.venue, path, "transport", type(exc).__name__
            ) from None
        try:
            result = response.json()
        except ValueError:
            raise VenueAPIError(
                self.venue, path, str(response.status_code), "invalid JSON"
            ) from None
        meta = result if isinstance(result, dict) else {}
        code = str(_first(meta, "retCode", "code", "label", default="0"))
        if self.venue == "okx" and isinstance(meta.get("data"), list):
            errors = [
                item
                for item in _rows(meta["data"])
                if str(item.get("sCode", "0")) != "0"
            ]
            if errors:
                reason = ", ".join(
                    f"{item['sCode']} {item.get('sMsg', '')} "
                    f"{_first(item, 'ordId', 'algoId', 'clOrdId', 'algoClOrdId', default='')}"
                    for item in errors
                )
                raise VenueAPIError(self.venue, path, str(errors[0]["sCode"]), reason)
        if not 200 <= response.status_code < 300 or code not in {"0", "200"}:
            message = str(
                _first(meta, "retMsg", "msg", "message", default="request rejected")
            )
            raise VenueAPIError(self.venue, path, code, message)
        if self.venue == "okx":
            if meta.get("code") not in (0, "0"):
                raise ValueError("invalid OKX response")
            return _rows(meta.get("data"))
        if self.venue == "bybit":
            if "retCode" not in meta or not isinstance(meta.get("result"), dict):
                raise ValueError("invalid Bybit response")
            return meta["result"]
        return result

    @abstractmethod
    def _positions(self, settings: bool) -> list[Row]: ...

    def current_positions(self) -> list[Row]:
        positions = [r for r in self._positions(False) if _number(r["total"])]
        self._held_qty = {
            (r["symbol"], r["posSide"]): _number(r["total"]) for r in positions
        }
        self._held_modes = {}
        for r in positions:
            self._held_modes.setdefault((r["symbol"], r["posSide"]), set()).add(
                str(r["marginMode"])
            )
        self._hedge_qty = {
            (r["symbol"], r["posSide"]): _number(r["total"])
            for r in positions
            if r.get("configSide") == r["posSide"]
        }
        return positions

    def account_settings(self) -> Row:
        configs = [
            {
                "symbol": r["symbol"],
                "marginMode": r["marginMode"],
                "leverage": r["leverage"],
                "posSide": r.get("configSide"),
                "configSide": r.get("configSide"),
            }
            for r in self._positions(True)
        ]
        return {"symbolConfigList": configs}

    def _history_windows(
        self, start: int | None, end: int | None
    ) -> Iterable[tuple[int | None, int | None]]:
        """Inclusive bounds. Stay below both venues' seven-day request limit."""
        if start is None:
            yield None, end
            return
        if end is None:
            end = int((time.time() if self._now is None else self._now) * 1000)
        if end < start:
            raise ValueError("invalid history interval")
        while start <= end:
            upper = min(end, start + 156 * 3_600_000 - 1)
            yield start, upper
            start = upper + 1

    def _parent_registered(self, c: _Contract, wire: str) -> bool:
        logical = self._original.get(wire)
        if not logical or logical not in self._registered:
            return False
        scoped = self._registered_symbols.get(logical)
        return not scoped or c.symbol in scoped

    def register_protection_intent(
        self,
        *,
        symbol: str,
        client_oid: str,
        side: str,
        qty: Decimal | float,
        stop_loss: Decimal | float,
        wire_oid: str | None = None,
        order_id: str | None = None,
    ) -> None:
        """Rebind journaled protection before recovery, without submitting the entry."""
        if side not in {"buy", "sell"} or not client_oid:
            raise ValueError("invalid entry protection intent")
        c = self._contract(symbol)
        wire = wire_oid or self.wire_client_oid(client_oid)
        entry = _Order(
            c,
            side,
            c.stop_size(qty),
            None,
            "gtc",
            False,
            wire,
            c.price(stop_loss, "buy" if side == "sell" else "sell"),
        )
        key = c.symbol, client_oid
        if self._entry_intents.get(key, entry) != entry:
            raise ValueError("conflicting entry protection intent")
        if order_id:
            self._validate_parent(c.symbol, str(order_id), wire)
        self.register_client_oid_map({client_oid: wire}, symbol=c.symbol)
        self._entry_intents[key] = entry
        if order_id:
            self._bind_parent(c.symbol, str(order_id), wire)
            self._remember(c, str(order_id), client_oid)

    def _validate_parent(self, symbol: str, oid: str, wire: str) -> None:
        if self._entry_clients.get((symbol, oid), wire) != wire or (
            wire and self._entry_ids.get((symbol, wire), oid) != oid
        ):
            raise ValueError("conflicting protective entry identity")

    def _bind_parent(self, symbol: str, oid: str, wire: str) -> None:
        self._validate_parent(symbol, oid, wire)
        if wire:
            self._entry_clients[symbol, oid] = wire
            self._entry_ids[symbol, wire] = oid

    def _check_detail(
        self, c: _Contract | None, oid: str, client: str, raw: Row
    ) -> None:
        native, id_field, wire_field = {
            "gate": ("contract", "id", "text"),
            "binance": ("symbol", "orderId", "clientOrderId"),
            "okx": ("instId", "ordId", "clOrdId"),
            "bybit": ("symbol", "orderId", "orderLinkId"),
        }[self.venue]
        actual = str(raw.get(id_field) or "")
        wire = str(raw.get(wire_field) or "")
        if not actual or (oid and oid != actual) or (c and c.native != raw.get(native)):
            raise ValueError("unexpected order detail identity")
        if client and wire != client:
            raise ValueError("unexpected client order identity")
        self._validate_parent(self._contract(raw[native]).symbol, actual, wire)

    def _protect(self, order: _Order, ack: Row, executed: Decimal | None) -> Row:
        if order.stop is None:
            return ack
        if not ack["orderId"] or (
            order.client and ack["clientOid"] != self._client_id(order.client)
        ):
            raise VenueAPIError(
                self.venue, "entry", "unconfirmed", "cannot bind stop to entry"
            )
        key = order.contract.symbol, ack["orderId"]
        self._bind_parent(*key, order.client)
        self._protection[key] = _Protection(order)
        if executed is None:
            try:
                detail = self.order_info(order_id=key[1], symbol=key[0])
            except (
                VenueAPIError,
                requests.RequestException,
                TimeoutError,
                ValueError,
                KeyError,
                TypeError,
            ) as exc:
                # Preserve the acknowledged entry and obligation for the next poll.
                detail = {"protection_pending": True, "protection_error": str(exc)}
        else:
            detail = self._read_protection(
                {
                    **ack,
                    "side": order.side,
                    "cumExecQty": _fmt(executed * order.contract.unit),
                }
            )
        ack.update(
            {
                k: detail[k]
                for k in (
                    "stopLoss",
                    "slTriggerBy",
                    "slOrderType",
                    "protection_pending",
                    "protection_error",
                    "stopOrderId",
                )
                if k in detail
            }
        )
        return ack

    def _read_protection(self, row: Row) -> Row:
        key = row["symbol"], row["orderId"]
        obligation = self._protection.get(key)
        if not obligation:
            restored = self._entry_intents.get(
                (row["symbol"], row.get("clientOid", ""))
            )
            if not restored:
                return row
            obligation = _Protection(restored, recovering=True)
        entry = obligation.entry
        c = entry.contract
        if (
            row["side"] != entry.side
            or ("qty" in row and _number(row["qty"]) != entry.size * c.unit)
            or row.get("reduceOnly")
            or (
                entry.client
                and (
                    row.get("clientOid") != self._client_id(entry.client)
                    or row.get("wireClientOid", entry.client) != entry.client
                )
            )
        ):
            raise ValueError("protective entry identity mismatch")
        self._bind_parent(*key, entry.client)
        self._protection[key] = obligation
        qty = _number(row["cumExecQty"])
        row["protection_pending"] = True
        if not qty:
            if row.get("orderStatus") == "cancelled":
                self._protection.pop(key)
                row["protection_pending"] = False
            return row
        try:
            size = c.stop_size(qty)
            if not obligation.size <= size <= entry.size:
                raise ValueError("invalid cumulative protective fill")
            trigger = _Order(
                c,
                entry.opposite,
                size,
                None,
                "gtc",
                True,
                _stop_client(self.venue, *key, _fmt(size)),
                entry.stop,
            )
            obligation.attempted_clients.add(trigger.client)
            if size > obligation.size:
                # Replace only after confirming the larger stop. A missing readback
                # must never cause a second submission for the same cumulative fill.
                result = self._place_trigger(
                    trigger, verify=False, recovering=obligation.recovering
                )
                obligation.recovering = False
                if obligation.stop_id:
                    if obligation.stop_id == result["orderId"]:
                        raise ValueError("replacement stop reused live identity")
                    obligation.predecessors.add(obligation.stop_id)
                obligation.stop_id = result["orderId"]
                obligation.size = size
            stop = self._confirmed_trigger(trigger, obligation.stop_id)
            if stop is None:
                raise ValueError("standalone stop readback unconfirmed")
            if obligation.predecessors or obligation.needs_reconcile:
                snapshot = self._strategies()
                possible = {
                    r["orderId"]
                    for r in snapshot
                    if r["symbol"] == c.symbol
                    and r["orderId"] != obligation.stop_id
                    and r.get("wireClientOid") in obligation.attempted_clients
                }
                for stop in snapshot:
                    if stop["orderId"] in possible:
                        self._owned_stops[stop["symbol"], stop["orderId"]] = stop[
                            "clientOid"
                        ]
                obligation.predecessors.update(possible)
                for old_id in sorted(obligation.predecessors):
                    self.cancel_strategy_order(order_id=old_id, symbol=c.symbol)
                snapshot = self._strategies()
                if any(
                    r["symbol"] == c.symbol and r["orderId"] in obligation.predecessors
                    for r in snapshot
                ):
                    raise ValueError("superseded protective stop still live")
                obligation.predecessors.clear()
                obligation.needs_reconcile = False
                stop = _one(
                    [
                        r
                        for r in snapshot
                        if r["orderId"] == obligation.stop_id
                        and self._owned(r)
                        and self._matches_trigger(trigger, r)
                    ]
                )
            row.update({k: stop[k] for k in ("stopLoss", "slTriggerBy", "slOrderType")})
            row["stopOrderId"] = obligation.stop_id
            row["protection_pending"] = False
        except (
            ValueError,
            VenueAPIError,
            KeyError,
            TypeError,
            requests.RequestException,
            TimeoutError,
        ) as exc:
            # Return the confirmed exposure so the executor can emergency-close it.
            obligation.needs_reconcile = True
            row["protection_error"] = str(exc)
        return row

    def strategy_order_history(
        self,
        *,
        category: str = UTA_CATEGORY,
        symbol: str | None = None,
        start_time_ms: int | None = None,
        end_time_ms: int | None = None,
        limit: int = 100,
        strategy_type: str | None = None,
    ) -> list[Row]:
        if category != UTA_CATEGORY or limit < 1:
            raise ValueError("expected USDT futures and a positive history limit")
        rows = self._historical_strategies(
            start_time_ms,
            end_time_ms,
            limit,
            self._contract(symbol) if symbol else None,
        )
        return _unique_orders(
            r
            for r in rows
            if (not symbol or r["symbol"] == self._contract(symbol).symbol)
            and (not strategy_type or strategy_type == r["strategyType"])
            and _in_window(r["updatedTime"], start_time_ms, end_time_ms)
        )

    @abstractmethod
    def _historical_strategies(
        self,
        start: int | None,
        end: int | None,
        limit: int,
        contract_filter: _Contract | None = None,
    ) -> list[Row]: ...

    def position_history(
        self,
        *,
        start_time_ms: int | None = None,
        end_time_ms: int | None = None,
        limit: int = 100,
    ) -> list[Row]:
        # Income and transaction ledgers alone do not identify a position cycle.
        raise ValueError(f"{self.venue} has no verified closed-cycle funding history")


def _historical_stop(
    stop: Row, success: bool, updated: Any, created: Any, child_id: Any
) -> Row:
    return {
        **stop,
        "status": "success" if success else "cancelled",
        "orderStatus": "triggered" if success else "cancelled",
        "updatedTime": updated,
        "createdTime": created,
        "executeOrderId": str(child_id or ""),
    }


class BinancePrivateClient(_Private):
    venue = "binance"

    def _balance(self) -> Row:
        return _one(
            [
                r
                for r in _rows(self._request("GET", "/fapi/v2/balance"))
                if r["asset"] == "USDT"
            ]
        )

    def account_info(self) -> Row:
        raw = self._request("GET", "/fapi/v2/account")
        if not isinstance(raw, dict):
            raw = {}
        can_trade = raw.get("canTrade")
        try:
            restrictions = self._request("GET", _BINANCE_RESTRICTIONS)
        except (VenueAPIError, ValueError):
            # Keep account reads available without inferring a grant from canTrade.
            restrictions = {}
        if not isinstance(restrictions, dict):
            restrictions = {}
        futures = restrictions.get("enableFutures")
        multi_asset = raw.get("multiAssetsMargin", False)
        supported = can_trade is True and multi_asset is False
        writable: bool | None = None
        if futures is False:
            writable = False
        elif (
            futures is True
            and restrictions.get("enableReading", True) is True
            and type(can_trade) is bool
            and type(multi_asset) is bool
        ):
            writable = supported
        uid = _first(raw, "userId", "accountId", "accountAlias", "uid")
        if not uid:
            uid = self._balance().get("accountAlias")
        info = _account(uid, writable=writable)
        info["isolatedMarginSupported"] = supported
        if raw.get("totalMarginBalance") is not None and "availableBalance" in raw:
            info.update(
                _balances(
                    raw["totalMarginBalance"],
                    raw["availableBalance"],
                    raw.get("totalWalletBalance", raw["totalMarginBalance"]),
                )
            )
        return info

    def account_assets(self) -> Row:
        row = self._balance()
        # crossUnPnl excludes isolated legs. Prefer the USDT margin balance.
        account = self._request("GET", "/fapi/v2/account")
        assets = [
            asset
            for asset in _rows(account.get("assets", []))
            if asset["asset"] == "USDT"
        ]
        equity = (
            _one(assets)["marginBalance"] if assets else account["totalMarginBalance"]
        )
        return _balances(equity, row["availableBalance"], row["balance"])

    def hold_mode(self) -> str:
        self._dual = _flag(
            self._request("GET", "/fapi/v1/positionSide/dual")["dualSidePosition"]
        )
        self._mode_known = True
        return _mode(self._dual)

    def _positions(self, settings: bool) -> list[Row]:
        rows = _rows(self._request("GET", "/fapi/v2/positionRisk"))
        return [
            _position(
                self._contract(r["symbol"]),
                r["positionAmt"],
                entry=r.get("entryPrice"),
                mark=r.get("markPrice"),
                leverage=r["leverage"],
                margin=_first(r, "isolatedWallet", "isolatedMargin"),
                isolated=r["marginType"].lower() == "isolated",
                pnl=r.get("unRealizedProfit"),
                liquidation=r.get("liquidationPrice"),
                side=r.get("positionSide", "").lower(),
            )
            for r in rows
            if r["symbol"].endswith("USDT")
            and (
                _number(r["positionAmt"]) or (settings and r["symbol"] in self._native)
            )
        ]

    def _leverage(self, c: _Contract, leverage: str, side: str | None) -> Any:
        if not leverage.isdigit():
            raise ValueError("Binance requires integer leverage")
        try:
            self._request(
                "POST",
                "/fapi/v1/marginType",
                params={"symbol": c.native, "marginType": "ISOLATED"},
            )
        except VenueAPIError as exc:
            if exc.code != "-4046":
                raise
        return self._request(
            "POST",
            "/fapi/v1/leverage",
            params={"symbol": c.native, "leverage": leverage},
        )

    def _margin(self, c: _Contract, delta: Decimal, side: str | None) -> Any:
        if not self._mode_known:
            self.hold_mode()
        if self._dual and side not in {"long", "short"}:
            raise ValueError("Binance hedge margin adjustment requires a position side")
        return self._request(
            "POST",
            "/fapi/v1/positionMargin",
            params={
                "symbol": c.native,
                "type": 1 if delta > 0 else 2,
                "amount": _fmt(abs(delta)),
                "positionSide": side.upper() if self._dual and side else None,
            },
        )

    def fee_rate(self, *, symbol: str = "BTCUSDT", category: str = UTA_CATEGORY) -> Row:
        row = self._request(
            "GET",
            "/fapi/v1/commissionRate",
            params={"symbol": self._contract(symbol).native},
        )
        return _rates(row["makerCommissionRate"], row["takerCommissionRate"])

    def _params(self, order: _Order) -> Row:
        data: Row = {
            "symbol": order.contract.native,
            "side": order.side.upper(),
            "quantity": _fmt(order.size),
        }
        if self._dual:
            data["positionSide"] = (
                "LONG" if (order.side == "buy") != order.reduce else "SHORT"
            )
        elif order.reduce:
            data["reduceOnly"] = "true"
        return data

    def _submit(self, order: _Order) -> Row:
        data = self._params(order)
        data.update(type="MARKET", newClientOrderId=order.client or None)
        if order.price:
            data.update(
                type="LIMIT",
                price=_fmt(order.price),
                timeInForce={"post_only": "GTX", "ioc": "IOC", "gtc": "GTC"}[order.tif],
            )
        if order.stop:
            if order.price and order.tif != "ioc":
                raise ValueError("standalone stops require market or IOC entry")
            data["newOrderRespType"] = "RESULT"
        r = self._request("POST", "/fapi/v1/order", params=data)
        ack = self._ack(
            order.contract, r.get("orderId"), r.get("clientOrderId", order.client)
        )
        executed = (
            _number(r["executedQty"])
            if "executedQty" in r and r.get("status") != "NEW"
            else None
        )
        return self._protect(order, ack, executed)

    def _trade_pages(self, c: _Contract, row: Row) -> list[Row]:
        base: Row = {"symbol": c.native, "orderId": row["orderId"], "limit": 1000}
        trades: list[Row] = []
        created, updated = row.get("time"), row.get("updateTime")
        if created and updated:
            # The default trade horizon is seven days. Cover the whole order
            # lifetime, including GTC fills well before the last update.
            for lo, hi in self._history_windows(int(created), int(updated)):
                page = _rows(
                    self._request(
                        "GET",
                        "/fapi/v1/userTrades",
                        params={**base, "startTime": lo, "endTime": hi},
                    )
                )
                if len(page) >= 1000:
                    break
                trades.extend(page)
            else:
                return trades
        # A saturated time window can contain 1000+ fills in one millisecond.
        # Restart at the lowest trade ID without mixing time and ID selectors.
        cursor = 0
        trades.clear()
        while True:
            page = _rows(
                self._request(
                    "GET", "/fapi/v1/userTrades", params={**base, "fromId": cursor}
                )
            )
            trades.extend(page)
            if len(page) < 1000:
                return trades
            next_id = max(int(t["id"]) for t in page) + 1
            if next_id <= cursor:
                raise ValueError("non-advancing Binance execution ID")
            cursor = next_id

    def _normalize(self, row: Row, *, fees: bool = True) -> Row:
        c = self._contract(row["symbol"])
        filled = _number(row["executedQty"])
        details = (
            _fee_evidence(
                lambda: _trade_fees(
                    self._trade_pages(c, row),
                    str(row["orderId"]),
                    filled,
                    amount="commission",
                    size="qty",
                    currency="commissionAsset",
                    native=c.native,
                )
            )
            if fees and filled
            else _Fees()
        )
        reduce = _flag(row.get("reduceOnly", False)) or (
            row.get("positionSide"),
            row["side"],
        ) in {
            ("LONG", "SELL"),
            ("SHORT", "BUY"),
        }
        return self._order(
            c,
            row["orderId"],
            row.get("clientOrderId"),
            row["side"].lower(),
            row["origQty"],
            filled,
            row.get("avgPrice"),
            row["status"],
            reduce,
            value=row.get("cumQuote"),
            fees=details,
            created=row.get("time"),
            updated=row.get("updateTime"),
            price=row.get("price"),
        )

    def _lookup(
        self, c: _Contract | None, oid: str, client: str, *, cancel: bool
    ) -> Row:
        if c is None:
            raise ValueError("Binance order lookup requires symbol context")
        row = self._request(
            "DELETE" if cancel else "GET",
            "/fapi/v1/order",
            params={
                "symbol": c.native,
                "orderId": oid or None,
                "origClientOrderId": client if not oid else None,
            },
        )
        if cancel:
            return self._ack(c, row["orderId"], row.get("clientOrderId", client))
        self._check_detail(c, oid, client, row)
        return self._normalize(row)

    def _orders(
        self,
        c: _Contract | None,
        pending: bool,
        start: int | None,
        end: int | None,
        limit: int,
    ) -> list[Row]:
        if pending:
            rows = self._request(
                "GET", "/fapi/v1/openOrders", params={"symbol": c.native if c else None}
            )
            return [
                self._normalize(r, fees=False)
                for r in _rows(rows)
                if r["symbol"].endswith("USDT")
            ]
        history: list[Row] = []
        for contract in [c] if c else list(self._contracts.values()):
            rows = self._history_page("allOrders", contract, start, end, limit)
            history.extend(self._normalize(r) for r in rows)
        return sorted(history, key=lambda r: int(r["updatedTime"] or 0), reverse=True)

    def _history_page(
        self,
        resource: str,
        c: _Contract,
        start: int | None,
        end: int | None,
        limit: int,
    ) -> list[Row]:
        count = min(1000, limit)
        identity = "algoId" if resource == "allAlgoOrders" else "orderId"
        records: dict[str, Row] = {}
        for lo, hi in self._history_windows(start, end):
            # Without a lower ID bound Binance returns the *newest* page.
            # Start at the first possible positive ID even for dense timestamps.
            cursor = 1
            while True:
                params: Row = {
                    "symbol": c.native,
                    "startTime": lo,
                    "endTime": hi,
                    "limit": count,
                }
                params[identity] = cursor
                page = _rows(
                    self._request("GET", "/fapi/v1/" + resource, params=params)
                )
                for row in page:
                    if row["symbol"] != c.native or not row.get(identity):
                        raise ValueError("unexpected identity in Binance history")
                    key = str(row[identity])
                    if records.setdefault(key, row) != row:
                        raise ValueError("conflicting Binance history")
                if len(page) < count:
                    break
                next_id = max(int(row[identity]) for row in page) + 1
                if next_id <= cursor:
                    raise ValueError("non-advancing Binance history ID")
                cursor = next_id
        return list(records.values())

    def _trigger(self, order: _Order) -> Row:
        params = self._params(order)
        params.update(
            algoType="CONDITIONAL",
            type="TAKE_PROFIT_MARKET" if order.take_profit else "STOP_MARKET",
            triggerPrice=_fmt(_positive(order.stop, "trigger")),
            workingType="MARK_PRICE",
            clientAlgoId=order.client or None,
        )
        r = self._request("POST", "/fapi/v1/algoOrder", params=params)
        return self._ack(
            order.contract,
            r["algoId"],
            r.get("clientAlgoId", order.client),
            strategy=True,
        )

    def _algo(self, r: Row) -> Row:
        result = _strategy(
            self._contract(r["symbol"]),
            r["algoId"],
            self._client_id(r.get("clientAlgoId")),
            r["side"].lower(),
            r["quantity"],
            r["triggerPrice"],
            mark=r["workingType"] == "MARK_PRICE",
            market=r["orderType"].endswith("MARKET"),
            loss=r["orderType"] in {"STOP", "STOP_MARKET"},
            reducing=_flag(r.get("reduceOnly", False))
            or _flag(r.get("closePosition", False))
            or (r.get("positionSide"), r["side"])
            in {("SHORT", "BUY"), ("LONG", "SELL")},
        )
        result["wireClientOid"] = r.get("clientAlgoId")
        return result

    def _strategies(self) -> list[Row]:
        rows = _rows(self._request("GET", "/fapi/v1/openAlgoOrders"))
        if any(
            str(r.get("algoStatus", "NEW")).upper() not in {"NEW", "WORKING"}
            for r in rows
        ):
            raise ValueError("invalid Binance pending strategy state")
        return [self._algo(r) for r in rows if r["symbol"].endswith("USDT")]

    def _historical_strategies(
        self,
        start: int | None,
        end: int | None,
        limit: int,
        contract_filter: _Contract | None = None,
    ) -> list[Row]:
        history: list[Row] = []
        for contract in (
            [contract_filter] if contract_filter else list(self._contracts.values())
        ):
            for r in self._history_page("allAlgoOrders", contract, start, end, limit):
                state = r["algoStatus"].upper()
                if state in {"NEW", "WORKING"}:
                    continue
                history.append(
                    _historical_stop(
                        self._algo(r),
                        state in {"TRIGGERED", "FINISHED"},
                        r.get("triggerTime") or r.get("updateTime"),
                        r.get("createTime"),
                        r.get("actualOrderId"),
                    )
                )
        return history

    def _cancel_trigger(self, c: _Contract, oid: str) -> Row:
        self._request(
            "DELETE", "/fapi/v1/algoOrder", params={"algoId": oid, "symbol": c.native}
        )
        return {"orderId": oid}


_GATE = "/futures/usdt"


class GatePrivateClient(_Private):
    venue = "gate"

    _account_margin: str | None = None
    _position_mode: str | None = None
    _user_id: str | None = None

    def _authorize(self) -> None:
        super()._authorize()
        if self._dual or self._position_mode not in {None, "single"}:
            raise ValueError("Gate isolated execution requires one-way mode")

    def _wallet(self) -> Row:
        wallet = dict(self._request("GET", _GATE + "/accounts"))
        margin = {
            "0": "classic",
            "1": "multi_currency",
            "2": "portfolio",
            "3": "single_currency",
        }.get(str(wallet.get("margin_mode")), "unknown")
        dual = _flag(wallet["in_dual_mode"]) if "in_dual_mode" in wallet else None
        mode = (
            wallet.get("position_mode")
            or {True: "dual", False: "single", None: "unknown"}[dual]
        )
        if mode not in ("dual", "dual_plus", "single") or (
            dual is not None and mode != "dual_plus" and dual != (mode == "dual")
        ):
            mode = "unknown"
        self._account_margin = margin
        self._position_mode = mode
        self._mode_known = mode != "unknown"
        self._dual = mode == "dual"
        return wallet

    def _futures_writable(self, uid: str, detail: Row, wallet: Row) -> bool | None:
        """Verify the signing key against Gate's main API-key inventory."""
        key = detail.get("key")
        role = detail.get("copy_trading_role")
        if type(role) is not int:
            return None
        if role != 0:
            return False
        # Only the exact signer's inventory perms can prove a grant. Reject
        # alternative permission fields instead of giving one source precedence.
        extra_permissions = {"permissions", "read_only", "write", "futures"}
        wallet_role = wallet.get("copy_trading_role", 0)
        if (
            not self._key
            or "perms" in detail
            or extra_permissions.intersection(detail)
            or "perms" in wallet
            or extra_permissions.intersection(wallet)
            or type(wallet_role) is not int
            or wallet_role != 0
            or not isinstance(key, dict)
            or set(key) != {"mode"}
            or type(key["mode"]) is not int
            or key["mode"] != 1
        ):
            return None
        try:
            inventory = _rows(self._request("GET", "/account/main_keys"))
        except (VenueAPIError, ValueError):
            # Keep wallet/identity reads available for reconciliation and exits.
            return None

        # A matching mask creates ambiguity even if the restrictions agree.
        matches = []
        for row in inventory:
            identifier = row.get("key")
            if (
                not isinstance(identifier, str)
                or not identifier
                or identifier.strip() != identifier
            ):
                return None
            if "*" in identifier:
                if not re.fullmatch(r"[A-Za-z0-9]{12}[*]{5}", identifier):
                    return None
                if identifier == self._key[:12] + "*****":
                    return None
            elif identifier == self._key:
                matches.append(row)
        if len(matches) != 1:
            return None
        record = matches[0]
        record_role = record.get("copy_trading_role", 0)
        if (
            str(record.get("user_id")) != uid
            or type(record.get("state")) is not int
            or record["state"] != 1
            or type(record.get("mode")) is not int
            or record["mode"] != key["mode"]
            or extra_permissions.intersection(record)
            or type(record_role) is not int
            or record_role != 0
        ):
            return None
        for restriction in ("ip_whitelist", "currency_pairs"):
            if restriction in record and restriction in detail:
                if (
                    not _string_list(detail.get(restriction))
                    or not _string_list(record.get(restriction))
                    or sorted(detail[restriction]) != sorted(record[restriction])
                ):
                    return None
        try:
            grants = _rows(record.get("perms"))
        except ValueError:
            return None
        rights: dict[str, bool] = {}
        for grant in grants:
            name, read_only = grant.get("name"), grant.get("read_only")
            if (
                set(grant) != {"name", "read_only"}
                or not isinstance(name, str)
                or not name
                or name.strip().lower() != name
                or name in rights
                or type(read_only) is not bool
            ):
                return None
            rights[name] = not read_only
        return "futures" in rights and "copy" not in rights and all(rights.values())

    def account_info(self) -> Row:
        wallet = self._wallet()
        detail = self._request("GET", "/account/detail")
        if not isinstance(detail, dict):
            raise ValueError("invalid Gate account detail")
        uid = str(detail.get("user_id") or "").strip()
        if not uid.isascii() or not uid.isdigit() or int(uid) <= 0:
            raise ValueError("Gate account has no stable identifier")
        if any(
            v not in (None, "") and str(v) != uid
            for v in (self._user_id, wallet.get("user"), wallet.get("user_id"))
        ):
            raise ValueError("conflicting Gate account identifiers")
        self._user_id = uid
        supported = (
            self._account_margin == "classic"
            and self._position_mode == "single"
            and wallet.get("currency") == "USDT"
        )
        return {
            **_account(
                uid,
                writable=self._futures_writable(uid, detail, wallet)
                if supported
                else None,
                mode=self._account_margin or "unknown",
            ),
            **self._assets(wallet),
            "positionMode": self._position_mode,
            "isolatedMarginSupported": supported,
        }

    @staticmethod
    def _assets(wallet: Row) -> Row:
        total = _number(wallet["total"])
        return _balances(
            total + _number(wallet.get("unrealised_pnl", 0)), wallet["available"], total
        )

    def account_assets(self) -> Row:
        return self._assets(self._wallet())

    def hold_mode(self) -> str:
        self._wallet()
        if self._position_mode == "dual_plus":
            return "split"
        if not self._mode_known:
            raise ValueError("unknown or conflicting Gate position mode")
        return _mode(self._dual)

    def _positions(self, settings: bool) -> list[Row]:
        rows = _rows(
            self._request("GET", _GATE + "/positions", params={"holding": "true"})
        )
        if settings:
            held = {r["contract"] for r in rows}
            for symbol in sorted(self._configured):
                native = self._contract(symbol).native
                if native not in held:
                    rows.append(self._request("GET", _GATE + "/positions/" + native))
        return [
            _position(
                self._contract(r["contract"]),
                r["size"],
                entry=r.get("entry_price"),
                mark=r.get("mark_price"),
                leverage=r["leverage"],
                margin=r.get("margin"),
                isolated=_number(r["leverage"]) > 0,
                pnl=r.get("unrealised_pnl"),
                liquidation=r.get("liq_price"),
                funding=r.get("pnl_fund"),
                side={"dual_long": "long", "dual_short": "short"}.get(
                    str(r.get("mode")), ""
                ),
                position_id=r.get("position_id"),
                created=_gate_ms(r, "open_time", "create_time"),
                updated=_gate_ms(r, "update_time"),
            )
            for r in rows
            if settings or _number(r["size"])
        ]

    def _leverage(self, c: _Contract, leverage: str, side: str | None) -> Any:
        return self._request(
            "POST",
            f"{_GATE}/positions/{c.native}/leverage",
            params={"leverage": leverage},
        )

    def _margin(self, c: _Contract, delta: Decimal, side: str | None) -> Any:
        return self._request(
            "POST",
            f"{_GATE}/positions/{c.native}/margin",
            params={"change": _fmt(delta)},
        )

    def fee_rate(self, *, symbol: str = "BTCUSDT", category: str = UTA_CATEGORY) -> Row:
        native = self._contract(symbol).native
        row = self._request("GET", _GATE + "/fee", params={"contract": native})[native]
        return _rates(row["maker_fee"], row["taker_fee"])

    def _submit(self, order: _Order) -> Row:
        if not order.reduce and self._account_margin not in {None, "classic"}:
            raise ValueError("unsupported Gate account margin mode")
        if order.stop and order.price and order.tif != "ioc":
            raise ValueError("standalone stops require market or IOC entry")
        data: Row = {
            "contract": order.contract.native,
            "size": order.signed_size,
            "price": _fmt(order.price) if order.price else "0",
            "reduce_only": order.reduce,
            "tif": ("poc" if order.tif == "post_only" else order.tif)
            if order.price
            else "ioc",
        }
        if order.client:
            data["text"] = order.client
        row = self._request("POST", _GATE + "/orders", body=data)
        ack = self._ack(order.contract, row.get("id"), row.get("text", order.client))
        executed = None
        if "left" in row and row.get("status") != "open":
            executed = abs(_number(row["size"])) - abs(_number(row["left"]))
        return self._protect(order, ack, executed)

    def _normalize(self, row: Row, *, fees: bool = True) -> Row:
        c = self._contract(row["contract"])
        size = _number(row["size"])
        filled = abs(size) - abs(_number(row["left"]))
        if filled < 0 or (
            not c.decimal_size
            and (
                size != size.to_integral_value() or filled != filled.to_integral_value()
            )
        ):
            raise ValueError("invalid Gate contract count")
        status = row["status"]
        if status == "finished":
            reason = row.get("finish_as")
            status = (
                "filled"
                if (reason == "filled" or (not reason and size and filled == abs(size)))
                else "cancelled"
            )

        def load_fees() -> _Fees:
            if row.get("fee") not in (None, ""):
                evidence = _Fees()
                evidence.add_gate(row)
                return evidence
            trades = self._pages(
                "/my_trades", {"contract": c.native, "order": row["id"], "limit": 1000}
            )
            return _trade_fees(
                _rows(trades),
                str(row["id"]),
                filled,
                amount="fee",
                size="size",
                identity="order_id",
                currency="fee_currency",
                native=c.native,
            )

        details = _fee_evidence(load_fees) if fees and filled else _Fees()
        if fees and filled and not details.details:
            details.add_gate(row)
        result = self._order(
            c,
            row["id"],
            row.get("text"),
            "buy" if size > 0 else "sell",
            size,
            filled,
            row.get("fill_price"),
            status,
            _flag(_first(row, "is_reduce_only", "reduce_only", default=False)),
            fees=details,
            price=row.get("price"),
            created=_gate_ms(row, "create_time"),
            updated=_gate_ms(row, "finish_time", "update_time", "create_time"),
        )

        if not size:
            # Zero is a close-all sentinel, with no signed direction or fill size.
            auto_size = row.get("auto_size")
            leg = (
                {"close_short": "short", "close_long": "long"}.get(auto_size)
                if isinstance(auto_size, str)
                else None
            )
            result.update(
                closeAll=True,
                reduceOnly=True,
                posSide=leg,
                side={"short": "buy", "long": "sell"}.get(leg or ""),
                execution_pending=status == "filled",
            )
        return result

    def _lookup(
        self, c: _Contract | None, oid: str, client: str, *, cancel: bool
    ) -> Row:
        key = oid or client
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", key):
            raise ValueError("invalid Gate order ID")
        if cancel:
            # DELETE has no symbol parameter. Resolve a cold order or mutable
            # text to its immutable exchange ID before changing anything.
            if client or (
                c and c.symbol not in self._symbols.get(("order", oid), set())
            ):
                target = self._request("GET", f"{_GATE}/orders/{key}")
                self._check_detail(c, oid, client, target)
                c = self._contract(target["contract"])
                oid = str(target["id"])
                client = str(target.get("text") or "")
            if not oid.isdigit():
                raise ValueError("invalid Gate cancellation identity")
            row = self._request("DELETE", f"{_GATE}/orders/{oid}")
            if (
                str(row.get("id")) != oid
                or (c and row.get("contract", c.native) != c.native)
                or (client and row.get("text", client) != client)
            ):
                raise ValueError("conflicting Gate cancellation acknowledgement")
            return {"orderId": oid, "clientOid": self._client_id(row.get("text"))}
        row = self._request("GET", f"{_GATE}/orders/{key}")
        self._check_detail(c, oid, client, row)
        return self._normalize(row)

    def _orders(
        self,
        c: _Contract | None,
        pending: bool,
        start: int | None,
        end: int | None,
        limit: int,
    ) -> list[Row]:
        params: Row = {
            "contract": c.native if c else None,
            "status": "open" if pending else "finished",
            "limit": min(limit, 100),
            "from": start // 1000 if start is not None else None,
            "to": end // 1000 if end is not None else None,
        }
        ranged = not pending and (start is not None or end is not None)
        path = "/orders_timerange" if ranged else "/orders"
        if ranged:
            params.pop("status")
        rows = self._pages(path, params)
        return [
            self._normalize(r, fees=not pending)
            for r in rows
            if (not c or r["contract"] == c.native)
            and (
                not ranged
                or (
                    r.get("status") != "open"
                    and _in_window(
                        _gate_ms(r, "finish_time", "update_time", "create_time"),
                        start,
                        end,
                    )
                )
            )
        ]

    def _pages(self, path: str, params: Row) -> list[Row]:
        result: list[Row] = []
        seen: set[str] = set()
        while True:
            rows = _rows(
                self._request(
                    "GET", _GATE + path, params={**params, "offset": len(result)}
                )
            )
            if len(rows) >= params["limit"]:
                token = json.dumps(rows, sort_keys=True)
                if token in seen:
                    raise ValueError("non-advancing Gate pagination")
                seen.add(token)
            result.extend(rows)
            if len(rows) < params["limit"]:
                return result

    def _trigger(self, order: _Order) -> Row:
        initial: Row = {
            "contract": order.contract.native,
            "size": order.signed_size,
            "price": "0",
            "tif": "ioc",
            "reduce_only": True,
        }
        if order.contract.decimal_size:
            initial["amount"] = initial.pop("size")
        if order.client:
            initial["text"] = order.client
        above = (order.side == "buy") != order.take_profit
        trigger = {
            "strategy_type": 0,
            "price_type": 1,
            "price": _fmt(_positive(order.stop, "trigger")),
            "rule": 1 if above else 2,
            "expiration": 86400 * 7,
        }
        row = self._request(
            "POST",
            _GATE + "/price_orders",
            body={"initial": initial, "trigger": trigger},
        )
        initial_ack = row.get("initial") or {}
        if (
            initial_ack.get("contract", order.contract.native) != order.contract.native
            or initial_ack.get("text", order.client) != order.client
        ):
            raise ValueError("conflicting Gate strategy acknowledgement")
        return self._ack(order.contract, row["id"], order.client, strategy=True)

    def _price_order(self, row: Row, *, historical: bool = False) -> Row:
        if not historical and row.get("status", "open") != "open":
            raise ValueError("invalid Gate pending strategy state")
        initial, trigger = row["initial"], row["trigger"]
        c = self._contract(initial["contract"])
        size = _number(_first(initial, "amount", "size"))
        close = _flag(initial.get("close", False))
        auto = str(initial.get("auto_size") or "")
        kind = str(row.get("order_type") or "")
        close_all = not size and (
            close
            or auto in {"close_short", "close_long"}
            or kind in {"close-short-position", "close-long-position"}
        )
        reducing = close_all or _flag(
            _first(initial, "reduce_only", "is_reduce_only", default=False)
        )
        if close_all:
            leg = (
                "short"
                if auto == "close_short" or kind == "close-short-position"
                else (
                    "long"
                    if auto == "close_long" or kind == "close-long-position"
                    else ""
                )
            )
            if historical:
                size = abs(_number(row.get("trade_size") or 0))
            else:
                position = _one(
                    [
                        p
                        for p in self.current_positions()
                        if p["symbol"] == c.symbol and (not leg or p["posSide"] == leg)
                    ]
                )
                leg = position["posSide"]
                size = _number(position["total"]) / c.unit
            if not leg:
                raise ValueError("ambiguous Gate close-all direction")
            if leg == "long":
                size = -size
        elif not size:
            raise ValueError("invalid zero-size Gate strategy")
        buy = size > 0 or (
            not size and (auto == "close_short" or kind == "close-short-position")
        )
        stop = _strategy(
            c,
            row["id"],
            self._client_id(initial.get("text")),
            "buy" if buy else "sell",
            size,
            trigger["price"],
            mark=int(trigger["price_type"]) == 1,
            market=_number(initial["price"]) == 0,
            loss=(int(trigger["rule"]) == 1) == buy,
            reducing=reducing,
        )
        created = _gate_ms(row, "create_time")
        seconds = int(trigger.get("expiration") or 0)
        expires = created + seconds * 1000 if created and seconds else None
        now = time.time() if self._now is None else self._now
        expiring = bool(
            seconds
            and (
                seconds <= 86400
                or not created
                or created <= 0
                or created > now * 1000
                or not expires
                or expires <= (now + 86400) * 1000
            )
        )
        stop.update(
            wireClientOid=initial.get("text"),
            close=close,
            closeAll=bool(close_all),
            auto_size=auto,
            order_type=kind,
            createdTime=created,
            expiration=seconds,
            expiresAt=expires,
            expiring=expiring,
        )
        if expiring and not historical:
            # Do not count a stop expiring before the next daily check as durable protection.
            stop["orderStatus"] = "expiring"
            stop["slOrderType"] = "expiring"
        return stop

    def _strategies(self) -> list[Row]:
        return [
            self._price_order(r)
            for r in self._pages("/price_orders", {"status": "open", "limit": 100})
        ]

    def _historical_strategies(
        self,
        start: int | None,
        end: int | None,
        limit: int,
        contract_filter: _Contract | None = None,
    ) -> list[Row]:
        rows = self._pages(
            "/price_orders", {"status": "finished", "limit": min(100, limit)}
        )
        history = []
        for r in rows:
            if contract_filter and r["initial"]["contract"] != contract_filter.native:
                continue
            updated = _gate_ms(r, "finish_time", "update_time")
            if not _in_window(updated, start, end):
                continue
            success = r.get("finish_as") == "succeeded"
            stop = _historical_stop(
                self._price_order(r, historical=True),
                success,
                updated,
                _gate_ms(r, "create_time"),
                r.get("trade_id"),
            )
            if success and stop["closeAll"]:
                stop["execution_pending"] = True
                if stop["executeOrderId"]:
                    child = self._lookup(
                        self._contract(stop["symbol"]),
                        stop["executeOrderId"],
                        "",
                        cancel=False,
                    )
                    if child["side"] != stop["side"] or not child["reduceOnly"]:
                        raise ValueError("conflicting Gate close-all execution")
                    if _number(child["cumExecQty"]) > 0:
                        stop.update(
                            qty=child["qty"],
                            cumExecQty=child["cumExecQty"],
                            execution_pending=False,
                        )
            history.append(stop)
        return history

    def position_history(
        self,
        *,
        start_time_ms: int | None = None,
        end_time_ms: int | None = None,
        limit: int = 100,
    ) -> list[Row]:
        rows = self._pages(
            "/position_close",
            {
                "limit": min(100, limit),
                "from": start_time_ms // 1000 if start_time_ms is not None else None,
                "to": end_time_ms // 1000 if end_time_ms is not None else None,
            },
        )
        return [
            {
                "symbol": self._contract(r["contract"]).symbol,
                "posSide": r.get("side"),
                "positionId": r.get("position_id"),
                "totalFunding": _funding(r.get("pnl_fund")),
                "createdTime": _gate_ms(
                    r, "first_open_time", "open_time", "create_time"
                ),
                "updatedTime": _gate_ms(r, "time", "finish_time"),
            }
            for r in rows
            if _in_window(
                _gate_ms(r, "time", "finish_time"), start_time_ms, end_time_ms
            )
        ]

    def _cancel_trigger(self, c: _Contract, oid: str) -> Row:
        if not oid.isdigit():
            raise ValueError("invalid Gate price order ID")
        self._request("DELETE", f"{_GATE}/price_orders/{oid}")
        return {"orderId": oid}


class BybitPrivateClient(_Private):
    venue = "bybit"

    def _init_contracts(self, contracts: Contracts | None) -> None:
        super()._init_contracts(contracts)
        self._unified_isolated: bool | None = None
        self._position_modes: dict[str, bool] = {}
        self._nonisolated_symbols: set[str] = set()

    def _list(self, path: str, params: Row) -> list[Row]:
        if path != "order/history":
            return self._list_pages(path, params)
        records: dict[tuple[str, str], Row] = {}
        for lo, hi in self._history_windows(
            params.get("startTime"), params.get("endTime")
        ):
            query = {**params, "startTime": lo, "endTime": hi}
            rows = self._list_pages(path, query)
            # The default history excludes unfilled cancellations. Filtering
            # for them alone would in turn omit partial executions.
            now = int((time.time() if self._now is None else self._now) * 1000)
            recent = max(now - 86_400_000, lo or 0)
            until = min(now, hi if hi is not None else now)
            if recent <= until:
                terminal = self._list_pages(
                    path,
                    {
                        **query,
                        "orderStatus": "Cancelled,Rejected,Deactivated",
                        "startTime": recent,
                        "endTime": until,
                    },
                )
                if len(terminal) >= 10000:
                    raise ValueError("incomplete Bybit terminal order history")
                rows.extend(terminal)
            for row in rows:
                if not row["symbol"].endswith("USDT"):
                    continue
                key = row["symbol"], str(row["orderId"])
                if records.setdefault(key, row) != row:
                    raise ValueError("conflicting Bybit history")
        return list(records.values())

    def _list_pages(self, path: str, params: Row) -> list[Row]:
        rows: list[Row] = []
        seen: set[str] = set()
        while True:
            page = self._request(
                "GET", "/v5/" + path, params={"category": "linear", **params}
            )
            raw = _rows(page["list"])
            rows.extend(raw)
            cursor = page.get("nextPageCursor")
            if not cursor:
                return rows
            if cursor in seen:
                raise ValueError("non-advancing Bybit cursor")
            seen.add(cursor)
            params = {**params, "cursor": cursor}

    def _account_mode(self) -> str:
        raw = self._request("GET", "/v5/account/info")
        mode = raw.get("marginMode")
        if not isinstance(mode, str) or str(raw.get("unifiedMarginStatus", 5)) not in {
            "3",
            "4",
            "5",
            "6",
        }:
            self._unified_isolated = None
            return "unknown"
        self._unified_isolated = {
            "ISOLATED_MARGIN": True,
            "REGULAR_MARGIN": False,
            "PORTFOLIO_MARGIN": False,
        }.get(mode)
        if self._unified_isolated is None:
            return "unknown"
        return "isolated" if self._unified_isolated else "crossed"

    def account_info(self) -> Row:
        mode = self._account_mode()
        key = self._request("GET", "/v5/user/query-api")
        if not isinstance(key, dict):
            key = {}
        grants = key.get("permissions")
        readonly = key.get("readOnly")
        writable: bool | None = None
        if (
            isinstance(grants, dict)
            and grants
            and all(_string_list(group) for group in grants.values())
            and type(readonly) is int
            and readonly in {0, 1}
            and key.get("apiKey", self._key) == self._key
        ):
            futures = {"Order", "Position"}.issubset(
                grants.get("ContractTrade", [])
            ) or ("DerivativesTrade" in grants.get("Derivatives", []))
            writable = (
                readonly == 0
                and futures
                and not grants.get("CopyTrading")
                and self._unified_isolated is True
            )
        info = _account(
            _first(key, "userID", "userId", "uid"), writable=writable, mode=mode
        )
        info["isolatedMarginSupported"] = self._unified_isolated
        return info

    def account_assets(self) -> Row:
        wallet = self._request(
            "GET", "/v5/account/wallet-balance", params={"accountType": "UNIFIED"}
        )
        account = _one(wallet["list"])
        coin = _one([r for r in _rows(account["coin"]) if r["coin"] == "USDT"])
        balance = _number(coin["walletBalance"])
        reserved = sum(
            max(Decimal(0), _number(coin.get(k) or 0))
            for k in (
                "totalPositionIM",
                "totalOrderIM",
                "locked",
                "bonus",
                "accruedInterest",
            )
        )
        # borrowAmount includes spotBorrow. Reserve their union only once.
        liability = max(
            Decimal(0),
            _number(coin.get("borrowAmount") or 0),
            _number(coin.get("spotBorrow") or 0),
        )
        caps = [balance - reserved - liability]
        for value in (
            coin.get("availableBalance"),
            coin.get("availableToWithdraw"),
            coin.get("equity"),
            account.get("totalAvailableBalance"),
        ):
            if value not in (None, ""):
                caps.append(_number(value))
        free = max(Decimal(0), min(caps))
        return {
            **_balances(coin["equity"], free, balance),
            "liabilityReserve": _fmt(liability),
        }

    def _raw_positions(self) -> list[Row]:
        rows = self._list("position/list", {"settleCoin": "USDT", "limit": 200})
        return [r for r in rows if r["symbol"].endswith("USDT")]

    def _record_modes(self, rows: list[Row]) -> None:
        modes = dict(self._position_modes)
        for row in rows:
            index = int(row["positionIdx"])
            if row.get("marginMode") not in (None, "", "ISOLATED_MARGIN", "isolated"):
                self._nonisolated_symbols.add(row["symbol"])
            if index not in {0, 1, 2}:
                raise ValueError("invalid Bybit position index")
            if modes.setdefault(row["symbol"], bool(index)) != bool(index):
                raise ValueError("conflicting Bybit position mode")
        if len(set(modes.values())) > 1:
            raise ValueError("mixed Bybit position modes are unsupported")
        self._position_modes = modes
        self._dual = any(modes.values())
        self._mode_known = bool(modes)

    def _verify_mode(self, native: str) -> None:
        if native not in self._position_modes:
            rows = self._list("position/list", {"symbol": native})
            if not rows or any(r.get("symbol") != native for r in rows):
                raise ValueError(f"missing Bybit position mode for {native}")
            self._record_modes(rows)

    def hold_mode(self) -> str:
        rows = self._raw_positions()
        self._record_modes(rows)
        if not rows:
            self._verify_mode(next(iter(self._native), "BTCUSDT"))
        self._mode_known = True
        return _mode(self._dual)

    def _positions(self, settings: bool) -> list[Row]:
        rows = self._raw_positions()
        if settings:
            seen = {(r["symbol"], int(r["positionIdx"])) for r in rows}
            missing = {
                self._contract(sym).native
                for sym, leg in self._configured_legs
                if (self._contract(sym).native, self._index(leg)) not in seen
            }
            for native in sorted(missing):
                for raw in self._list("position/list", {"symbol": native}):
                    if raw["symbol"] != native:
                        raise ValueError("unexpected Bybit leverage instrument")
                    key = (native, int(raw["positionIdx"]))
                    if key not in seen:
                        rows.append(raw)
                        seen.add(key)
        self._record_modes(rows)
        # tradeMode=0 is also returned by isolated UTA 2.0 accounts.
        if self._unified_isolated is None and rows:
            self._account_mode()
        result: list[Row] = []
        for r in rows:
            if not settings and not _number(r.get("size") or 0):
                continue
            hedge_side = {1: "long", 2: "short"}.get(int(r["positionIdx"]))
            side = hedge_side or ("short" if r.get("side") == "Sell" else "long")
            pos = _position(
                self._contract(r["symbol"]),
                r.get("size") or 0,
                entry=r.get("avgPrice"),
                mark=r.get("markPrice"),
                leverage=r["leverage"],
                margin=next(
                    (
                        r[k]
                        for k in ("positionIM", "positionIMByMp", "positionBalance")
                        if _number(r.get(k) or 0) > 0
                    ),
                    None,
                ),
                isolated=self._unified_isolated is True
                and r["symbol"] not in self._nonisolated_symbols,
                pnl=r.get("unrealisedPnl"),
                liquidation=r.get("liqPrice"),
                side=side,
                created=r.get("createdTime"),
                updated=r.get("updatedTime"),
            )
            if self._unified_isolated is None:
                pos["marginMode"] = "unknown"
            pos["configSide"] = hedge_side
            pos["positionIdx"] = r["positionIdx"]
            result.append(pos)
        return result

    def _leverage(self, c: _Contract, leverage: str, side: str | None) -> Any:
        body = {
            "category": "linear",
            "symbol": c.native,
            "buyLeverage": leverage,
            "sellLeverage": leverage,
        }
        # Unified margin mode is account-wide. Never change that setting implicitly.
        if self._unified_isolated is None:
            self._account_mode()
        if self._unified_isolated is not True:
            raise ValueError("Bybit UNIFIED account is not in isolated mode")
        try:
            return self._request("POST", "/v5/position/set-leverage", body=body)
        except VenueAPIError as exc:
            if exc.code != "110043":
                raise
            return {}

    def _index(self, side: str | None) -> int:
        if not self._dual:
            return 0
        if side not in {"long", "short"}:
            raise ValueError("hedge mode requires a position side")
        return 1 if side == "long" else 2

    def _margin(self, c: _Contract, delta: Decimal, side: str | None) -> Any:
        return self._request(
            "POST",
            "/v5/position/add-margin",
            body={
                "category": "linear",
                "symbol": c.native,
                "margin": _fmt(delta),
                "positionIdx": self._index(side),
            },
        )

    def fee_rate(self, *, symbol: str = "BTCUSDT", category: str = UTA_CATEGORY) -> Row:
        row = _one(
            self._list("account/fee-rate", {"symbol": self._contract(symbol).native})
        )
        return _rates(row["makerFeeRate"], row["takerFeeRate"])

    def _create(self, order: _Order, *, conditional: bool) -> Row:
        if order.stop and not conditional and not order.client:
            raise ValueError("protected Bybit entry requires client_oid")
        if not order.reduce:
            if self._unified_isolated is None:
                self._account_mode()
            if self._unified_isolated is not True:
                raise ValueError(
                    "Bybit requires a verified isolated account for entries"
                )
            self._verify_mode(order.contract.native)
            if order.contract.native in self._nonisolated_symbols:
                raise ValueError("Bybit position is not isolated")
        elif self._position_modes:
            self._verify_mode(order.contract.native)
        leg = "long" if (order.side == "buy") != order.reduce else "short"
        data: Row = {
            "category": "linear",
            "symbol": order.contract.native,
            "positionIdx": self._index(leg),
            "side": order.side.title(),
            "orderType": "Market",
            "qty": _fmt(order.size),
            "reduceOnly": order.reduce,
        }
        if order.client:
            data["orderLinkId"] = order.client
        if order.price:
            data.update(
                orderType="Limit",
                price=_fmt(order.price),
                timeInForce={"post_only": "PostOnly", "ioc": "IOC", "gtc": "GTC"}[
                    order.tif
                ],
            )
        if conditional:
            data.update(
                triggerPrice=_fmt(_positive(order.stop, "trigger")),
                triggerBy="MarkPrice",
                triggerDirection=1 if (order.side == "buy") != order.take_profit else 2,
                closeOnTrigger=True,
            )
        elif order.stop:
            data.update(
                stopLoss=_fmt(order.stop),
                slTriggerBy="MarkPrice",
                slOrderType="Market",
                tpslMode="Partial",
            )
        row = self._request("POST", "/v5/order/create", body=data)
        ack = self._ack(
            order.contract,
            row.get("orderId"),
            row.get("orderLinkId", order.client),
            strategy=conditional,
        )
        if order.stop and not conditional:
            if (
                not ack["orderId"]
                or row.get("orderLinkId", order.client) != order.client
            ):
                raise VenueAPIError(
                    self.venue,
                    "entry",
                    "unconfirmed",
                    "missing or conflicting Bybit parent",
                )
            self._bind_parent(order.contract.symbol, ack["orderId"], order.client)
            ack["protection_pending"] = True
            self._attached[order.contract.symbol, ack["orderId"]] = (
                order.stop,
                order.client,
            )
        return ack

    def _submit(self, order: _Order) -> Row:
        return self._create(order, conditional=False)

    def _trigger(self, order: _Order) -> Row:
        return self._create(order, conditional=True)

    def _normalize(self, row: Row, *, fees: bool = True) -> Row:
        c = self._contract(row["symbol"])
        filled = _number(row["cumExecQty"])
        details = (
            _fee_evidence(
                lambda: _trade_fees(
                    self._list(
                        "execution/list",
                        {"symbol": c.native, "orderId": row["orderId"], "limit": 100},
                    ),
                    str(row["orderId"]),
                    filled,
                    amount="execFee",
                    size="execQty",
                    currency="feeCurrency",
                    native=c.native,
                )
            )
            if fees and filled
            else _Fees()
        )
        result = self._order(
            c,
            row["orderId"],
            row.get("orderLinkId"),
            row["side"].lower(),
            row["qty"],
            filled,
            row.get("avgPrice"),
            row["orderStatus"],
            _flag(row.get("reduceOnly", False)),
            value=row.get("cumExecValue"),
            fees=details,
            price=row.get("price"),
            created=row.get("createdTime"),
            updated=row.get("updatedTime"),
        )
        if filled and not result["reduceOnly"]:
            try:
                self._confirm_attachment(c, row, result)
            except (
                ValueError,
                VenueAPIError,
                KeyError,
                TypeError,
                requests.RequestException,
                TimeoutError,
            ) as exc:
                result["protection_error"] = str(exc)
        return result

    def _confirm_attachment(self, c: _Contract, raw: Row, result: Row) -> None:
        expected = self._attached.get((c.symbol, result["orderId"]))
        parent = str(raw.get("orderLinkId") or "")
        intent = self._entry_intents.get((c.symbol, result["clientOid"]))
        if intent and intent.stop:
            if result["side"] != intent.side:
                result["protection_pending"] = True
                return
            expected = intent.stop, intent.client
        trigger = _number(raw.get("stopLoss") or 0)
        if not expected and not trigger:
            return
        result["protection_pending"] = True
        if not parent or (
            expected and (parent != expected[1] or (trigger and trigger != expected[0]))
        ):
            return
        if not expected and not self._parent_registered(c, parent):
            return
        price = expected[0] if expected else trigger
        idx = int(raw.get("positionIdx", self._index(result["posSide"])))
        if idx not in {0, 2 if result["posSide"] == "short" else 1}:
            return
        if (
            c.native in self._position_modes
            and bool(idx) != self._position_modes[c.native]
        ):
            return
        side = "buy" if result["side"] == "sell" else "sell"
        order = _Order(
            c, side, c.stop_size(result["cumExecQty"]), None, "gtc", True, parent, price
        )
        for attempt in range(3):
            if attempt:
                time.sleep(0.1)
            children = self._list(
                "order/realtime",
                {"symbol": c.native, "orderFilter": "StopOrder", "limit": 50},
            )
            linked = [
                child
                for child in children
                if child.get("parentOrderLinkId") == parent
                and child.get("symbol") == c.native
                and child.get("orderStatus") == "Untriggered"
                and int(child.get("positionIdx", -1)) == idx
                and child.get("side", "").lower() == side
                and int(child.get("triggerDirection", 0)) == (1 if side == "buy" else 2)
                and _flag(child.get("reduceOnly", False))
            ]
            matches = [
                s
                for s in map(self._stop_order, linked)
                if self._matches_trigger(order, s)
            ]
            if matches:
                stop = _one(matches)
                self._owned_stops[c.symbol, stop["orderId"]] = stop["clientOid"]
                result.update(
                    {k: stop[k] for k in ("stopLoss", "slTriggerBy", "slOrderType")}
                )
                result.update(protection_pending=False, stopOrderId=stop["orderId"])
                return

    def _lookup(
        self, c: _Contract | None, oid: str, client: str, *, cancel: bool
    ) -> Row:
        params = {"orderId": oid} if oid else {"orderLinkId": client}
        if cancel:
            if c is None:
                raise ValueError("Bybit cancellation requires symbol context")
            raw = self._request(
                "POST",
                "/v5/order/cancel",
                body={"category": "linear", "symbol": c.native, **params},
            )
            return self._ack(c, raw["orderId"], raw.get("orderLinkId", client))
        params.update({"symbol": c.native} if c else {"settleCoin": "USDT"})
        rows = self._list("order/realtime", params) or self._list(
            "order/history", params
        )
        raw = _one(rows)
        self._check_detail(c, oid, client, raw)
        return self._normalize(raw)

    def _orders(
        self,
        c: _Contract | None,
        pending: bool,
        start: int | None,
        end: int | None,
        limit: int,
    ) -> list[Row]:
        params: Row = {"symbol": c.native} if c else {"settleCoin": "USDT"}
        params.update(limit=min(limit, 50))
        if pending:
            params.update(orderFilter="Order")
        else:
            # Include triggered stop executions in addition to ordinary orders.
            params.update(startTime=start, endTime=end)
        rows = self._list(
            "order/realtime" if pending else "order/history",
            params,
        )
        return [
            self._normalize(r, fees=not pending)
            for r in rows
            if r["symbol"].endswith("USDT")
        ]

    def _stop_order(self, r: Row, *, historical: bool = False) -> Row:
        c = self._contract(r["symbol"])
        wire = str(r.get("orderLinkId") or "")
        parent = str(r.get("parentOrderLinkId") or "")
        if not wire and self._parent_registered(c, parent):
            wire = parent
        requested = _number(_first(r, "origQty", "qty"))
        executed = _number(_first(r, "cumExecQty", "filledQty", default=0))
        remaining = _number(_first(r, "leavesQty", default=requested - executed))
        if not 0 <= executed <= requested or not 0 <= remaining <= requested:
            raise ValueError("invalid remaining Bybit stop quantity")
        # Live protection is measured in remaining units. History is matched
        # against the original request, including cancelled partial executions.
        size = requested if historical else min(remaining, requested - executed)
        stop = _strategy(
            c,
            r["orderId"],
            self._client_id(wire),
            r["side"].lower(),
            size,
            r["triggerPrice"],
            mark=r["triggerBy"] == "MarkPrice",
            market=r["orderType"] == "Market",
            loss=int(r["triggerDirection"]) == (1 if r["side"] == "Buy" else 2),
            reducing=_flag(r.get("reduceOnly", False)),
        )
        index = str(r.get("positionIdx", ""))
        leg = {"1": "long", "2": "short"}.get(index, stop["posSide"])
        wrong_leg = leg != stop["posSide"]
        stop.update(
            parentOrderLinkId=parent,
            wireClientOid=wire,
            positionIdx=r.get("positionIdx"),
            posSide=leg,
            origQty=_fmt(requested * c.unit),
            filledQty=_fmt(executed * c.unit),
        )
        if historical:
            stop["cumExecQty"] = stop["filledQty"]
            return stop
        stop["leavesQty"] = stop["qty"]
        state = str(r.get("orderStatus") or "")
        mode = self._position_modes.get(c.native)
        if (
            wrong_leg
            or index not in {"0", "1", "2"}
            or (mode is not None and mode != (index != "0"))
        ):
            stop["orderStatus"] = "failed"
        elif state == "Triggered":
            stop["orderStatus"] = "triggered"
        elif state == "Filled":
            stop["orderStatus"] = "filled"
        elif _status(state, executed) == "cancelled":
            stop["orderStatus"] = "cancelled"
        elif state == "PartiallyFilled" and size > 0 and executed > 0:
            # The execution is still working, but its trigger has fired.
            stop.update(orderStatus="partially_filled", status="triggered")
        elif state != "Untriggered" or not size or executed:
            stop["orderStatus"] = "failed"
        return stop

    def _strategies(self) -> list[Row]:
        rows = self._list(
            "order/realtime",
            {"settleCoin": "USDT", "orderFilter": "StopOrder", "limit": 50},
        )
        return [self._stop_order(r) for r in rows if r["symbol"].endswith("USDT")]

    def _historical_strategies(
        self,
        start: int | None,
        end: int | None,
        limit: int,
        contract_filter: _Contract | None = None,
    ) -> list[Row]:
        rows = self._list(
            "order/history",
            {
                "settleCoin": "USDT",
                "orderFilter": "StopOrder",
                "startTime": start,
                "endTime": end,
                "limit": min(limit, 50),
            },
        )
        result: list[Row] = []
        for raw in rows:
            if not raw["symbol"].endswith("USDT"):
                continue
            executed = _number(_first(raw, "cumExecQty", "filledQty", default=0))
            triggered = executed > 0 or raw["orderStatus"] in {"Triggered", "Filled"}
            stop = _historical_stop(
                self._stop_order(raw, historical=True),
                triggered,
                raw.get("updatedTime"),
                raw.get("createdTime"),
                raw["orderId"] if triggered else None,
            )
            state = raw["orderStatus"]
            if state in {"New", "Untriggered", "PartiallyFilled"}:
                state_label = _status(state, executed)
                stop.update(
                    status=state_label, orderStatus=state_label, executeOrderId=""
                )
            elif not triggered and _status(state, executed) != "cancelled":
                stop.update(status="unknown", orderStatus="unknown")
            if executed:
                fill = self._normalize(
                    {
                        **raw,
                        "qty": _first(raw, "origQty", "qty"),
                        "cumExecQty": executed,
                    }
                )
                stop.update(
                    {
                        k: fill[k]
                        for k in (
                            "cumExecQty",
                            "cumExecValue",
                            "avgPrice",
                            "fee",
                            "feeCoin",
                            "fee_usdt",
                            "feeDetail",
                            "unvalued_fees",
                            "fee_valuation_incomplete",
                            "fee_pending",
                            "fee_reconciled",
                        )
                    }
                )
            result.append(stop)
        return result

    def _cancel_trigger(self, c: _Contract, oid: str) -> Row:
        row = self._request(
            "POST",
            "/v5/order/cancel",
            body={
                "category": "linear",
                "symbol": c.native,
                "orderId": oid,
            },
        )
        return self._ack(c, row["orderId"], row.get("orderLinkId"), strategy=True)

    def _amend(self, c: _Contract, row: Row, size: Decimal, stop: Decimal) -> Row:
        result = self._request(
            "POST",
            "/v5/order/amend",
            body={
                "category": "linear",
                "symbol": c.native,
                "orderId": row["orderId"],
                "qty": _fmt(size),
                "triggerPrice": _fmt(stop),
                "triggerBy": "MarkPrice",
            },
        )
        return self._ack(c, result["orderId"], result.get("orderLinkId"), strategy=True)


class OKXPrivateClient(_Private):
    venue = "okx"

    def _config(self) -> Row:
        return _one(self._request("GET", "/api/v5/account/config"))

    def account_info(self) -> Row:
        cfg = self._config()
        account_level = str(cfg.get("acctLv"))
        position_mode = cfg.get("posMode")
        permission = cfg.get("perm")
        account_known = account_level in {"1", "2", "3", "4"} and position_mode in (
            "net_mode",
            "long_short_mode",
        )
        writable: bool | None = None
        if account_known and isinstance(permission, str) and permission.strip():
            grants = {value.strip() for value in permission.split(",")}
            writable = (
                "trade" in grants
                and account_level in {"2", "3"}
                and cfg.get("roleType", "0") == "0"
            )
        info = _account(cfg.get("uid"), writable=writable)
        info["isolatedMarginSupported"] = account_known and account_level in {"2", "3"}
        info["positionMode"] = position_mode if account_known else "unknown"
        return info

    def account_assets(self) -> Row:
        wallet = _one(
            self._request("GET", "/api/v5/account/balance", params={"ccy": "USDT"})
        )
        coin = _one([r for r in _rows(wallet["details"]) if r["ccy"] == "USDT"])
        return _balances(
            coin["eq"],
            _first(coin, "availBal", "availEq"),
            _first(coin, "cashBal", "eq"),
        )

    def hold_mode(self) -> str:
        mode = self._config()["posMode"]
        if mode not in {"net_mode", "long_short_mode"}:
            raise ValueError("unknown OKX position mode")
        self._dual = mode == "long_short_mode"
        self._mode_known = True
        return _mode(self._dual)

    def _positions(self, settings: bool) -> list[Row]:
        rows = _rows(
            self._request(
                "GET", "/api/v5/account/positions", params={"instType": "SWAP"}
            )
        )
        return [
            _position(
                self._contract(r["instId"]),
                r["pos"],
                entry=r.get("avgPx"),
                mark=r.get("markPx"),
                leverage=r["lever"],
                margin=r.get("margin"),
                isolated=r["mgnMode"] == "isolated",
                pnl=r.get("upl"),
                liquidation=r.get("liqPx"),
                side=r.get("posSide", "net"),
                funding=r.get("fundingFee"),
                position_id=r.get("posId"),
                created=r.get("cTime"),
                updated=r.get("uTime"),
            )
            for r in rows
            if r["instId"].endswith("-USDT-SWAP") and _number(r["pos"])
        ]

    def account_settings(self) -> Row:
        settings = super().account_settings()
        rows = settings["symbolConfigList"]
        held = {
            (r["symbol"], r["configSide"])
            for r in rows
            if r["marginMode"] == "isolated"
        }
        for symbol in sorted({key[0] for key in self._configured_legs - held}):
            c = self._contract(symbol)
            configs = self._request(
                "GET",
                "/api/v5/account/leverage-info",
                params={"instId": c.native, "mgnMode": "isolated"},
            )
            for item in _rows(configs):
                key = (symbol, item.get("posSide") if self._dual else None)
                if (
                    item["instId"] == c.native
                    and item["mgnMode"] == "isolated"
                    and key not in held
                ):
                    held.add(key)
                    rows.append(
                        {
                            "symbol": symbol,
                            "marginMode": item["mgnMode"],
                            "leverage": item["lever"],
                            "posSide": item.get("posSide") if self._dual else None,
                            "configSide": item.get("posSide") if self._dual else None,
                        }
                    )
        return settings

    def _leverage(self, c: _Contract, leverage: str, side: str | None) -> Any:
        data = {"instId": c.native, "lever": leverage, "mgnMode": "isolated"}
        if self._dual and side:
            data["posSide"] = side
        return self._request("POST", "/api/v5/account/set-leverage", body=data)

    def _margin(self, c: _Contract, delta: Decimal, side: str | None) -> Any:
        return self._request(
            "POST",
            "/api/v5/account/position/margin-balance",
            body={
                "instId": c.native,
                "posSide": side if self._dual else "net",
                "amt": _fmt(abs(delta)),
                "type": "add" if delta > 0 else "reduce",
            },
        )

    def fee_rate(self, *, symbol: str = "BTCUSDT", category: str = UTA_CATEGORY) -> Row:
        c = self._contract(symbol)
        params = {"instType": "SWAP"}
        if c.fee_group:
            params["groupId"] = c.fee_group
        else:
            params["instFamily"] = c.native.removesuffix("-SWAP")
        rows = _rows(self._request("GET", "/api/v5/account/trade-fee", params=params))
        groups: list[Row] = []
        for item in rows:
            if item.get("instType", "SWAP") != "SWAP":
                continue
            if isinstance(item.get("feeGroup"), list):
                groups.extend(_rows(item["feeGroup"]))
            elif item.get("groupId") is not None:
                groups.append(item)
        if c.fee_group or groups:
            matches = [
                g
                for g in groups
                if str(g.get("groupId")) == c.fee_group
                and g.get("instType", "SWAP") == "SWAP"
            ]
            if len(matches) != 1:
                raise ValueError("missing or ambiguous OKX SWAP fee group")
            row = matches[0]
        else:
            row = _one(rows)
        return _rates(
            -_number(_first(row, "makerU", "maker")),
            -_number(_first(row, "takerU", "taker")),
        )

    def _data(self, order: _Order) -> Row:
        data: Row = {
            "instId": order.contract.native,
            "tdMode": "cross" if order.margin_mode == "cross" else "isolated",
            "side": order.side,
            "sz": _fmt(order.size),
        }
        if self._dual:
            data["posSide"] = (
                "long" if (order.side == "buy") != order.reduce else "short"
            )
        else:
            data["reduceOnly"] = order.reduce
        return data

    def _submit(self, order: _Order) -> Row:
        data = self._data(order)
        data["ordType"] = "market"
        if order.client:
            data["clOrdId"] = order.client
        if order.price:
            data.update(
                ordType="limit" if order.tif == "gtc" else order.tif,
                px=_fmt(order.price),
            )
        if order.stop:
            link = _stop_client(
                self.venue, order.contract.symbol, order.client or time.time_ns()
            )
            data["attachAlgoOrds"] = [
                {
                    "attachAlgoClOrdId": link,
                    "slTriggerPx": _fmt(order.stop),
                    "slOrdPx": "-1",
                    "slTriggerPxType": "mark",
                }
            ]
        row = _one(self._request("POST", "/api/v5/trade/order", body=data))
        ack = self._ack(
            order.contract, row.get("ordId"), row.get("clOrdId", order.client)
        )
        if order.stop:
            self._attached[order.contract.symbol, ack["orderId"]] = order.stop, link
        return ack

    def _normalize(self, row: Row, *, fees: bool = True) -> Row:
        c = self._contract(row["instId"])

        details = _Fees()
        if fees and _number(row["accFillSz"]):
            details.add(row.get("fee"), row.get("feeCcy"), invert=True)
            details.add(
                row.get("rebate"), row.get("rebateCcy"), invert=True, optional=True
            )
        reduce = _flag(row.get("reduceOnly", False)) or (
            row.get("posSide"),
            row["side"],
        ) in {
            ("long", "sell"),
            ("short", "buy"),
        }
        result = self._order(
            c,
            row["ordId"],
            row.get("clOrdId"),
            row["side"],
            row["sz"],
            row["accFillSz"],
            row.get("avgPx"),
            row["state"],
            reduce,
            fees=details,
            created=row.get("cTime"),
            updated=row.get("uTime"),
            price=row.get("px"),
        )
        if _number(result["cumExecQty"]) and not reduce:
            try:
                self._confirm_attachment(c, row, result)
            except (
                ValueError,
                VenueAPIError,
                KeyError,
                TypeError,
                requests.RequestException,
                TimeoutError,
            ) as exc:
                result["protection_error"] = str(exc)
        return result

    @staticmethod
    def _valid_algo(algo: Row) -> bool:
        return all(
            str(algo.get(key) or "0") == "0" for key in ("failCode", "sCode")
        ) and all(
            str(algo.get(key) or "live").lower() in {"live", "pending", "active"}
            for key in ("state", "algoState")
        )

    def _confirm_attachment(self, c: _Contract, row: Row, result: Row) -> None:
        expected = self._attached.get((c.symbol, result["orderId"]))
        parent = str(row.get("clOrdId") or "")
        intent = self._entry_intents.get((c.symbol, result["clientOid"]))
        if intent and intent.stop:
            if parent != intent.client or result["side"] != intent.side:
                result["protection_pending"] = True
                return
            expected = (intent.stop, _stop_client(self.venue, c.symbol, intent.client))
        algos = _rows(row.get("attachAlgoOrds") or [])
        if not algos and row.get("slTriggerPx"):
            algos = [{**row, "state": row.get("algoState")}]
        if expected or algos:
            result["protection_pending"] = True
        # A net stop and a hedge stop can have identical economics. Require
        # both raw position scopes, including margin, before reporting coverage.
        position = row.get("posSide")
        if row.get("tdMode") != "isolated" or position not in {
            "net",
            result["posSide"],
        }:
            return
        if expected and not algos:
            algos = [{"attachAlgoClOrdId": expected[1], "slTriggerPx": expected[0]}]
        for algo in algos:
            if (
                not self._valid_algo(algo)
                or algo.get("slTriggerPxType", "mark") != "mark"
                or str(algo.get("slOrdPx", "-1")) != "-1"
            ):
                continue
            # attachAlgoId identifies the attachment, not the pending algo.
            link = str(
                algo.get("attachAlgoClOrdId")
                or algo.get("algoClOrdId")
                or (expected[1] if expected else "")
            )
            live_id = str(algo.get("algoId") or "")
            if not (link or live_id):
                continue
            price = _positive(
                algo.get("slTriggerPx") or (expected[0] if expected else 0), "trigger"
            )
            if expected and (expected[0] != price or expected[1] != link):
                continue
            side = "buy" if result["side"] == "sell" else "sell"
            order = _Order(
                c,
                side,
                c.stop_size(result["cumExecQty"]),
                None,
                "gtc",
                True,
                link,
                price,
            )
            for attempt in range(3):
                if attempt:
                    time.sleep(0.1)
                rows = self._pending(
                    "/api/v5/trade/orders-algo-pending",
                    {"ordType": "conditional", "instType": "SWAP", "instId": c.native},
                    "algoId",
                )
                pending = [
                    p
                    for p in rows
                    if p.get("instId") == c.native
                    and p.get("algoId")
                    and (
                        p.get("algoClOrdId") == link
                        if link
                        else str(p["algoId"]) == live_id
                    )
                ]
                if not pending:
                    if not link:
                        break
                    continue
                child = _one(pending)
                if (
                    not self._valid_algo(child)
                    or child.get("ordType", "conditional") != "conditional"
                    or child.get("posSide") != position
                    or child.get("tdMode") != row["tdMode"]
                    or (live_id and str(child["algoId"]) != live_id)
                ):
                    break
                stop = self._algo(child, "conditional")
                if not self._matches_trigger(order, stop):
                    break
                result.update(
                    {k: stop[k] for k in ("stopLoss", "slTriggerBy", "slOrderType")}
                )
                result.update(
                    protection_pending=False,
                    algoId=stop["orderId"],
                    stopOrderId=stop["orderId"],
                )
                if expected or self._parent_registered(c, parent):
                    self._owned_stops[c.symbol, stop["orderId"]] = stop["clientOid"]
                return

    def _lookup(
        self, c: _Contract | None, oid: str, client: str, *, cancel: bool
    ) -> Row:
        if c is None:
            raise ValueError("OKX order lookup requires symbol context")
        params = {"instId": c.native, "ordId" if oid else "clOrdId": oid or client}
        if cancel:
            row = _one(self._request("POST", "/api/v5/trade/cancel-order", body=params))
            return self._ack(c, row["ordId"], row.get("clOrdId", client))
        raw = _one(self._request("GET", "/api/v5/trade/order", params=params))
        self._check_detail(c, oid, client, raw)
        return self._normalize(raw)

    def _pending(self, path: str, params: Row, id_key: str) -> list[Row]:
        rows: list[Row] = []
        seen: set[str] = set()
        count = int(params.get("limit", 100))
        while True:
            page = _rows(self._request("GET", path, params={**params, "limit": count}))
            rows.extend(page)
            if len(page) < count:
                return rows
            cursor = str(page[-1].get(id_key) or "")
            if not cursor or cursor in seen:
                raise ValueError("non-advancing OKX pagination")
            seen.add(cursor)
            params = {**params, "after": cursor}

    def _orders(
        self,
        c: _Contract | None,
        pending: bool,
        start: int | None,
        end: int | None,
        limit: int,
    ) -> list[Row]:
        params: Row = {"instType": "SWAP", "instId": c.native if c else None}
        if pending:
            rows = self._pending("/api/v5/trade/orders-pending", params, "ordId")
        else:
            params.update(begin=start, end=end, limit=min(100, limit))
            now = int((time.time() if self._now is None else self._now) * 1000)
            archive = any(
                bound is not None and bound < now - 7 * 86400000
                for bound in (start, end)
            )
            endpoint = "orders-history-archive" if archive else "orders-history"
            rows = self._pending(f"/api/v5/trade/{endpoint}", params, "ordId")
        return [
            self._normalize(r, fees=not pending)
            for r in rows
            if r["instId"].endswith("-USDT-SWAP")
        ]

    def _trigger(self, order: _Order) -> Row:
        data = self._data(order)
        key = "tp" if order.take_profit else "sl"
        data.update(ordType="conditional")
        data[key + "TriggerPx"] = _fmt(_positive(order.stop, "trigger"))
        data[key + "TriggerPxType"] = "mark"
        data[key + "OrdPx"] = "-1"
        if order.client:
            data["algoClOrdId"] = order.client
        row = _one(self._request("POST", "/api/v5/trade/order-algo", body=data))
        return self._ack(
            order.contract,
            row["algoId"],
            row.get("algoClOrdId", order.client),
            strategy=True,
        )

    _algo_types = ("conditional", "trigger", "oco", "move_order_stop")

    def _algo(self, row: Row, kind: str) -> Row:
        oid = str(row.get("algoId") or "")
        if not oid:
            raise ValueError("missing OKX strategy identity")
        native = row.get("instId")
        c = self._contract(native) if native else None
        side = row.get("side")
        client = self._client_id(row.get("algoClOrdId"))
        key = "sl" if row.get("slTriggerPx") else "tp"
        if (
            not c
            or kind != "conditional"
            or not row.get(key + "TriggerPx")
            or side not in {"buy", "sell"}
            or not row.get("sz")
        ):
            # Preserve unknown pending entries for account-wide preflight.
            return {
                "symbol": c.symbol if c else "*",
                "orderId": oid,
                "clientOid": client,
                "strategyType": "trigger",
                "algoType": kind,
                "reduceOnly": False,
                "side": side or "",
                "orderStatus": "live",
                "qty": row.get("sz"),
            }
        result = _strategy(
            c,
            oid,
            client,
            side,
            row["sz"],
            row[key + "TriggerPx"],
            mark=row.get(key + "TriggerPxType") == "mark",
            market=str(row.get(key + "OrdPx")) == "-1",
            loss=key == "sl",
            reducing=_flag(row.get("reduceOnly", False))
            or (row.get("posSide"), side) in {("long", "sell"), ("short", "buy")},
        )

        position = row.get("posSide")
        result.update(
            wireClientOid=row.get("algoClOrdId"),
            tdMode=row.get("tdMode"),
            marginMode=row.get("tdMode"),
            positionSide=position,
            holdMode={
                "net": "one_way_mode",
                "short": "hedge_mode",
                "long": "hedge_mode",
            }.get(position if isinstance(position, str) else ""),
        )
        if position in {"long", "short"}:
            result["posSide"] = position
        return result

    def _strategies(self) -> list[Row]:
        results: list[Row] = []
        for kind in self._algo_types:
            rows = self._pending(
                "/api/v5/trade/orders-algo-pending",
                {"ordType": kind, "instType": "SWAP"},
                "algoId",
            )
            for row in rows:
                if row.get("instId") and not row["instId"].endswith("-USDT-SWAP"):
                    continue
                if not self._valid_algo(row):
                    raise ValueError("invalid OKX pending strategy state")
                stop = self._algo(row, row.get("ordType") or kind)
                if stop["reduceOnly"]:
                    leg = "short" if stop["side"] == "buy" else "long"
                    modes = self._held_modes.get((stop["symbol"], leg), {"isolated"})
                    side = leg if self._dual else "net"
                    if (
                        len(modes) != 1
                        or stop.get("tdMode") not in modes
                        or stop.get("positionSide") != side
                    ):
                        stop.update(
                            protection_pending=True,
                            orderStatus="unverified",
                            slOrderType="unverified",
                        )
                results.append(stop)
        return _unique_orders(results)

    def _historical_strategies(
        self,
        start: int | None,
        end: int | None,
        limit: int,
        contract_filter: _Contract | None = None,
    ) -> list[Row]:
        rows = [
            row
            for state in ("effective", "canceled", "order_failed")
            for row in self._pending(
                "/api/v5/trade/orders-algo-history",
                {
                    "ordType": "conditional",
                    "state": state,
                    "instId": contract_filter.native if contract_filter else None,
                    "instType": "SWAP",
                    "limit": min(100, limit),
                },
                "algoId",
            )
        ]
        return [
            _historical_stop(
                self._algo(r, "conditional"),
                r.get("state") == "effective" and str(r.get("failCode") or "0") == "0",
                r.get("triggerTime") or r.get("uTime"),
                r.get("cTime"),
                r.get("ordId"),
            )
            for r in rows
            if r["instId"].endswith("-USDT-SWAP")
        ]

    def position_history(
        self,
        *,
        start_time_ms: int | None = None,
        end_time_ms: int | None = None,
        limit: int = 100,
    ) -> list[Row]:
        rows = self._pending(
            "/api/v5/account/positions-history",
            {"instType": "SWAP", "limit": min(100, limit)},
            "uTime",
        )
        return [
            {
                "symbol": self._contract(r["instId"]).symbol,
                "posSide": r.get("direction") or r.get("posSide"),
                "positionId": r.get("posId"),
                "totalFunding": _funding(r.get("fundingFee")),
                "createdTime": r.get("cTime"),
                "updatedTime": r.get("uTime"),
            }
            for r in rows
            if r["instId"].endswith("-USDT-SWAP")
            and _in_window(r.get("uTime"), start_time_ms, end_time_ms)
        ]

    def _cancel_trigger(self, c: _Contract, oid: str) -> Row:
        row = _one(
            self._request(
                "POST",
                "/api/v5/trade/cancel-algos",
                body=[{"instId": c.native, "algoId": oid}],
            )
        )
        return {"orderId": str(row["algoId"])}

    def _amend(self, c: _Contract, row: Row, size: Decimal, stop: Decimal) -> Row:
        result = _one(
            self._request(
                "POST",
                "/api/v5/trade/amend-algos",
                body={
                    "instId": c.native,
                    "algoId": row["orderId"],
                    "newSz": _fmt(size),
                    "newSlTriggerPx": _fmt(stop),
                    "newSlTriggerPxType": "mark",
                    "newSlOrdPx": "-1",
                },
            )
        )
        return {"orderId": str(result["algoId"])}


@dataclass
class _Leg:
    qty: Decimal
    entry: Decimal
    margin: Decimal
    generation: str = ""


# User rebate schedules as fractions of traded notional. Live fee lookups
# already report the user's actual tier and must never apply this twice.
REBATED_FEE_RATES = {
    "gate": (Decimal("0.00004"), Decimal("0.0001")),
    "bitget": (Decimal("0.00008"), Decimal("0.00024")),
    "binance": (Decimal("0.00012"), Decimal("0.0003")),
    "bybit": (Decimal("0.00012"), Decimal("0.00033")),
    "okx": (Decimal("0.00012"), Decimal("0.0003")),
}


class DryRunVenueTradingClient(_Trading):
    """In-memory one-way paper book. Quotes are canonical (bid, ask) pairs.

    set_book advances the simulated market, with unlimited liquidity at the
    touch, maker fills at resting limits, and midpoint as the mark. There is no
    transport, funding, latency, queue priority or liquidation simulation.
    """

    def __init__(
        self,
        venue: str,
        *,
        contracts: Contracts | None = None,
        orderbook: Mapping[str, tuple[float, float]] | None = None,
        initial_equity: Decimal | float | None = None,
        checkpoint: Mapping[str, Any] | None = None,
        maker_fee: Decimal | float | None = None,
        taker_fee: Decimal | float | None = None,
    ) -> None:
        self.venue = _venue(venue)
        self._init_contracts(contracts)
        # Synthetic planner rows have no venue price filter. Never adapt an
        # exchange grid, even if its tick looks coarse for the current book.
        self._synthetic_ticks: set[str] = set()
        self._paper_meta: dict[str, tuple[dict[str, VenueContractMeta], str]] = {}
        if self.venue != "bitget":
            items = (
                contracts.items()
                if isinstance(contracts, Mapping)
                else (
                    (
                        str(
                            _first(
                                meta,
                                "canonical_symbol",
                                "symbol",
                                "venue_symbol",
                                "instId",
                                default="",
                            )
                        )
                        if isinstance(meta, Mapping)
                        else meta.symbol,
                        meta,
                    )
                    for meta in contracts or ()
                )
            )
            for key, meta in items:
                if not key.isascii():
                    continue
                raw = meta if isinstance(meta, Mapping) else meta.raw
                if any(
                    k in raw
                    for k in (
                        "filters",
                        "priceFilter",
                        "tickSz",
                        "order_price_round",
                        "tickSize",
                    )
                ):
                    continue
                if isinstance(meta, Mapping):
                    synthetic = (
                        raw.get("synthetic")
                        or "tick_size" in raw
                        or "price_multiplier" in raw
                    )
                else:
                    synthetic = raw.get("synthetic") or (set(raw) <= {"instCategory"})
                if synthetic:
                    symbol = self._contract(key).symbol
                    self._synthetic_ticks.add(symbol)
                    if isinstance(contracts, dict) and isinstance(
                        meta, VenueContractMeta
                    ):
                        self._paper_meta[symbol] = contracts, key
        self._balance = _positive(
            1000 if initial_equity is None else initial_equity, "initial equity"
        )
        maker, taker = REBATED_FEE_RATES[self.venue]
        if self.venue == "bitget":
            maker, taker = Decimal("0.0002"), Decimal("0.0006")
        self._maker = maker if maker_fee is None else _number(maker_fee)
        self._taker = taker if taker_fee is None else _number(taker_fee)
        self._legs: dict[str, _Leg] = {}
        self._books: dict[str, tuple[Decimal, Decimal]] = {}
        self._levels: dict[str, Decimal] = {}
        self._receipts: dict[str, Row] = {}
        self._resting: dict[str, _Order] = {}
        self._stops: dict[str, Row] = {}
        self._serial = 0
        self._stop_history: list[Row] = []
        if checkpoint is not None:
            self.restore_checkpoint(checkpoint)
        self.apply_orderbook(orderbook or {})

    def checkpoint(self) -> Row:
        """A detached JSON snapshot of the entire simulated account, including open orders."""
        state = {
            "venue": self.venue,
            "balance": self._balance,
            "maker": self._maker,
            "taker": self._taker,
            "serial": self._serial,
            "books": self._books,
            "levels": self._levels,
            "contracts": {k: asdict(v) for k, v in self._contracts.items()},
            "synthetic_ticks": sorted(self._synthetic_ticks),
            "legs": {k: asdict(v) for k, v in self._legs.items()},
            "receipts": self._receipts,
            "resting": {
                k: {**asdict(v), "contract": v.contract.symbol}
                for k, v in self._resting.items()
            },
            "stops": self._stops,
            "stop_history": self._stop_history,
            "client_oids": self._wire_by_logical,
        }
        return dict(json.loads(json.dumps(state, default=str, allow_nan=False)))

    def restore_checkpoint(self, checkpoint: Mapping[str, Any]) -> None:
        """Restore the last mark without firing orders. Apply fresh books afterwards."""
        # Build detached indexes too. A corrupt snapshot must leave every
        # reservation, position and receipt in the running book intact.
        candidate = copy(self)
        candidate._init_contracts(None)
        candidate._contracts = dict(self._contracts)
        candidate._native = dict(self._native)
        candidate._synthetic_ticks = set(self._synthetic_ticks)
        candidate._restore(checkpoint)
        self.__dict__.update(candidate.__dict__)

    def _restore(self, checkpoint: Mapping[str, Any]) -> None:
        data = json.loads(json.dumps(dict(checkpoint), default=str, allow_nan=False))
        if data["venue"] != self.venue:
            raise ValueError("paper checkpoint belongs to another venue")
        for symbol, raw in data["contracts"].items():
            for field_name in (
                "unit",
                "price_factor",
                "step",
                "minimum",
                "tick",
                "market_step",
                "market_minimum",
                "maximum",
                "market_maximum",
                "max_limit_notional_usd",
                "min_notional",
            ):
                if raw.get(field_name) is not None:
                    raw[field_name] = _number(raw[field_name])
            c = _Contract(**raw)
            supplied = self._contracts.get(symbol)
            if supplied and symbol in self._synthetic_ticks:
                supplied = replace(supplied, tick=c.tick)
            if c.symbol != symbol or (supplied and supplied != c):
                raise ValueError("inconsistent paper contract on restart")
            self._contracts[symbol] = self._native[c.native] = c
        self._synthetic_ticks.update(data.get("synthetic_ticks", []))
        self._balance = _number(data["balance"])
        self._maker, self._taker = _number(data["maker"]), _number(data["taker"])
        self._serial = data["serial"]
        if type(self._serial) is not int or self._serial < 0:
            raise ValueError("invalid paper receipt counter")
        issued: set[str] = set()
        for oid, row in [
            *data["receipts"].items(),
            *data["stops"].items(),
            *((s["orderId"], s) for s in data["stop_history"]),
        ]:
            match = re.fullmatch(r"paper([1-9][0-9]*)", oid)
            if (
                not match
                or int(match[1]) > self._serial
                or oid != row["orderId"]
                or oid in issued
            ):
                raise ValueError("inconsistent paper receipt identity or serial")
            issued.add(oid)
        self._levels = {s: _positive(v, "leverage") for s, v in data["levels"].items()}
        self._books = {
            s: (_positive(b, "bid"), _positive(a, "ask"))
            for s, (b, a) in data["books"].items()
        }
        if any(b > a for b, a in self._books.values()):
            raise ValueError("crossed paper checkpoint book")
        self._legs = {
            s: _Leg(
                _number(v["qty"]),
                _positive(v["entry"], "entry"),
                _number(v["margin"]),
                str(v.get("generation") or ""),
            )
            for s, v in data["legs"].items()
        }
        self._receipts, self._stops, self._stop_history = (
            data["receipts"],
            data["stops"],
            data["stop_history"],
        )
        self._resting = {}
        if set(data["resting"]) != {
            oid for oid, r in self._receipts.items() if r["orderStatus"] == "live"
        }:
            raise ValueError("inconsistent paper reservations")
        for oid, fields in data["resting"].items():
            fields["contract"] = self._contracts[fields["contract"]]
            for name in ("size", "price", "stop"):
                if fields[name] is not None:
                    fields[name] = _number(fields[name])
            order = _Order(**fields)
            receipt = self._receipts[oid]
            if (
                order.contract.symbol != receipt["symbol"]
                or order.side != receipt["side"]
                or order.reduce != receipt["reduceOnly"]
                or order.size * order.contract.unit != _number(receipt["qty"])
                or order.price
                != _number(receipt["price"]) * order.contract.price_factor
                or order.client != receipt["wireClientOid"]
            ):
                raise ValueError("resting paper order conflicts with receipt")
            self._resting[oid] = order
        self.register_client_oid_map(data["client_oids"])
        for oid, row in self._receipts.items():
            self._remember(self._contract(row["symbol"]), oid, row["clientOid"])
        for sym, leg in self._legs.items():
            # Old snapshots have no lifecycle field. They can be upgraded
            # only when the opening receipt is unambiguous.
            if not leg.generation:
                entries = [
                    oid
                    for oid, r in self._receipts.items()
                    if r["symbol"] == sym
                    and not r["reduceOnly"]
                    and r["orderStatus"] == "filled"
                ]
                if len(entries) != 1:
                    raise ValueError("ambiguous legacy paper position")
                leg.generation = entries[0]
            opening = self._receipts.get(leg.generation)
            if (
                not opening
                or opening["symbol"] != sym
                or opening["reduceOnly"]
                or opening["orderStatus"] != "filled"
                or not leg.qty
                or (opening["side"] == "buy") != (leg.qty > 0)
            ):
                raise ValueError("invalid paper position generation")
        seen: set[tuple[str, str]] = set()
        for stop in [*self._stops.values(), *self._stop_history]:
            logical = stop["clientOid"]
            wire = stop.setdefault("wireClientOid", self.wire_client_oid(logical))
            key = (stop["symbol"], wire)
            if key in seen or wire != self.wire_client_oid(logical):
                raise ValueError("conflicting paper stop identity")
            seen.add(key)
            self.register_client_oid_map({logical: wire})
            if stop["orderId"] in self._stops:
                held = self._legs.get(stop["symbol"])
                if (
                    not held
                    or (held.qty < 0) != (stop["side"] == "buy")
                    or stop.setdefault("positionId", held.generation) != held.generation
                ):
                    raise ValueError("stale paper stop")
        self._owned_stops = {
            (s["symbol"], oid): s["clientOid"] for oid, s in self._stops.items()
        }

    def _bind_legacy_generations(self) -> None:
        """Upgrade positions restored by the legacy CLI's three-field ledger."""
        for symbol, leg in self._legs.items():
            if leg.generation:
                continue
            entries = sorted(
                (
                    (int(match[1]), oid)
                    for oid, row in self._receipts.items()
                    if row.get("symbol") == symbol
                    and row.get("orderStatus") == "filled"
                    and not row.get("reduceOnly")
                    and ((row.get("side") == "buy") == (leg.qty > 0))
                    and (match := re.fullmatch(r"paper([1-9][0-9]*)", oid))
                )
            )
            eligible = [oid for _, oid in entries]
            if not eligible:
                raise ValueError("cannot bind legacy paper position lifecycle")
            leg.generation = eligible[-1]
            for stop in self._stops.values():
                if stop.get("symbol") == symbol and not stop.get("positionId"):
                    stop["positionId"] = leg.generation

    def apply_orderbook(self, orderbook: Mapping[str, tuple[float, float]]) -> None:
        for symbol, (bid, ask) in orderbook.items():
            self.set_book(symbol, bid, ask)

    def _authorize(self) -> None:
        # This object has no live client or transport.
        return None

    def _next(self) -> str:
        oid = f"paper{self._serial + 1}"
        if (
            oid in self._receipts
            or oid in self._stops
            or any(r["orderId"] == oid for r in self._stop_history)
        ):
            raise ValueError("duplicate paper order ID")
        self._serial += 1
        return oid

    def set_book(self, symbol: str, bid: float, ask: float) -> None:
        self._bind_legacy_generations()
        bid_price, ask_price = _positive(bid, "bid"), _positive(ask, "ask")
        if bid_price > ask_price:
            raise ValueError("crossed paper book")
        tick = Decimal(1).scaleb(min(-8, bid_price.adjusted() - 10))
        if symbol.upper() not in self._contracts and symbol.upper() not in self._native:
            grid = {"tick_size": tick, "qty_step": "1e-12", "min_order_qty": "1e-12"}
            if self.venue == "bitget":
                grid["symbolStatus"] = "normal"
            c = _Contract.parse(self.venue, symbol, grid)
            self._contracts[c.symbol] = self._native[c.native] = c
            self._synthetic_ticks.add(c.symbol)
        c = self._contract(symbol)
        if (
            c.symbol in self._synthetic_ticks
            and c.tick > bid_price * c.price_factor / 10000
        ):
            c = replace(c, tick=tick * c.price_factor)
            self._contracts[c.symbol] = self._native[c.native] = c
            for oid, order in self._resting.items():
                if order.contract.symbol == c.symbol:
                    self._resting[oid] = replace(order, contract=c)
        # The paper planner builds maker limits from this same metadata map.
        # Publish a replacement only for its synthetic, immutable instrument.
        if c.symbol in self._paper_meta:
            contracts, key = self._paper_meta[c.symbol]
            if _number(contracts[key].tick_size) != c.tick:
                contracts[key] = replace(contracts[key], tick_size=float(c.tick))
        best_bid, best_ask = (
            c.price(bid_price, "buy") / c.price_factor,
            c.price(ask_price, "sell") / c.price_factor,
        )
        if best_bid > best_ask:
            raise ValueError("crossed paper book")
        self._books[c.symbol] = best_bid, best_ask
        errors: list[ValueError] = []
        for oid, order in list(self._resting.items()):
            if (
                oid in self._resting
                and order.contract == c
                and order.price
                and self._marketable(order)
            ):
                try:
                    self._fill_resting(oid, order)
                except ValueError as exc:
                    errors.append(exc)
        for oid, stop in list(self._stops.items()):
            if oid not in self._stops or stop["symbol"] != c.symbol:
                continue
            loss = "stopLoss" in stop
            trigger = _number(stop["stopLoss"] if loss else stop["takeProfit"])
            above = (stop["side"] == "buy") == loss
            if (
                self._mark(c.symbol) >= trigger
                if above
                else self._mark(c.symbol) <= trigger
            ):
                leg = self._legs.get(c.symbol)
                if (
                    leg
                    and leg.generation == stop["positionId"]
                    and (leg.qty < 0) == (stop["side"] == "buy")
                ):
                    self._stops.pop(oid)
                    try:
                        ack = self.close_position(
                            symbol=c.symbol,
                            qty=min(abs(leg.qty), _number(stop["qty"])),
                            pos_side=stop["posSide"],
                        )
                    except ValueError as exc:
                        self._stops[oid] = stop
                        errors.append(exc)
                        continue
                    self._stop_history.append(
                        _historical_stop(
                            stop,
                            True,
                            int(time.time() * 1000),
                            stop["createdTime"],
                            ack["orderId"],
                        )
                    )
                else:
                    self._cancel_trigger(c, oid)

        if errors:
            raise errors[0]

    def _fill_resting(self, oid: str, order: _Order) -> None:
        del self._resting[oid]  # Release exactly this order's reservation.
        try:
            price = (
                _positive(order.price, "resting limit") / order.contract.price_factor
            )
            self._fill(oid, order, price, self._maker)
        except ValueError:
            self._receipts[oid]["orderStatus"] = "cancelled"
            raise

    def simulate_maker_fills(self) -> None:
        """Model a touch at each resting limit, using its exact reservation."""
        for oid, order in list(self._resting.items()):
            if oid in self._resting and order.tif == "post_only":
                self._fill_resting(oid, order)

    def _mark(self, symbol: str) -> Decimal:
        bid, ask = self._books[symbol]
        return (bid + ask) / 2

    def hold_mode(self) -> str:
        return "one_way_mode"

    def fee_rate(self, *, symbol: str = "BTCUSDT", category: str = UTA_CATEGORY) -> Row:
        return _rates(self._maker, self._taker)

    def account_info(self) -> Row:
        return _account("paper-" + self.venue, writable=True)

    def _reservation(self, order: _Order, leverage: Decimal | None = None) -> Decimal:
        if order.reduce:
            return Decimal(0)
        c = order.contract
        lev = leverage or self._levels.get(c.symbol, Decimal(1))
        value = (
            _positive(order.price, "limit price") / c.price_factor * order.size * c.unit
        )
        return value / lev + value * max(self._maker, Decimal(0))

    def _available(self) -> Decimal:
        return (
            self._balance
            - sum(leg.margin for leg in self._legs.values())
            - sum(self._reservation(order) for order in self._resting.values())
        )

    def account_assets(self) -> Row:
        pnl = sum(
            (self._mark(sym) - leg.entry) * leg.qty for sym, leg in self._legs.items()
        )
        return _balances(self._balance + pnl, self._available(), self._balance)

    def account_settings(self) -> Row:
        return {
            "holdMode": self.hold_mode(),
            "symbolConfigList": [
                {
                    "symbol": sym,
                    "leverage": _fmt(lev),
                    "marginMode": "isolated",
                    "configSide": None,
                    "posSide": None,
                }
                for sym, lev in self._levels.items()
            ],
        }

    def current_positions(self) -> list[Row]:
        rows = []
        for symbol, leg in self._legs.items():
            c = self._contract(symbol)
            mark = self._mark(symbol)
            rows.append(
                _position(
                    c,
                    leg.qty / c.unit,
                    entry=leg.entry * c.price_factor,
                    mark=mark * c.price_factor,
                    leverage=_fmt(self._levels[symbol]),
                    margin=_fmt(leg.margin),
                    isolated=True,
                    pnl=_fmt((mark - leg.entry) * leg.qty),
                )
            )
        return rows

    def _leverage(self, c: _Contract, leverage: str, side: str | None) -> Row:
        level = _positive(leverage, "leverage")
        leg = self._legs.get(c.symbol)
        extra = (
            Decimal(0)
            if not leg
            else max(Decimal(0), abs(leg.qty) * leg.entry / level - leg.margin)
        )
        change = sum(
            self._reservation(order, level) - self._reservation(order)
            for order in self._resting.values()
            if order.contract == c
        )
        if extra + change > self._available():
            raise ValueError("insufficient paper margin for leverage change")
        if leg:
            leg.margin += extra
        self._levels[c.symbol] = level
        return {"leverage": leverage}

    def _margin(self, c: _Contract, delta: Decimal, side: str | None) -> Row:
        leg = self._legs.get(c.symbol)
        if (
            not leg
            or delta > self._available()
            or leg.margin + delta < abs(leg.qty) * leg.entry / self._levels[c.symbol]
        ):
            raise ValueError("invalid paper margin adjustment")
        leg.margin += delta
        return {"positionBalance": _fmt(leg.margin)}

    def _marketable(self, order: _Order) -> bool:
        bid, ask = self._books[order.contract.symbol]
        if not order.price:
            return True
        price = order.price / order.contract.price_factor
        return price >= ask if order.side == "buy" else price <= bid

    def _check_stop(self, order: _Order) -> None:
        if order.stop is None:
            return
        c = order.contract
        side = order.side if order.reduce else order.opposite
        above = (side == "buy") != order.take_profit
        mark = self._mark(c.symbol) * c.price_factor
        if mark >= order.stop if above else mark <= order.stop:
            raise ValueError("paper trigger already crossed at current mark")

    def _check_reduction(self, order: _Order) -> None:
        leg = self._legs.get(order.contract.symbol)
        if (
            not leg
            or (leg.qty < 0) != (order.side == "buy")
            or order.size * order.contract.unit > abs(leg.qty)
        ):
            raise ValueError(
                "paper reduce-only order would increase or reverse exposure"
            )

    def _submit(self, order: _Order) -> Row:
        c = order.contract
        if c.symbol not in self._books:
            raise ValueError(f"missing paper quote for {c.symbol}")
        self._check_stop(order)
        if order.reduce:
            self._check_reduction(order)
        if order.client and any(
            r["symbol"] == c.symbol and r["clientOid"] == self._client_id(order.client)
            for r in self._receipts.values()
        ):
            raise ValueError("duplicate paper client ID")
        oid = self._next()
        crosses = self._marketable(order)
        if crosses and order.tif != "post_only":
            bid, ask = self._books[c.symbol]
            self._fill(oid, order, ask if order.side == "buy" else bid, self._taker)
        else:
            status = "cancelled" if crosses or order.tif == "ioc" else "live"
            if status == "live":
                if self._reservation(order) > self._available():
                    raise ValueError("insufficient paper margin for resting order")
                self._resting[oid] = order
            self._receipts[oid] = self._order(
                c,
                oid,
                order.client,
                order.side,
                order.size,
                0,
                0,
                status,
                order.reduce,
                price=order.price,
                created=int(time.time() * 1000),
            )
        return self._ack(c, oid, order.client)

    def _fill(self, oid: str, order: _Order, price: Decimal, rate: Decimal) -> None:
        c = order.contract
        self._check_stop(order)
        if c.size(order.size * c.unit, market=order.price is None) != order.size:
            raise ValueError("invalid paper execution size")
        if order.price is not None:
            c.check_notional(order.size, order.price, order.reduce)
        if not order.reduce and order.size * c.unit * price < c.min_notional:
            raise ValueError("paper fill notional below minimum")
        qty = order.size * c.unit * (1 if order.side == "buy" else -1)
        leg = self._legs.get(c.symbol)
        fee = abs(qty) * price * rate
        if order.reduce:
            if not leg or leg.qty * qty >= 0 or abs(qty) > abs(leg.qty):
                raise ValueError(
                    "paper reduce-only order would increase or reverse exposure"
                )
            self._balance -= qty * (price - leg.entry)
            leg.margin *= 1 + qty / leg.qty
            leg.qty += qty
            if not leg.qty:
                del self._legs[c.symbol]
                for stop_id, stop_row in list(self._stops.items()):
                    if stop_row["symbol"] == c.symbol:
                        self._cancel_trigger(c, stop_id)
            for resting_id, resting in list(self._resting.items()):
                if (
                    resting.contract == c
                    and resting.reduce
                    and resting.size * c.unit > abs(leg.qty)
                ):
                    del self._resting[resting_id]
                    self._receipts[resting_id]["orderStatus"] = "cancelled"
        else:
            if leg and leg.qty * qty < 0:
                raise ValueError("close paper position before reversal")
            margin = abs(qty) * price / self._levels.setdefault(c.symbol, Decimal(1))
            if margin + fee > self._available():
                raise ValueError("insufficient paper margin")
            if leg:
                leg.entry = (leg.entry * leg.qty + price * qty) / (leg.qty + qty)
                leg.qty += qty
                leg.margin += margin
            else:
                self._legs[c.symbol] = _Leg(qty, price, margin, oid)
        self._balance -= fee
        now = int(time.time() * 1000)
        row = self._order(
            c,
            oid,
            order.client,
            order.side,
            order.size,
            order.size,
            price * c.price_factor,
            "filled",
            order.reduce,
            fees=_Fees([{"fee": _fmt(fee), "feeCoin": "USDT"}]),
            price=order.price,
            created=now,
            updated=now,
        )
        if order.stop:
            stop = self._place_trigger(
                _Order(c, order.opposite, order.size, None, "gtc", True, "", order.stop)
            )
            row.update({k: stop[k] for k in ("stopLoss", "slTriggerBy", "slOrderType")})
        self._receipts[oid] = row

    def _lookup(
        self, c: _Contract | None, oid: str, client: str, *, cancel: bool
    ) -> Row:
        row = _one(
            [
                r
                for r in self._receipts.values()
                if (not c or r["symbol"] == c.symbol)
                and (not oid or r["orderId"] == oid)
                and (not client or r["clientOid"] == self._client_id(client))
            ]
        )
        if cancel:
            if not self._resting.pop(row["orderId"], None):
                raise ValueError("paper order already terminal")
            row["orderStatus"] = "cancelled"
        return deepcopy(row)

    def _orders(
        self,
        c: _Contract | None,
        pending: bool,
        start: int | None,
        end: int | None,
        limit: int,
    ) -> list[Row]:
        return [
            deepcopy(r)
            for r in reversed(self._receipts.values())
            if (not c or r["symbol"] == c.symbol)
            and (r["orderStatus"] == "live") == pending
            and (start is None or start <= r["createdTime"])
            and (end is None or end >= r["createdTime"])
        ]

    def _recover_trigger(self, order: _Order) -> Row | None:
        if any(
            r["symbol"] == order.contract.symbol and r["wireClientOid"] == order.client
            for r in self._stop_history
        ):
            raise ValueError("paper stop already terminal")
        return super()._recover_trigger(order)

    def _trigger(self, order: _Order) -> Row:
        self._check_reduction(order)
        self._check_stop(order)
        oid = self._next()
        row = _strategy(
            order.contract,
            oid,
            self._client_id(order.client),
            order.side,
            order.size,
            order.stop,
            loss=not order.take_profit,
        )
        row.update(
            createdTime=int(time.time() * 1000),
            wireClientOid=order.client,
            positionId=self._legs[order.contract.symbol].generation,
        )
        self._stops[oid] = row
        return deepcopy(row)

    def _strategies(self) -> list[Row]:
        return deepcopy(list(self._stops.values()))

    def _cancel_trigger(self, c: _Contract, oid: str) -> Row:
        row = self._stops.pop(oid)
        self._stop_history.append(
            _historical_stop(
                row, False, int(time.time() * 1000), row["createdTime"], None
            )
        )
        return deepcopy(row)

    def strategy_order_history(
        self,
        *,
        start_time_ms: int | None = None,
        end_time_ms: int | None = None,
        limit: int = 100,
    ) -> list[Row]:
        return [
            deepcopy(r)
            for r in self._stop_history
            if _in_window(r["updatedTime"], start_time_ms, end_time_ms)
        ]


class _BitgetAdapter(BitgetPrivateClient, _Catalog):
    """Base-unit facade. The legacy CLI still instantiates the native UTA class."""

    venue = "bitget"
    _quantities = frozenset(
        {
            "total",
            "available",
            "frozen",
            "locked",
            "qty",
            "size",
            "positionQty",
            "orderQty",
            "origQty",
            "cumExecQty",
            "execQty",
            "filledQty",
            "leavesQty",
            "baseVolume",
            "openQty",
            "closeQty",
            "quantityMultiplier",
            "slQty",
            "tpQty",
        }
    )
    _prices = frozenset(
        {
            "price",
            "avgPrice",
            "entryPrice",
            "openPrice",
            "closePrice",
            "markPrice",
            "liquidationPrice",
            "breakEvenPrice",
            "openAvgPrice",
            "closeAvgPrice",
            "stopLoss",
            "takeProfit",
            "triggerPrice",
            "slTriggerPrice",
            "tpTriggerPrice",
            "slLimitPrice",
            "tpLimitPrice",
            "slOrderPrice",
            "tpOrderPrice",
            "execPrice",
            "executePrice",
            "orderPrice",
            "fillPrice",
            "priceMultiplier",
        }
    )

    def __init__(
        self,
        credentials: BitgetCredentials,
        *,
        contracts: Contracts | None,
        **kwargs: Any,
    ) -> None:
        super().__init__(credentials, **kwargs)
        self._load_catalog(contracts)
        self._strategy_symbols: dict[tuple[str, str], set[str]] = {}

    def _authorize(self) -> None:
        pass

    def account_info(self) -> Row:
        info = super().account_info()
        grants = info.get("permissions")
        if (
            not grants
            or not _string_list(grants)
            or info.get("permType") not in ("read_and_write", "read_only")
            or info.get("permissionsKnown", True) is not True
        ):
            info.update(permissionsKnown=False, permissions=None, permType="unknown")
            return info
        rights = set(grants)
        info["permissionsKnown"] = True
        if not (
            info.get("permType") == "read_and_write"
            and (
                "uta_trade" in rights or {"futures_order", "futures_position"} <= rights
            )
            and not any(s.startswith("copy_futures_") for s in rights)
        ):
            info["permType"] = "read_only"
        return info

    def _contract(self, symbol: str) -> _Contract:
        if not symbol or not symbol.isascii():
            raise ValueError("invalid Bitget symbol")
        c = self._native.get(symbol.upper()) or self._contracts.get(symbol.upper())
        if c is None or (c.unit != 1 and (not c.step or not c.tick)):
            raise ValueError(
                f"missing or incomplete Bitget contract metadata for {symbol}"
            )
        return c

    def _base_row(self, raw: Row, expected: _Contract | None = None) -> Row:
        native = raw.get("symbol")
        c = self._native.get(str(native)) if native else expected
        if (
            c is None
            or (expected and c != expected)
            or raw.get("category", UTA_CATEGORY) != UTA_CATEGORY
        ):
            raise ValueError("unknown or conflicting Bitget instrument")
        self._contract(c.native)
        result = {**raw, "symbol": c.symbol}
        for key in self._quantities.intersection(raw):
            if raw[key] not in (None, ""):
                result[key] = _fmt(_number(raw[key]) * c.unit)
        for key in self._prices.intersection(raw):
            if raw[key] not in (None, ""):
                result[key] = c.base_price(raw[key])
        return result

    def _cursor_all(
        self, path: str, *, params: Mapping[str, Any], max_pages: int = 20
    ) -> list[Row]:
        # All paginated UTA views pass here once, including each history window.
        if params.get("category") != UTA_CATEGORY:
            raise ValueError("expected USDT futures")
        query = dict(params)
        c = self._contract(query["symbol"]) if query.get("symbol") else None
        if c:
            query["symbol"] = c.native
        rows = [
            self._base_row(r, c)
            for r in super()._cursor_all(path, params=query, max_pages=max_pages)
        ]
        if path.endswith("/unfilled-strategy-orders"):
            for r in rows:
                for field_name in ("orderId", "clientOid"):
                    if r.get(field_name):
                        self._strategy_symbols.setdefault(
                            (field_name, str(r[field_name])), set()
                        ).add(r["symbol"])
        return rows

    def order_info(
        self,
        *,
        order_id: str | None = None,
        client_oid: str | None = None,
        symbol: str | None = None,
    ) -> Row:
        c = self._contract(symbol) if symbol else None
        raw = super().order_info(order_id=order_id, client_oid=client_oid)
        if not raw.get("symbol"):
            raise ValueError("Bitget order detail is missing native symbol identity")
        if (order_id and str(raw.get("orderId")) != order_id) or (
            client_oid and raw.get("clientOid") != client_oid
        ):
            raise ValueError("unexpected Bitget order identity")
        return self._base_row(raw, c)

    order_detail = order_info
    open_orders = BitgetPrivateClient.unfilled_orders

    def account_settings(self) -> Row:
        settings = super().account_settings()
        if "symbolConfigList" in settings:
            settings["symbolConfigList"] = [
                self._base_row(r) for r in _rows(settings["symbolConfigList"])
            ]
        return settings

    def fee_rate(self, *, symbol: str = "BTCUSDT", category: str = UTA_CATEGORY) -> Row:
        return super().fee_rate(symbol=self._contract(symbol).native, category=category)

    def set_leverage(self, symbol: str, leverage: int | float, **kwargs: Any) -> Any:
        self._authorize()
        return super().set_leverage(self._contract(symbol).native, leverage, **kwargs)

    def set_margin(self, symbol: str, amount: float, **kwargs: Any) -> Any:
        self._authorize()
        return super().set_margin(self._contract(symbol).native, amount, **kwargs)

    def place_order(
        self,
        *,
        symbol: str,
        qty: Decimal | str | int | float,
        side: str,
        order_type: str = "market",
        pos_side: str | None = None,
        reduce_only: bool = False,
        client_oid: str | None = None,
        margin_mode: str | None = None,
        price: Decimal | str | int | float | None = None,
        time_in_force: str | None = None,
        stop_loss: Decimal | str | int | float | None = None,
        sl_trigger_by: str = MARK_PRICE_TRIGGER,
        sl_order_type: str = "market",
        category: str = UTA_CATEGORY,
        **kwargs: Any,
    ) -> Row:
        self._authorize()
        c = self._contract(symbol)
        if set(kwargs) - {"close_only"}:
            raise TypeError("unexpected Bitget order options")
        close_only = kwargs.get("close_only", False)
        if (
            category != UTA_CATEGORY
            or side not in {"buy", "sell"}
            or order_type not in {"limit", "market"}
            or pos_side not in {None, "long", "short"}
        ):
            raise ValueError("invalid Bitget futures order")
        if type(reduce_only) is not bool or type(close_only) is not bool:
            raise ValueError("expected boolean reduction flags")
        reduce_only = reduce_only or close_only
        leg = "short" if side == "buy" else "long"
        if reduce_only and pos_side and pos_side != leg:
            raise ValueError("conflicting close direction")
        reducing = reduce_only or pos_side == leg
        if not reducing and not c.active:
            raise ValueError("cannot open inactive Bitget contract")
        size = c.size(qty, market=order_type == "market")
        if size * c.unit != _number(qty) or not c.tick:
            raise ValueError(
                "Bitget order requires exact executable lots and a price grid"
            )
        if not c.active:
            held = _one(
                [
                    r
                    for r in self.current_positions(symbol=c.symbol)
                    if _first(r, "posSide", "holdSide") == leg
                ]
            )
            if size * c.unit > _positive(held.get("total"), "held quantity"):
                raise ValueError("Bitget close exceeds held leg")
        # Serialize the quantized Decimals directly. Legacy UTA formatters may
        # round through float, which can lose executable lots.
        body: Row = dict(
            category=category,
            symbol=c.native,
            qty=_fmt(size),
            side=side,
            orderType=order_type,
        )
        if pos_side:
            body["posSide"] = pos_side
        elif reduce_only:
            body["reduceOnly"] = "yes"
        if margin_mode is not None:
            body["marginMode"] = margin_mode
        if order_type == "limit":
            limit = c.price(price, side)
            c.check_notional(size, limit, reducing)
            body["price"] = _fmt(limit)
        if time_in_force is not None:
            if time_in_force.lower() not in {"gtc", "ioc", "fok", "post_only", "rpi"}:
                raise ValueError("invalid time in force")
            body["timeInForce"] = time_in_force.lower()
        if stop_loss is not None:
            if reducing:
                raise ValueError("cannot attach stop to reduction")
            _validate_stop(sl_trigger_by, sl_order_type)
            body.update(
                stopLoss=_fmt(c.price(stop_loss, "buy" if side == "sell" else "sell")),
                slTriggerBy=sl_trigger_by,
                slOrderType=sl_order_type,
            )
        if client_oid:
            _check_wire(self.venue, client_oid)
            body["clientOid"] = client_oid
        ack = self._request("POST", "/api/v3/trade/place-order", body=body)
        if (
            not isinstance(ack, dict)
            or not ack.get("orderId")
            or (client_oid and ack.get("clientOid", client_oid) != client_oid)
        ):
            raise BitgetAPIError("unconfirmed Bitget order identity")
        return self._base_row(ack, c)

    def modify_strategy_order(
        self,
        *,
        order_id: str | None = None,
        client_oid: str | None = None,
        qty: Decimal | str | int | float | None = None,
        stop_loss: Decimal | str | int | float | None = None,
        sl_trigger_by: str = MARK_PRICE_TRIGGER,
        sl_order_type: str = "market",
        **kwargs: Any,
    ) -> Row:
        self._authorize()
        if set(kwargs) - {"symbol"}:
            raise TypeError("unexpected Bitget strategy options")
        symbol = kwargs.get("symbol")
        if bool(order_id) == bool(client_oid) or (qty is None and stop_loss is None):
            raise ValueError("expected one strategy identity and an amendment")
        _validate_stop(sl_trigger_by, sl_order_type)
        key = ("orderId", order_id) if order_id else ("clientOid", str(client_oid))
        if key not in self._strategy_symbols:
            self.unfilled_strategy_orders()
        symbols = self._strategy_symbols.get(key, set())
        if len(symbols) != 1 or (
            symbol and self._contract(symbol).symbol not in symbols
        ):
            raise ValueError("unverified Bitget strategy instrument")
        c = self._contract(next(iter(symbols)))
        body: Row = {key[0]: key[1]}
        if qty is not None:
            body["qty"] = _fmt(c.stop_size(qty))
        if stop_loss is not None:
            raw = _positive(stop_loss, "stop_loss") * c.price_factor
            if not c.tick or raw % c.tick:
                raise ValueError("off-grid Bitget stop")
            body.update(
                stopLoss=_fmt(raw), slTriggerBy=sl_trigger_by, slOrderType=sl_order_type
            )
        return self._base_row(
            self._request("POST", "/api/v3/trade/modify-strategy-order", body=body), c
        )

    @staticmethod
    def wire_client_oid(logical_oid: str) -> str:
        return logical_oid


class _GuardedBitget(_BitgetAdapter):
    """Keep the existing UTA implementation and guard its single transport."""

    def _authorize(self) -> None:
        _require_live(False)

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        body: Mapping[str, Any] | None = None,
    ) -> Any:
        if method != "GET":
            _require_live(False)
        return super()._request(method, path, params=params, body=body)

    def close_position(self, **kwargs: Any) -> Row:
        # The original performs a hold-mode read before delegating to place_order.
        raise LiveOrderSafetyError("private mutation requires allow_live_orders=True")


_CLIENTS: dict[str, type[_Private]] = {
    "binance": BinancePrivateClient,
    "gate": GatePrivateClient,
    "bybit": BybitPrivateClient,
    "okx": OKXPrivateClient,
}


def create_live_trading_client(
    venue: str,
    *,
    allow_live_orders: bool = False,
    dry_run: bool = False,
    contracts: Contracts | None = None,
    api_key: str | None = None,
    api_secret: str | None = None,
    passphrase: str | None = None,
    credentials: BitgetCredentials | None = None,
    environ: Mapping[str, str] | None = None,
    session: requests.Session | None = None,
    timeout_seconds: float = 10.0,
    now_seconds: float | None = None,
    sapi_base_url: str | None = None,
    orderbook: Mapping[str, tuple[float, float]] | None = None,
    initial_equity: Decimal | float | None = None,
    checkpoint: Mapping[str, Any] | None = None,
) -> LiveTradingClient:
    """Dry run always wins. Live clients are read-only unless explicitly enabled."""
    venue = _venue(venue)
    if dry_run:
        return DryRunVenueTradingClient(
            venue,
            contracts=contracts,
            orderbook=orderbook,
            initial_equity=initial_equity,
            checkpoint=checkpoint,
        )
    if venue == "bitget":
        if credentials is None:
            if api_key and api_secret and passphrase:
                credentials = BitgetCredentials(api_key, api_secret, passphrase)
            else:
                credentials = BitgetCredentials.from_env(environ)
        cls = _BitgetAdapter if allow_live_orders is True else _GuardedBitget
        return cls(
            credentials,
            contracts=contracts,
            session=session,
            timeout_seconds=timeout_seconds,
            now_seconds=now_seconds,
        )
    return _CLIENTS[venue](
        api_key,
        api_secret,
        passphrase=passphrase,
        contracts=contracts,
        allow_live_orders=allow_live_orders,
        session=session,
        timeout_seconds=timeout_seconds,
        now_seconds=now_seconds,
        environ=environ,
        sapi_base_url=sapi_base_url,
    )
