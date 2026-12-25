"""Read-only USDT perpetual market data in Atlas20's base-asset units.

Contract filters retain the venue's raw price and quantity units. Quotes, depth
and candles use prices per underlying coin, base volume and USDT quote volume.
All history ranges are UTC and half open, as in the Bitget client.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from decimal import Decimal
import math
import re
import time
from typing import Any, Protocol, TypeAlias, cast, runtime_checkable

import numpy as np
import pandas as pd
import requests

from .bitget import BITGET_BASE_URL, _ALLOWED_INTERVALS, BitgetClient, candle_frame, funding_frame
from .mapping import (
    COIN_BASE_ALIASES,
    LiveSymbolMap,
    asset_candidates,
    bitget_active,
    bitget_identity_matches,
    bitget_usdt_perpetual,
    is_rwa_contract,
)
from .mapping import split_bundle as _base
from .orderbook import OrderBookError, OrderBookLevel, OrderBookSnapshot
from .orderbook import fetch_order_books as bitget_books
from .quotes import ExecutionQuote, QuoteError
from .quotes import fetch_execution_quotes as bitget_quotes

SUPPORTED_VENUES = ("bitget", "binance", "gate", "bybit", "okx")
_ORIGINS = {
    "bitget": BITGET_BASE_URL,
    "binance": "https://fapi.binance.com",
    "gate": "https://api.gateio.ws",
    "bybit": "https://api.bybit.com",
    "okx": "https://www.okx.com",
}
_GATE = "/api/v4/futures/usdt"
_BYBIT = "/v5/market"
_OKX = "/api/v5"
_HOUR = 3_600_000
_Date: TypeAlias = str | pd.Timestamp
_Row = dict[str, Any]


def _number(value: Any, name: str = "value") -> float:
    try:
        result = float(value)
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValueError(f"Invalid {name}: {value!r}") from exc
    if isinstance(value, bool) or not math.isfinite(result):
        raise ValueError(f"Invalid {name}: {value!r}")
    return result


def _positive(value: Any, name: str) -> float:
    result = _number(value, name)
    if result <= 0:
        raise ValueError(f"{name} must be positive")
    return result


def _decimal(value: Any, name: str = "value") -> Decimal:
    _number(value, name)
    return Decimal(str(value))


def _multiplier(venue: str, row: Mapping[str, Any], fallback: Any = 1) -> Decimal:
    if venue == "gate":
        result = _decimal(row.get("quanto_multiplier", fallback), "quanto_multiplier")
    elif venue == "okx" and "ctVal" in row:
        value = _decimal(row["ctVal"], "ctVal")
        multiple = _decimal(row.get("ctMult", 1), "ctMult")
        if min(value, multiple) <= 0:
            raise ValueError("ctVal and ctMult must be positive")
        result = value * multiple
    else:
        result = _decimal(
            row.get("contract_multiplier", fallback), "contract_multiplier"
        )
    _positive(result, "contract multiplier")
    return result


@dataclass(frozen=True)
class _LotRules:
    step: Decimal
    minimum: Decimal
    maximum: Decimal | None
    market_step: Decimal
    market_minimum: Decimal
    market_maximum: Decimal | None


def _gate_decimal(row: Mapping[str, Any]) -> bool:
    return str(row.get("enable_decimal", False)).lower() in {"1", "true", "yes"}


def _gate_step(row: Mapping[str, Any]) -> Decimal:
    decimal = _gate_decimal(row)
    raw = row.get("order_size_round")
    if raw in (None, ""):
        raw = row.get("order_size_min") if decimal else 1
    step = _decimal(raw, "Gate contract step")
    if step <= 0 or (not decimal and step != step.to_integral_value()):
        raise ValueError("invalid Gate contract step")
    return step


def _limit_notional(row: Mapping[str, Any]) -> Decimal | None:
    cap = _decimal(
        row.get("maxLmtAmt") or row.get("max_limit_notional_usd") or 0, "limit notional"
    )
    if cap < 0:
        raise ValueError("negative limit notional")
    return cap or None


def _lot_rules(
    venue: str, row: Mapping[str, Any], step: Any, minimum: Any
) -> _LotRules:
    """Native lots, with zero/absent market filters falling back to the limit grid."""
    filters = {r["filterType"]: r for r in _rows(row.get("filters", []))}
    lot = filters.get("LOT_SIZE", row.get("lotSizeFilter", {}))
    market = filters.get("MARKET_LOT_SIZE", {})
    # Retain the exchange strings, even when display fields were rounded to floats.
    if venue == "gate":
        step = _gate_step(row)
        minimum = row.get("order_size_min", minimum)
    elif venue == "okx":
        step = row.get("lotSz", step)
        minimum = row.get("minSz", minimum)
    elif venue == "bitget":
        step = row.get("sizeMultiplier", step)
        minimum = row.get("minTradeNum", minimum)
    else:
        step = lot.get(
            "stepSize",
            lot.get("qtyStep", row.get("qtyStep", row.get("stepSize", step))),
        )
        minimum = lot.get(
            "minQty",
            lot.get("minOrderQty", row.get("minOrderQty", row.get("minQty", minimum))),
        )
    cap = {"gate": "order_size_max", "okx": "maxLmtSz", "bitget": "maxOrderQty"}.get(
        venue, "maxQty"
    )
    market_cap = {"okx": "maxMktSz", "bybit": "maxMktOrderQty"}.get(
        venue, "maxMarketOrderQty"
    )
    maximum = lot.get(
        "maxQty", lot.get("maxOrderQty", row.get(cap, row.get("max_qty")))
    )
    market_maximum = market.get(
        "maxQty", lot.get(market_cap, row.get(market_cap, row.get("max_market_qty")))
    )
    if venue == "gate":
        cap_value = _decimal(
            row.get("market_order_size_max") or 0, "market_order_size_max"
        )
        market_maximum = cap_value if cap_value > 0 else maximum
    values = tuple(
        _decimal(item or 0, "lot rule")
        for item in (
            step,
            minimum,
            maximum,
            market.get("stepSize", row.get("market_qty_step")),
            market.get("minQty", row.get("market_min_qty")),
            market_maximum,
        )
    )
    if min(values) < 0:
        raise ValueError("negative instrument grid")
    normal, low, high, market_step, market_low, market_high = values
    if (
        venue == "gate"
        and not _gate_decimal(row)
        and any(
            x != x.to_integral_value() for x in (normal, low, market_step, market_low)
        )
    ):
        raise ValueError("Gate requires whole contracts")
    rules = _LotRules(
        normal,
        low,
        high or None,
        market_step or normal,
        market_low or low,
        market_high or high or None,
    )
    if (rules.maximum and rules.maximum < low) or (
        rules.market_maximum and rules.market_maximum < rules.market_minimum
    ):
        raise ValueError("invalid lot quantity range")
    return rules


@dataclass(frozen=True)
class VenueContractMeta:
    venue: str
    symbol: str
    base_asset: str
    quote_asset: str
    price_divisor: float
    contract_multiplier: float
    qty_step: float
    tick_size: float
    min_qty: float
    min_notional: float
    funding_interval_hours: float | None
    is_active: bool
    raw: dict[str, Any]
    _funding_loader: Callable[[str], _Row] | None = field(
        default=None, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        _positive(self.price_divisor, "price_divisor")
        _positive(self.contract_multiplier, "contract_multiplier")
        _positive(
            self.price_divisor * self.contract_multiplier, "base units per contract"
        )
        if (
            self.funding_interval_hours is not None
            and _positive(self.funding_interval_hours, "funding_interval_hours") > 24
        ):
            raise ValueError("funding_interval_hours exceeds 24")
        for name in ("qty_step", "tick_size", "min_qty", "min_notional"):
            if _number(getattr(self, name), name) < 0:
                raise ValueError(f"{name} must be non-negative")

        base, divisor = _native_base(self.venue, self.symbol)
        if divisor != self.price_divisor or (
            base != self.base_asset
            and not any(
                base in aliases and self.base_asset in aliases
                for aliases in _ALIASES.values()
            )
        ):
            raise ValueError("inconsistent bundle asset or divisor")
        for name in ("price_divisor", "base_multiplier", "multiplier"):
            if name in self.raw and _decimal(self.raw[name]) != _decimal(divisor):
                raise ValueError("inconsistent bundle divisor")
        lots = self.lots
        multiplier = _multiplier(self.venue, self.raw, self.contract_multiplier)
        if (float(lots.step), float(lots.minimum), float(multiplier)) != (
            self.qty_step,
            self.min_qty,
            self.contract_multiplier,
        ):
            raise ValueError("inconsistent contract units or lot rules")

    @property
    def base_unit(self) -> Decimal:
        return _multiplier(self.venue, self.raw, self.contract_multiplier) * _decimal(
            self.price_divisor
        )

    @property
    def lots(self) -> _LotRules:
        return _lot_rules(self.venue, self.raw, self.qty_step, self.min_qty)

    @property
    def market_qty_step(self) -> float:
        return float(self.lots.market_step)

    @property
    def market_min_qty(self) -> float:
        return float(self.lots.market_minimum)

    @property
    def max_qty(self) -> float | None:
        return float(cap) if (cap := self.lots.maximum) is not None else None

    @property
    def max_market_qty(self) -> float | None:
        return float(cap) if (cap := self.lots.market_maximum) is not None else None

    @property
    def max_order_qty(self) -> float | None:
        return (
            _number(cap * self.base_unit)
            if (cap := self.lots.maximum) is not None
            else None
        )

    @property
    def max_market_order_qty(self) -> float | None:
        return (
            _number(cap * self.base_unit)
            if (cap := self.lots.market_maximum) is not None
            else None
        )

    @property
    def max_limit_notional_usd(self) -> float | None:
        cap = _limit_notional(self.raw)
        return float(cap) if cap else None

    def base_qty_from_contracts(self, raw_qty: float) -> float:
        return _number(_decimal(raw_qty) * self.base_unit)

    def contracts_from_base_qty(self, base_qty: float) -> float:
        return _number(_decimal(base_qty) / self.base_unit)

    def unit_price_from_raw(self, raw_price: float) -> float:
        return _number(_decimal(raw_price) / _decimal(self.price_divisor))

    def raw_price_from_unit(self, unit_price: float) -> float:
        return _number(_decimal(unit_price) * _decimal(self.price_divisor))

    def notional_usd(self, raw_price: float, raw_qty: float) -> float:
        return _number(
            _decimal(raw_price)
            * _decimal(raw_qty)
            * self.base_unit
            / _decimal(self.price_divisor)
        )


@runtime_checkable
class VenuePublicClient(Protocol):
    venue: str

    def fetch_contracts(self) -> list[VenueContractMeta]: ...

    def contract_by_native_id(self, symbol: str) -> VenueContractMeta: ...

    def fetch_history_candles(
        self,
        symbol: str,
        start: _Date,
        end: _Date,
        *,
        interval: str = "1H",
        candle_type: str = "market",
    ) -> pd.DataFrame: ...

    def fetch_funding_history(
        self, symbol: str, start: _Date, end: _Date
    ) -> pd.DataFrame: ...

    def fetch_current_funding(self, symbol: str) -> _Row: ...

    def fetch_execution_quotes(
        self, symbols: Iterable[str]
    ) -> dict[str, ExecutionQuote]: ...

    def fetch_order_books(
        self, symbols: Iterable[str], limit: int = 50
    ) -> dict[str, OrderBookSnapshot]: ...


def _venue(name: str) -> str:
    name = name.strip().lower()
    if name not in SUPPORTED_VENUES:
        raise ValueError(f"Unsupported public venue: {name}")
    return name


_PRODUCT_FIELDS = {
    "binance": {"contractType": "PERPETUAL", "quoteAsset": "USDT", "marginAsset": "USDT"},
    "gate": {"type": "direct", "settle": "USDT"},
    "bybit": {"contractType": "LinearPerpetual", "quoteCoin": "USDT", "settleCoin": "USDT"},
    "okx": {"instType": "SWAP", "ctType": "linear", "settleCcy": "USDT"},
}


def _crypto_contract(venue: str, row: Mapping[str, Any]) -> bool:
    """Apply catalog exclusions even when given partial, caller-supplied metadata."""
    if is_rwa_contract(row) or any(
        not str(row.get(field, "")).isascii()
        for field in ("baseCoin", "baseAsset", "symbol", "instId", "venue_symbol")
    ):
        return False
    if venue == "bitget":
        if not bitget_usdt_perpetual(row):
            return False
        if "baseCoin" in row and "symbol" in row:
            return bitget_identity_matches({"quoteCoin": "USDT", **row})
        return True
    if any(
        row.get(field, expected) != expected
        for field, expected in _PRODUCT_FIELDS[venue].items()
    ):
        return False
    if venue == "okx":
        if str(row.get("instCategory")) != "1":
            return False
        native = str(row.get("instId", "")).removesuffix("-USDT-SWAP")
        return (
            not native
            or not row.get("ctValCcy")
            or row["ctValCcy"] in {native, _base(native)[0]}
        )
    if venue == "gate":
        return str(row.get("contract_type") or "").lower() in {"", "crypto", "coin"}
    if venue == "binance":
        return str(row.get("underlyingType") or "").upper() in {"", "COIN", "CRYPTO"}
    if venue == "bybit":
        if str(row.get("symbolType") or "").lower() not in {
            "",
            "innovation",
            "normal",
            "crypto",
        }:
            return False
        if row.get("symbol") == "PUMPFUNUSDT":
            return row.get("baseCoin", "PUMPFUN") in {"PUMPFUN", "PUMP"}
    return True


def _supported_symbol(venue: str, value: str) -> bool:
    suffix = {"gate": "_USDT", "okx": "-USDT-SWAP"}.get(venue, "USDT")
    symbol = value.strip().upper()
    return (
        value.isascii()
        and symbol.endswith(suffix)
        and symbol.removesuffix(suffix).isalnum()
    )


def _symbol(venue: str, value: str) -> str:
    symbol = value.upper().strip()
    if not _supported_symbol(venue, value):
        raise ValueError(f"Invalid {venue} perpetual symbol: {value!r}")
    return symbol


def _native_base(venue: str, native: str) -> tuple[str, float]:
    symbol = _symbol(venue, native)
    if venue == "bybit" and symbol == "PUMPFUNUSDT":
        return "PUMP", 1.0
    suffix = {"gate": "_USDT", "okx": "-USDT-SWAP"}.get(venue, "USDT")
    return _base(symbol.removesuffix(suffix))


def _contract(
    venue: str,
    row: _Row,
    symbol: str,
    *,
    active: bool,
    step: Any,
    tick: Any,
    minimum: Any,
    notional: Any = None,
    hours: Any = 8,
    multiplier: float = 1.0,
    funding_loader: Callable[[str], _Row] | None = None,
) -> VenueContractMeta:
    symbol = _symbol(venue, symbol)
    base, divisor = _native_base(venue, symbol)
    if notional is None:
        notional = row.get("min_notional", row.get("minNotional", 0))
    return VenueContractMeta(
        venue,
        symbol,
        base,
        "USDT",
        divisor,
        multiplier,
        _number(step, "qty_step"),
        _number(tick, "tick_size"),
        _number(minimum, "min_qty"),
        _number(notional, "min_notional"),
        _number(hours, "funding_interval_hours") if hours is not None else None,
        active
        and _crypto_contract(venue, row)
        and (
            venue not in {"binance", "bybit"}
            or min(_decimal(v) for v in (step, tick, minimum)) > 0
        ),
        row,
        funding_loader,
    )


_ALIASES = {
    **COIN_BASE_ALIASES,
    "bitcoin-cash": ["BCH"],
    "1inch": ["1INCH"],
    "mog-coin": ["MOG"],
    "ethena": ["ENA"],
    "just": ["JST"],
    "midnight-3": ["NIGHT"],
    "lighter": ["LIT"],
    "layerzero": ["ZRO"],
    "ether-fi": ["ETHFI"],
    "toncoin": ["TON", "GRAM"],
    "bnb": ["BNB"],
    "avalanche": ["AVAX"],
    "near-protocol": ["NEAR"],
    "polygon": ["POL", "MATIC"],
    "hedera": ["HBAR"],
    "okb": ["OKB"],
    "bitcoin-cash-sv": ["BSV"],
    "floki": ["FLOKI"],
    "bonk": ["BONK"],
    "dogwifcoin": ["WIF"],
    "fetch-ai": ["FET"],
    "crypto-com-coin": ["CRO"],
}


def _assets(
    rows: Iterable[str | Mapping[str, Any]] | pd.DataFrame,
) -> Iterator[tuple[str, str]]:
    if isinstance(rows, pd.DataFrame):
        rows = rows.to_dict("records")
    elif isinstance(rows, str):
        rows = [rows]
    elif isinstance(rows, Mapping):
        if "coin_id" in rows or "id" in rows:
            rows = [rows]
        else:
            rows = [
                dict(v, coin_id=k)
                if isinstance(v, Mapping)
                else {"coin_id": k, "symbol": v}
                for k, v in rows.items()
            ]
    for item in rows:
        if isinstance(item, str):
            if not item.isascii():
                continue
            asset = item.strip().lower()
            # A bare ticker is accepted only when there is no approved alias.
            yield asset, "" if _ALIASES.get(asset) else item.strip().upper()
        else:
            coin = item.get("coin_id", item.get("slug", item.get("id")))
            ticker = next(
                (
                    str(item[k])
                    for k in ("symbol", "ticker", "panel_symbol", "base_asset")
                    if k in item and pd.notna(item[k]) and str(item[k]).strip()
                ),
                "",
            )
            if pd.notna(coin) and ticker.isascii():
                yield (
                    str(coin).strip().lower(),
                    ticker.strip().upper(),
                )


def build_venue_symbol_map(
    venue: str,
    contracts: Iterable[VenueContractMeta] | Mapping[str, VenueContractMeta],
    metadata_rows_or_ids: Iterable[str | Mapping[str, Any]] | pd.DataFrame,
    *,
    include_inactive_for_close: bool = False,
) -> tuple[LiveSymbolMap, dict[str, VenueContractMeta]]:
    """Prefer active contracts. Opt into inactive metadata only when resolving held exits."""
    venue = _venue(venue)
    by_base: dict[str, VenueContractMeta] = {}
    for meta in contracts.values() if isinstance(contracts, Mapping) else contracts:
        if (
            meta.venue != venue
            or (not meta.is_active and not include_inactive_for_close)
            or meta.quote_asset != "USDT"
            or not _crypto_contract(venue, meta.raw)
        ):
            continue
        base = _base(meta.base_asset)[0]
        previous = by_base.get(base)
        if previous is None or (not meta.is_active, meta.price_divisor, meta.symbol) < (
            not previous.is_active,
            previous.price_divisor,
            previous.symbol,
        ):
            by_base[base] = meta

    assets: dict[str, str] = {}
    canonical: dict[str, str] = {}
    selected: dict[str, VenueContractMeta] = {}
    for coin, ticker in _assets(metadata_rows_or_ids):
        if not coin:
            continue
        candidates = asset_candidates(coin, ticker, aliases_by_id=_ALIASES)
        # max keeps the declared alias order among equally active matches.
        matches = (by_base.get(_base(candidate)[0]) for candidate in candidates)
        match = max((m for m in matches if m), key=lambda m: m.is_active, default=None)
        if match is None:
            continue
        symbol = match.symbol
        if assets.setdefault(coin, symbol) != symbol:
            raise ValueError(f"Conflicting symbols for {coin}")
        previous_coin = canonical.setdefault(symbol, coin)
        if previous_coin != coin:
            if {previous_coin, coin} != {
                "matic-network",
                "polygon-ecosystem-token",
            }:
                raise ValueError(
                    f"Ambiguous {venue} symbol {symbol}: {previous_coin}, {coin}"
                )
            canonical[symbol] = "polygon-ecosystem-token"
        if symbol not in selected and match._funding_loader and match.is_active:
            # OKX publishes schedules per swap, separately from the catalogue.
            schedule = match._funding_loader(symbol)
            match = replace(
                match,
                funding_interval_hours=schedule["fundingIntervalHours"],
                _funding_loader=None,
            )
        selected.setdefault(symbol, match)
    return LiveSymbolMap(assets, canonical), selected


# The transport is shared with the existing Bitget readers. Check the entire
# path before handing it to requests, including the one dynamic Gate route.
_PUBLIC_PATHS = {
    "bitget": r"/api/(v2/mix/market/(contracts|history-fund-rate)|v3/market/(history-candles|current-fund-rate|tickers|orderbook))",
    "binance": r"/fapi/(v1/(exchangeInfo|fundingInfo|klines|markPriceKlines|indexPriceKlines|fundingRate|premiumIndex|ticker/bookTicker|depth)|v2/ticker/price)",
    "gate": rf"{_GATE}/(contracts(/\w+_USDT)?|candlesticks|funding_rate|tickers|order_book)",
    "bybit": rf"{_BYBIT}/(instruments-info|kline|mark-price-kline|index-price-kline|funding/history|tickers|orderbook)",
    "okx": rf"{_OKX}/(public/(instruments|mark-price|funding-rate(-history)?)|market/(history-((mark-price|index)-)?candles|tickers|books))",
}


class _PublicHTTP:
    def __init__(
        self,
        venue: str,
        session: requests.Session | None,
        max_retries: int,
        backoff: float,
    ) -> None:
        self.origin = _ORIGINS[venue]
        self.headers = {"X-Gate-Size-Decimal": "1"} if venue == "gate" else {}
        self.paths = re.compile(_PUBLIC_PATHS[venue])
        self.session = session if session is not None else requests.Session()
        if session is None:
            self.session.trust_env = False  # No implicit .netrc credentials.
        if max_retries < 1 or _number(backoff) < 0:
            raise ValueError("Invalid public HTTP retry settings")
        self.attempts = max_retries
        self.backoff = backoff

    def get(
        self, url: str, *, params: Mapping[str, Any], timeout: float
    ) -> requests.Response:
        if not url.startswith(self.origin + "/") or not self.paths.fullmatch(
            url[len(self.origin) :]
        ):
            raise ValueError(f"Not an allowlisted public market URL: {url}")
        for attempt in range(self.attempts):
            response = self.session.get(
                url,
                params=params,
                timeout=timeout,
                headers=self.headers,
                allow_redirects=False,
            )
            status = response.status_code
            if 200 <= status < 300:
                return response
            if (
                status != 429 and not 500 <= status < 600
            ) or attempt + 1 == self.attempts:
                raise requests.HTTPError(
                    f"Public GET {url} returned HTTP {status}", response=response
                )
            delay = min(20.0, self.backoff * 2**attempt)
            retry_after = response.headers.get("Retry-After", "")
            if retry_after.isdigit():
                delay = max(delay, min(60, int(retry_after)))
            time.sleep(delay)
        raise RuntimeError("No public HTTP attempts")


def _rows(value: Any) -> list[_Row]:
    if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
        raise ValueError("Expected a list of market data records")
    return value


def _index(rows: Any, key: str, wanted: set[str] | None = None) -> dict[str, _Row]:
    result: dict[str, _Row] = {}
    for row in _rows(rows):
        symbol = str(row[key])
        if wanted is not None and symbol not in wanted:
            continue
        if symbol in result:
            raise ValueError(f"Duplicate market data for {symbol}")
        result[symbol] = row
    return result


def _utc(value: _Date) -> pd.Timestamp:
    stamp = pd.Timestamp(value)
    if pd.isna(stamp):
        raise ValueError("Missing date")
    return stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp.tz_convert("UTC")


def _stamp(ms: Any) -> pd.Timestamp:
    return pd.Timestamp(int(_positive(ms, "timestamp")), unit="ms", tz="UTC")


def _ms(value: _Date) -> int:
    return int(_utc(value).ceil("ms").value // 1_000_000)


def _check_symbol(record: _Row, symbol: str, key: str = "symbol") -> None:
    if record.get(key, symbol) != symbol:
        raise ValueError(f"Unexpected {key} for {symbol}")


def _current(symbol: str, row: _Row, field: str = "fundingRate") -> _Row:
    _check_symbol(row, symbol)
    _number(row.get(field), "funding rate")
    return {**row, "symbol": symbol, "fundingRate": row[field]}


def _quote(
    symbol: str,
    last: Any,
    mark: Any,
    bid: Any,
    ask: Any,
    bid_qty: Any,
    ask_qty: Any,
    observed: pd.Timestamp,
    received: pd.Timestamp,
) -> ExecutionQuote:
    try:
        quote = ExecutionQuote(
            symbol,
            _positive(last, "last"),
            _positive(mark, "mark"),
            _positive(bid, "bid"),
            _positive(ask, "ask"),
            _positive(bid_qty, "bid size"),
            _positive(ask_qty, "ask size"),
            observed,
            received,
        )
    except ValueError as exc:
        raise QuoteError(f"Invalid {symbol} quote: {exc}") from exc
    if quote.bid_price >= quote.ask_price or observed > received + pd.Timedelta(
        seconds=60
    ):
        raise QuoteError(f"Crossed or future-dated quote for {symbol}")
    return quote


def merge_execution_quote(
    quote: ExecutionQuote, book: OrderBookSnapshot
) -> ExecutionQuote:
    """Replace BBO from depth without extending the lifetime of either observation."""
    if quote.symbol != book.symbol or not book.bids or not book.asks:
        raise QuoteError(f"Invalid depth for {quote.symbol}")
    for snapshot in (quote, book):
        if (
            pd.isna(snapshot.observed_at)
            or pd.isna(snapshot.received_at)
            or snapshot.observed_at > snapshot.received_at + pd.Timedelta(seconds=60)
        ):
            raise QuoteError(f"Invalid timestamp for {quote.symbol}")
    bid, ask = book.bids[0], book.asks[0]
    return _quote(
        quote.symbol,
        quote.last_price,
        quote.mark_price,
        bid.price,
        ask.price,
        bid.size,
        ask.size,
        min(quote.observed_at, book.observed_at),
        min(quote.received_at, book.received_at),
    )


def _book(
    symbol: str, bids: Any, asks: Any, observed: pd.Timestamp, received: pd.Timestamp
) -> OrderBookSnapshot | None:
    def levels(rows: Any, reverse: bool) -> tuple[OrderBookLevel, ...]:
        if not isinstance(rows, list):
            raise OrderBookError(f"Missing levels for {symbol}")
        parsed: dict[float, OrderBookLevel] = {}
        for row in rows:
            if isinstance(row, dict):
                row = [row.get("p"), row.get("s")]
            if not isinstance(row, list) or len(row) < 2:
                raise OrderBookError(f"Malformed level for {symbol}")
            try:
                price = _positive(row[0], "price")
                size = _positive(row[1], "size")
            except ValueError as exc:
                raise OrderBookError(f"Invalid {symbol} depth: {exc}") from exc
            if price in parsed:
                raise OrderBookError(f"Duplicate price for {symbol}")
            parsed[price] = OrderBookLevel(price, size)
        return tuple(parsed[p] for p in sorted(parsed, reverse=reverse))

    buy, sell = levels(bids, True), levels(asks, False)
    if not buy or not sell or buy[0].price >= sell[0].price:
        return None  # As in orderbook.fetch_order_books, omit unusable snapshots.
    return OrderBookSnapshot(symbol, buy, sell, observed, received)


_INTERVALS = {
    "1m": 1,
    "3m": 3,
    "5m": 5,
    "15m": 15,
    "30m": 30,
    "1H": 60,
    "2H": 120,
    "4H": 240,
    "6H": 360,
    "8H": 480,
    "12H": 720,
    "1D": 1440,
    "3D": 4320,
    "1W": 10080,
    "1M": 43200,
}


# Native bar names. Calendar units are case-sensitive (1m != 1M).
_CANDLE_INTERVALS = {
    "bitget": {i: i for i in _ALLOWED_INTERVALS},
    "binance": {i: i.lower() if i != "1M" else i for i in _INTERVALS},
    "gate": {
        i: i.lower()
        for i in (
            "1m",
            "5m",
            "15m",
            "30m",
            "1H",
            "2H",
            "4H",
            "6H",
            "8H",
            "12H",
            "1D",
            "1W",
        )
    },
    "bybit": {
        i: {"1D": "D", "1W": "W", "1M": "M"}.get(i, str(n))
        for i, n in _INTERVALS.items()
        if i not in {"8H", "3D"}
    },
    "okx": {
        i: i + "utc" if n >= 360 else i for i, n in _INTERVALS.items() if i != "8H"
    },
}
_DEPTH_LIMITS = {"binance": 1000, "bybit": 1000, "okx": 400, "gate": 100, "bitget": 200}


def _unit_price(value: float, divisor: float) -> float:
    return _positive(_decimal(value) / _decimal(divisor), "unit price")


class _Client:
    venue: str

    def __init__(
        self,
        *,
        session: requests.Session | None = None,
        base_url: str | None = None,
        timeout_seconds: float = 30.0,
        max_retries: int = 4,
        retry_backoff_seconds: float = 0.5,
    ) -> None:
        if base_url is not None and base_url.rstrip("/") != _ORIGINS[self.venue]:
            raise ValueError(f"Unexpected public origin for {self.venue}")
        self._http = _PublicHTTP(
            self.venue, session, max_retries, retry_backoff_seconds
        )
        self._timeout = _positive(timeout_seconds, "timeout_seconds")
        self._contracts: dict[str, VenueContractMeta] = {}
        self._close_only: dict[str, _Row] = {}

    def _get(self, path: str, **params: Any) -> Any:
        return self._http.get(
            self._http.origin + path, params=params, timeout=self._timeout
        ).json()

    def _instruments(self) -> Iterator[tuple[str, _Row]]:
        raise NotImplementedError

    def _metadata(self, r: _Row) -> VenueContractMeta:
        raise NotImplementedError

    def fetch_contracts(self) -> list[VenueContractMeta]:
        # A failed refresh must invalidate any earlier lot sizes. Classify
        # native rows before trying to parse crypto units or ticker aliases.
        self._contracts.clear()
        self._close_only.clear()
        excluded: dict[str, _Row] = {}
        result: dict[str, VenueContractMeta] = {}
        for native, raw in self._instruments():
            if not _supported_symbol(self.venue, native):
                continue
            if not _crypto_contract(self.venue, raw):
                excluded[native] = raw
                continue
            meta = self._metadata(raw)
            if meta.symbol in result:
                raise ValueError(f"Duplicate {self.venue} contract {meta.symbol}")
            result[meta.symbol] = meta
        self._contracts = result
        self._close_only = excluded
        return list(result.values())

    def contract_by_native_id(self, symbol: str) -> VenueContractMeta:
        """Exact native lookup for reductions. Never alias excluded assets."""
        symbol = _symbol(self.venue, symbol)
        if not self._contracts and not self._close_only:
            self.fetch_contracts()
        if symbol in self._contracts:
            return self._contracts[symbol]
        if symbol in self._close_only:
            return replace(self._metadata(self._close_only[symbol]), is_active=False)
        raise ValueError(f"Unknown native contract {symbol}")

    def _units(self, symbol: str) -> tuple[float, Decimal]:
        """Return raw price divisor and base coins per raw quantity unit."""
        if (
            self.venue in ("gate", "okx")
            and symbol not in self._contracts
            and symbol not in self._close_only
        ):
            self.fetch_contracts()
            if symbol not in self._contracts and symbol not in self._close_only:
                raise ValueError(f"Missing contract multiplier for {symbol}")
        if symbol in self._contracts or symbol in self._close_only:
            meta = self.contract_by_native_id(symbol)
            return meta.price_divisor, meta.base_unit
        _, divisor = _native_base(self.venue, symbol)
        return divisor, _decimal(divisor)

    def _symbols(self, symbols: Iterable[str]) -> list[str]:
        return list(dict.fromkeys(_symbol(self.venue, s) for s in symbols if s.strip()))

    def _quotes(self, wanted: set[str]) -> Iterable[ExecutionQuote]:
        raise NotImplementedError

    def fetch_execution_quotes(
        self, symbols: Iterable[str]
    ) -> dict[str, ExecutionQuote]:
        wanted = set(self._symbols(symbols))
        result: dict[str, ExecutionQuote] = {}
        if not wanted:
            return result
        for quote in self._quotes(wanted):
            divisor, scale = self._units(quote.symbol)
            if divisor != 1 or scale != 1:
                quote = _quote(
                    quote.symbol,
                    _unit_price(quote.last_price, divisor),
                    _unit_price(quote.mark_price, divisor),
                    _unit_price(quote.bid_price, divisor),
                    _unit_price(quote.ask_price, divisor),
                    _decimal(quote.bid_size) * _decimal(scale),
                    _decimal(quote.ask_size) * _decimal(scale),
                    quote.observed_at,
                    quote.received_at,
                )
            result[quote.symbol] = quote
        return result

    def _depth(self, symbol: str, limit: int) -> OrderBookSnapshot | None:
        raise NotImplementedError

    def fetch_order_books(
        self, symbols: Iterable[str], limit: int = 50
    ) -> dict[str, OrderBookSnapshot]:
        maximum = _DEPTH_LIMITS[self.venue]
        if type(limit) is not int or not 1 <= limit <= maximum:
            raise ValueError(
                f"{self.venue} depth limit must be between 1 and {maximum}"
            )
        result: dict[str, OrderBookSnapshot] = {}
        for symbol in self._symbols(symbols):
            divisor, scale = self._units(symbol)
            book = self._depth(symbol, limit)
            if book is None:
                continue

            def convert(
                levels: tuple[OrderBookLevel, ...],
            ) -> tuple[OrderBookLevel, ...]:
                return tuple(
                    OrderBookLevel(
                        _unit_price(x.price, divisor),
                        _positive(_decimal(x.size) * _decimal(scale), "base quantity"),
                    )
                    for x in levels[:limit]
                )

            result[symbol] = replace(
                book, bids=convert(book.bids), asks=convert(book.asks)
            )
        return result

    def _history(
        self, symbol: str, start: int, end: int, interval: str, candle_type: str | None
    ) -> Iterator[list[Any]]:
        """Yield raw candle rows, or [settlement_ms, rate] when candle_type is None."""
        raise NotImplementedError

    def _candles(
        self, symbol: str, start: _Date, end: _Date, interval: str, candle_type: str
    ) -> pd.DataFrame:
        return candle_frame(
            list(self._history(symbol, _ms(start), _ms(end), interval, candle_type))
        )

    def fetch_history_candles(
        self,
        symbol: str,
        start: _Date,
        end: _Date,
        *,
        interval: str = "1H",
        candle_type: str = "market",
    ) -> pd.DataFrame:
        symbol = _symbol(self.venue, symbol)
        if interval not in _INTERVALS and interval.endswith(("h", "d", "w")):
            interval = interval.upper()
        if interval not in _CANDLE_INTERVALS[self.venue] or candle_type not in {
            "market",
            "index",
            "mark",
        }:
            raise ValueError(
                f"Unsupported {self.venue} {candle_type} candle interval or type: {interval}"
            )
        if _utc(end) <= _utc(start):
            return candle_frame([])
        divisor, scale = self._units(symbol)
        frame = self._candles(symbol, start, end, interval, candle_type)
        if not frame.empty:
            if divisor != 1:
                for key in ("open", "high", "low", "close"):
                    frame[key] = frame[key].map(
                        lambda value: _unit_price(value, divisor)
                    )
            if scale != 1:
                frame["volume"] = frame["volume"] * float(scale)
                if not np.isfinite(frame["volume"].to_numpy(dtype=float)).all():
                    raise ValueError(f"Non-finite base volume for {symbol}")
        return _slice(frame, "open_time", start, end)

    def fetch_funding_history(
        self, symbol: str, start: _Date, end: _Date
    ) -> pd.DataFrame:
        symbol = _symbol(self.venue, symbol)
        if _utc(end) <= _utc(start):
            return funding_frame([])
        rows = self._history(symbol, _ms(start), _ms(end), "", None)
        frame = funding_frame(
            [
                {"symbol": symbol, "fundingTime": stamp, "fundingRate": rate}
                for stamp, rate in rows
            ]
        )
        return _slice(frame, "funding_time", start, end)

    def fetch_current_funding(self, symbol: str) -> _Row:
        raise NotImplementedError


def _slice(frame: pd.DataFrame, key: str, start: _Date, end: _Date) -> pd.DataFrame:
    if frame.empty:
        return frame
    return frame.loc[
        (frame[key] >= _utc(start)) & (frame[key] < _utc(end))
    ].reset_index(drop=True)


def _pages(
    start: int,
    end: int,
    limit: int,
    fetch: Callable[[int, int], list[list[Any]]],
    *,
    reverse: bool,
) -> Iterator[list[Any]]:
    while start < end:
        rows = fetch(start, end)
        yield from rows
        if len(rows) < limit:
            break
        stamps = [int(row[0]) for row in rows]
        if reverse:
            if min(stamps) >= end:
                raise ValueError("History cursor did not move backwards")
            end = min(stamps)
        else:
            if max(stamps) < start:
                raise ValueError("History cursor did not move forwards")
            start = max(stamps) + 1


class BitgetVenuePublicClient(_Client):
    venue = "bitget"

    def __init__(self, *, rate_limit_seconds: float = 0.05, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        # These readers use only Session.get. Keep every call behind the same
        # route/redirect policy, with a single retry loop for history requests.
        self._session = cast(requests.Session, self._http)
        self._client = BitgetClient(
            session=self._session,
            timeout_seconds=self._timeout,
            max_retries=1,
            rate_limit_seconds=rate_limit_seconds,
        )

    def _instruments(self) -> Iterator[tuple[str, _Row]]:
        for r in self._client.fetch_contracts():
            if r.get("quoteCoin") != "USDT" or r.get("symbolType") != "perpetual":
                continue
            yield r["symbol"], r

    def _metadata(self, r: _Row) -> VenueContractMeta:
        tick = r.get("tick_size", r.get("tickSize", 0))
        if "priceEndStep" in r or "pricePlace" in r:
            tick = _decimal(r.get("priceEndStep", 1)).scaleb(-int(r.get("pricePlace", 0)))
        return _contract(
            self.venue,
            r,
            r["symbol"],
            active=bitget_active(r),
            step=r.get("sizeMultiplier", r.get("qty_step", 0)),
            tick=tick,
            minimum=r.get("minTradeNum", r.get("min_qty", 0)),
            notional=r.get("minTradeUSDT"),
            hours=r.get("fundInterval", 8),
        )

    def fetch_history_candles(
        self,
        symbol: str,
        start: _Date,
        end: _Date,
        *legacy_end: _Date,
        interval: str = "1H",
        candle_type: str = "market",
    ) -> pd.DataFrame:
        """Also accept Bitget's original (symbol, candle_type, start, end) call."""
        if legacy_end:
            if len(legacy_end) != 1 or candle_type != "market":
                raise TypeError("Expected symbol, candle_type, start, end")
            candle_type, start, end = str(start), end, legacy_end[0]
        return super().fetch_history_candles(
            symbol, start, end, interval=interval, candle_type=candle_type
        )

    def _candles(
        self, symbol: str, start: _Date, end: _Date, interval: str, candle_type: str
    ) -> pd.DataFrame:
        return self._client.fetch_history_candles(
            symbol, candle_type, start, end, interval=interval
        )

    def fetch_funding_history(
        self,
        symbol: str,
        start: _Date | None = None,
        end: _Date | None = None,
        *,
        page_size: int = 100,
        max_pages: int | None = None,
        stop_before_timestamp: _Date | None = None,
    ) -> pd.DataFrame:
        symbol = _symbol(self.venue, symbol)
        if (start is None) != (end is None):
            raise ValueError("Pass both start and end for a funding range")
        if start is not None and end is not None and _utc(end) <= _utc(start):
            return funding_frame([])
        frame = self._client.fetch_funding_history(
            symbol,
            page_size=page_size,
            max_pages=max_pages,
            stop_before_timestamp=start if start is not None else stop_before_timestamp,
        )
        if start is None or end is None:
            return frame
        return _slice(frame, "funding_time", start, end)

    def fetch_current_funding(self, symbol: str) -> _Row:
        return self._client.fetch_current_funding(_symbol(self.venue, symbol))

    def _quotes(self, wanted: set[str]) -> Iterable[ExecutionQuote]:
        return bitget_quotes(
            self._session, wanted, timeout_seconds=self._timeout
        ).values()

    def _depth(self, symbol: str, limit: int) -> OrderBookSnapshot | None:
        return bitget_books(
            self._session, [symbol], limit=limit, timeout_seconds=self._timeout
        ).get(symbol)


