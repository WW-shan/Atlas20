"""Offline checks for USDT perpetual metadata, history, unit quotes and depth on five venues."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
import json
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pandas as pd
import pytest
import requests

from atlas20.derivatives import venues_public as venues
from atlas20.derivatives.bitget import candle_frame, funding_frame
from atlas20.derivatives.mapping import LiveSymbolMap, build_symbol_map
from atlas20.derivatives.orderbook import (
    OrderBookError,
    OrderBookSnapshot,
    walk_order_book,
)
from atlas20.derivatives.quotes import ExecutionQuote, QuoteError


T = 1_735_689_600_000
HOUR = 3_600_000
START = pd.Timestamp("2025-01-01", tz="UTC")
END = START + pd.Timedelta(hours=1)
GATE = "/api/v4/futures/usdt"
OKX = "/api/v5"
HOSTS = {
    "bitget": "api.bitget.com",
    "binance": "fapi.binance.com",
    "gate": "api.gateio.ws",
    "bybit": "api.bybit.com",
    "okx": "www.okx.com",
}
SYMBOLS = {
    "bitget": "BTCUSDT",
    "binance": "1000SHIBUSDT",
    "gate": "BTC_USDT",
    "bybit": "SHIB1000USDT",
    "okx": "BTC-USDT-SWAP",
}


class PublicHTTP:
    """Intercept prepared requests before any socket I/O, including Bitget's own calls."""

    def __init__(self) -> None:
        self.routes: dict[str, Any] = {}
        self.statuses: list[int] = []
        self.calls: list[tuple[str, dict[str, str]]] = []
        self.host = ""

    def send(
        self, request: requests.PreparedRequest, **kwargs: Any
    ) -> requests.Response:
        url = urlsplit(str(request.url))
        assert (
            request.method == "GET"
            and url.scheme == "https"
            and url.netloc == self.host
        )
        assert not kwargs["allow_redirects"]
        assert "Authorization" not in request.headers
        if url.path.startswith(GATE):
            assert request.headers.get("X-Gate-Size-Decimal") == "1"
        params = {k: v[0] for k, v in parse_qs(url.query).items()}
        self.calls.append((url.path, params))
        body = self.routes[url.path]
        response = requests.Response()
        response.status_code = self.statuses.pop(0) if self.statuses else 200
        response._content = json.dumps(
            body(params) if callable(body) else body
        ).encode()
        return response

    def client(self, venue: str, **kwargs: Any) -> venues.VenuePublicClient:
        self.host = HOSTS[venue]
        return venues.create_venue_public_client(venue, **kwargs)


@pytest.fixture
def http(monkeypatch: pytest.MonkeyPatch) -> PublicHTTP:
    mock = PublicHTTP()
    monkeypatch.setattr(requests.Session, "send", mock.send)
    return mock


def _bitget(data: Any) -> dict[str, Any]:
    return {"code": "00000", "data": data, "requestTime": T + 100}


def _bybit(data: Any) -> dict[str, Any]:
    return {"retCode": 0, "result": data, "time": T + 100}


def _okx(*rows: Any) -> dict[str, Any]:
    return {"code": "0", "data": list(rows)}


def _contracts(http: PublicHTTP, venue: str) -> dict[str, Any]:
    symbol = SYMBOLS[venue]
    row: dict[str, Any]
    if venue == "bitget":
        row = dict(
            symbol=symbol,
            baseCoin="BTC",
            quoteCoin="USDT",
            symbolType="perpetual",
            symbolStatus="normal",
            pricePlace="2",
            priceEndStep="5",
            sizeMultiplier="0.01",
            minTradeNum="0.02",
            minTradeUSDT="5",
            fundInterval="4",
        )
        http.routes["/api/v2/mix/market/contracts"] = _bitget(
            [row, dict(row, isRwa="YES")]
        )
    elif venue == "binance":
        row = dict(
            symbol=symbol,
            baseAsset="1000SHIB",
            quoteAsset="USDT",
            status="TRADING",
            contractType="PERPETUAL",
            filters=[
                dict(filterType="PRICE_FILTER", tickSize="0.05"),
                dict(filterType="LOT_SIZE", stepSize="0.01", minQty="0.02"),
                dict(filterType="MIN_NOTIONAL", notional="5"),
            ],
        )
        http.routes["/fapi/v1/exchangeInfo"] = {
            "symbols": [row, dict(row, contractType="CURRENT_QUARTER")]
        }
        http.routes["/fapi/v1/fundingInfo"] = [
            {"symbol": symbol, "fundingIntervalHours": 4}
        ]
    elif venue == "gate":
        row = dict(
            name=symbol,
            type="direct",
            quanto_multiplier="0.01",
            order_size_min=2,
            order_price_round="0.05",
            funding_interval=14400,
            in_delisting=False,
        )
        http.routes[f"{GATE}/contracts"] = [row]
    elif venue == "bybit":
        row = dict(
            symbol=symbol,
            baseCoin="SHIB1000",
            quoteCoin="USDT",
            settleCoin="USDT",
            contractType="LinearPerpetual",
            status="Trading",
            fundingInterval="240",
            priceFilter={"tickSize": "0.05"},
            lotSizeFilter={
                "qtyStep": "0.01",
                "minOrderQty": "0.02",
                "minNotionalValue": "5",
            },
        )
        http.routes["/v5/market/instruments-info"] = _bybit(
            {"list": [row, dict(row, settleCoin="USDC")]}
        )
    else:
        row = dict(
            instId=symbol,
            instCategory="1",
            instType="SWAP",
            state="live",
            ctType="linear",
            settleCcy="USDT",
            ctVal="0.1",
            ctMult="2",
            ctValCcy="BTC",
            lotSz="0.01",
            tickSz="0.05",
            minSz="0.02",
        )
        http.routes[f"{OKX}/public/instruments"] = _okx(
            row, dict(row, ctType="inverse")
        )
        http.routes.setdefault(
            f"{OKX}/public/funding-rate",
            lambda q: _okx(
                dict(
                    instId=q["instId"],
                    fundingRate="0.0001",
                    fundingTime=T,
                    nextFundingTime=T + 4 * HOUR,
                )
            ),
        )
    return row


@pytest.mark.parametrize(
    "venue,divisor,multiplier",
    [
        ("bitget", 1, 1),
        ("binance", 1000, 1),
        ("gate", 1, 0.01),
        ("bybit", 1000, 1),
        ("okx", 1, 0.2),
    ],
)
def test_contract_units(
    http: PublicHTTP, venue: str, divisor: int, multiplier: float
) -> None:
    row = _contracts(http, venue)
    (meta,) = http.client(venue).fetch_contracts()
    assert isinstance(meta, venues.VenueContractMeta)
    assert meta.venue == venue and meta.symbol == SYMBOLS[venue] and meta.raw == row
    assert meta.is_active and meta.quote_asset == "USDT"
    assert meta.base_asset == ("SHIB" if divisor == 1000 else "BTC")
    assert meta.price_divisor == divisor and meta.contract_multiplier == multiplier
    assert meta.funding_interval_hours == (None if venue == "okx" else 4)
    assert meta.tick_size == 0.05 and meta.qty_step == (1 if venue == "gate" else 0.01)
    assert meta.min_qty == (2 if venue == "gate" else 0.02)
    assert meta.min_notional == (0 if venue in {"gate", "okx"} else 5)
    price = meta.unit_price_from_raw(12.34)
    quantity = meta.base_qty_from_contracts(7)
    assert price == 12.34 / divisor and quantity == pytest.approx(
        7 * divisor * multiplier
    )
    expected = float(Decimal("86.38") * Decimal(str(multiplier)))
    assert meta.notional_usd(12.34, 7) == expected
    assert price * quantity == pytest.approx(expected)
    assert meta.contracts_from_base_qty(quantity) == pytest.approx(7)
    assert meta.raw_price_from_unit(price) == pytest.approx(12.34)


@pytest.mark.parametrize(
    "venue,field", [("gate", "quanto_multiplier"), ("okx", "ctVal"), ("okx", "ctMult")]
)
@pytest.mark.parametrize("bad", [None, "", "0", "-1", "nan", "inf"])
def test_required_multipliers(
    http: PublicHTTP, venue: str, field: str, bad: Any
) -> None:
    row = _contracts(http, venue)
    if bad is None:
        del row[field]
    else:
        row[field] = bad
    with pytest.raises(ValueError):
        http.client(venue).fetch_contracts()


@pytest.mark.parametrize(
    "field,bad",
    [
        ("price_divisor", 0),
        ("contract_multiplier", -1),
        ("funding_interval_hours", 24.1),
        ("funding_interval_hours", 0),
        ("funding_interval_hours", float("nan")),
        ("min_notional", float("inf")),
        ("tick_size", float("nan")),
        ("min_qty", -1),
        ("qty_step", -1),
    ],
)
def test_invalid_units(http: PublicHTTP, field: str, bad: float) -> None:
    _contracts(http, "gate")
    (meta,) = http.client("gate").fetch_contracts()
    with pytest.raises(ValueError):
        invalid: dict[str, Any] = {field: bad}
        replace(meta, **invalid)
    with pytest.raises(ValueError):
        meta.notional_usd(1, float("nan"))
    with pytest.raises(ValueError):
        meta.raw_price_from_unit(float("inf"))