class BinanceFuturesPublicClient(_Client):
    venue = "binance"

    def _instruments(self) -> Iterator[tuple[str, _Row]]:
        info = self._get("/fapi/v1/exchangeInfo")
        self._funding_intervals = _index(self._get("/fapi/v1/fundingInfo"), "symbol")
        for r in _rows(info["symbols"]):
            if (
                r.get("contractType") != "PERPETUAL"
                or r.get("quoteAsset") != "USDT"
                or r.get("marginAsset", "USDT") != "USDT"
            ):
                continue
            yield r["symbol"], r

    def _metadata(self, r: _Row) -> VenueContractMeta:
        symbol = r["symbol"]
        filters = _index(r.get("filters", []), "filterType")
        lot = filters.get("LOT_SIZE", {})
        minimum = filters.get("MIN_NOTIONAL", filters.get("NOTIONAL", {}))
        return _contract(
            self.venue,
            r,
            symbol,
            active=r.get("status") == "TRADING",
            step=lot.get("stepSize", 0),
            minimum=lot.get("minQty", 0),
            tick=filters.get("PRICE_FILTER", {}).get("tickSize", 0),
            notional=minimum.get("notional", minimum.get("minNotional")),
            hours=self._funding_intervals.get(symbol, {}).get(
                "fundingIntervalHours", 8
            ),
        )

    def _history(
        self, symbol: str, start: int, end: int, interval: str, candle_type: str | None
    ) -> Iterator[list[Any]]:
        limit = 1000

        def page(lo: int, hi: int) -> list[list[Any]]:
            params: _Row = dict(startTime=lo, endTime=hi - 1, limit=limit)
            if candle_type is None:
                records = _rows(
                    self._get("/fapi/v1/fundingRate", symbol=symbol, **params)
                )
                for row in records:
                    _check_symbol(row, symbol)
                return [[r["fundingTime"], r["fundingRate"]] for r in records]
            endpoint = {
                "market": "klines",
                "mark": "markPriceKlines",
                "index": "indexPriceKlines",
            }[candle_type]
            params["pair" if candle_type == "index" else "symbol"] = symbol
            params["interval"] = _CANDLE_INTERVALS[self.venue][interval]
            data = self._get(f"/fapi/v1/{endpoint}", **params)
            return [
                r[:6] + [r[7]] if candle_type == "market" else r[:5] + [0, 0]
                for r in data
            ]

        yield from _pages(start, end, limit, page, reverse=False)

    def fetch_current_funding(self, symbol: str) -> _Row:
        symbol = _symbol(self.venue, symbol)
        return _current(
            symbol, self._get("/fapi/v1/premiumIndex", symbol=symbol), "lastFundingRate"
        )

    def _quotes(self, wanted: set[str]) -> Iterator[ExecutionQuote]:
        books = _index(self._get("/fapi/v1/ticker/bookTicker"), "symbol", wanted)
        lasts = _index(self._get("/fapi/v2/ticker/price"), "symbol", wanted)
        marks = _index(self._get("/fapi/v1/premiumIndex"), "symbol", wanted)
        now = pd.Timestamp.now(tz="UTC")
        for symbol in books.keys() & lasts.keys() & marks.keys():
            book, last, mark = books[symbol], lasts[symbol], marks[symbol]
            observed = min(_stamp(r["time"]) for r in (book, last, mark))
            yield _quote(
                symbol,
                last["price"],
                mark["markPrice"],
                book["bidPrice"],
                book["askPrice"],
                book["bidQty"],
                book["askQty"],
                observed,
                now,
            )

    def _depth(self, symbol: str, limit: int) -> OrderBookSnapshot | None:
        depth = next((n for n in (5, 10, 20, 50, 100, 500, 1000) if n >= limit), None)
        if depth is None:
            raise ValueError("Binance supports up to 1000 levels")
        r = self._get("/fapi/v1/depth", symbol=symbol, limit=depth)
        _check_symbol(r, symbol)
        return _book(
            symbol, r["bids"], r["asks"], _stamp(r.get("T", r.get("E"))), _stamp(r["E"])
        )