def _history(http: PublicHTTP, venue: str) -> None:
    symbol = SYMBOLS[venue]
    candle = [T, "10", "12", "9", "11", "3"]
    funding = dict(symbol=symbol, fundingTime=T, fundingRate="-0.0002")
    if venue == "bitget":
        http.routes["/api/v3/market/history-candles"] = _bitget([candle + ["32"]])
        http.routes["/api/v2/mix/market/history-fund-rate"] = _bitget([funding])
        http.routes["/api/v3/market/current-fund-rate"] = _bitget([funding])
    elif venue == "binance":
        http.routes["/fapi/v1/klines"] = [candle + [T + HOUR - 1, "32", 77]]
        http.routes["/fapi/v1/fundingRate"] = [funding]
        http.routes["/fapi/v1/premiumIndex"] = dict(
            symbol=symbol,
            lastFundingRate="-0.0002",
            markPrice="10",
            nextFundingTime=T + HOUR,
            time=T,
        )
    elif venue == "gate":
        http.routes[f"{GATE}/candlesticks"] = [
            dict(t=T // 1000, o="10", h="12", l="9", c="11", v=300, sum="32")
        ]
        http.routes[f"{GATE}/funding_rate"] = [dict(t=T // 1000, r="-0.0002")]
        http.routes[f"{GATE}/contracts/{symbol}"] = dict(
            name=symbol, funding_rate="-0.0002", funding_next_apply=T // 1000 + 3600
        )
    elif venue == "bybit":
        http.routes["/v5/market/kline"] = _bybit(
            dict(symbol=symbol, list=[candle + ["32"]])
        )
        http.routes["/v5/market/funding/history"] = _bybit(
            {
                "list": [
                    dict(
                        symbol=symbol,
                        fundingRateTimestamp=str(T),
                        fundingRate="-0.0002",
                    )
                ]
            }
        )
        http.routes["/v5/market/tickers"] = _bybit(
            {"list": [dict(symbol=symbol, fundingRate="-0.0002")]}
        )
    else:
        http.routes[f"{OKX}/market/history-candles"] = _okx(
            candle[:5] + ["15", "3", "32", "1"]
        )
        http.routes[f"{OKX}/public/funding-rate-history"] = _okx(
            dict(
                instId=symbol,
                fundingTime=str(T),
                fundingRate="0.4",
                realizedRate="-0.0002",
            )
        )
        http.routes[f"{OKX}/public/funding-rate"] = _okx(
            dict(
                instId=symbol,
                fundingRate="-0.0002",
                fundingTime=str(T + HOUR),
                nextFundingTime=str(T + 5 * HOUR),
            )
        )


@pytest.mark.parametrize("venue", HOSTS)
def test_candle_and_funding_frames(http: PublicHTTP, venue: str) -> None:
    _contracts(http, venue)
    _history(http, venue)
    client = http.client(venue)
    symbol = SYMBOLS[venue]
    client.fetch_contracts()
    candles = client.fetch_history_candles(symbol, START, END)
    divisor = 1000 if venue in {"binance", "bybit"} else 1
    expected = candle_frame(
        [[T, 10 / divisor, 12 / divisor, 9 / divisor, 11 / divisor, 3 * divisor, 32]]
    )
    pd.testing.assert_frame_equal(candles, expected, check_dtype=False)
    rates = client.fetch_funding_history(symbol, START, END)
    pd.testing.assert_frame_equal(
        rates,
        funding_frame(
            [
                dict(symbol=symbol, fundingTime=T, fundingRate=-0.0002),
            ]
        ),
    )
    current = client.fetch_current_funding(symbol)
    assert current["symbol"] == symbol and float(current["fundingRate"]) == -0.0002
    assert client.fetch_history_candles(symbol, END, END).empty
    assert client.fetch_funding_history(symbol, END, START).empty


def _market(http: PublicHTTP, venue: str, *, ask: int = 11) -> None:
    symbol = SYMBOLS[venue]
    bids = [["8", "5"], ["9", "3"]]
    asks = [["12", "7"], [str(ask), "4"]]
    if venue == "bitget":
        http.routes["/api/v3/market/orderbook"] = _bitget(
            dict(symbol=symbol, ts=T, b=bids, a=asks)
        )
        http.routes["/api/v3/market/tickers"] = _bitget(
            [
                dict(
                    symbol=symbol,
                    lastPrice="10",
                    markPrice="10.1",
                    bid1Price="9",
                    ask1Price="11",
                    bid1Size="3",
                    ask1Size="4",
                    ts=T,
                )
            ]
        )
    elif venue == "binance":
        http.routes["/fapi/v1/depth"] = dict(
            lastUpdateId=52, T=T, E=T + 100, bids=bids, asks=asks
        )
        http.routes["/fapi/v1/ticker/bookTicker"] = [
            dict(
                symbol=symbol,
                bidPrice="9",
                askPrice="11",
                bidQty="3",
                askQty="4",
                time=T,
            )
        ]
        http.routes["/fapi/v2/ticker/price"] = [dict(symbol=symbol, price="10", time=T)]
        http.routes["/fapi/v1/premiumIndex"] = [
            dict(symbol=symbol, markPrice="10.1", time=T)
        ]
    elif venue == "gate":
        http.routes[f"{GATE}/order_book"] = dict(
            current=T + 100,
            update=T,
            bids=[dict(p=p, s=int(s)) for p, s in bids],
            asks=[dict(p=p, s=int(s)) for p, s in asks],
        )
        http.routes[f"{GATE}/tickers"] = [
            dict(
                contract=symbol,
                last="10",
                mark_price="10.1",
                highest_bid="9",
                lowest_ask="11",
            )
        ]
    elif venue == "bybit":
        http.routes["/v5/market/orderbook"] = _bybit(
            dict(s=symbol, ts=T, b=bids, a=asks)
        )
        http.routes["/v5/market/tickers"] = _bybit(
            {
                "list": [
                    dict(
                        symbol=symbol,
                        lastPrice="10",
                        markPrice="10.1",
                        bid1Price="9",
                        ask1Price="11",
                        bid1Size="3",
                        ask1Size="4",
                    )
                ]
            }
        )
    else:
        http.routes[f"{OKX}/market/books"] = _okx(
            dict(
                ts=str(T),
                bids=[x + ["0", "1"] for x in bids],
                asks=[x + ["0", "1"] for x in asks],
            )
        )
        http.routes[f"{OKX}/market/tickers"] = _okx(
            dict(
                instId=symbol,
                ts=T,
                last="10",
                bidPx="9",
                askPx="11",
                bidSz="3",
                askSz="4",
            )
        )
        http.routes[f"{OKX}/public/mark-price"] = _okx(
            dict(instId=symbol, ts=T, markPx="10.1")
        )


@pytest.mark.parametrize(
    "venue,price_scale,size_scale",
    [
        ("bitget", 1, 1),
        ("binance", 0.001, 1000),
        ("gate", 1, 0.01),
        ("bybit", 0.001, 1000),
        ("okx", 1, 0.2),
    ],
)
def test_unit_quotes_and_every_depth_level(
    http: PublicHTTP, venue: str, price_scale: float, size_scale: float
) -> None:
    _contracts(http, venue)
    _market(http, venue)
    client = http.client(venue)
    symbol = SYMBOLS[venue]
    quote = client.fetch_execution_quotes([symbol])[symbol]
    assert isinstance(quote, ExecutionQuote) and quote.symbol == symbol
    assert [
        quote.last_price,
        quote.mark_price,
        quote.bid_price,
        quote.ask_price,
    ] == pytest.approx([x * price_scale for x in (10, 10.1, 9, 11)])
    assert [quote.bid_size, quote.ask_size] == pytest.approx(
        [3 * size_scale, 4 * size_scale]
    )
    assert quote.observed_at == (
        START + pd.Timedelta(milliseconds=100) if venue == "bybit" else START
    )
    book = client.fetch_order_books([symbol])[symbol]
    assert (
        isinstance(book, OrderBookSnapshot)
        and book.symbol == symbol
        and book.observed_at == START
    )
    levels = book.bids + book.asks
    assert [x.price for x in levels] == pytest.approx(
        [x * price_scale for x in (9, 8, 11, 12)]
    )
    assert [x.size for x in levels] == pytest.approx(
        [x * size_scale for x in (3, 5, 4, 7)]
    )
    for side, notional, quantity in [("buy", 128, 11), ("sell", 67, 8)]:
        fill = walk_order_book(book, side, 200 * price_scale * size_scale)
        assert fill.levels_consumed == 2
        assert fill.filled_notional == pytest.approx(
            notional * price_scale * size_scale
        )
        assert fill.filled_quantity == pytest.approx(quantity * size_scale)


@pytest.mark.parametrize("venue", HOSTS)
def test_crossed_depth_is_never_returned(http: PublicHTTP, venue: str) -> None:
    _contracts(http, venue)
    _market(http, venue, ask=8)
    client = http.client(venue)
    assert client.fetch_order_books([SYMBOLS[venue]]) == {}
    with pytest.raises(ValueError):
        client.fetch_order_books([SYMBOLS[venue]], limit=0)


@pytest.mark.parametrize("bad", ["nan", "0", "-1", "inf", None])
def test_malformed_book_fails_closed(http: PublicHTTP, bad: Any) -> None:
    _contracts(http, "gate")
    _market(http, "gate")
    http.routes[f"{GATE}/order_book"]["asks"][1]["s"] = bad
    with pytest.raises(OrderBookError):
        http.client("gate").fetch_order_books(["BTC_USDT"])


# Atlas20's cached CMC Top-50, plus the legacy Polygon and numeric-symbol cases.
COINS = """
bitcoin ethereum binancecoin ripple solana tron hyperliquid zcash monero dogecoin
chainlink cardano stellar near bitcoin-cash litecoin uniswap avalanche-2 sui the-open-network
hedera-hashgraph bittensor shiba-inu quant-network aave pepe ethena aster-2 world-liberty-financial
ondo-finance polkadot internet-computer pump-fun just venice-token pieverse worldcoin-wld
ethereum-classic arbitrum jupiter-exchange-solana polygon-ecosystem-token midnight-3 algorand
injective-protocol lighter layerzero dash filecoin ether-fi aptos matic-network 1inch mog-coin
""".split()
BASES = """
BTC ETH BNB XRP SOL TRX HYPE ZEC XMR DOGE LINK ADA XLM NEAR BCH LTC UNI AVAX SUI TON
HBAR TAO SHIB QNT AAVE PEPE ENA ASTER WLFI ONDO DOT ICP PUMP JST VVV PIEVERSE WLD ETC ARB JUP
POL NIGHT ALGO INJ LIT ZRO DASH FIL ETHFI APT POL 1INCH MOG
""".split()


@pytest.mark.parametrize("venue", HOSTS)
def test_top_50_and_rebrand_mapping(http: PublicHTTP, venue: str) -> None:
    _contracts(http, venue)
    (template,) = http.client(venue).fetch_contracts()
    suffix = {"gate": "_USDT", "okx": "-USDT-SWAP"}.get(venue, "USDT")
    aliases = {"TON": "GRAM"} if venue == "bitget" else {}
    if venue in {"binance", "bybit"}:
        aliases.update(
            SHIB="1000SHIB" if venue == "binance" else "SHIB1000",
            PEPE="1000PEPE",
            MOG="1000000MOG",
        )
    expected = {
        key: aliases.get(base, base) + suffix
        for key, base in zip(COINS, BASES, strict=True)
    }
    contracts = [
        replace(
            template,
            base_asset=base,
            symbol=aliases.get(base, base) + suffix,
            price_divisor=1000000
            if base == "MOG" and base in aliases
            else 1000
            if base in {"PEPE", "SHIB"} and base in aliases
            else 1,
        )
        for base in sorted(set(BASES))
    ]
    contracts.append(
        replace(
            template,
            base_asset="BAD",
            symbol="BAD" + suffix,
            price_divisor=1,
            is_active=False,
        )
    )
    mapping, metas = venues.build_venue_symbol_map(
        venue, contracts, [*reversed(COINS), "bad", "unknown"]
    )
    assert isinstance(mapping, LiveSymbolMap) and mapping == expected
    assert set(metas) == set(expected.values())
    assert mapping.canonical_asset("matic-network") == "polygon-ecosystem-token"
    assert mapping.canonical_index()["1INCH" + suffix] == "1inch"
    rows = [
        {"coin_id": "the-open-network", "symbol": "TON"},
        {"coin_id": "example", "panel_symbol": "btc"},
    ]
    assert venues.build_venue_symbol_map(venue, contracts, rows)[0] == {
        "the-open-network": expected["the-open-network"],
        "example": "BTC" + suffix,
    }


def test_cursor_and_scaled_tickers(http: PublicHTTP) -> None:
    row = _contracts(http, "bybit")

    def page(params: dict[str, str]) -> dict[str, Any]:
        assert params["category"] == "linear"
        if "cursor" not in params:
            return _bybit({"list": [row], "nextPageCursor": "next+1"})
        assert params["cursor"] == "next+1"
        return _bybit(
            {
                "list": [
                    dict(row, symbol=x + "USDT", baseCoin=x)
                    for x in ("1INCH", "1000PEPE", "1000000MOG")
                ]
            }
        )

    http.routes["/v5/market/instruments-info"] = page
    contracts = http.client("bybit").fetch_contracts()
    assert {m.base_asset: m.price_divisor for m in contracts} == {
        "SHIB": 1000,
        "PEPE": 1000,
        "1INCH": 1,
        "MOG": 1000000,
    }
    mapping, _ = venues.build_venue_symbol_map(
        "bybit", contracts, ["1inch", "shiba-inu", "pepe", "mog-coin"]
    )
    assert mapping == {
        "1inch": "1INCHUSDT",
        "shiba-inu": "SHIB1000USDT",
        "pepe": "1000PEPEUSDT",
        "mog-coin": "1000000MOGUSDT",
    }


def test_history_pagination_and_exclusive_end(http: PublicHTTP) -> None:
    _contracts(http, "binance")
    symbol = SYMBOLS["binance"]

    def page(params: dict[str, str]) -> list[dict[str, Any]]:
        start = int(params["startTime"])
        assert int(params["endTime"]) < T + 1002 * HOUR
        return [
            dict(symbol=symbol, fundingTime=T + i * HOUR, fundingRate="0.001")
            for i in range(1002)
            if T + i * HOUR >= start
        ][: int(params["limit"])]

    http.routes["/fapi/v1/fundingRate"] = page
    rates = http.client("binance").fetch_funding_history(
        symbol, START, START + pd.Timedelta(hours=1001)
    )
    assert list(rates.funding_time) == list(
        pd.date_range(START, periods=1001, freq="h")
    )


def test_retries_and_redirects(
    http: PublicHTTP, monkeypatch: pytest.MonkeyPatch
) -> None:
    _contracts(http, "gate")
    delays: list[float] = []
    monkeypatch.setattr(time, "sleep", delays.append)
    http.statuses = [429, 501, 200]
    client = http.client("gate", max_retries=3, retry_backoff_seconds=0.25)
    assert client.fetch_contracts()[0].symbol == "BTC_USDT"
    assert delays == [0.25, 0.5]
    for status in [302, 403]:
        http.statuses = [status]
        with pytest.raises(requests.HTTPError):
            client.fetch_contracts()
    assert len(http.calls) == 5


@pytest.mark.parametrize(
    "url",
    [
        "http://api.gateio.ws",
        "https://api.gateio.ws.evil.invalid",
        "https://api.gateio.ws/other",
        "https://api.gateio.ws@elsewhere.invalid",
    ],
)
def test_host_restrictions(http: PublicHTTP, url: str) -> None:
    assert tuple(HOSTS) == venues.SUPPORTED_VENUES
    with pytest.raises(ValueError):
        http.client("gate", base_url=url).fetch_contracts()
    with pytest.raises(ValueError):
        venues.create_venue_public_client("other")
    with pytest.raises(ValueError):
        http.client("gate").fetch_current_funding("../other")
    assert not http.calls


def test_bitget_original_candle_call_and_funding_attributes(http: PublicHTTP) -> None:
    _history(http, "bitget")
    http.host = HOSTS["bitget"]
    client = venues.BitgetVenuePublicClient(rate_limit_seconds=0)
    legacy = client.fetch_history_candles("BTCUSDT", "mark", START, END)
    assert http.calls[-1][1]["type"] == "mark"
    pd.testing.assert_frame_equal(
        legacy, client.fetch_history_candles("BTCUSDT", START, END, candle_type="mark")
    )
    funding = client.fetch_funding_history("BTCUSDT", stop_before_timestamp=START)
    assert funding.attrs["request_time_ms"] == T + 100


def test_gate_month_cannot_silently_become_one_minute(http: PublicHTTP) -> None:
    _contracts(http, "gate")
    _history(http, "gate")
    with pytest.raises(ValueError, match="interval"):
        http.client("gate").fetch_history_candles("BTC_USDT", START, END, interval="1M")
    assert not any(path.endswith("candlesticks") for path, _ in http.calls)


@pytest.mark.parametrize("venue", ["bybit", "okx"])
def test_history_reverse_cursor(http: PublicHTTP, venue: str) -> None:
    symbol = SYMBOLS[venue]
    endpoint = (
        "/v5/market/funding/history"
        if venue == "bybit"
        else f"{OKX}/public/funding-rate-history"
    )

    def page(params: dict[str, str]) -> dict[str, Any]:
        end = int(params["endTime"]) + 1 if venue == "bybit" else int(params["after"])
        stamps = [str(T + i * HOUR) for i in range(200, -1, -1) if T + i * HOUR < end][
            : int(params["limit"])
        ]
        if venue == "bybit":
            return _bybit(
                {
                    "list": [
                        dict(symbol=symbol, fundingRateTimestamp=t, fundingRate=0.01)
                        for t in stamps
                    ]
                }
            )
        return _okx(
            *(
                dict(instId=symbol, fundingTime=t, realizedRate="0", fundingRate=0.01)
                for t in stamps
            )
        )

    http.routes[endpoint] = page
    rates = http.client(venue).fetch_funding_history(
        symbol, START, START + pd.Timedelta(hours=201)
    )
    assert list(rates.funding_time) == list(pd.date_range(START, periods=201, freq="h"))
    assert all(rates.funding_rate == (0 if venue == "okx" else 0.01))


def test_minute_hour_and_second_cadences_cannot_be_zero(http: PublicHTTP) -> None:
    for venue, field in [
        ("gate", "funding_interval"),
        ("bybit", "fundingInterval"),
        ("bitget", "fundInterval"),
    ]:
        row = _contracts(http, venue)
        row[field] = "0"
        with pytest.raises(ValueError):
            http.client(venue).fetch_contracts()


def test_bad_contracts_cannot_leave_cached_size_units_in_use(http: PublicHTTP) -> None:
    row = _contracts(http, "gate")
    _market(http, "gate")
    client = http.client("gate")
    client.fetch_contracts()
    row["quanto_multiplier"] = "NaN"
    with pytest.raises(ValueError):
        client.fetch_contracts()
    with pytest.raises(ValueError):
        client.fetch_order_books(["BTC_USDT"])


def test_unknown_multiplier_never_defaults_to_one(http: PublicHTTP) -> None:
    _contracts(http, "okx")
    _market(http, "okx")
    with pytest.raises(ValueError):
        http.client("okx").fetch_order_books(["ETH-USDT-SWAP"])


def test_gate_combined_bundle_and_lot_size(http: PublicHTTP) -> None:
    row = _contracts(http, "gate")
    row.update(name="1000SHIB_USDT", quanto_multiplier="0.25")
    _market(http, "gate")
    client = http.client("gate")
    (meta,) = client.fetch_contracts()
    depth = client.fetch_order_books([meta.symbol], limit=1)[meta.symbol]
    assert len(depth.bids) == len(depth.asks) == 1
    assert depth.bids[0].price == 0.009 and depth.bids[0].size == 750
    assert depth.asks[0].price == 0.011 and depth.asks[0].size == 1000
    assert depth.asks[0].notional == meta.notional_usd(11, 4)


def test_different_symbols_and_duplicate_prices_are_rejected(http: PublicHTTP) -> None:
    _market(http, "bybit")
    row = http.routes["/v5/market/orderbook"]["result"]
    row["s"] = "WRONGUSDT"
    client = http.client("bybit")
    with pytest.raises(ValueError):
        client.fetch_order_books([SYMBOLS["bybit"]])
    row["s"] = SYMBOLS["bybit"]
    row["a"] = [["12", "1"], ["12.00", "2"]]
    with pytest.raises(OrderBookError):
        client.fetch_order_books([SYMBOLS["bybit"]])


def test_cannot_mislabel_a_funding_settlement(http: PublicHTTP) -> None:
    _history(http, "binance")
    http.routes["/fapi/v1/fundingRate"][0]["symbol"] = "ETHUSDT"
    with pytest.raises(ValueError):
        http.client("binance").fetch_funding_history(SYMBOLS["binance"], START, END)


def test_okx_zero_settled_rate_must_override_prediction(http: PublicHTTP) -> None:
    _history(http, "okx")
    http.routes[f"{OKX}/public/funding-rate-history"]["data"][0]["realizedRate"] = 0
    rates = http.client("okx").fetch_funding_history(SYMBOLS["okx"], START, END)
    assert rates.funding_rate.tolist() == [0.0]


def test_http_error_envelopes_are_not_empty_results(http: PublicHTTP) -> None:
    http.routes["/v5/market/instruments-info"] = {
        "retCode": 10001,
        "result": {"list": []},
    }
    http.routes[f"{OKX}/public/instruments"] = {"code": "50011", "data": []}
    for venue in ("bybit", "okx"):
        with pytest.raises(ValueError):
            http.client(venue).fetch_contracts()


def test_gate_prelaunch_is_not_an_active_contract(http: PublicHTTP) -> None:
    row = _contracts(http, "gate")
    row["status"] = "prelaunch"
    contracts = http.client("gate").fetch_contracts()
    assert not contracts[0].is_active
    assert venues.build_venue_symbol_map("gate", contracts, ["bitcoin"]) == ({}, {})


def test_post_conversion_volume_overflow_is_rejected(http: PublicHTTP) -> None:
    _history(http, "binance")
    http.routes["/fapi/v1/klines"][0][5] = "1e308"
    with pytest.raises(ValueError):
        http.client("binance").fetch_history_candles("1000SHIBUSDT", START, END)


def test_invalid_metadata_numbers_cannot_reach_a_contract(http: PublicHTTP) -> None:
    _contracts(http, "binance")
    http.routes["/fapi/v1/fundingInfo"][0]["fundingIntervalHours"] = "NaN"
    with pytest.raises(ValueError):
        http.client("binance").fetch_contracts()


def test_repeated_instrument_cursor_cannot_loop(http: PublicHTTP) -> None:
    http.routes["/v5/market/instruments-info"] = _bybit(
        {"list": [], "nextPageCursor": "same"}
    )
    with pytest.raises(ValueError, match="cursor"):
        http.client("bybit").fetch_contracts()


def test_same_origin_non_market_route_cannot_be_requested(http: PublicHTTP) -> None:
    client = venues.BitgetVenuePublicClient()
    with pytest.raises(ValueError):
        client._get("/unlisted")
    assert not http.calls


@pytest.mark.parametrize("venue", HOSTS)
def test_each_orderbook_retries_public_rate_limits(
    http: PublicHTTP, venue: str
) -> None:
    _contracts(http, venue)
    _market(http, venue)
    client = http.client(venue, retry_backoff_seconds=0.0)
    client.fetch_contracts()
    http.statuses = [429, 503, 200]
    symbol = SYMBOLS[venue]
    assert client.fetch_order_books([symbol])[symbol].bids
    assert not http.statuses


def test_canonical_alias_lookup_from_panel_frame(http: PublicHTTP) -> None:
    _contracts(http, "bitget")
    client = http.client("bitget")
    (meta,) = client.fetch_contracts()
    panel = pd.DataFrame(
        [
            {"coin_id": "custom-asset", "symbol": "BTC"},
            {"coin_id": pd.NA, "symbol": pd.NA},
        ]
    )
    mapping, selected = venues.build_venue_symbol_map(
        "bitget", {meta.symbol: meta}, panel
    )
    assert mapping.canonical_index() == {"BTCUSDT": "custom-asset"}
    assert selected == {"BTCUSDT": meta}
    with pytest.raises(ValueError, match="Ambiguous"):
        venues.build_venue_symbol_map(
            "bitget", [meta], ["bitcoin", {"coin_id": "another", "symbol": "BTC"}]
        )


@pytest.mark.parametrize("venue", ("binance", "bybit", "gate", "okx"))
def test_no_coin_slug_fallback_and_close_only_mapping(
    http: PublicHTTP, venue: str
) -> None:
    _contracts(http, venue)
    (template,) = http.client(venue).fetch_contracts()
    suffix = {"gate": "_USDT", "okx": "-USDT-SWAP"}.get(venue, "USDT")
    wrong = replace(
        template, symbol="BITCOIN" + suffix, base_asset="BITCOIN", price_divisor=1
    )
    held = replace(wrong, symbol="BTC" + suffix, base_asset="BTC", is_active=False)
    for asset in ("bitcoin", {"coin_id": "bitcoin", "symbol": "BTC"}):
        assert venues.build_venue_symbol_map(venue, [wrong, held], [asset]) == ({}, {})
        mapping, selected = venues.build_venue_symbol_map(
            venue, [wrong, held], [asset], include_inactive_for_close=True
        )
        assert mapping == {"bitcoin": held.symbol} and selected == {held.symbol: held}
    assert (
        venues.build_venue_symbol_map(
            venue, [wrong], [{"coin_id": "bitcoin", "symbol": "XYZ"}]
        )[0]
        == {}
    )
    assert venues.build_venue_symbol_map(
        venue, [wrong], [{"coin_id": "bitcoin", "symbol": "BITCOIN"}]
    )[0] == {"bitcoin": wrong.symbol}


@pytest.mark.parametrize("prefix", [1000, 10000, 1000000])
def test_bundle_prefix_and_market_lots(http: PublicHTTP, prefix: int) -> None:
    row = _contracts(http, "binance")
    row["symbol"] = f"{prefix}MOGUSDT"
    row["filters"][1]["maxQty"] = "20"
    row["filters"].append(
        dict(filterType="MARKET_LOT_SIZE", stepSize="0.1", minQty="0.2", maxQty="10")
    )
    (meta,) = http.client("binance").fetch_contracts()
    assert meta.base_asset == "MOG" and meta.price_divisor == prefix
    assert (
        meta.qty_step == 0.01
        and meta.market_qty_step == 0.1
        and meta.market_min_qty == 0.2
    )
    assert meta.max_qty == 20 and meta.max_market_qty == 10
    assert (
        meta.max_order_qty == 20 * prefix and meta.max_market_order_qty == 10 * prefix
    )
    assert meta.base_qty_from_contracts(12) == 12 * prefix
    assert meta.raw_price_from_unit(0.000001) == prefix / 1000000


@pytest.mark.parametrize("venue,expected", [("gate", 0.0015), ("okx", 0.35)])
def test_exact_lot_roundtrip_and_caps(
    http: PublicHTTP, venue: str, expected: float
) -> None:
    row = _contracts(http, venue)
    if venue == "gate":
        row.update(quanto_multiplier=".0003", order_size_max="5")
    else:
        row.update(ctVal=".7", ctMult=".1", maxLmtSz="5", maxMktSz="2")
    (meta,) = http.client(venue).fetch_contracts()
    assert meta.base_qty_from_contracts(5) == expected == meta.max_order_qty
    assert meta.contracts_from_base_qty(expected) == 5
    assert meta.max_market_order_qty == (expected if venue == "gate" else 0.14)


def test_gate_ticker_and_book_cannot_refresh_each_other(http: PublicHTTP) -> None:
    _contracts(http, "gate")
    _market(http, "gate")
    client = http.client("gate")
    symbol = SYMBOLS["gate"]
    http.routes[f"{GATE}/tickers"][0]["time"] = (T - 121000) / 1000
    quote = client.fetch_execution_quotes([symbol])[symbol]
    assert quote.observed_at == START - pd.Timedelta(seconds=121)
    book = client.fetch_order_books([symbol])[symbol]
    recent = replace(
        quote,
        observed_at=START + pd.Timedelta(seconds=119),
        received_at=START + pd.Timedelta(seconds=119),
    )
    combined = venues.merge_execution_quote(recent, book)
    assert (
        combined.observed_at == book.observed_at
        and combined.received_at == book.received_at
    )
    assert recent.observed_at > combined.observed_at
    with pytest.raises(QuoteError):
        venues.merge_execution_quote(
            recent, replace(book, received_at=START - pd.Timedelta(seconds=61))
        )


def test_mapping_honors_ticker_even_with_missing_primary_field(
    http: PublicHTTP,
) -> None:
    _contracts(http, "binance")
    (template,) = http.client("binance").fetch_contracts()
    wrong = replace(
        template, symbol="PROJECTUSDT", base_asset="PROJECT", price_divisor=1
    )
    asset = {"coin_id": "project", "symbol": None, "ticker": "PRJ"}
    assert venues.build_venue_symbol_map("binance", [wrong], [asset]) == ({}, {})
    right = replace(wrong, symbol="PRJUSDT", base_asset="PRJ")
    assert venues.build_venue_symbol_map("binance", [wrong, right], [asset])[0] == {
        "project": right.symbol
    }


def test_public_lot_strings_are_exact_and_conflicting_units_fail_closed(
    http: PublicHTTP,
) -> None:
    row = _contracts(http, "binance")
    step = "0.0100000000000000001"
    row["filters"][1]["stepSize"] = step
    (meta,) = http.client("binance").fetch_contracts()
    assert meta.lots.step == meta.lots.market_step == Decimal(step)
    with pytest.raises(ValueError, match="lot rules"):
        replace(meta, qty_step=1.0)
    with pytest.raises(ValueError, match="bundle"):
        replace(meta, price_divisor=2)
    with pytest.raises(ValueError, match="divisor"):
        replace(meta, raw={**row, "price_divisor": "2"})


@pytest.mark.parametrize("category", [None, "", "0", "3", "4", "unknown"])
def test_okx_noncrypto_native_close_only(
    http: PublicHTTP, category: str | None
) -> None:
    row = _contracts(http, "okx")
    row.update(instId="QNT-USDT-SWAP", ctValCcy="QNT", instCategory=category)
    client = http.client("okx")
    assert not client.fetch_contracts()
    held = client.contract_by_native_id("QNT-USDT-SWAP")
    assert not held.is_active
    assert not venues.build_venue_symbol_map(
        "okx", [held], ["QNT"], include_inactive_for_close=True
    )[0]


@pytest.mark.parametrize(
    ("venue", "field", "value"),
    [
        ("bybit", "symbolType", "tradfi"),
        ("bybit", "symbolType", "xStock"),
        ("gate", "contract_type", "metals"),
        ("gate", "contract_type", "indices"),
        ("binance", "underlyingType", "COMMODITY"),
        ("bitget", "isRwa", "YES"),
    ],
)
def test_noncrypto_discovery(
    http: PublicHTTP, venue: str, field: str, value: str
) -> None:
    _contracts(http, venue)[field] = value
    assert not http.client(venue).fetch_contracts()


@pytest.mark.parametrize("venue", ["binance", "gate"])
def test_ascii_discovery_quarantines_single_ticker(
    http: PublicHTTP, venue: str
) -> None:
    row = _contracts(http, venue)
    if venue == "gate":
        http.routes[f"{GATE}/contracts"].append(dict(row, name="币安人生_USDT"))
    else:
        http.routes["/fapi/v1/exchangeInfo"]["symbols"].append(
            dict(row, symbol="币安人生USDT")
        )
    assert [m.symbol for m in http.client(venue).fetch_contracts()] == [SYMBOLS[venue]]


def test_bybit_verified_id_aliases_and_strict_terra(http: PublicHTTP) -> None:
    row = _contracts(http, "bybit")
    expected = {
        "pump-fun": "PUMPFUN",
        "bitway": "BTW",
        "official-trump": "TRUMP",
        "starknet": "STRK",
        "terra-luna-2": "LUNA",
    }
    rows = [dict(row, symbol=x + "USDT", baseCoin=x) for x in expected.values()]
    http.routes["/v5/market/instruments-info"] = _bybit({"list": rows})
    client = http.client("bybit")
    panel = [*expected, {"coin_id": "terra-luna", "symbol": "LUNA"}]
    mapped, metas = venues.build_venue_symbol_map(
        "bybit", client.fetch_contracts(), panel
    )
    assert mapped == {k: v + "USDT" for k, v in expected.items()}
    assert mapped.canonical_index()["PUMPFUNUSDT"] == "pump-fun"
    assert metas["PUMPFUNUSDT"].base_asset == "PUMP"
    rows.append(dict(row, symbol="LUNCUSDT", baseCoin="LUNC"))
    assert (
        venues.build_venue_symbol_map("bybit", client.fetch_contracts(), panel)[0][
            "terra-luna"
        ]
        == "LUNCUSDT"
    )


@pytest.mark.parametrize(
    "market,cap", [("2.5", 0.025), ("0", 0.1), (None, 0.1), ("-1", 0.1)]
)
def test_gate_decimal_grid_and_market_cap(
    http: PublicHTTP, market: str | None, cap: float
) -> None:
    row = _contracts(http, "gate")
    row.update(
        enable_decimal=True,
        order_size_min="0.1",
        order_size_max="10",
        market_order_size_max=market,
    )
    (meta,) = http.client("gate").fetch_contracts()
    assert meta.lots.step == Decimal("0.1") and meta.min_qty == 0.1
    assert meta.max_market_order_qty == cap and meta.max_order_qty == 0.1


def test_okx_live_funding_schedule_and_limit_amount(http: PublicHTTP) -> None:
    row = _contracts(http, "okx")
    row["maxLmtAmt"] = "125.25"
    _history(http, "okx")
    client = http.client("okx")
    contracts = client.fetch_contracts()
    _, selected = venues.build_venue_symbol_map("okx", contracts, ["bitcoin"])
    meta = selected[SYMBOLS["okx"]]
    assert meta.funding_interval_hours == 4 and meta.max_limit_notional_usd == 125.25
    assert client.fetch_current_funding(meta.symbol)["fundingIntervalHours"] == 4


@pytest.mark.parametrize(
    "venue,depth", [("bybit", 1001), ("okx", 401), ("binance", 1001)]
)
def test_excess_depth_does_not_send(http: PublicHTTP, venue: str, depth: int) -> None:
    with pytest.raises(ValueError):
        http.client(venue).fetch_order_books([SYMBOLS[venue]], limit=depth)
    assert not http.calls


@pytest.mark.parametrize(
    "venue,interval", [("bybit", "3D"), ("bybit", "8H"), ("okx", "8H"), ("gate", "3m")]
)
@pytest.mark.parametrize("source", ["index", "mark", "market"])
def test_unsupported_candles_fail_locally(
    http: PublicHTTP, venue: str, interval: str, source: str
) -> None:
    with pytest.raises(ValueError, match="interval"):
        http.client(venue).fetch_history_candles(
            SYMBOLS[venue], START, END, interval=interval, candle_type=source
        )
    assert not http.calls


def test_gate_week_is_calendar_aligned(http: PublicHTTP) -> None:
    _contracts(http, "gate")
    http.routes[f"{GATE}/candlesticks"] = []
    http.client("gate").fetch_history_candles(
        SYMBOLS["gate"], START, END, interval="1W"
    )
    assert http.calls[-1][1]["interval"] == "1w"


def test_pepe_quote_and_depth_use_decimal_divisor(http: PublicHTTP) -> None:
    _market(http, "binance")
    native = "1000PEPEUSDT"
    ticker = http.routes["/fapi/v1/ticker/bookTicker"][0]
    ticker.update(symbol=native, bidPrice="0.004015", askPrice="0.004016")
    for path in ("/fapi/v2/ticker/price", "/fapi/v1/premiumIndex"):
        http.routes[path][0]["symbol"] = native
    http.routes["/fapi/v1/depth"].update(
        bids=[["0.004015", "1"]], asks=[["0.004016", "1"]]
    )
    client = http.client("binance")
    quote = client.fetch_execution_quotes([native])[native]
    book = client.fetch_order_books([native])[native]
    assert quote.bid_price == book.bids[0].price == 0.000004015
    assert quote.ask_price == book.asks[0].price == 0.000004016


@pytest.mark.parametrize(
    "metadata",
    [{"isTradFi": True}, {"tradfi": "stock"}, {"symbolType": "tradfi_stocks"}],
)
def test_bybit_tradfi_markers_block_crypto_collisions(
    http: PublicHTTP, metadata: dict[str, Any]
) -> None:
    row = _contracts(http, "bybit")
    row.update(metadata)
    assert not http.client("bybit").fetch_contracts()


def test_gate_depth_respects_fractional_lots(http: PublicHTTP) -> None:
    row = _contracts(http, "gate")
    row.update(enable_decimal=True, order_size_min="0.1", quanto_multiplier=".001")
    http.routes[f"{GATE}/order_book"] = dict(
        current=T + 100,
        update=T,
        bids=[dict(p="10", s="0.8")],
        asks=[dict(p="11", s="1.2")],
    )
    book = http.client("gate").fetch_order_books(["BTC_USDT"])["BTC_USDT"]
    assert book.bids[0].size == 0.0008 and book.asks[0].size == 0.0012


def test_missing_price_grid_is_not_an_entry(http: PublicHTTP) -> None:
    _contracts(http, "binance")["filters"] = []
    (meta,) = http.client("binance").fetch_contracts()
    assert (
        not meta.is_active
        and not venues.build_venue_symbol_map("binance", [meta], ["shiba-inu"])[0]
    )


def test_bitget_terra_stale_panel_and_id_only_mapping(http: PublicHTTP) -> None:
    template = _contracts(http, "bitget")
    panel = pd.DataFrame(
        [
            dict(coin_id="terra-luna", symbol="LUNA"),
            dict(coin_id="terra-luna-2", symbol="LUNC"),
            dict(coin_id="bitway", symbol=""),
        ]
    )
    contracts = [
        dict(template, baseCoin=s, symbol=s + "USDT") for s in ("LUNA", "LUNC", "BTW")
    ]
    result = (
        build_symbol_map(panel, contracts)
        .set_index("coin_id")["bitget_symbol"]
        .to_dict()
    )
    assert result == {
        "terra-luna": "LUNCUSDT",
        "terra-luna-2": "LUNAUSDT",
        "bitway": "BTWUSDT",
    }


def test_okx_adi_and_inconsistent_underlying_are_not_crypto(http: PublicHTTP) -> None:
    row = _contracts(http, "okx")
    http.routes[f"{OKX}/public/instruments"] = _okx(
        dict(row, instCategory="3", instId="ADI-USDT-SWAP", ctValCcy="ADI"),
        dict(row, instCategory="1", instId="QNT-USDT-SWAP", ctValCcy="BTC"),
    )
    assert not http.client("okx").fetch_contracts()


@pytest.mark.parametrize("venue", ["okx", "gate"])
def test_incomplete_stock_grid_is_never_required_for_crypto_discovery(
    http: PublicHTTP, venue: str
) -> None:
    _contracts(http, venue)
    if venue == "okx":
        http.routes[f"{OKX}/public/instruments"]["data"].append(
            dict(instId="QNT-USDT-SWAP", instCategory="3")
        )
    else:
        http.routes[f"{GATE}/contracts"].append(
            dict(name="QNT_USDT", contract_type="stocks")
        )
    assert [m.symbol for m in http.client(venue).fetch_contracts()] == [SYMBOLS[venue]]


def test_okx_selected_schedule_refreshes(http: PublicHTTP) -> None:
    _contracts(http, "okx")
    _history(http, "okx")
    contracts = http.client("okx").fetch_contracts()
    for interval in (1, 4, 8):
        http.routes[f"{OKX}/public/funding-rate"]["data"][0].update(
            fundingTime=str(T), nextFundingTime=str(T + HOUR * interval)
        )
        _, chosen = venues.build_venue_symbol_map("okx", contracts, ["bitcoin"])
        assert chosen[SYMBOLS["okx"]].funding_interval_hours == interval