def _gate_timestamp(value: Any) -> pd.Timestamp:
    epoch = _positive(value, "Gate timestamp")
    return _stamp(epoch * 1000 if epoch < 100_000_000_000 else epoch)


class GateFuturesPublicClient(_Client):
    venue = "gate"

    def _instruments(self) -> Iterator[tuple[str, _Row]]:
        for r in _rows(self._get(f"{_GATE}/contracts")):
            if r.get("type", "direct") != "direct" or not r["name"].endswith("_USDT"):
                continue
            yield r["name"], r

    def _metadata(self, r: _Row) -> VenueContractMeta:
        return _contract(
            self.venue,
            r,
            r["name"],
            active=r.get("status", "trading") == "trading"
            and not r.get("in_delisting", False),
            step=_gate_step(r),
            minimum=r.get("order_size_min", 1),
            tick=r.get("order_price_round", 0),
            notional=r.get("order_value_min"),
            hours=_number(r.get("funding_interval", 28800)) / 3600,
            multiplier=_positive(r.get("quanto_multiplier"), "quanto_multiplier"),
        )

    def _history(
        self, symbol: str, start: int, end: int, interval: str, candle_type: str | None
    ) -> Iterator[list[Any]]:
        # Gate expects inclusive seconds. Candlesticks disallow limit with from/to.
        if candle_type is None:
            endpoint = "funding_rate"
            params: _Row = {"contract": symbol, "limit": 100}
            window = 100 * _HOUR
        else:
            endpoint = "candlesticks"
            prefix = "" if candle_type == "market" else f"{candle_type}_"
            params = {
                "contract": prefix + symbol,
                "interval": _CANDLE_INTERVALS[self.venue][interval],
            }
            window = 1000 * _INTERVALS[interval] * 60_000
        while start < end:
            hi = min(start + window, end)
            params.update({"from": start // 1000, "to": (hi - 1) // 1000})
            for r in _rows(self._get(f"{_GATE}/{endpoint}", **params)):
                stamp = int(r["t"]) * 1000
                if candle_type is None:
                    yield [stamp, r["r"]]
                else:
                    volumes = [r["v"], r["sum"]] if candle_type == "market" else [0, 0]
                    yield [stamp, r["o"], r["h"], r["l"], r["c"], *volumes]
            start = hi

    def fetch_current_funding(self, symbol: str) -> _Row:
        symbol = _symbol(self.venue, symbol)
        row = self._get(f"{_GATE}/contracts/{symbol}")
        _check_symbol(row, symbol, "name")
        if "funding_next_apply" in row:
            row["nextFundingTime"] = int(row["funding_next_apply"]) * 1000
        return _current(symbol, row, "funding_rate")

    def _quotes(self, wanted: set[str]) -> Iterator[ExecutionQuote]:
        # Gate's futures tickers lack sizes. Read prices and both sizes from
        # one depth snapshot, then convert raw contracts only once.
        tickers = _index(self._get(f"{_GATE}/tickers"), "contract", wanted)
        received = pd.Timestamp.now(tz="UTC")
        for symbol, ticker in tickers.items():
            timestamp = ticker.get(
                "update", ticker.get("time", ticker.get("timestamp"))
            )
            observed = _gate_timestamp(timestamp) if timestamp is not None else received
            book = self._depth(symbol, 1)
            if book is not None:
                bid, ask = book.bids[0], book.asks[0]
                quote = _quote(
                    symbol,
                    ticker["last"],
                    ticker["mark_price"],
                    bid.price,
                    ask.price,
                    bid.size,
                    ask.size,
                    observed,
                    received,
                )
                yield merge_execution_quote(quote, book)

    def _depth(self, symbol: str, limit: int) -> OrderBookSnapshot | None:
        r = self._get(f"{_GATE}/order_book", contract=symbol, limit=limit)
        _check_symbol(r, symbol, "contract")

        return _book(
            symbol,
            r["bids"],
            r["asks"],
            _gate_timestamp(r["update"]),
            _gate_timestamp(r["current"]),
        )


class BybitLinearPublicClient(_Client):
    venue = "bybit"

    def _market(self, endpoint: str, **params: Any) -> _Row:
        data = self._get(f"{_BYBIT}/{endpoint}", category="linear", **params)
        if not isinstance(data, dict) or str(data.get("retCode")) != "0":
            raise ValueError(f"Bybit {endpoint} request failed")
        return data

    def _instruments(self) -> Iterator[tuple[str, _Row]]:
        seen: set[str] = set()
        params: _Row = {"limit": 1000}
        while True:
            data = self._market("instruments-info", **params)["result"]
            for r in _rows(data["list"]):
                if (
                    r.get("contractType") != "LinearPerpetual"
                    or r.get("quoteCoin") != "USDT"
                    or r.get("settleCoin", "USDT") != "USDT"
                ):
                    continue
                yield r["symbol"], r
            cursor = data.get("nextPageCursor")
            if not cursor:
                break
            if cursor in seen:
                raise ValueError("Repeated Bybit instruments cursor")
            seen.add(cursor)
            params["cursor"] = cursor

    def _metadata(self, r: _Row) -> VenueContractMeta:
        lot = r.get("lotSizeFilter", {})
        return _contract(
            self.venue,
            r,
            r["symbol"],
            active=r.get("status") == "Trading",
            step=lot.get("qtyStep", 0),
            minimum=lot.get("minOrderQty", 0),
            tick=r.get("priceFilter", {}).get("tickSize", 0),
            notional=lot.get("minNotionalValue"),
            hours=_number(r.get("fundingInterval", 480)) / 60,
        )

    def _history(
        self, symbol: str, start: int, end: int, interval: str, candle_type: str | None
    ) -> Iterator[list[Any]]:
        limit = 200 if candle_type is None else 1000

        def page(lo: int, hi: int) -> list[list[Any]]:
            if candle_type is None:
                result = self._market(
                    "funding/history",
                    symbol=symbol,
                    startTime=lo,
                    endTime=hi - 1,
                    limit=limit,
                )["result"]
                records = _rows(result["list"])
                for row in records:
                    _check_symbol(row, symbol)
                return [[r["fundingRateTimestamp"], r["fundingRate"]] for r in records]
            endpoint = {
                "market": "kline",
                "mark": "mark-price-kline",
                "index": "index-price-kline",
            }[candle_type]
            unit = _CANDLE_INTERVALS[self.venue][interval]
            result = self._market(
                endpoint,
                symbol=symbol,
                start=lo,
                end=hi - 1,
                interval=unit,
                limit=limit,
            )["result"]
            _check_symbol(result, symbol)
            return [
                r[:7] if candle_type == "market" else r[:5] + [0, 0]
                for r in result["list"]
            ]

        yield from _pages(start, end, limit, page, reverse=True)

    def fetch_current_funding(self, symbol: str) -> _Row:
        symbol = _symbol(self.venue, symbol)
        data = self._market("tickers", symbol=symbol)
        (ticker,) = _rows(data["result"]["list"])
        return _current(symbol, ticker)

    def _quotes(self, wanted: set[str]) -> Iterator[ExecutionQuote]:
        data = self._market("tickers")
        now = _stamp(data["time"])
        for symbol, r in _index(data["result"]["list"], "symbol", wanted).items():
            yield _quote(
                symbol,
                r["lastPrice"],
                r["markPrice"],
                r["bid1Price"],
                r["ask1Price"],
                r["bid1Size"],
                r["ask1Size"],
                now,
                now,
            )

    def _depth(self, symbol: str, limit: int) -> OrderBookSnapshot | None:
        data = self._market("orderbook", symbol=symbol, limit=limit)
        r = data["result"]
        _check_symbol(r, symbol, "s")
        return _book(symbol, r["b"], r["a"], _stamp(r["ts"]), _stamp(data["time"]))


class OKXSwapPublicClient(_Client):
    venue = "okx"

    def _data(self, endpoint: str, **params: Any) -> list[Any]:
        payload = self._get(f"{_OKX}/{endpoint}", **params)
        if not isinstance(payload, dict) or str(payload.get("code")) != "0":
            raise ValueError(f"OKX {endpoint} request failed")
        rows = payload.get("data")
        if not isinstance(rows, list):
            raise ValueError(f"Malformed OKX {endpoint} response")
        return rows

    def _instruments(self) -> Iterator[tuple[str, _Row]]:
        for r in _rows(self._data("public/instruments", instType="SWAP")):
            if (
                r.get("instType", "SWAP") != "SWAP"
                or not r["instId"].endswith("-USDT-SWAP")
                or r.get("settleCcy", "USDT") != "USDT"
                or r.get("ctType", "linear") != "linear"
            ):
                continue
            yield r["instId"], r

    def _metadata(self, r: _Row) -> VenueContractMeta:
        if "ctMult" not in r or "ctVal" not in r:
            raise ValueError("missing OKX ctVal or ctMult")
        multiplier = _number(_multiplier(self.venue, r))
        return _contract(
            self.venue,
            r,
            r["instId"],
            active=r.get("state") == "live",
            multiplier=multiplier,
            step=r.get("lotSz", 0),
            minimum=r.get("minSz", 0),
            tick=r.get("tickSz", 0),
            hours=None,
            funding_loader=self.fetch_current_funding,
        )

    def _history(
        self, symbol: str, start: int, end: int, interval: str, candle_type: str | None
    ) -> Iterator[list[Any]]:
        limit = 100

        def page(lo: int, hi: int) -> list[list[Any]]:
            if candle_type is None:
                data = self._data(
                    "public/funding-rate-history", instId=symbol, after=hi, limit=limit
                )
                for row in _rows(data):
                    _check_symbol(row, symbol, "instId")
                return [
                    [
                        r["fundingTime"],
                        r["fundingRate"]
                        if r.get("realizedRate") in (None, "")
                        else r["realizedRate"],
                    ]
                    for r in data
                ]
            endpoint = {
                "market": "history-candles",
                "mark": "history-mark-price-candles",
                "index": "history-index-candles",
            }[candle_type]
            inst = symbol.removesuffix("-SWAP") if candle_type == "index" else symbol
            bar = _CANDLE_INTERVALS[self.venue][interval]
            data = self._data(
                f"market/{endpoint}", instId=inst, bar=bar, after=hi, limit=limit
            )
            # Swap vol is contracts. volCcy is already base, volCcyQuote is USDT.
            return [
                r[:6] + [r[7]] if candle_type == "market" else r[:5] + [0, 0]
                for r in data
            ]

        yield from _pages(start, end, limit, page, reverse=True)

    def fetch_current_funding(self, symbol: str) -> _Row:
        symbol = _symbol(self.venue, symbol)
        (row,) = _rows(self._data("public/funding-rate", instId=symbol))
        _check_symbol(row, symbol, "instId")
        current = _current(symbol, row)
        interval = None
        if row.get("nextFundingTime") and row.get("fundingTime"):
            interval = (int(row["nextFundingTime"]) - int(row["fundingTime"])) / _HOUR
            if not 0 < interval <= 24:
                raise ValueError("invalid OKX funding interval")
        current["fundingIntervalHours"] = interval
        return current

    def _quotes(self, wanted: set[str]) -> Iterator[ExecutionQuote]:
        tickers = _index(
            self._data("market/tickers", instType="SWAP"), "instId", wanted
        )
        marks = _index(
            self._data("public/mark-price", instType="SWAP"), "instId", wanted
        )
        now = pd.Timestamp.now(tz="UTC")
        for symbol in tickers.keys() & marks.keys():
            r, mark = tickers[symbol], marks[symbol]
            observed = min(_stamp(r["ts"]), _stamp(mark["ts"]))
            yield _quote(
                symbol,
                r["last"],
                mark["markPx"],
                r["bidPx"],
                r["askPx"],
                r["bidSz"],
                r["askSz"],
                observed,
                now,
            )

    def _depth(self, symbol: str, limit: int) -> OrderBookSnapshot | None:
        (row,) = _rows(self._data("market/books", instId=symbol, sz=limit))
        _check_symbol(row, symbol, "instId")
        return _book(
            symbol,
            row["bids"],
            row["asks"],
            _stamp(row["ts"]),
            pd.Timestamp.now(tz="UTC"),
        )


_CLIENTS: dict[str, type[_Client]] = {
    "bitget": BitgetVenuePublicClient,
    "binance": BinanceFuturesPublicClient,
    "gate": GateFuturesPublicClient,
    "bybit": BybitLinearPublicClient,
    "okx": OKXSwapPublicClient,
}


def create_venue_public_client(venue: str, **kwargs: Any) -> VenuePublicClient:
    """Create an unauthenticated, public-market-only client without any I/O."""
    return _CLIENTS[_venue(venue)](**kwargs)
