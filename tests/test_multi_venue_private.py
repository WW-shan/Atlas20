"""Offline verification for Atlas20 Wave 1B.

Binance, Gate, Bybit and OKX requests are signed against fixed fixtures.
All five venues default to read-only and support local paper execution.
Executor checks open an isolated L106 leg, reconcile fills and fees, then
return to cash through both market and maker-first execution paths.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import socket
from collections.abc import Callable
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any
from unittest.mock import Mock
from urllib.parse import parse_qsl, urlsplit

import pandas as pd
import pytest
import requests

from atlas20.derivatives.account import (
    BitgetCredentials,
    BitgetPrivateClient,
    account_fingerprint,
    isolated_margin_capability_error,
)
from atlas20.derivatives.execution import (
    AccountState,
    ContractSpec,
    PositionState,
    build_execution_plan,
)
from atlas20.derivatives.live_executor import (
    LiveTradingClient,
    MakerExecutionConfig,
    _account_equity,
    _available_usdt,
    _fee_from_detail,
    _signed_position_qty,
    execute_plan,
    known_order_identities,
    match_venue_stop_fills,
    short_stop_symbol_issue,
)
from atlas20.derivatives.quotes import ExecutionQuote
from atlas20.derivatives import venues_private as private
from atlas20.derivatives import venues_public as public
from atlas20.derivatives.venues_private import (
    BinancePrivateClient,
    BybitPrivateClient,
    DryRunVenueTradingClient,
    GatePrivateClient,
    LiveOrderSafetyError,
    OKXPrivateClient,
    VenueAPIError,
    create_live_trading_client,
    venue_account_fingerprint,
)

Row = dict[str, Any]
_VENUES = ("binance", "gate", "bybit", "okx")
_SYMBOL = "BTCUSDT"
_META: dict[str, Row] = {
    "binance": {
        "symbol": _SYMBOL,
        "filters": [
            {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
            {"filterType": "PRICE_FILTER", "tickSize": "0.1"},
        ],
    },
    "gate": {
        "name": "BTC_USDT",
        "quanto_multiplier": "0.0001",
        "order_price_round": "0.1",
    },
    "bybit": {
        "symbol": _SYMBOL,
        "lotSizeFilter": {"qtyStep": "0.001", "minOrderQty": "0.001"},
        "priceFilter": {"tickSize": "0.1"},
    },
    "okx": {
        "instId": "BTC-USDT-SWAP",
        "instCategory": "1",
        "ctVal": "0.001",
        "ctMult": "2",
        "minSz": "0.5",
        "lotSz": "0.1",
        "tickSz": "0.1",
    },
    "bitget": {
        "symbol": _SYMBOL,
        "symbolStatus": "normal",
        "sizeMultiplier": "0.001",
        "tickSize": "0.1",
    },
}
_NOW = 1700000000.125


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def blocked(*args: Any, **kwargs: Any) -> None:
        pytest.fail("network forbidden in private client tests")

    monkeypatch.setattr(requests.Session, "send", blocked)
    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)


@dataclass(frozen=True)
class _Call:
    method: str
    path: str
    query: str
    headers: dict[str, str]
    data: str

    @property
    def params(self) -> dict[str, str]:
        return dict(parse_qsl(self.query))

    @property
    def body(self) -> Any:
        return json.loads(self.data) if self.data else {}


class _Wire:
    def __init__(self, venue: str, respond: Callable[[_Call], Any]) -> None:
        self.venue = venue
        self.respond = respond
        self.calls: list[_Call] = []
        self.session = Mock(spec=requests.Session)
        self.session.request.side_effect = self._request

    def _request(self, method: str, url: str, **kwargs: Any) -> Mock:
        split = urlsplit(url)
        assert split.scheme == "https"
        assert (
            split.hostname
            == {
                "binance": "api.binance.com"
                if split.path == "/sapi/v1/account/apiRestrictions"
                else "fapi.binance.com",
                "gate": "api.gateio.ws",
                "bybit": "api.bybit.com",
                "okx": "www.okx.com",
            }[self.venue]
        )
        call = _Call(
            method, split.path, split.query, kwargs["headers"], kwargs["data"] or ""
        )
        self.calls.append(call)
        payload = self.respond(call)
        status = 200
        if isinstance(payload, tuple):
            status, payload = payload
        elif self.venue == "okx":
            payload = {"code": "0", "data": payload}
        elif self.venue == "bybit":
            payload = {"retCode": 0, "result": payload}
        return Mock(status_code=status, json=lambda: payload)

    def client(
        self, *, enabled: bool = True, contracts: dict[str, Row] | None = None
    ) -> LiveTradingClient:
        return create_live_trading_client(
            self.venue,
            api_key="key",
            api_secret="secret",
            passphrase="pass",
            now_seconds=_NOW,
            allow_live_orders=enabled,
            session=self.session,
            contracts=contracts
            if contracts is not None
            else {_SYMBOL: _META[self.venue]},
        )


@pytest.mark.parametrize("venue", _VENUES)
def test_default_interlock_precedes_validation_and_transport(venue: str) -> None:
    session = Mock(spec=requests.Session)
    classes: dict[
        str,
        type[
            BinancePrivateClient
            | GatePrivateClient
            | BybitPrivateClient
            | OKXPrivateClient
        ],
    ] = {
        "binance": BinancePrivateClient,
        "gate": GatePrivateClient,
        "bybit": BybitPrivateClient,
        "okx": OKXPrivateClient,
    }
    cls = classes[venue]
    client = cls("key", "secret", session=session, passphrase="pass")
    with pytest.raises(LiveOrderSafetyError):
        client.set_leverage(_SYMBOL, 4)
    with pytest.raises(LiveOrderSafetyError):
        client.set_margin(_SYMBOL, 1)
    with pytest.raises(LiveOrderSafetyError):
        client.place_order(symbol=_SYMBOL, qty=0.01, side="buy")
    with pytest.raises(LiveOrderSafetyError):
        client.cancel_order(order_id="1")
    with pytest.raises(LiveOrderSafetyError):
        client.modify_strategy_order(order_id="1", qty=1)
    with pytest.raises(LiveOrderSafetyError):
        client.cancel_strategy_order(order_id="1")
    with pytest.raises(LiveOrderSafetyError):
        client.close_position(symbol=_SYMBOL, qty=1)
    with pytest.raises(LiveOrderSafetyError):
        client._request("POST", "/unexpected")
    session.request.assert_not_called()


def test_factory_and_account_binding() -> None:
    creds = BitgetCredentials("key", "secret", "pass")
    session = Mock(spec=requests.Session, headers={})
    bitget = create_live_trading_client("bitget", credentials=creds, session=session)
    assert isinstance(bitget, BitgetPrivateClient)
    with pytest.raises(LiveOrderSafetyError):
        bitget.place_order(symbol=_SYMBOL, qty=1, side="buy")
    with pytest.raises(LiveOrderSafetyError):
        bitget.close_position(symbol=_SYMBOL, qty=1)
    with pytest.raises(LiveOrderSafetyError):
        bitget.set_leverage(_SYMBOL, 4)
    with pytest.raises(LiveOrderSafetyError):
        bitget.set_margin(_SYMBOL, 1)
    with pytest.raises(LiveOrderSafetyError):
        bitget.cancel_order(order_id="1")
    with pytest.raises(LiveOrderSafetyError):
        bitget.modify_strategy_order(order_id="1", qty=1, stop_loss=100)
    with pytest.raises(LiveOrderSafetyError):
        bitget.cancel_strategy_order(order_id="1")
    session.request.assert_not_called()
    live = create_live_trading_client(
        "bitget", credentials=creds, allow_live_orders=True, session=session
    )
    assert isinstance(live, BitgetPrivateClient)
    assert live.wire_client_oid("a20-bitget") == "a20-bitget"
    account = {"userId": "1234"}
    assert venue_account_fingerprint("bitget", account) == account_fingerprint(account)
    for venue in _VENUES:
        fingerprint = venue_account_fingerprint(venue, account)
        assert re.fullmatch(venue + ":[0-9a-f]{16}", fingerprint)
        assert fingerprint == venue_account_fingerprint(
            venue, {**account, "balance": "0"}
        )
        assert fingerprint != venue_account_fingerprint(venue, {"userId": "12345"})
        with pytest.raises(ValueError):
            venue_account_fingerprint(venue, {"balance": "0"})
    with pytest.raises(ValueError):
        create_live_trading_client("other", dry_run=True)


def _ack(venue: str) -> Any:
    return {
        "binance": {"orderId": 42},
        "gate": {"id": 42},
        "bybit": {"orderId": "42"},
        "okx": [{"ordId": "42", "sCode": "0"}],
    }[venue]


@pytest.mark.parametrize("venue", _VENUES)
def test_signed_limit_order_and_native_units(venue: str) -> None:
    wire = _Wire(venue, lambda _: _ack(venue))
    client = wire.client()
    original = "a20-wave1b-" + "z" * 24 if venue in {"okx", "gate"} else "a20test"
    ack = client.place_order(
        symbol=_SYMBOL,
        qty=0.01239,
        side="sell",
        reduce_only=True,
        order_type="limit",
        price=50000.01,
        time_in_force="post_only",
        client_oid=original,
    )
    assert ack == {"symbol": _SYMBOL, "orderId": "42", "clientOid": original}
    (call,) = wire.calls
    assert call.method == "POST"
    h, b, p = call.headers, call.body, call.params
    assert "secret" not in str(call)
    if venue == "binance":
        assert call.path == "/fapi/v1/order" and h["X-MBX-APIKEY"] == "key"
        payload, signature = call.query.split("&signature=")
        assert (
            signature
            == hmac.new(b"secret", payload.encode(), hashlib.sha256).hexdigest()
        )
        assert p == {
            "symbol": _SYMBOL,
            "side": "SELL",
            "type": "LIMIT",
            "quantity": "0.012",
            "timeInForce": "GTX",
            "reduceOnly": "true",
            "price": "50000.1",
            "newClientOrderId": original,
            "timestamp": "1700000000125",
            "recvWindow": "5000",
            "signature": signature,
        }
    elif venue == "gate":
        assert call.path == "/api/v4/futures/usdt/orders"
        assert h["KEY"] == "key" and h["Timestamp"] == "1700000000"
        message = "\n".join(
            [
                "POST",
                call.path,
                "",
                hashlib.sha512(call.data.encode()).hexdigest(),
                "1700000000",
            ]
        )
        assert (
            h["SIGN"]
            == hmac.new(b"secret", message.encode(), hashlib.sha512).hexdigest()
        )
        assert b["text"].startswith("t-a20") and len(b["text"]) <= 28
        assert b == {
            "contract": "BTC_USDT",
            "size": -123,
            "price": "50000.1",
            "reduce_only": True,
            "tif": "poc",
            "text": b["text"],
        }
    elif venue == "bybit":
        assert call.path == "/v5/order/create"
        assert h["X-BAPI-API-KEY"] == "key" and h["X-BAPI-TIMESTAMP"] == "1700000000125"
        assert h["X-BAPI-RECV-WINDOW"] == "5000"
        message = "1700000000125key5000" + call.data
        assert (
            h["X-BAPI-SIGN"]
            == hmac.new(b"secret", message.encode(), hashlib.sha256).hexdigest()
        )
        assert b == {
            "category": "linear",
            "symbol": _SYMBOL,
            "side": "Sell",
            "qty": "0.012",
            "price": "50000.1",
            "orderType": "Limit",
            "orderLinkId": original,
            "positionIdx": 0,
            "timeInForce": "PostOnly",
            "reduceOnly": True,
        }
    else:
        assert call.path == "/api/v5/trade/order"
        assert h["OK-ACCESS-KEY"] == "key" and h["OK-ACCESS-PASSPHRASE"] == "pass"
        assert h["OK-ACCESS-TIMESTAMP"] == "2023-11-14T22:13:20.125Z"
        message = "2023-11-14T22:13:20.125ZPOST/api/v5/trade/order" + call.data
        assert (
            h["OK-ACCESS-SIGN"]
            == base64.b64encode(
                hmac.digest(b"secret", message.encode(), "sha256")
            ).decode()
        )
        assert re.fullmatch("[a-zA-Z0-9]{1,32}", b["clOrdId"])
        assert b == {
            "instId": "BTC-USDT-SWAP",
            "side": "sell",
            "sz": "6.1",
            "px": "50000.1",
            "tdMode": "isolated",
            "clOrdId": b["clOrdId"],
            "reduceOnly": True,
            "ordType": "post_only",
        }


@pytest.mark.parametrize(
    ("venue", "qty", "bad"),
    [
        ("gate", 0.000099, {}),
        ("gate", 2, {"quanto_multiplier": "0"}),
        ("gate", 1, {"quanto_multiplier": -1}),
        ("okx", 0.000999, {}),
        ("okx", 2, {"ctVal": 0}),
        ("okx", 2, {"ctMult": 0}),
        ("okx", 2, {"lotSz": 0}),
    ],
)
def test_invalid_contract_size_never_reaches_transport(
    venue: str, qty: float, bad: Row
) -> None:
    wire = _Wire(venue, lambda _: pytest.fail("unexpected request"))
    with pytest.raises(ValueError):
        client = wire.client(contracts={_SYMBOL: {**_META[venue], **bad}})
        client.place_order(symbol=_SYMBOL, qty=qty, side="buy")
    assert not wire.calls


@pytest.mark.parametrize(
    ("venue", "native"), [("binance", "1000SHIBUSDT"), ("bybit", "SHIB1000USDT")]
)
def test_bundle_prices_and_quantities(venue: str, native: str) -> None:
    def respond(call: _Call) -> Any:
        if call.path.endswith("account/info"):
            return {"marginMode": "ISOLATED_MARGIN"}
        if call.method == "POST":
            return _ack(venue)
        if call.path.endswith("positionRisk"):
            return [
                {
                    "symbol": native,
                    "positionAmt": "-12",
                    "entryPrice": "0.012",
                    "markPrice": "0.013",
                    "leverage": "4",
                    "marginType": "isolated",
                    "unRealizedProfit": "-0.012",
                }
            ]
        if call.path.endswith("position/list"):
            return {
                "list": [
                    {
                        "symbol": native,
                        "size": "12",
                        "side": "Sell",
                        "avgPrice": "0.012",
                        "markPrice": "0.013",
                        "leverage": "4",
                        "tradeMode": 1,
                        "positionIdx": 0,
                    }
                ]
            }
        if call.path.endswith("userTrades"):
            return [
                {
                    "orderId": 42,
                    "qty": "12",
                    "commission": "0.001",
                    "commissionAsset": "USDT",
                }
            ]
        if call.path.endswith("execution/list"):
            return {
                "list": [
                    {
                        "orderId": "42",
                        "execQty": "12",
                        "execFee": "0.001",
                        "feeCurrency": "USDT",
                    }
                ]
            }
        if venue == "binance":
            return {
                "orderId": 42,
                "symbol": native,
                "origQty": "12",
                "executedQty": "12",
                "side": "SELL",
                "status": "FILLED",
                "avgPrice": "0.012",
            }
        return {
            "list": [
                {
                    "symbol": native,
                    "orderId": "42",
                    "qty": "12",
                    "cumExecQty": "12",
                    "side": "Sell",
                    "orderStatus": "Filled",
                    "avgPrice": "0.012",
                }
            ]
        }

    wire = _Wire(venue, respond)
    client = wire.client(
        contracts={
            "SHIBUSDT": {
                "symbol": native,
                "qty_step": 1,
                "min_order_qty": 1,
                "tick_size": "0.0001",
            }
        }
    )
    client.place_order(
        symbol="SHIBUSDT",
        qty=12001,
        side="sell",
        order_type="limit",
        price=0.000012,
        time_in_force="ioc",
    )
    fields = wire.calls[-1].params if venue == "binance" else wire.calls[-1].body
    assert (
        fields["symbol"] == native
        and fields["price"] == "0.012"
        and fields["timeInForce"] == "IOC"
    )
    assert fields.get("quantity", fields.get("qty")) == "12"
    (pos,) = client.current_positions()
    assert pos["symbol"] == "SHIBUSDT" and _signed_position_qty(pos) == -12000
    assert pos["markPrice"] == "0.000013" and pos["avgPrice"] == "0.000012"
    detail = client.order_info(order_id="42")
    assert detail["cumExecQty"] == detail["qty"] == "12000"
    assert detail["avgPrice"] == "0.000012" and detail["cumExecValue"] == "0.144"
    assert _fee_from_detail(detail) == (0.001, "USDT")


class _Exchange:
    """Model one isolated BTC leg at the four native API boundaries."""

    def __init__(self, venue: str, *, maker: bool = False) -> None:
        self.venue = venue
        self.maker = maker
        self.qty = Decimal(0)
        self.margin = Decimal(0)
        self.leverage = "2"
        self.orders: list[Row] = []
        self.wire = _Wire(venue, self.respond)

    def respond(self, call: _Call) -> Any:
        wallet = Decimal(1000) - Decimal("0.3") * len(self.orders)
        available = str(wallet - self.margin)
        p, b, path = call.params, call.body, call.path
        if path == "/fapi/v2/account":
            return {
                "accountAlias": "abc",
                "canTrade": True,
                "multiAssetsMargin": False,
                "totalMarginBalance": str(wallet),
                "totalWalletBalance": str(wallet),
                "availableBalance": available,
            }
        if path == "/sapi/v1/account/apiRestrictions":
            return {"enableReading": True, "enableFutures": True}
        if path == "/fapi/v2/balance":
            return [
                {"asset": "USDT", "balance": str(wallet), "availableBalance": available}
            ]
        if path == "/api/v4/account/detail":
            return {"user_id": 123, "key": {"mode": 1}, "copy_trading_role": 0}
        if path == "/api/v4/account/main_keys":
            return [
                {
                    "user_id": 123,
                    "key": "key",
                    "mode": 1,
                    "state": 1,
                    "perms": [{"name": "futures", "read_only": False}],
                }
            ]
        if path.endswith("/accounts"):
            return {
                "currency": "USDT",
                "position_mode": "single",
                "margin_mode": 0,
                "total": str(wallet),
                "available": available,
                "in_dual_mode": False,
            }
        if path == "/v5/account/wallet-balance":
            assert p == {"accountType": "UNIFIED"}
            return {
                "list": [
                    {
                        "totalAvailableBalance": available,
                        "coin": [
                            {
                                "coin": "USDT",
                                "equity": str(wallet),
                                "walletBalance": str(wallet),
                            }
                        ],
                    }
                ]
            }
        if path == "/v5/account/info":
            return {"marginMode": "ISOLATED_MARGIN", "unifiedMarginStatus": 5}
        if path.endswith("/query-api"):
            return {
                "userID": 123,
                "readOnly": 0,
                "permissions": {"ContractTrade": ["Order", "Position"]},
            }
        if path == "/api/v5/account/balance":
            return [
                {
                    "details": [
                        {
                            "ccy": "USDT",
                            "eq": str(wallet),
                            "availBal": available,
                            "cashBal": str(wallet),
                        }
                    ]
                }
            ]
        if path.endswith("/config"):
            return [
                {
                    "uid": "abc",
                    "posMode": "net_mode",
                    "perm": "read_only,trade",
                    "acctLv": "2",
                }
            ]
        if path.endswith("/dual"):
            return {"dualSidePosition": False}
        if path.endswith("/positionRisk"):
            return [
                {
                    "symbol": _SYMBOL,
                    "positionAmt": str(self.qty),
                    "marginType": "isolated",
                    "leverage": self.leverage,
                    "isolatedWallet": str(self.margin),
                    "entryPrice": "50000",
                    "markPrice": "50000",
                    "unRealizedProfit": "0",
                }
            ]
        if path.endswith(("/usdt/positions", "/positions/BTC_USDT")):
            gate = {
                "contract": "BTC_USDT",
                "size": int(self.qty * 10000),
                "margin": str(self.margin),
                "leverage": self.leverage,
                "entry_price": "50000",
                "mark_price": "50000",
                "unrealised_pnl": "0",
            }
            if path.endswith("BTC_USDT"):
                return gate
            return [gate] if self.qty else []
        if path.endswith("/position/list"):
            return {
                "list": [
                    {
                        "symbol": _SYMBOL,
                        "size": str(abs(self.qty)),
                        "side": "Sell" if self.qty < 0 else "Buy",
                        "positionIdx": 0,
                        "tradeMode": 1,
                        "leverage": self.leverage,
                        "markPrice": "50000",
                        "avgPrice": "50000",
                        "positionBalance": str(self.margin),
                        "unrealisedPnl": "0",
                    }
                ]
            }
        if path.endswith("/account/positions"):
            return (
                [
                    {
                        "instId": "BTC-USDT-SWAP",
                        "pos": str(self.qty / Decimal("0.002")),
                        "lever": self.leverage,
                        "posSide": "net",
                        "avgPx": "50000",
                        "markPx": "50000",
                        "margin": str(self.margin),
                        "mgnMode": "isolated",
                        "upl": "0",
                    }
                ]
                if self.qty
                else []
            )
        if path.endswith("/leverage-info"):
            return [
                {
                    "instId": "BTC-USDT-SWAP",
                    "lever": self.leverage,
                    "mgnMode": "isolated",
                }
            ]
        if path.endswith("/marginType"):
            assert p["marginType"] == "ISOLATED"
            return 400, {"code": -4046, "msg": "No need to change margin type."}
        if path.endswith("/leverage"):
            if self.venue == "gate":
                assert "cross_leverage_limit" not in p
            self.leverage = p["leverage"]
            return {}
        if path.endswith("/set-leverage"):
            if self.venue == "bybit":
                assert b["buyLeverage"] == b["sellLeverage"]
                self.leverage = b["buyLeverage"]
                return {}
            assert b["mgnMode"] == "isolated"
            self.leverage = b["lever"]
            return [{}]
        if path.endswith(
            ("/positionMargin", "/margin", "/add-margin", "/margin-balance")
        ):
            if self.venue == "binance":
                delta = Decimal(p["amount"]) * (1 if p["type"] == "1" else -1)
            elif self.venue == "gate":
                delta = Decimal(p["change"])
            elif self.venue == "bybit":
                assert b["positionIdx"] == 0
                delta = Decimal(b["margin"])
            else:
                assert b["posSide"] == "net"
                delta = Decimal(b["amt"]) * (1 if b["type"] == "add" else -1)
            self.margin += delta
            return [{}] if self.venue == "okx" else {}
        if call.method == "POST" and path.endswith(
            ("/order", "/orders", "/order/create")
        ):
            return self._fill(p if self.venue == "binance" else b)
        if path.endswith(
            (
                "/openAlgoOrders",
                "/openOrders",
                "/price_orders",
                "/orders-algo-pending",
                "/orders-pending",
            )
        ):
            return []
        if path.endswith("/userTrades"):
            return [
                {
                    "orderId": p["orderId"],
                    "qty": qty,
                    "commissionAsset": "USDT",
                    "commission": fee,
                }
                for qty, fee in [("0.002", "0.05"), ("0.010", "0.25")]
            ]
        if path.endswith("/my_trades"):
            return [{"order_id": p["order"], "size": 120, "fee": "0.30"}]
        if path.endswith("/execution/list"):
            return {
                "list": [
                    {
                        "orderId": p["orderId"],
                        "execQty": "0.012",
                        "execFee": "0.30",
                        "feeCurrency": "USDT",
                    }
                ]
            }
        if path.endswith("/order/realtime"):
            return {"list": [self.orders[-1]] if "orderId" in p else []}
        if path.endswith("/order/history"):
            return {"list": self.orders}
        if path.endswith("/orders_timerange"):
            return [
                dict(row, finish_time=int(p["to"]) if "to" in p else int(p["from"]) + 1)
                for row in self.orders
            ]
        if path.endswith(("/orders-history", "/allOrders", "/orders")):
            return [] if p.get("status") == "open" else self.orders
        if path.endswith("/trade/order"):
            return [self.orders[-1]]
        if path.endswith("/order") or "/orders/" in path:
            return self.orders[-1]
        pytest.fail(f"unexpected {call.method} {path}")

    def _fill(self, data: Row) -> Any:
        oid = str(42 + len(self.orders))
        if self.venue == "binance":
            assert (
                data["type"] == ("LIMIT" if self.maker else "MARKET")
                and data["quantity"] == "0.012"
            )
            if self.maker:
                assert data["timeInForce"] == "GTX"
            reduce = data.get("reduceOnly") == "true"
            row = {
                "orderId": oid,
                "clientOrderId": data["newClientOrderId"],
                "symbol": _SYMBOL,
                "side": data["side"],
                "status": "FILLED",
                "origQty": "0.012",
                "executedQty": "0.012",
                "avgPrice": "50000",
                "reduceOnly": reduce,
            }
        elif self.venue == "gate":
            assert (
                data["tif"] == ("poc" if self.maker else "ioc")
                and data["contract"] == "BTC_USDT"
            )
            assert data["price"] == ("50000" if self.maker else "0")
            reduce = data["reduce_only"]
            assert data["size"] == (-120 if reduce else 120)
            row = {
                **data,
                "id": oid,
                "left": 0,
                "status": "finished",
                "fill_price": "50000",
            }
        elif self.venue == "bybit":
            assert (
                data["orderType"] == ("Limit" if self.maker else "Market")
                and data["qty"] == "0.012"
            )
            if self.maker:
                assert data["timeInForce"] == "PostOnly"
            reduce = data["reduceOnly"]
            row = {
                **data,
                "orderId": oid,
                "orderStatus": "Filled",
                "cumExecQty": "0.012",
                "avgPrice": "50000",
            }
        else:
            assert data["ordType"] == ("post_only" if self.maker else "market")
            assert data["sz"] == "6" and data["tdMode"] == "isolated"
            reduce = data["reduceOnly"]
            row = {
                **data,
                "ordId": oid,
                "state": "filled",
                "accFillSz": "6",
                "avgPx": "50000",
                "fee": "-0.30",
                "feeCcy": "USDT",
            }
        assert self.leverage == "4" and bool(self.qty) == reduce
        if self.venue != "gate":
            assert data["side"].lower() == ("sell" if reduce else "buy")
        self.orders.append(row)
        self.qty = Decimal(0 if reduce else "0.012")
        self.margin = Decimal(0 if reduce else 150)
        return [row] if self.venue == "okx" else row


def _rebalance(client: LiveTradingClient, *, paper: bool, maker: bool = False) -> None:
    now = pd.Timestamp.now(tz="UTC").timestamp()

    def advance(seconds: float) -> None:
        nonlocal now
        now += seconds

    spec = ContractSpec(
        symbol=_SYMBOL,
        min_order_qty=0.001,
        quantity_multiplier=0.001,
        min_order_usdt=5,
        quantity_precision=3,
        price_multiplier=0.1,
    )
    positions: dict[str, PositionState] = {}
    for day, target in enumerate((0.6, 0.0), start=1):
        # One tick spread for a passive fill at 50000. In paper mode the
        # resting child misses the touch and the IOC sweeps the remainder.
        bid, ask = (50000.0, 50000.1) if target else (49999.9, 50000.0)
        if paper:
            bid, ask = 49999.5, 50000.5
        stamp = pd.Timestamp(now, unit="s", tz="UTC")
        quote = ExecutionQuote(
            _SYMBOL, 50000.0, 50000.0, bid, ask, 1.0, 1.0, stamp, stamp
        )
        assets = client.account_assets()
        if day == 1:
            assert _account_equity(assets) == _available_usdt(assets) == 1000
        assert isolated_margin_capability_error(client.account_info()) is None
        assert client.hold_mode() == "one_way_mode"
        plan = build_execution_plan(
            AccountState(_account_equity(assets), _available_usdt(assets), positions),
            {"btc": target},
            {"btc": spec},
            {"btc": 50000.0},
            leverage=4.0,
            max_margin_utilization=0.90,
            max_gross_multiple=1.25,
        )
        report = execute_plan(
            client,
            plan,
            signal_date=f"2026-12-0{day}",
            leverage=4,
            long_only=True,
            require_isolated=True,
            max_gross_multiple=1.25,
            max_margin_utilization=0.90,
            contract_specs_by_symbol={_SYMBOL: spec},
            fill_timeout_seconds=0,
            sleep=advance,
            clock=lambda: now,
            client_oid_prefix=f"a20day{day}",
            maker_config=MakerExecutionConfig(
                mode="maker_first", max_reprices=0, chase_seconds=1
            )
            if maker
            else None,
            quotes_by_symbol={_SYMBOL: quote} if maker else None,
            marketable_limit_collar_bps=15 if maker else None,
        )
        assert not report.failures, (report.failures, report.margin_notes)
        (fill,) = report.fills
        assert fill.action == ("OPEN" if day == 1 else "CLOSE")
        if maker:
            assert fill.execution_mode == "maker_first"
            assert fill.maker_filled_qty == (0.0 if paper else 0.012)
            assert fill.taker_filled_qty == (0.012 if paper else 0.0)
            if paper:
                cancelled = [
                    r for r in client.order_history() if r["orderStatus"] == "cancelled"
                ]
                assert len(cancelled) == day and all(
                    r["cumExecQty"] == "0" for r in cancelled
                )
        assert fill.filled_size == pytest.approx(0.012) and fill.notional == 600
        assert report.fee_total == pytest.approx(
            600 * float(client.fee_rate(symbol=_SYMBOL)["takerFeeRate"])
            if paper
            else 0.30
        )
        assert known_order_identities(report.fills, filled_only=True) == (
            {fill.order_id},
            {fill.client_oid},
        )
        detail = client.order_info(order_id=fill.order_id)
        assert _fee_from_detail(detail) == (report.fee_total, "USDT")
        assert detail["clientOid"] == fill.client_oid
        assert detail["qty"] == detail["cumExecQty"] == "0.012"
        assert float(detail["cumExecValue"]) == 600
        assert any(
            r["orderId"] == fill.order_id and r["cumExecQty"] == "0.012"
            for r in client.order_history()
        )
        if day == 1:
            (pos,) = report.positions_after
            assert (
                _signed_position_qty(pos) == 0.012 and pos["marginMode"] == "isolated"
            )
            assert float(pos["positionBalance"]) == pytest.approx(309)
            positions["btc"] = PositionState(
                "btc", _SYMBOL, "long", 0.012, 50000.0, 50000.0, 309.0
            )
        else:
            assert not report.positions_after and not client.unfilled_orders()
            assert report.equity_after == pytest.approx(1000 - 2 * report.fee_total)


@pytest.mark.parametrize("venue", _VENUES)
@pytest.mark.parametrize("maker", [False, True])
def test_live_executor_full_isolated_rebalance_and_cash_exit(
    venue: str, maker: bool
) -> None:
    exchange = _Exchange(venue, maker=maker)
    client = exchange.wire.client()
    _rebalance(client, paper=False, maker=maker)
    assert len(exchange.orders) == 2 and exchange.qty == 0


@pytest.mark.parametrize("venue", (*_VENUES, "bitget"))
@pytest.mark.parametrize("maker", [False, True])
def test_paper_executor_full_isolated_rebalance_and_cash_exit(
    venue: str, maker: bool
) -> None:
    client = create_live_trading_client(
        venue,
        dry_run=True,
        allow_live_orders=True,
        environ={},
        contracts={_SYMBOL: _META[venue]},
        orderbook={_SYMBOL: (50000, 50000)},
    )
    assert isinstance(client, DryRunVenueTradingClient)
    _rebalance(client, paper=True, maker=maker)


@pytest.mark.parametrize("venue", _VENUES)
def test_readonly_environment_credentials_sign_the_exact_get_query(venue: str) -> None:
    def respond(call: _Call) -> Any:
        assert call.method == "GET"
        if venue == "binance":
            if call.path.endswith("/balance"):
                return [
                    {
                        "asset": "USDT",
                        "balance": "100",
                        "crossUnPnl": "0",
                        "availableBalance": "70",
                    }
                ]
            return {
                "totalMarginBalance": "99",
                "assets": [{"asset": "USDT", "marginBalance": "95"}],
            }
        if venue == "gate":
            return []
        if venue == "bybit":
            return {
                "list": [
                    {
                        "coin": [
                            {
                                "coin": "USDT",
                                "equity": "95",
                                "walletBalance": "100",
                                "totalPositionIM": "28",
                                "totalOrderIM": "2",
                            }
                        ]
                    }
                ]
            }
        return [
            {
                "details": [
                    {"ccy": "USDT", "cashBal": "100", "eq": "95", "availBal": "70"}
                ]
            }
        ]

    wire = _Wire(venue, respond)
    prefix = venue.upper() + "_API_"
    env = {
        prefix + "KEY": "key",
        prefix + "SECRET": "secret",
        prefix + "PASSPHRASE": "pass",
    }
    client = create_live_trading_client(
        venue,
        environ=env,
        session=wire.session,
        now_seconds=_NOW,
        contracts={_SYMBOL: _META[venue]},
    )
    if venue == "gate":
        assert client.unfilled_orders(symbol=_SYMBOL) == []
    else:
        assets = client.account_assets()
        assert _account_equity(assets) == 95 and _available_usdt(assets) == 70
    first = wire.calls[0]
    assert first.query and not first.data
    if venue == "gate":
        message = "\n".join(
            [
                "GET",
                first.path,
                first.query,
                hashlib.sha512(b"").hexdigest(),
                "1700000000",
            ]
        )
        assert (
            first.headers["SIGN"]
            == hmac.digest(b"secret", message.encode(), "sha512").hex()
        )
    elif venue == "bybit":
        message = "1700000000125key5000accountType=UNIFIED"
        assert (
            first.headers["X-BAPI-SIGN"]
            == hmac.digest(b"secret", message.encode(), "sha256").hex()
        )
    elif venue == "okx":
        message = "2023-11-14T22:13:20.125ZGET/api/v5/account/balance?ccy=USDT"
        assert (
            first.headers["OK-ACCESS-SIGN"]
            == base64.b64encode(
                hmac.digest(b"secret", message.encode(), "sha256")
            ).decode()
        )
    else:
        message = "timestamp=1700000000125&recvWindow=5000"
        assert (
            first.params["signature"]
            == hmac.digest(b"secret", message.encode(), "sha256").hex()
        )
    with pytest.raises(LiveOrderSafetyError):
        client.place_order(symbol=_SYMBOL, qty=0.01, side="buy")


@pytest.mark.parametrize("venue", _VENUES)
def test_pending_partial_fill_and_cancel_use_original_identity(venue: str) -> None:
    original = (
        "a20abcdef-1234567890_0123456789012345"
        if venue in {"okx", "gate"}
        else "a20test"
    )
    wire_id = ""

    def respond(call: _Call) -> Any:
        nonlocal wire_id
        if call.path.endswith("account/info"):
            return {"marginMode": "ISOLATED_MARGIN"}
        if call.path.endswith("position/list"):
            return {"list": [{"symbol": _SYMBOL, "positionIdx": 0}]}
        if call.method == "POST" and "cancel" not in call.path:
            data = call.params if venue == "binance" else call.body
            wire_id = data[
                {
                    "binance": "newClientOrderId",
                    "gate": "text",
                    "bybit": "orderLinkId",
                    "okx": "clOrdId",
                }[venue]
            ]
            if venue in {"gate", "okx"}:
                assert data.get("tif", data.get("ordType")) == "ioc"
            return _ack(venue)
        if call.method == "GET":
            if venue == "binance":
                return [
                    {
                        "symbol": _SYMBOL,
                        "side": "SELL",
                        "orderId": 42,
                        "clientOrderId": wire_id,
                        "status": "PARTIALLY_FILLED",
                        "origQty": "0.012",
                        "executedQty": "0.004",
                        "avgPrice": "50000",
                    }
                ]
            if venue == "gate":
                return [
                    {
                        "contract": "BTC_USDT",
                        "id": 42,
                        "text": wire_id,
                        "size": -120,
                        "left": -80,
                        "status": "open",
                        "fill_price": "50000",
                    }
                ]
            if venue == "bybit":
                return {
                    "list": [
                        {
                            "symbol": _SYMBOL,
                            "side": "Sell",
                            "orderId": "42",
                            "orderLinkId": wire_id,
                            "orderStatus": "PartiallyFilled",
                            "qty": "0.012",
                            "cumExecQty": "0.004",
                            "avgPrice": "50000",
                        }
                    ]
                }
            return [
                {
                    "instId": "BTC-USDT-SWAP",
                    "side": "sell",
                    "ordId": "42",
                    "clOrdId": wire_id,
                    "sz": "6",
                    "accFillSz": "2",
                    "state": "partially_filled",
                    "avgPx": "50000",
                }
            ]
        if venue == "binance":
            assert (
                call.method == "DELETE"
                and call.params["symbol"] == _SYMBOL
                and call.params["orderId"] == "42"
            )
        elif venue == "gate":
            assert call.method == "DELETE" and call.path.endswith("/orders/42")
        elif venue == "bybit":
            assert call.path == "/v5/order/cancel" and call.body["symbol"] == _SYMBOL
        else:
            assert (
                call.path.endswith("/trade/cancel-order")
                and call.body["instId"] == "BTC-USDT-SWAP"
            )
        return _ack(venue)

    wire = _Wire(venue, respond)
    client = wire.client()
    client.place_order(
        symbol=_SYMBOL,
        qty=0.012,
        side="sell",
        order_type="limit",
        time_in_force="ioc",
        price=50000,
        client_oid=original,
    )
    (row,) = client.unfilled_orders()
    assert (
        row["clientOid"] == original
        and row["orderId"] == "42"
        and row["posSide"] == "short"
    )
    assert (
        row["qty"] == "0.012"
        and row["cumExecQty"] == "0.004"
        and row["cumExecValue"] == "200"
    )
    assert row["orderStatus"] == "partially_filled"
    assert client.cancel_order(order_id="42")["orderId"] == "42"


@pytest.mark.parametrize("venue", _VENUES)
def test_mark_stop_creation_readback_amend_and_cancel(venue: str) -> None:
    active: dict[str, Row] = {}
    serial = 100

    def respond(call: _Call) -> Any:
        nonlocal serial
        if call.method == "GET":
            if venue == "bybit":
                assert call.params["orderFilter"] == "StopOrder"
                return {"list": list(active.values())}
            return list(active.values())
        data: Any = call.params if venue == "binance" else call.body
        if call.method == "DELETE":
            oid = data["algoId"] if venue == "binance" else call.path.split("/")[-1]
            del active[oid]
            return {}
        if "cancel" in call.path:
            if venue == "okx":
                assert call.path.endswith("/cancel-algos")
                del active[data[0]["algoId"]]
                return data
            del active[data["orderId"]]
            return data
        if "amend" in call.path:
            if venue == "okx":
                assert call.path.endswith("/amend-algos") and data["newSlOrdPx"] == "-1"
                active[data["algoId"]].update(
                    sz=data["newSz"], slTriggerPx=data["newSlTriggerPx"]
                )
                return [data]
            active[data["orderId"]].update(data)
            return data
        serial += 1
        oid = str(serial)
        if venue == "binance":
            assert call.path.endswith("/algoOrder") and data["type"] == "STOP_MARKET"
            assert data["workingType"] == "MARK_PRICE" and data["reduceOnly"] == "true"
            active[oid] = {**data, "algoId": oid, "orderType": data["type"]}
            return {"algoId": oid}
        if venue == "gate":
            assert (
                call.path.endswith("/price_orders") and data["initial"]["reduce_only"]
            )
            assert data["trigger"]["rule"] == data["trigger"]["price_type"] == 1
            assert data["initial"]["size"] > 0
            active[oid] = {**data, "id": oid, "create_time": _NOW}
            return {"id": oid}
        if venue == "bybit":
            assert (
                "orderFilter" not in data
                and data["triggerDirection"] == 1
                and data["reduceOnly"]
            )
            active[oid] = {**data, "orderId": oid, "orderStatus": "Untriggered"}
            return {"orderId": oid}
        assert (
            call.path.endswith("/order-algo")
            and data["slOrdPx"] == "-1"
            and data["reduceOnly"]
        )
        active[oid] = {**data, "algoId": oid, "posSide": "net"}
        return [{"algoId": oid}]

    client = _Wire(venue, respond).client()
    ack = client.place_order(
        symbol=_SYMBOL, qty=0.012, side="buy", order_type="stop_market", stop_loss=60000
    )
    (stop,) = client.unfilled_strategy_orders()
    assert (
        stop["posSide"] == "short"
        and stop["slOrderType"] == "market"
        and stop["slTriggerBy"] == "mark"
    )
    assert stop["stopLoss"] == "60000" and stop["qty"] == "0.012"
    client.modify_strategy_order(order_id=ack["orderId"], qty=0.01, stop_loss=61000)
    (stop,) = client.unfilled_strategy_orders()
    assert stop["qty"] == "0.01" and stop["stopLoss"] == "61000"
    client.cancel_strategy_order(order_id=stop["orderId"])
    assert not client.unfilled_strategy_orders()


@pytest.mark.parametrize("venue", ("binance", "gate"))
@pytest.mark.parametrize(
    ("strategy_id", "reducing"), [(55, True), (56, True), (55, False)]
)
def test_separate_protection_requires_matching_reduce_only_stop(
    venue: str, strategy_id: int, reducing: bool
) -> None:
    def respond(call: _Call) -> Any:
        if call.path.endswith("/userTrades"):
            return [{"qty": "0.01", "commission": "0.1", "commissionAsset": "USDT"}]
        if call.path.endswith("/order"):
            return {
                "symbol": _SYMBOL,
                "orderId": 42,
                "origQty": "0.012",
                "executedQty": "0.01",
                "side": "SELL",
                "status": "EXPIRED",
                "avgPrice": "50000",
            }
        if call.path.endswith(("/orders", "/orders/42")):
            return {
                "contract": "BTC_USDT",
                "id": 42,
                "size": -120,
                "left": -20,
                "fee": "0.1",
                "status": "finished",
                "fill_price": "50000",
            }
        if call.method == "POST":
            if venue == "gate":
                assert call.body["initial"]["size"] == 100
                return {"id": 55}
            assert call.params["quantity"] == "0.01"
            return {"algoId": 55}
        if venue == "gate":
            return [
                {
                    "id": strategy_id,
                    "initial": {
                        "contract": "BTC_USDT",
                        "size": 100,
                        "price": "0",
                        "reduce_only": reducing,
                    },
                    "trigger": {"price": "60000", "price_type": 1, "rule": 1},
                }
            ]
        return [
            {
                "algoId": strategy_id,
                "symbol": _SYMBOL,
                "quantity": "0.01",
                "triggerPrice": "60000",
                "side": "BUY",
                "workingType": "MARK_PRICE",
                "orderType": "STOP_MARKET",
                "reduceOnly": reducing,
            }
        ]

    client = _Wire(venue, respond).client()
    client.place_order(
        symbol=_SYMBOL,
        qty=0.012,
        side="sell",
        order_type="limit",
        price=50000,
        time_in_force="ioc",
        stop_loss=60000,
    )
    row = client.order_info(order_id="42")
    assert row["orderStatus"] == "cancelled" and row["cumExecQty"] == "0.01"
    if strategy_id == 55 and reducing:
        assert (
            row["stopLoss"] == "60000"
            and row["slTriggerBy"] == "mark"
            and row["slOrderType"] == "market"
        )
    else:
        assert not row.get("stopLoss")
    if not reducing:
        with pytest.raises(ValueError, match="only protective"):
            client.modify_strategy_order(order_id="55", stop_loss=59999)


@pytest.mark.parametrize("venue", (*_VENUES, "bitget"))
def test_paper_book_maker_ioc_and_triggered_close(venue: str) -> None:
    client = DryRunVenueTradingClient(
        venue, contracts={_SYMBOL: _META[venue]}, orderbook={_SYMBOL: (49999, 50001)}
    )
    client.set_leverage(_SYMBOL, 4)
    for tif, px in (("post_only", 50001), ("ioc", 49999)):
        ack = client.place_order(
            symbol=_SYMBOL,
            qty=0.012,
            side="buy",
            order_type="limit",
            time_in_force=tif,
            price=px,
        )
        assert client.order_info(order_id=ack["orderId"])["orderStatus"] == "cancelled"
    ack = client.place_order(
        symbol=_SYMBOL,
        qty=0.012,
        side="sell",
        order_type="limit",
        price=50001,
        time_in_force="post_only",
        stop_loss=60000,
        client_oid="a20paper",
    )
    assert len(client.unfilled_orders()) == 1 and not client.current_positions()
    client.set_book(_SYMBOL, 50001, 50002)
    assert _signed_position_qty(client.current_positions()[0]) == -0.012
    detail = client.order_info(client_oid="a20paper")
    assert detail["orderId"] == ack["orderId"] and detail["avgPrice"] == "50001"
    assert _fee_from_detail(detail)[0] == pytest.approx(
        0.012 * 50001 * float(client.fee_rate()["makerFeeRate"])
    )
    assert client.unfilled_strategy_orders()[0]["stopLoss"] == "60000"
    client.set_book(_SYMBOL, 60000, 60001)
    assert not client.current_positions() and not client.unfilled_strategy_orders()
    assert _account_equity(client.account_assets()) < 880


@pytest.mark.parametrize("venue", ("gate", "okx"))
def test_short_position_and_market_close_in_native_contracts(venue: str) -> None:
    def respond(call: _Call) -> Any:
        if call.method == "GET":
            if venue == "gate":
                return [
                    {
                        "contract": "BTC_USDT",
                        "size": -122,
                        "leverage": "4",
                        "margin": "200",
                        "entry_price": "51000",
                        "mark_price": "50000",
                        "unrealised_pnl": "12.2",
                    }
                ]
            return [
                {
                    "instId": "BTC-USDT-SWAP",
                    "pos": "-6.1",
                    "posSide": "net",
                    "lever": "4",
                    "mgnMode": "isolated",
                    "margin": "200",
                    "avgPx": "51000",
                    "markPx": "50000",
                    "upl": "12.2",
                }
            ]
        if venue == "gate":
            assert call.body["size"] == 122 and call.body["reduce_only"] is True
        else:
            assert (
                call.body["side"] == "buy"
                and call.body["sz"] == "6.1"
                and call.body["reduceOnly"] is True
            )
        return _ack(venue)

    client = _Wire(venue, respond).client()
    (pos,) = client.current_positions()
    assert _signed_position_qty(pos) == -0.0122 and pos["unrealizedPL"] == "12.2"
    assert pos["marginMode"] == "isolated" and pos["markPrice"] == "50000"
    assert isinstance(client, (GatePrivateClient, OKXPrivateClient))
    client.close_position(
        symbol=pos["symbol"], qty=float(pos["total"]), pos_side=pos["holdSide"]
    )


@pytest.mark.parametrize("venue", _VENUES)
def test_readonly_fee_rates(venue: str) -> None:
    def respond(call: _Call) -> Any:
        assert call.method == "GET"
        if venue == "binance":
            return {"makerCommissionRate": "0.0002", "takerCommissionRate": "0.0005"}
        if venue == "gate":
            return {"BTC_USDT": {"maker_fee": "0.0002", "taker_fee": "0.0005"}}
        if venue == "bybit":
            return {"list": [{"makerFeeRate": "0.0002", "takerFeeRate": "0.0005"}]}
        return [{"makerU": "-0.0002", "takerU": "-0.0005"}]

    client = _Wire(venue, respond).client(enabled=False)
    assert isinstance(
        client,
        (BinancePrivateClient, GatePrivateClient, BybitPrivateClient, OKXPrivateClient),
    )
    assert client.fee_rate(symbol=_SYMBOL) == {
        "makerFeeRate": "0.0002",
        "takerFeeRate": "0.0005",
    }


def test_bybit_unified_mode_checked_before_leverage() -> None:
    def respond(call: _Call) -> Any:
        if call.method == "GET":
            assert call.path.endswith("/account/info")
            return {"marginMode": "ISOLATED_MARGIN", "unifiedMarginStatus": 5}
        assert call.path.endswith("/set-leverage")
        assert call.body["buyLeverage"] == call.body["sellLeverage"] == "4"
        return 200, {"retCode": 110043, "retMsg": "Leverage not modified"}

    wire = _Wire("bybit", respond)
    wire.client().set_leverage(_SYMBOL, 4)
    assert len(wire.calls) == 2
    client, request = _adapter("bybit", {})
    with pytest.raises(ValueError):
        client.set_leverage(_SYMBOL, 4)
    assert request.call_count == 1


def test_fail_closed_api_errors_and_missing_fee_evidence() -> None:
    wire = _Wire("okx", lambda _: [{"sCode": "51008", "sMsg": "insufficient margin"}])
    with pytest.raises(VenueAPIError, match="51008"):
        wire.client().place_order(symbol=_SYMBOL, qty=0.012, side="buy")
    assert len(wire.calls) == 1
    wire = _Wire("binance", lambda _: (400, {"code": -4047, "msg": "open orders"}))
    with pytest.raises(VenueAPIError, match="-4047"):
        wire.client().set_leverage(_SYMBOL, 4)
    assert len(wire.calls) == 1
    wire = _Wire(
        "bybit",
        lambda c: (
            {"list": []}
            if c.path.endswith("execution/list")
            else {
                "list": [
                    {
                        "symbol": _SYMBOL,
                        "orderId": "42",
                        "orderStatus": "Filled",
                        "qty": "1",
                        "cumExecQty": "1",
                        "side": "Buy",
                    }
                ]
            }
        ),
    )
    receipt = wire.client(enabled=False).order_info(order_id="42")
    assert receipt["orderStatus"] == "filled" and receipt["cumExecQty"] == "1"
    assert (
        receipt["fee_pending"] and receipt["fee"] is None and not receipt["feeDetail"]
    )


def _adapter(
    venue: str, *responses: Any, meta: dict[str, Row] | None = None
) -> tuple[private._Private, Mock]:
    client = _Wire(venue, lambda _: pytest.fail("unexpected transport")).client(
        contracts=meta
    )
    assert isinstance(client, private._Private)
    request = Mock(side_effect=responses)
    setattr(client, "_request", request)
    return client, request


@pytest.mark.parametrize("venue", ("bybit", "binance", "gate", "okx"))
@pytest.mark.parametrize("multiplier", [1000, 10000, 1000000])
def test_raw_and_public_bundle_orders_agree(venue: str, multiplier: int) -> None:
    symbol = "MOGUSDT"
    native = (
        str(multiplier)
        + "MOG"
        + {"gate": "_USDT", "okx": "-USDT-SWAP"}.get(venue, "USDT")
    )
    raw: Row = {
        "symbol": native,
        "qtyStep": "1",
        "quanto_multiplier": "1",
        "ctVal": "1",
        "ctMult": "1",
    }
    meta = public._contract(venue, raw, native, active=True, step=1, minimum=1, tick=0)
    for instrument in (raw, meta):
        client = DryRunVenueTradingClient(venue, contracts={symbol: instrument})
        c = client._contract(symbol)
        assert c.price("0.000001", "buy") == Decimal(multiplier) / 1000000
        assert c.size(12 * multiplier, market=True) == 12
    with pytest.raises(ValueError, match="divisor"):
        _adapter(venue, meta={symbol: {**raw, "price_divisor": 1}})


def test_bybit_raw_mog_wire_quantity_and_price() -> None:
    native = "1000000MOGUSDT"
    client, request = _adapter(
        "bybit",
        {"marginMode": "ISOLATED_MARGIN"},
        {"list": [{"symbol": native, "positionIdx": 0}]},
        {"orderId": "7"},
        meta={
            "MOGUSDT": {
                "symbol": native,
                "qtyStep": "1",
                "minOrderQty": "1",
                "tickSize": ".01",
            }
        },
    )
    client.place_order(
        symbol="MOGUSDT", qty=12000000, side="buy", price=0.000001, order_type="limit"
    )
    assert request.call_args.kwargs["body"]["qty"] == "12"
    assert request.call_args.kwargs["body"]["price"] == "1"


@pytest.mark.parametrize(
    "venue,raw,n,qty",
    [
        ("gate", {"quanto_multiplier": ".0003"}, 5, 0.0015),
        ("okx", {"ctVal": ".7", "ctMult": ".1"}, 1, 0.07),
    ],
)
def test_contract_round_trips_do_not_lose_or_create_lots(
    venue: str, raw: Row, n: int, qty: float
) -> None:
    c = _adapter(venue, meta={_SYMBOL: raw})[0]._contract(_SYMBOL)
    assert c.size(qty) == n
    if n > 1:
        assert c.size("0.0014999999999999998") == n - 1
    else:
        with pytest.raises(ValueError, match="minimum"):
            c.size("0.06999999999999999")


@pytest.mark.parametrize(
    "venue,raw",
    [
        (
            "binance",
            {
                "filters": [
                    {"filterType": "LOT_SIZE", "stepSize": ".01", "maxQty": "20"},
                    {"filterType": "MARKET_LOT_SIZE", "stepSize": ".1", "maxQty": "10"},
                ]
            },
        ),
        (
            "bybit",
            {
                "lotSizeFilter": {
                    "qtyStep": ".1",
                    "maxOrderQty": "20",
                    "maxMktOrderQty": "10",
                }
            },
        ),
        ("okx", {"lotSz": ".1", "ctVal": "1", "maxLmtSz": "20", "maxMktSz": "10"}),
        ("gate", {"quanto_multiplier": "1", "order_size_max": "10"}),
    ],
)
def test_maximum_size_rejected_before_submission(venue: str, raw: Row) -> None:
    client, request = _adapter(venue, meta={_SYMBOL: raw})
    if venue == "binance":
        c = client._contract(_SYMBOL)
        assert c.size(0.19) == Decimal(".19") and c.size(0.19, market=True) == Decimal(
            ".1"
        )
    for kind, qty in (("market", 11), ("limit", 21)):
        with pytest.raises(ValueError, match="maximum"):
            client.place_order(
                symbol=_SYMBOL, side="buy", qty=qty, order_type=kind, price=100
            )
    request.assert_not_called()


def _order_row(venue: str, client: str = "", *, filled: bool = False) -> Row:
    if venue == "binance":
        return dict(
            symbol=_SYMBOL,
            orderId=7,
            clientOrderId=client,
            side="BUY",
            origQty="2",
            executedQty="1" if filled else "0",
            status="PARTIALLY_FILLED" if filled else "NEW",
            avgPrice="100",
        )
    if venue == "gate":
        return dict(
            contract="BTC_USDT",
            id=7,
            text=client,
            size=20000,
            left=10000 if filled else 20000,
            status="open",
            fill_price="100",
        )
    if venue == "bybit":
        return dict(
            symbol=_SYMBOL,
            orderId="7",
            orderLinkId=client,
            side="Buy",
            qty="2",
            cumExecQty="1" if filled else "0",
            orderStatus="PartiallyFilled" if filled else "New",
            avgPrice="100",
        )
    return dict(
        instId="BTC-USDT-SWAP",
        ordId="7",
        tdMode="isolated",
        posSide="net",
        clOrdId=client,
        side="buy",
        sz="1000",
        accFillSz="500" if filled else "0",
        state="partially_filled" if filled else "live",
        avgPx="100",
    )


@pytest.mark.parametrize("venue", _VENUES)
def test_restart_maps_all_order_views(venue: str) -> None:
    logical = "a20" + "a" * 37
    wire = private.wire_client_oid(venue, logical)
    assert wire != logical and wire == private._wire_id(venue, logical)
    raw = _order_row(venue, wire)
    page: Any = {"list": [raw]} if venue == "bybit" else [raw]
    client, _ = _adapter(
        venue,
        page if venue in {"bybit", "okx"} else raw,
        page,
        page,
        *([{"list": []}] if venue == "bybit" else []),
    )
    client.register_client_oid_map(iter([logical]))
    for row in (
        client.order_info(order_id="7"),
        *client.unfilled_orders(),
        *client.order_history(),
    ):
        assert row["clientOid"] == logical
    paper = DryRunVenueTradingClient(venue)
    paper.register_client_oid_map([logical])
    assert paper._client_id(wire) == logical
    if venue != "gate":
        with pytest.raises(ValueError, match="collision"):
            client.register_client_oid_map([wire])


def test_symbol_scoped_history_and_ambiguous_id() -> None:
    first = _order_row("binance")
    second = dict(first, symbol="ETHUSDT")
    client, _ = _adapter(
        "binance", [first, first], [second], second, meta={_SYMBOL: {}, "ETHUSDT": {}}
    )
    assert {r["symbol"] for r in client.order_history()} == {_SYMBOL, "ETHUSDT"}
    with pytest.raises(ValueError, match="ambiguous"):
        client.order_info(order_id="7")
    assert client.order_info(order_id="7", symbol="ETHUSDT")["symbol"] == "ETHUSDT"
    assert _adapter("gate")[0]._client_id("web") == ""


@pytest.mark.parametrize("venue", _VENUES)
def test_partial_status_survives_late_fees_and_cancellation(venue: str) -> None:
    row = _order_row(venue, filled=True)
    lookup: Any = {"bybit": {"list": [row]}, "okx": [row]}.get(venue, row)
    responses: list[Any] = [lookup]
    if venue != "okx":
        responses.append({"list": []} if venue == "bybit" else [])
    responses.append([row] if venue == "okx" else row)
    client, request = _adapter(venue, *responses)
    info = client.order_info(order_id="7")
    assert (info["orderStatus"], info["cumExecQty"], info["avgPrice"]) == (
        "partially_filled",
        "1",
        "100",
    )
    assert info["fee_pending"] and not info["fee_reconciled"] and info["fee"] is None
    assert client.cancel_order(order_id="7")["orderId"] == "7"
    assert request.call_args.args[0] in {"POST", "DELETE"}


def test_fee_evidence_deduplicates_and_keeps_mixed_assets() -> None:
    row = _order_row("binance", filled=True)
    trade = dict(orderId=7, id=1, qty=".5", commission=".1", commissionAsset="USDT")
    other = dict(trade, id=2, commission="-.001", commissionAsset="BNB")
    client, _ = _adapter(
        "binance",
        row,
        [trade, trade],
        row,
        [trade, trade, other],
        row,
        [dict(trade, qty=1, commissionAsset="")],
        row,
        [{"qty": 1, "commission": ".1"}],
    )
    assert client.order_info(order_id="7")["fee_pending"]
    info = client.order_info(order_id="7")
    assert info["fee"] == "0.1" and info["unvalued_fees"] == {"BNB": -0.001}
    assert info["fee_usdt"] == 0.1 and info["fee_valuation_incomplete"]
    assert len(info["feeDetail"]) == 2 and not info["fee_pending"]
    for _ in range(2):
        assert client.order_info(order_id="7")["fee_pending"]
    gate, _ = _adapter(
        "gate",
        _order_row("gate", filled=True),
        [dict(order_id=7, size=10000, fee="0", point_fee=".25", gt_fee=".03")],
    )
    assert gate.order_info(order_id="7")["unvalued_fees"] == {"POINT": 0.25, "GT": 0.03}


@pytest.mark.parametrize("venue", ["gate", "binance"])
def test_delayed_standalone_stop_tracks_cumulative_fills(venue: str) -> None:
    active: dict[str, Row] = {}
    submitted: list[int] = []
    filled = 0

    def respond(call: _Call) -> Any:
        if call.path.endswith(("/userTrades", "/my_trades")):
            return []
        if call.path.endswith(("/order", "/orders", "/orders/7")):
            if venue == "binance":
                return dict(
                    symbol=_SYMBOL,
                    orderId=7,
                    side="SELL",
                    origQty=2,
                    executedQty=filled,
                    avgPrice=100,
                    status="FILLED" if filled == 2 else "NEW",
                )
            return dict(
                id=7,
                contract="BTC_USDT",
                size=-20000,
                left=(filled - 2) * 10000,
                fill_price=100,
                status="finished" if filled == 2 else "open",
            )
        if call.method == "GET":
            return list(active.values())
        if call.method == "DELETE":
            oid = (
                call.params["algoId"]
                if venue == "binance"
                else call.path.split("/")[-1]
            )
            assert len(active) == 2
            del active[oid]
            return {}
        oid = str(100 + len(submitted))
        if venue == "binance":
            assert call.path.endswith("/algoOrder")
            submitted.append(int(call.params["quantity"]))
            active[oid] = dict(call.params, algoId=oid, orderType="STOP_MARKET")
            return {"algoId": oid}
        assert call.path.endswith("/price_orders")
        submitted.append(call.body["initial"]["size"] // 10000)
        active[oid] = dict(call.body, id=oid, create_time=_NOW)
        return {"id": oid}

    client = _Wire(venue, respond).client()
    ack = client.place_order(symbol=_SYMBOL, qty=2, side="sell", stop_loss=120)
    assert ack["protection_pending"] and not active
    for filled in (1, 1, 2, 2):
        info = client.order_info(order_id="7")
        assert (
            info["fee_pending"]
            and not info["protection_pending"]
            and info["stopLoss"] == "120"
        )
        (stop,) = client.unfilled_strategy_orders()
        assert stop["atlas20_owned"] and int(stop["qty"]) == filled
    assert submitted == [1, 2]


@pytest.mark.parametrize("venue", ["gate", "binance"])
def test_trigger_ack_alone_does_not_confirm_stop(venue: str) -> None:
    client, request = _adapter(venue, {"id": "7", "algoId": "7"}, [])
    with pytest.raises(ValueError, match="unconfirmed"):
        client.place_order(
            symbol=_SYMBOL, side="buy", order_type="stop_market", stop_loss=120, qty=1
        )
    assert request.call_count == 2


def _okx_stop(**overrides: Any) -> Row:
    return {
        "instId": "BTC-USDT-SWAP",
        "algoId": "12",
        "tdMode": "isolated",
        "posSide": "net",
        "side": "buy",
        "reduceOnly": True,
        "sz": "500",
        "slTriggerPx": "120",
        "slOrdPx": "-1",
        "slTriggerPxType": "mark",
        **overrides,
    }


@pytest.mark.parametrize(
    "error", [{"failCode": "51020"}, {"state": "failed"}, {"state": "canceled"}]
)
def test_okx_failed_attachment_is_never_confirmation(error: Row) -> None:
    raw = dict(
        _order_row("okx", filled=True),
        side="sell",
        state="filled",
        sz="500",
        attachAlgoOrds=[_okx_stop(**error)],
    )
    client, request = _adapter("okx", [raw])
    info = client.order_info(order_id="7")
    assert info["cumExecQty"] == "1" and "stopLoss" not in info
    assert request.call_count == 1


@pytest.mark.parametrize(
    "changes",
    [
        {},
        {"sz": "499"},
        {"slTriggerPx": "120.1"},
        {"side": "sell"},
        {"algoId": "13"},
        {"slTriggerPxType": "last"},
        {"reduceOnly": False},
    ],
)
def test_okx_attached_stop_needs_exact_live_readback(changes: Row) -> None:
    raw = dict(
        _order_row("okx", filled=True),
        side="sell",
        state="filled",
        sz="500",
        attachAlgoOrds=[_okx_stop()],
    )
    client, _ = _adapter("okx", [raw], [_okx_stop(**changes)])
    assert (client.order_info(order_id="7").get("stopLoss") == "120") == (not changes)


def test_all_pending_okx_algos_are_visible_and_foreign_cleanup_is_blocked() -> None:
    pages = [
        [_okx_stop(algoClOrdId="manual")],
        [{"algoId": "13"}],
        [{"algoId": "14"}],
        [{"algoId": "15"}],
    ]
    client, request = _adapter("okx", *(pages * 3))
    rows = client.unfilled_strategy_orders()
    assert [call.kwargs["params"]["ordType"] for call in request.call_args_list] == [
        "conditional",
        "trigger",
        "oco",
        "move_order_stop",
    ]
    assert len(rows) == 4 and all(not r["atlas20_owned"] for r in rows)
    assert all(not r["reduceOnly"] and r["strategyType"] == "trigger" for r in rows[1:])
    with pytest.raises(ValueError, match="foreign"):
        client.cancel_strategy_order(order_id="12")
    with pytest.raises(ValueError, match="foreign"):
        client.modify_strategy_order(order_id="12", qty=2)
    assert all(call.args[0] == "GET" for call in request.call_args_list)
    client, _ = _adapter("okx", [], [], [], ValueError("missing algo page"))
    with pytest.raises(ValueError, match="missing algo page"):
        client.unfilled_strategy_orders()


@pytest.mark.parametrize("venue", _VENUES)
def test_verified_crossed_closes_only(venue: str) -> None:
    client, request = _adapter(venue, _ack(venue))
    with pytest.raises(ValueError, match="isolated"):
        client.place_order(symbol=_SYMBOL, qty=0.012, side="buy", margin_mode="crossed")
    with pytest.raises(ValueError, match="conflicts"):
        client.place_order(
            symbol=_SYMBOL,
            qty=0.012,
            side="buy",
            margin_mode="crossed",
            pos_side="long",
            reduce_only=True,
        )
    request.assert_not_called()
    client.place_order(
        symbol=_SYMBOL,
        qty=0.012,
        side="sell",
        pos_side="long",
        reduce_only=True,
        margin_mode="crossed",
    )
    params = request.call_args.kwargs
    data = params.get("params") or params["body"]
    assert data.get("reduceOnly", data.get("reduce_only")) in {True, "true"}
    if venue == "okx":
        assert data["tdMode"] == "cross"


def test_inactive_okx_position_can_close_in_held_mode() -> None:
    position = {"instId": "BTC-USDT-SWAP", "pos": "6", "mgnMode": "cross", "lever": "4"}
    meta = dict(_META["okx"], state="suspend")
    client, request = _adapter("okx", [position], _ack("okx"), meta={_SYMBOL: meta})
    assert client.current_positions()[0]["marginMode"] == "cross"
    with pytest.raises(ValueError, match="inactive"):
        client.place_order(symbol=_SYMBOL, qty=0.012, side="buy")
    client.close_position(symbol=_SYMBOL, qty=0.012)
    assert request.call_args.kwargs["body"]["tdMode"] == "cross"


@pytest.mark.parametrize("mode", ["REGULAR_MARGIN", "PORTFOLIO_MARGIN", ""])
def test_bybit_unknown_or_crossed_account_cannot_increase_risk(mode: str) -> None:
    raw = {"marginMode": mode}
    client, request = _adapter("bybit", raw, {"userID": "1"}, raw)
    assert client.account_info()["marginMode"] == ("crossed" if mode else "unknown")
    with pytest.raises(ValueError, match="isolated"):
        client.place_order(
            symbol=_SYMBOL, side="buy", qty=0.012, margin_mode="isolated"
        )
    assert all(call.args[0] == "GET" for call in request.call_args_list)


def test_bybit_modes_are_scoped_to_symbol_and_empty_hedge_leg() -> None:
    rows = [
        {
            "symbol": _SYMBOL,
            "positionIdx": i,
            "size": "0",
            "side": "",
            "leverage": i * 2,
        }
        for i in (1, 2)
    ]
    client, request = _adapter(
        "bybit",
        {"list": rows},
        {"marginMode": "ISOLATED_MARGIN"},
        {"list": [{"symbol": "ETHUSDT", "positionIdx": 0}]},
        meta={
            _SYMBOL: _META["bybit"],
            "ETHUSDT": dict(_META["bybit"], symbol="ETHUSDT"),
        },
    )
    configs = client.account_settings()["symbolConfigList"]
    assert {row["posSide"]: row["leverage"] for row in configs} == {
        "long": 2,
        "short": 4,
    }
    with pytest.raises(ValueError, match="mixed"):
        client.place_order(symbol="ETHUSDT", side="buy", qty=1)
    assert request.call_args.kwargs["params"]["symbol"] == "ETHUSDT"
    assert all(call.args[0] == "GET" for call in request.call_args_list)


def test_binance_hedge_config_preserves_empty_position_side() -> None:
    client, _ = _adapter(
        "binance",
        [
            dict(
                symbol=_SYMBOL,
                positionAmt="0",
                positionSide=leg,
                marginType="isolated",
                leverage=lev,
            )
            for leg, lev in (("LONG", 2), ("SHORT", 4))
        ],
    )
    configs = client.account_settings()["symbolConfigList"]
    assert {r["posSide"]: r["leverage"] for r in configs} == {"long": 2, "short": 4}


def test_gate_history_validates_milliseconds_and_pages_before_filtering() -> None:
    raw = dict(_order_row("gate"), status="finished", create_time=1699999999)
    client, request = _adapter(
        "gate",
        [dict(raw, finish_time=1699999999), dict(raw, finish_time=1700000001)],
        [dict(raw, id=8, finish_time_ms=1700000002001)],
    )
    result = client.order_history(
        start_time_ms=1700000000001, end_time_ms=1700000002000, limit=2
    )
    assert len(result) == 1 and result[0]["updatedTime"] == 1700000001000
    assert result[0]["createdTime"] == 1699999999000
    assert (
        request.call_args.args[1].endswith("/orders_timerange")
        and request.call_args.kwargs["params"]["offset"] == 2
    )
    client, _ = _adapter(
        "gate", [_order_row("gate", filled=True) | {"status": "finished"}]
    )
    with pytest.raises(ValueError, match="timestamp"):
        client.order_history(start_time_ms=1)


@pytest.mark.parametrize("venue", ("bybit", "okx"))
def test_history_paginates_raw_non_usdt_pages_or_fails_closed(venue: str) -> None:
    first: Any
    second: Any
    if venue == "okx":
        first = [{"instId": "BTC-USD-SWAP", "ordId": str(i)} for i in range(100)]
        second = [_order_row(venue)]
    else:
        first = {"list": [{"symbol": "BTCUSDC"}] * 50, "nextPageCursor": "next"}
        second = {"list": [_order_row(venue)]}
    client, request = _adapter(
        venue, first, second, *([{"list": []}] if venue == "bybit" else [])
    )
    assert [r["orderId"] for r in client.order_history_all()] == ["7"]
    assert request.call_count == (3 if venue == "bybit" else 2)
    client, _ = _adapter(venue, first, first)
    with pytest.raises(ValueError, match="advancing"):
        client.order_history()
    clipped = (
        [{"instId": "BTC-USD-SWAP"}] * 100
        if venue == "okx"
        else {"list": first["list"]}
    )
    if venue == "bybit":
        assert not _adapter(venue, clipped, {"list": []})[0].order_history()
    else:
        with pytest.raises(ValueError, match="advancing"):
            _adapter(venue, clipped)[0].order_history()


def _gate_stop() -> Row:
    return dict(
        id="5",
        create_time=_NOW - 604799,
        initial=dict(contract="BTC_USDT", size=10, price="0", reduce_only=True),
        trigger=dict(price=120, price_type=1, rule=1, expiration=604800),
    )


def test_gate_close_all_direction_expiry_and_funding() -> None:
    row = _gate_stop()
    row["initial"].update(size=0, close=True, auto_size="close_short")
    row["order_type"] = "close-short-position"
    pos = dict(
        contract="BTC_USDT",
        size=-10,
        leverage=4,
        pnl_fund="-2",
        position_id=8,
        open_time=100,
    )
    client, _ = _adapter(
        "gate", [row], [pos], [pos], [dict(pos, time=200, side="short")]
    )
    (stop,) = client.unfilled_strategy_orders()
    assert (stop["side"], stop["posSide"], stop["qty"], stop["strategyType"]) == (
        "buy",
        "short",
        "0.001",
        "stop_loss",
    )
    assert stop["closeAll"] and stop["expiration"] == 604800 and stop["expiring"]
    assert stop["expiresAt"] == int((_NOW + 1) * 1000)
    (position,) = client.current_positions()
    assert (
        position["totalFunding"] == "-2"
        and position["positionId"] == "8"
        and position["createdTime"] == 100000
    )
    (closed,) = client.position_history(start_time_ms=150000, end_time_ms=250000)
    assert closed["totalFunding"] == "-2" and closed["updatedTime"] == 200000


def test_okx_cycle_funding_and_unknown_funding_are_distinct() -> None:
    raw = dict(
        instId="BTC-USDT-SWAP",
        pos="-1",
        posSide="short",
        lever=4,
        posId="55",
        cTime="10",
        uTime="20",
        mgnMode="isolated",
    )
    client, _ = _adapter("okx", [raw], [dict(raw, fundingFee="-.01")])
    assert client.current_positions()[0]["totalFunding"] is None
    closed = client.position_history(start_time_ms=12, end_time_ms=21)[0]
    assert closed["totalFunding"] == "-0.01" and closed["positionId"] == "55"


@pytest.mark.parametrize("venue", _VENUES)
def test_strategy_order_history_has_triggered_stop_evidence(venue: str) -> None:
    raw: Any
    if venue == "gate":
        raw = [dict(_gate_stop(), finish_time=100, finish_as="succeeded", trade_id="9")]
    elif venue == "okx":
        raw = [_okx_stop(state="effective", triggerTime="100000", ordId="9")]
    elif venue == "bybit":
        raw = {
            "list": [
                dict(
                    symbol=_SYMBOL,
                    side="Buy",
                    orderId="9",
                    triggerBy="MarkPrice",
                    orderType="Market",
                    triggerDirection=1,
                    triggerPrice=120,
                    reduceOnly=True,
                    qty=1,
                    orderStatus="Filled",
                    updatedTime="100000",
                )
            ]
        }
    else:
        raw = [
            dict(
                symbol=_SYMBOL,
                algoId="5",
                side="BUY",
                quantity="1",
                triggerPrice=120,
                workingType="MARK_PRICE",
                orderType="STOP_MARKET",
                reduceOnly=True,
                algoStatus="FINISHED",
                actualOrderId="9",
                triggerTime=100000,
            )
        ]
    client, _ = _adapter(venue, raw, *([[], []] if venue == "okx" else []))
    (stop,) = client.strategy_order_history(start_time_ms=99000, end_time_ms=100001)
    assert stop["status"] == "success" and stop["executeOrderId"] == "9"
    assert (
        stop["symbol"] == _SYMBOL
        and stop["posSide"] == "short"
        and stop["side"] == "buy"
    )
    assert stop["stopLoss"] == "120" and int(stop["updatedTime"]) == 100000


def test_gate_signs_ordered_unescaped_fields_but_transmits_encoded_query() -> None:
    wire = _Wire("gate", lambda _: [])
    client = wire.client(enabled=False)
    assert isinstance(client, GatePrivateClient)
    client._request(
        "GET", "/probe", params={"q": "a+b /c", "absent": None, "symbol": "BTC_USDT"}
    )
    (call,) = wire.calls
    assert call.query == "q=a%2Bb+%2Fc&symbol=BTC_USDT"
    signed = "\n".join(
        [
            "GET",
            "/api/v4/probe",
            "q=a+b /c&symbol=BTC_USDT",
            hashlib.sha512(b"").hexdigest(),
            "1700000000",
        ]
    )
    assert (
        call.headers["SIGN"] == hmac.digest(b"secret", signed.encode(), "sha512").hex()
    )


@pytest.mark.parametrize(
    "operation,expected", [("add", "1.2345"), ("remove", "-1.2345")]
)
def test_bybit_margin_floors_magnitude(operation: str, expected: str) -> None:
    client, request = _adapter("bybit", {})
    client.set_margin(_SYMBOL, 1.23456789, operation=operation)
    assert request.call_args.kwargs["body"]["margin"] == expected
    with pytest.raises(ValueError, match="precision"):
        client.set_margin(_SYMBOL, 0.00009, operation=operation)
    assert request.call_count == 1


@pytest.mark.parametrize("free,expected", [(None, "30"), (800, "30"), (12, "12")])
def test_bybit_wallet_caps_available_collateral(
    free: int | None, expected: str
) -> None:
    coin = dict(
        coin="USDT", walletBalance=100, equity=100, locked=70, availableBalance=free
    )
    client, _ = _adapter(
        "bybit", {"list": [dict(totalAvailableBalance=800, coin=[coin])]}
    )
    assert client.account_assets()["available"] == expected


def test_exact_stop_lots_and_price_grid() -> None:
    client, request = _adapter(
        "binance", meta={_SYMBOL: {"qtyStep": 1, "tickSize": ".0000000001"}}
    )
    with pytest.raises(ValueError, match="exact executable"):
        client.place_order(
            symbol=_SYMBOL,
            side="buy",
            qty=999999.999,
            order_type="stop_market",
            stop_loss=1.002e-7,
        )
    request.assert_not_called()
    stop = private._strategy(
        client._contract(_SYMBOL), "7", "", "buy", 999999, 1.002e-7
    )
    assert (
        stop["quantityMultiplier"] == "1" and stop["priceMultiplier"] == "0.0000000001"
    )


def test_paper_margin_reservations_leverage_and_cancel() -> None:
    client = DryRunVenueTradingClient(
        "binance", orderbook={_SYMBOL: (100, 100)}, maker_fee=0.001, taker_fee=0
    )
    ack = client.place_order(
        symbol=_SYMBOL, side="buy", qty=6, order_type="limit", price=99
    )
    assert client.account_assets()["available"] == "405.406"
    with pytest.raises(ValueError, match="insufficient paper margin"):
        client.place_order(
            symbol=_SYMBOL, side="buy", qty=6, order_type="limit", price=99
        )
    client.cancel_order(order_id=ack["orderId"])
    assert client.account_assets()["available"] == "1000"
    client.set_leverage(_SYMBOL, 4)
    client.place_order(symbol=_SYMBOL, side="buy", qty=12, order_type="limit", price=99)
    reserved = client.account_assets()["available"]
    with pytest.raises(ValueError, match="leverage"):
        client.set_leverage(_SYMBOL, 1)
    client.set_book(_SYMBOL, 99, 99)
    assert client.account_assets()["available"] == reserved
    with pytest.raises(ValueError, match="margin adjustment"):
        client.set_margin(_SYMBOL, 296, operation="remove")
    client.set_leverage(_SYMBOL, 2)
    assert client.current_positions()[0]["positionBalance"] == "594"
    with pytest.raises(ValueError, match="leverage"):
        client.set_leverage(_SYMBOL, 1)
    assert client.current_positions()[0]["leverage"] == "2"


def test_paper_stops_retire_when_flat_and_do_not_follow_reopens() -> None:
    client = DryRunVenueTradingClient("binance", orderbook={_SYMBOL: (100, 100)})
    client.place_order(symbol=_SYMBOL, side="sell", qty=1, stop_loss=120)
    assert client.current_positions()[0]["liquidationPrice"] is None
    client.close_position(symbol=_SYMBOL, qty=1, pos_side="short")
    assert not client.unfilled_strategy_orders()
    client.place_order(symbol=_SYMBOL, side="sell", qty=1)
    client.set_book(_SYMBOL, 120, 120)
    assert client.current_positions()[0]["total"] == "1"
    assert client.strategy_order_history()[0]["status"] == "cancelled"


@pytest.mark.parametrize("venue", ["binance", "bybit", "gate", "okx"])
def test_missing_fee_component_preserves_confirmed_usdt_and_fill(venue: str) -> None:
    order = _order_row(venue, filled=True)
    replies: list[Any]
    if venue == "binance":
        trade = dict(orderId=7, qty="0.5", commission="0.1")
        replies = [
            order,
            [dict(trade, id=1, commissionAsset="USDT"), dict(trade, id=2)],
        ]
    elif venue == "bybit":
        trade = dict(orderId="7", execQty="0.5", execFee="0.1")
        replies = [
            {"list": [order]},
            {
                "list": [
                    dict(trade, execId="1", feeCurrency="USDT"),
                    dict(trade, execId="2"),
                ]
            },
        ]
    elif venue == "gate":
        replies = [dict(order, fee="0.1", point_fee=".5", gt_fee="malformed")]
    else:
        replies = [[dict(order, fee="-0.1", feeCcy="USDT", rebate=".01")]]
    client, _ = _adapter(venue, *replies)
    receipt = client.order_info(order_id="7")
    assert receipt["orderStatus"] == "partially_filled" and receipt["cumExecQty"] == "1"
    assert receipt["fee"] == "0.1" and receipt["feeCoin"] == "USDT"
    assert receipt["fee_pending"] and not receipt["fee_reconciled"]
    if venue == "gate":
        assert receipt["unvalued_fees"] == {"POINT": 0.5}


def test_fee_timeout_and_late_trade_do_not_change_terminal_execution() -> None:
    order = dict(_order_row("binance", filled=True), status="FILLED", origQty="1")
    trade = dict(orderId=7, qty=1, commission=".1", commissionAsset="USDT")
    client, _ = _adapter("binance", order, requests.Timeout(), order, [trade])
    pending = client.order_info(order_id="7")
    settled = client.order_info(order_id="7")
    for receipt in (pending, settled):
        assert receipt["orderStatus"] == "filled" and receipt["cumExecQty"] == "1"
    assert pending["fee_pending"] and pending["fee"] is None
    assert settled["fee_reconciled"] and settled["fee"] == "0.1"


@pytest.mark.parametrize("venue", ["gate", "binance"])
def test_finished_standalone_stop_is_not_live_protection(venue: str) -> None:
    stop = (
        dict(_gate_stop(), status="finished")
        if venue == "gate"
        else dict(
            symbol=_SYMBOL,
            algoId="5",
            algoStatus="CANCELED",
            side="BUY",
            quantity=1,
            triggerPrice="120",
            workingType="MARK_PRICE",
            orderType="STOP_MARKET",
            reduceOnly=True,
        )
    )
    client, _ = _adapter(venue, {"id": "5", "algoId": "5"}, [stop])
    with pytest.raises(ValueError, match="pending strategy state"):
        client.place_order(
            symbol=_SYMBOL, side="buy", qty=1, order_type="stop_market", stop_loss=120
        )


@pytest.mark.parametrize("venue", ["gate", "binance", "bybit"])
def test_manual_stops_cannot_be_cancelled_by_shared_symbol(venue: str) -> None:
    raw: Any
    if venue == "gate":
        raw = [_gate_stop()]
    elif venue == "binance":
        raw = [
            dict(
                symbol=_SYMBOL,
                algoId="5",
                clientAlgoId="manual",
                side="BUY",
                quantity="1",
                triggerPrice="120",
                workingType="MARK_PRICE",
                orderType="STOP_MARKET",
                reduceOnly=True,
            )
        ]
    else:
        raw = {
            "list": [
                dict(
                    symbol=_SYMBOL,
                    orderId="5",
                    orderLinkId="manual",
                    side="Buy",
                    qty="1",
                    triggerBy="MarkPrice",
                    triggerDirection=1,
                    triggerPrice="120",
                    orderType="Market",
                    reduceOnly=True,
                )
            ]
        }
    client, request = _adapter(venue, raw, raw, raw)
    assert not client.unfilled_strategy_orders()[0]["atlas20_owned"]
    with pytest.raises(ValueError, match="foreign"):
        client.cancel_strategy_order(order_id="5")
    with pytest.raises(ValueError, match="foreign"):
        client.modify_strategy_order(order_id="5", qty=2)
    assert all(call.args[0] == "GET" for call in request.call_args_list)


def test_bybit_crossed_symbol_overrides_isolated_account_for_entry() -> None:
    position = {"symbol": _SYMBOL, "positionIdx": 0, "marginMode": "REGULAR_MARGIN"}
    client, request = _adapter(
        "bybit", {"marginMode": "ISOLATED_MARGIN"}, {"list": [position]}
    )
    with pytest.raises(ValueError, match="not isolated"):
        client.place_order(symbol=_SYMBOL, side="buy", qty=1, margin_mode="isolated")
    assert all(call.args[0] == "GET" for call in request.call_args_list)


@pytest.mark.parametrize("venue", ["binance", "bybit"])
def test_unverified_cycle_funding_is_explicitly_unavailable(venue: str) -> None:
    client, request = _adapter(venue)
    with pytest.raises(ValueError, match="closed-cycle funding"):
        client.position_history(start_time_ms=1, end_time_ms=2)
    request.assert_not_called()


def test_paper_trigger_closes_once_and_retires_sibling_stop() -> None:
    client = DryRunVenueTradingClient(
        "gate", contracts={_SYMBOL: _META["gate"]}, orderbook={_SYMBOL: (100, 100)}
    )
    client.place_order(symbol=_SYMBOL, side="sell", qty=1, stop_loss=120)
    client.place_order(
        symbol=_SYMBOL, side="buy", qty=1, order_type="stop_market", stop_loss=125
    )
    client.set_book(_SYMBOL, 130, 130)
    assert not client.current_positions() and not client.unfilled_strategy_orders()
    stops = client.strategy_order_history()
    assert sorted(stop["status"] for stop in stops) == ["cancelled", "success"]
    assert len(client.order_history()) == 2


@pytest.mark.parametrize("venue", _VENUES)
def test_exact_wire_recovery_and_no_id_shape_ownership(venue: str) -> None:
    logical = "a20-" + "a" * 45
    client, _ = _adapter(venue)
    wire = client.wire_client_oid(logical)
    assert wire == private.wire_client_oid(venue, logical)
    fake = "a20sl" + "a" * 20
    assert not client._owned(dict(symbol=_SYMBOL, orderId="99", clientOid=fake))
    legacy = ("t-" if venue == "gate" else "") + "legacy47"
    client.register_client_oid_map({logical: legacy})
    assert (
        client._client_id(legacy) == logical
        and client.wire_client_oid(logical) == legacy
    )
    with pytest.raises(ValueError, match="collision"):
        client.register_client_oid_map({"other": legacy})


@pytest.mark.parametrize("venue", ["bybit", "binance"])
def test_missing_grid_blocks_entries_without_transport(venue: str) -> None:
    client, request = _adapter(venue, meta={_SYMBOL: {}})
    for symbol in (_SYMBOL, "MISSINGUSDT"):
        with pytest.raises(ValueError, match="metadata|inactive|grid"):
            client.place_order(symbol=symbol, qty=1, side="buy")
    request.assert_not_called()


def test_gate_decimal_orders_depth_and_fills() -> None:
    meta = dict(
        _META["gate"],
        enable_decimal=True,
        order_size_min="0.1",
        order_size_max="20",
        market_order_size_max="2.5",
        quanto_multiplier="0.01",
    )

    def respond(call: _Call) -> Row:
        assert call.headers.get("X-Gate-Size-Decimal") == "1"
        if call.method == "POST":
            assert call.body["size"] == "-1.2"
            return {"id": "7"}
        return dict(_order_row("gate"), size="-1.2", left="-0.8", fee=".02")

    wire = _Wire("gate", respond)
    client = wire.client(contracts={_SYMBOL: meta})
    client.place_order(symbol=_SYMBOL, qty=0.012, side="sell")
    assert client.order_info(order_id="7")["cumExecQty"] == "0.004"
    for kind in ("market", "stop_market"):
        with pytest.raises(ValueError, match="maximum"):
            client.place_order(
                symbol=_SYMBOL, qty=0.026, side="buy", order_type=kind, stop_loss=120
            )
    assert len(wire.calls) == 2
    trigger = _gate_stop()
    trigger["initial"].update(size=0, amount="0.8")
    assert (
        _adapter("gate", [trigger], meta={_SYMBOL: meta})[0].unfilled_strategy_orders()[
            0
        ]["qty"]
        == "0.008"
    )


@pytest.mark.parametrize("venue", ["binance", "gate"])
def test_net_flat_config_has_no_direction(venue: str) -> None:
    raw = (
        dict(
            symbol=_SYMBOL,
            positionAmt="0",
            positionSide="BOTH",
            marginType="isolated",
            leverage="4",
        )
        if venue == "binance"
        else dict(contract="BTC_USDT", size="0", mode="single", leverage="4")
    )
    config = _adapter(venue, [raw])[0].account_settings()["symbolConfigList"][0]
    assert config["posSide"] is None and config["configSide"] is None


@pytest.mark.parametrize("venue", ["binance", "okx"])
def test_cross_margin_balance_is_optional(venue: str) -> None:
    raw = (
        dict(
            symbol=_SYMBOL,
            positionAmt="-1",
            positionSide="BOTH",
            marginType="cross",
            isolatedWallet="0",
            leverage="4",
        )
        if venue == "binance"
        else dict(
            instId="BTC-USDT-SWAP", pos="-5", mgnMode="cross", margin="", lever="4"
        )
    )
    client, _ = _adapter(venue, [raw], _ack(venue))
    (position,) = client.current_positions()
    assert position["marginMode"] == "cross" and position["positionBalance"] is None
    client.close_position(symbol=_SYMBOL, qty=0.01, pos_side="short")


def test_bybit_margin_and_borrow_counted_once() -> None:
    pos = dict(
        symbol=_SYMBOL,
        positionIdx=0,
        side="Buy",
        size=1,
        positionBalance="0",
        positionIM="10",
        positionIMByMp="12",
        leverage="4",
    )
    coin = dict(
        coin="USDT",
        walletBalance=1000,
        equity=900,
        totalPositionIM=100,
        spotBorrow=100,
        borrowAmount=100,
    )
    client, _ = _adapter(
        "bybit",
        {"list": [pos]},
        {"marginMode": "ISOLATED_MARGIN"},
        {"list": [{"coin": [coin]}]},
    )
    assert client.current_positions()[0]["positionBalance"] == "10"
    assert client.account_assets()["available"] == "800"
    assert client.quantize_margin_amount(47.12345678) == Decimal("47.1234")


@pytest.mark.parametrize(
    "grants,ok",
    [
        ({"Spot": ["SpotTrade"], "ContractTrade": [], "Derivatives": []}, False),
        ({"ContractTrade": ["Order", "Position"]}, True),
        ({"Derivatives": ["DerivativesTrade"]}, True),
        ({}, False),
    ],
)
def test_bybit_actual_key_grants(grants: Row, ok: bool) -> None:
    client, _ = _adapter(
        "bybit",
        {"marginMode": "ISOLATED_MARGIN"},
        {"readOnly": 0, "permissions": grants},
    )
    account = client.account_info()
    assert ("futures" in (account["permissions"] or [])) is ok
    assert (account["permType"] == "read_and_write") is ok


def test_okx_limit_cap_after_rounding_and_group_fee() -> None:
    meta = dict(_META["okx"], maxLmtAmt="100.05", groupId="4")
    row = dict(
        makerU="-.0005",
        takerU="-.001",
        feeGroup=[dict(groupId="4", maker="-.00008", taker="-.0002")],
    )
    client, req = _adapter("okx", [row], _ack("okx"), meta={_SYMBOL: meta})
    assert client.fee_rate() == {"makerFeeRate": "0.00008", "takerFeeRate": "0.0002"}
    assert req.call_args.kwargs["params"] == {"instType": "SWAP", "groupId": "4"}
    with pytest.raises(ValueError, match="notional"):
        client.place_order(
            symbol=_SYMBOL, side="sell", qty=1, order_type="limit", price=100.01
        )
    client.place_order(
        symbol=_SYMBOL, side="buy", qty=1, order_type="limit", price=100.09
    )
    assert req.call_count == 2


def test_okx_per_order_error_survives_envelope() -> None:
    client = _Wire(
        "okx",
        lambda _: (
            200,
            {
                "code": "1",
                "msg": "failed",
                "data": [
                    {"sCode": "51008", "sMsg": "insufficient margin", "ordId": "7"}
                ],
            },
        ),
    ).client()
    with pytest.raises(VenueAPIError, match="51008.*insufficient margin"):
        client.place_order(symbol=_SYMBOL, qty=1, side="buy")


def _bybit_child(**changes: Any) -> Row:
    return dict(
        dict(
            symbol=_SYMBOL,
            orderId="s7",
            orderLinkId="",
            parentOrderLinkId="a20entry",
            side="Buy",
            positionIdx=0,
            reduceOnly=True,
            qty="2",
            leavesQty="1",
            triggerPrice="120",
            triggerBy="MarkPrice",
            triggerDirection=1,
            orderType="Market",
            orderStatus="Untriggered",
        ),
        **changes,
    )


@pytest.mark.parametrize(
    "changes",
    [
        {},
        {"symbol": "ETHUSDT"},
        {"side": "Sell"},
        {"positionIdx": 2},
        {"triggerDirection": 2},
        {"leavesQty": "2"},
        {"reduceOnly": False},
        {"orderType": "Limit"},
        {"triggerBy": "LastPrice"},
        {"triggerPrice": "121"},
        {"parentOrderLinkId": "other"},
        {"orderStatus": "Cancelled"},
    ],
)
def test_bybit_live_child_proves_attachment(
    changes: Row, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(private.time, "sleep", lambda _: None)
    parent = dict(
        _order_row("bybit", "a20entry", filled=True),
        side="Sell",
        stopLoss="120",
        slTriggerBy="MarkPrice",
        positionIdx=0,
    )
    page = {"list": [_bybit_child(**changes)]}
    client, _ = _adapter(
        "bybit", {"list": [parent]}, {"list": []}, {"list": []}, page, page, page
    )
    client.register_client_oid_map(["a20entry"])
    info = client.order_info(order_id="7")
    assert (info.get("slOrderType") == "market") is (not changes)
    assert info["protection_pending"] is bool(changes)
    if not changes:
        assert info["stopOrderId"] == "s7" and info["stopLoss"] == "120"
        assert client.unfilled_strategy_orders()[0]["atlas20_owned"]


def test_okx_child_uses_link_and_live_algo_id() -> None:
    attached = dict(
        attachAlgoId="old",
        attachAlgoClOrdId="a20link",
        slTriggerPx="120",
        slTriggerPxType="mark",
        slOrdPx="-1",
    )
    raw = dict(
        _order_row("okx", "a20entry", filled=True),
        side="sell",
        state="filled",
        sz="500",
        attachAlgoOrds=[attached],
    )
    pending = _okx_stop(algoId="new", algoClOrdId="a20link", state="live")
    client, _ = _adapter("okx", [raw], [pending], [pending], [], [], [])
    client.register_client_oid_map(["a20entry"])
    result = client.order_info(order_id="7")
    assert result["stopOrderId"] == "new" and result["algoId"] == "new"
    assert client.unfilled_strategy_orders()[0]["atlas20_owned"]


@pytest.mark.parametrize("venue", _VENUES)
def test_lost_trigger_ack_recovers_without_second_post(venue: str) -> None:
    active: list[Row] = []

    def respond(call: _Call) -> Any:
        if call.method == "GET":
            if venue == "bybit":
                return {"list": active}
            if venue == "okx" and call.params["ordType"] != "conditional":
                return []
            return active
        if venue == "binance":
            active.append(dict(call.params, algoId="55", orderType="STOP_MARKET"))
        elif venue == "gate":
            active.append(dict(call.body, id="55", create_time=_NOW))
        elif venue == "bybit":
            active.append(dict(call.body, orderId="55", orderStatus="Untriggered"))
        else:
            active.append(dict(call.body, algoId="55", posSide="net"))
        raise requests.Timeout()

    wire = _Wire(venue, respond)
    client = wire.client()

    def submit() -> Row:
        return client.place_order(
            symbol=_SYMBOL,
            side="buy",
            order_type="stop_market",
            qty=1,
            stop_loss=120,
            client_oid="a20stop",
        )

    try:
        submit()
    except VenueAPIError:
        pass
    assert submit()["orderId"] == "55"
    assert len([c for c in wire.calls if c.method == "POST"]) == 1


@pytest.mark.parametrize("state", ["Cancelled", "PartiallyFilledCanceled"])
def test_bybit_cancelled_stop_keeps_actual_execution(state: str) -> None:
    stop = _bybit_child(
        orderStatus=state, cumExecQty=".4", avgPrice="120", updatedTime="1234"
    )
    fill = dict(
        symbol=_SYMBOL,
        orderId="s7",
        execId="x1",
        execQty=".4",
        execFee=".08",
        feeCurrency="USDT",
    )
    client, _ = _adapter(
        "bybit", {"list": [stop]}, {"list": []}, {"list": [fill, fill]}
    )
    (history,) = client.strategy_order_history()
    assert history["status"] == "success" and history["executeOrderId"] == "s7"
    assert history["qty"] == history["origQty"] == "2"
    assert history["cumExecQty"] == history["filledQty"] == "0.4"
    assert history["fee"] == "0.08"
    (matched,), issues = match_venue_stop_fills(
        [history],
        [dict(history, orderStatus="cancelled")],
        known_order_ids=set(),
        venue="bybit",
    )
    assert (matched.requested_size, matched.filled_size) == (2, 0.4)
    assert (matched.action, matched.status) == ("REDUCE", "partially_filled")
    assert issues  # The remaining short still requires protection.
    stop["cumExecQty"] = "0"
    assert (
        _adapter("bybit", {"list": []}, {"list": [stop]})[0].strategy_order_history()[
            0
        ]["status"]
        == "cancelled"
    )


@pytest.mark.parametrize("venue", ["bybit", "binance"])
def test_history_splits_and_exhausts_exact_pages(venue: str) -> None:
    row = _order_row(venue)
    page = {"list": [row]} if venue == "bybit" else [row]
    responses = [page, page] if venue == "bybit" else [page, [], page, []]
    client, req = _adapter(venue, *responses)
    result = client.order_history_all(
        start_time_ms=1, end_time_ms=9 * 86400000, limit=1
    )
    assert len(result) == 1 and result[0]["orderId"] == "7"
    params = [c.kwargs["params"] for c in req.call_args_list]
    assert len(params) == len(responses)
    assert all(p["endTime"] - p["startTime"] < 7 * 86400000 for p in params)
    if venue == "binance":
        assert int(params[1]["orderId"]) == 8
    assert params[-1]["endTime"] == 9 * 86400000 and params[0]["startTime"] == 1


def test_okx_archive_and_pending_boundaries() -> None:
    client, req = _adapter("okx", [])
    client.order_history(start_time_ms=int(_NOW * 1000) - 10 * 86400000)
    assert req.call_args.args[1].endswith("orders-history-archive")
    with pytest.raises(ValueError, match="pending"):
        client.unfilled_orders(start_time_ms=1)


def test_binance_first_id_observation_does_not_steal_other_symbols() -> None:
    first = _order_row("binance")
    second = dict(first, symbol="ETHUSDT")
    client, req = _adapter(
        "binance", first, second, second, meta={_SYMBOL: {}, "ETHUSDT": {}}
    )
    assert client.order_info(order_id="7", symbol=_SYMBOL)["symbol"] == _SYMBOL
    assert client.order_info(order_id="7", symbol="ETHUSDT")["symbol"] == "ETHUSDT"
    client.cancel_order(order_id="7", symbol="ETHUSDT")
    assert req.call_args.kwargs["params"]["symbol"] == "ETHUSDT"


@pytest.mark.parametrize(
    "venue,maker,taker",
    [
        ("gate", "0.00004", "0.0001"),
        ("binance", "0.00012", "0.0003"),
        ("bybit", "0.00012", "0.00033"),
        ("okx", "0.00012", "0.0003"),
        ("bitget", "0.0002", "0.0006"),
    ],
)
def test_paper_fee_schedule(venue: str, maker: str, taker: str) -> None:
    client = DryRunVenueTradingClient(venue, initial_equity=None)
    assert client.fee_rate() == {"makerFeeRate": maker, "takerFeeRate": taker}


def test_paper_restores_then_applies_micro_price_book_once() -> None:
    sym = "PEPEUSDT"
    client = DryRunVenueTradingClient(
        "binance",
        initial_equity=Decimal("1200"),
        orderbook={sym: (0.000004561, 0.000004562)},
    )
    client.place_order(
        symbol=sym, qty=1000000, side="sell", stop_loss=0.0000055, client_oid="a20entry"
    )
    assert client.current_positions()[0]["avgPrice"] == "0.000004561"
    checkpoint = json.loads(json.dumps(client.checkpoint()))
    restored = create_live_trading_client(
        "binance",
        dry_run=True,
        initial_equity=None,
        checkpoint=checkpoint,
        orderbook={sym: (0.0000056, 0.00000561)},
    )
    assert isinstance(restored, DryRunVenueTradingClient)
    assert not restored.current_positions() and not restored.unfilled_strategy_orders()
    assert (
        len(restored.strategy_order_history()) == 1
        and len(restored.order_history()) == 2
    )
    assert 1198 < float(restored.account_assets()["usdtEquity"]) < 1200


def test_binance_inactive_native_ids_are_kept_separately() -> None:
    metas = [
        public._contract(
            "binance", {}, symbol, active=False, step=1, minimum=1, tick=0.01
        )
        for symbol in ("1000000BOBUSDT", "BOBUSDT")
    ]
    client = BinancePrivateClient(environ={}, contracts=metas)
    assert client._contract("BOBUSDT").unit == 1
    assert client._contract("1000000BOBUSDT").unit == 1000000


def test_gate_native_decimal_protection_uses_amount() -> None:
    meta = dict(
        _META["gate"],
        enable_decimal=True,
        order_size_min="0.1",
        quanto_multiplier=".01",
    )
    client, req = _adapter(
        "gate",
        {"id": "5"},
        [
            dict(
                _gate_stop(),
                create_time=_NOW,
                initial=dict(
                    contract="BTC_USDT",
                    size=0,
                    amount="0.8",
                    price="0",
                    reduce_only=True,
                ),
            )
        ],
        meta={_SYMBOL: meta},
    )
    client.place_order(
        symbol=_SYMBOL, qty=0.008, side="buy", order_type="stop_market", stop_loss=120
    )
    assert req.call_args_list[0].kwargs["body"]["initial"]["amount"] == "0.8"


@pytest.mark.parametrize("venue", ["gate", "binance"])
@pytest.mark.parametrize("existing", [True, False])
def test_recover_protection_from_persisted_entry_without_resubmitting_entry(
    venue: str, existing: bool
) -> None:
    entry = dict(
        _order_row(venue, "t-a20entry" if venue == "gate" else "a20entry", filled=True)
    )
    if venue == "gate":
        entry.update(size=-20000, left=-10000, fee="0.01")
    else:
        entry.update(side="SELL")
    native = "10000" if venue == "gate" else "1"
    link = private._stop_client(venue, _SYMBOL, "7", native)
    active: list[Row] = []
    stop = (
        dict(
            _gate_stop(),
            create_time=_NOW,
            initial=dict(
                contract="BTC_USDT", size=10000, price="0", text=link, reduce_only=True
            ),
        )
        if venue == "gate"
        else dict(
            symbol=_SYMBOL,
            algoId="5",
            clientAlgoId=link,
            side="BUY",
            quantity="1",
            triggerPrice="120",
            workingType="MARK_PRICE",
            orderType="STOP_MARKET",
            reduceOnly=True,
        )
    )
    if existing:
        active.append(stop)

    def reply(call: _Call) -> Any:
        if call.method == "POST":
            assert call.path.endswith(("/algoOrder", "/price_orders"))
            active.append(stop)
            return {"id": "5", "algoId": "5"}
        if call.path.endswith(("/orders/7", "/order")):
            return entry
        if (
            call.path.endswith(("userTrades", "allAlgoOrders"))
            or call.params.get("status") == "finished"
        ):
            return []
        return active

    wire = _Wire(venue, reply)
    client = wire.client()
    assert isinstance(client, private._Private)
    client.register_client_oid_map(["a20entry"], symbol=_SYMBOL)
    client.register_protection_intent(
        symbol=_SYMBOL, client_oid="a20entry", side="sell", qty=2, stop_loss=120
    )
    assert not wire.calls
    for _ in range(2):
        info = client.order_info(order_id="7", symbol=_SYMBOL)
        assert not info["protection_pending"] and info["stopOrderId"] == "5"
    assert sum(c.method == "POST" for c in wire.calls) == int(not existing)


def test_unknown_okx_category_is_reduce_only_even_for_raw_contract() -> None:
    meta = dict(_META["okx"], instCategory="3", instId="QNT-USDT-SWAP")
    client, request = _adapter("okx", _ack("okx"), meta={"QNTUSDT": meta})
    with pytest.raises(ValueError, match="inactive"):
        client.place_order(symbol="QNTUSDT", side="buy", qty=1)
    client.close_position(symbol="QNT-USDT-SWAP", qty=1)
    assert request.call_args.kwargs["body"]["reduceOnly"] is True


def test_okx_group_mismatch_fails_closed() -> None:
    row = dict(
        feeGroup=[dict(groupId="2", maker="-.001", taker="-.001")],
        makerU="-.002",
        takerU="-.003",
    )
    client, _ = _adapter("okx", [row], meta={_SYMBOL: dict(_META["okx"], groupId="4")})
    with pytest.raises(ValueError, match="group"):
        client.fee_rate()


def test_bitget_wire_id_remains_unchanged() -> None:
    client = create_live_trading_client(
        "bitget", credentials=BitgetCredentials("key", "secret", "pass"), session=Mock()
    )
    assert client.wire_client_oid("a20-legacy") == "a20-legacy"


def test_binance_fee_trade_pages_and_rebates_are_symbol_scoped() -> None:
    order = dict(
        _order_row("binance"), origQty="1001", executedQty="1001", status="FILLED"
    )
    trade = dict(
        orderId=7, symbol=_SYMBOL, qty="1", commission=".001", commissionAsset="USDT"
    )
    first = [dict(trade, id=i) for i in range(1, 1001)]
    second = [
        dict(trade, id=1001, symbol="ETHUSDT"),
        dict(trade, id=1001, commission="-.01"),
    ]
    client, request = _adapter("binance", order, first, second)
    info = client.order_info(order_id="7", symbol=_SYMBOL)
    assert info["fee"] == "0.99" and not info["fee_valuation_incomplete"]
    assert request.call_args.kwargs["params"]["fromId"] == 1001


def test_binance_bundle_quote_is_exact_on_both_limit_sides() -> None:
    meta = dict(symbol="1000PEPEUSDT", qty_step=1, min_order_qty=1, tick_size=".000001")
    client, request = _adapter(
        "binance", _ack("binance"), _ack("binance"), meta={"PEPEUSDT": meta}
    )
    for side in ("sell", "buy"):
        client.place_order(
            symbol="PEPEUSDT",
            qty=1000,
            side=side,
            order_type="limit",
            price=0.000004015,
        )
        assert request.call_args.kwargs["params"]["price"] == "0.004015"


def test_binance_stop_identity_needs_symbol_and_registered_scope() -> None:
    first = dict(
        symbol=_SYMBOL,
        algoId="7",
        clientAlgoId="a20stop",
        side="BUY",
        quantity="1",
        triggerPrice="120",
        workingType="MARK_PRICE",
        orderType="STOP_MARKET",
        reduceOnly=True,
    )
    rows = [first, dict(first, symbol="ETHUSDT")]
    client, request = _adapter(
        "binance", rows, rows, rows, {}, meta={_SYMBOL: {}, "ETHUSDT": {}}
    )
    client.register_client_oid_map(["a20stop"], symbol=_SYMBOL)
    assert not client.unfilled_strategy_orders(symbol="ETHUSDT")[0]["atlas20_owned"]
    with pytest.raises(ValueError, match="foreign"):
        client.cancel_strategy_order(order_id="7", symbol="ETHUSDT")
    client.cancel_strategy_order(order_id="7", symbol=_SYMBOL)
    assert request.call_args.kwargs["params"] == {"symbol": _SYMBOL, "algoId": "7"}


def test_gate_recovery_cannot_claim_a_different_wire_with_same_logical_text() -> None:
    raw = _gate_stop()
    raw["initial"]["text"] = "t-a20abc"
    client, _ = _adapter("gate", [raw])
    client.register_client_oid_map({"a20abc": "t-a20legacy"}, symbol=_SYMBOL)
    assert not client.unfilled_strategy_orders()[0]["atlas20_owned"]


def test_bybit_cancelled_unfilled_stop_has_no_execution_link() -> None:
    child = _bybit_child(cumExecQty="0", orderStatus="Cancelled", updatedTime="12")
    client, _ = _adapter("bybit", {"list": []}, {"list": [child]})
    stop = client.strategy_order_history()[0]
    assert stop["status"] == "cancelled" and not stop["executeOrderId"]


def test_bybit_spot_only_unknown_and_read_only_grants_differ() -> None:
    for grants, known, readonly in [
        ({"Spot": ["SpotTrade"]}, True, 0),
        ({}, False, 0),
        ({"ContractTrade": ["Order", "Position"]}, True, 1),
    ]:
        client, _ = _adapter(
            "bybit",
            {"marginMode": "ISOLATED_MARGIN"},
            {"readOnly": readonly, "permissions": grants},
        )
        account = client.account_info()
        assert not account["permissions"] and account["permissionsKnown"] is known


def test_paper_replay_resting_receipts_reservations_and_client_ids() -> None:
    client = DryRunVenueTradingClient("binance", orderbook={_SYMBOL: (100, 101)})
    logical = "a20" + "a" * 48
    client.set_leverage(_SYMBOL, 4)
    client.place_order(
        symbol=_SYMBOL,
        side="buy",
        qty=2,
        order_type="limit",
        price=99,
        client_oid=logical,
    )
    state = client.checkpoint()
    copy = DryRunVenueTradingClient("binance", checkpoint=state)
    assert copy.account_assets() == client.account_assets()
    copy.set_book(_SYMBOL, 98, 99)
    assert copy.order_info(client_oid=logical)["cumExecQty"] == "2"
    again = DryRunVenueTradingClient(
        "binance", checkpoint=copy.checkpoint(), orderbook={_SYMBOL: (98, 99)}
    )
    assert (
        len(again.order_history()) == 1
        and again.current_positions() == copy.current_positions()
    )
    assert state == client.checkpoint()


def test_recover_ambiguous_trigger_checks_history_and_never_reposts_terminal_stop() -> (
    None
):
    row = dict(
        symbol=_SYMBOL,
        algoId=9,
        algoStatus="FINISHED",
        clientAlgoId="a20stop",
        side="BUY",
        quantity=1,
        triggerPrice=120,
        workingType="MARK_PRICE",
        orderType="STOP_MARKET",
        reduceOnly=True,
        actualOrderId=11,
        triggerTime=123,
    )
    client, req = _adapter("binance", requests.Timeout(), [], [row])

    def submit() -> None:
        client.place_order(
            symbol=_SYMBOL,
            qty=1,
            side="buy",
            order_type="stop_market",
            stop_loss=120,
            client_oid="a20stop",
        )

    with pytest.raises(requests.Timeout):
        submit()
    with pytest.raises(ValueError, match="terminal"):
        submit()
    assert [c.args[0] for c in req.call_args_list] == ["POST", "GET", "GET"]


def test_paper_legacy_micro_grid_does_not_manufacture_gains() -> None:
    sym = "PEPEUSDT"
    synthetic = {
        sym: dict(symbol=sym, tick_size=".000001", qty_step=1, min_order_qty=1)
    }
    client = DryRunVenueTradingClient(
        "binance", contracts=synthetic, orderbook={sym: (0.000004015, 0.000004016)}
    )
    client.place_order(symbol=sym, side="buy", qty=1000000)
    leg = client.current_positions()[0]
    assert leg["avgPrice"] == "0.000004016" and leg["markPrice"] == "0.0000040155"
    snapshot = client.checkpoint()
    restored = DryRunVenueTradingClient(
        "binance",
        contracts=synthetic,
        checkpoint=snapshot,
        orderbook={sym: (0.000004015, 0.000004016)},
    )
    assert restored.current_positions() == [leg]


def test_binance_live_pending_stop_is_not_an_ordinary_order_identity() -> None:
    stop = dict(
        symbol=_SYMBOL,
        algoId="7",
        clientAlgoId="a20trigger",
        side="BUY",
        quantity="1",
        triggerPrice="120",
        workingType="MARK_PRICE",
        orderType="STOP_MARKET",
        reduceOnly=True,
    )
    meta = {
        _SYMBOL: _META["binance"],
        "ETHUSDT": dict(_META["binance"], symbol="ETHUSDT"),
    }
    client, _ = _adapter(
        "binance",
        {"algoId": "7"},
        [stop],
        dict(_order_row("binance"), symbol="ETHUSDT"),
        dict(_order_row("binance"), symbol="ETHUSDT"),
        meta=meta,
    )
    client.place_order(
        symbol=_SYMBOL,
        side="buy",
        qty=1,
        order_type="stop_market",
        stop_loss=120,
        client_oid="a20trigger",
    )
    client.order_info(symbol="ETHUSDT", order_id="7")
    assert client.order_info(order_id="7")["symbol"] == "ETHUSDT"


def test_bybit_link_with_nonzero_trigger_price_but_missing_child_cannot_confirm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(private.time, "sleep", lambda _: None)
    order = dict(
        _order_row("bybit", "a20entry", filled=True),
        side="Sell",
        stopLoss="120",
        slOrderType="Market",
        slTriggerBy="MarkPrice",
        positionIdx=0,
    )
    client, req = _adapter("bybit", {"list": [order]}, *[{"list": []}] * 4)
    client.register_client_oid_map(["a20entry"])
    info = client.order_info(order_id="7")
    assert info["protection_pending"] and "stopLoss" not in info
    assert req.call_count == 5


def test_partial_gate_fill_whole_lots_are_still_enforced() -> None:
    raw = dict(_order_row("gate"), size="2", left="0.8", fee="0")
    client, _ = _adapter("gate", raw)
    with pytest.raises(ValueError, match="contract count"):
        client.order_info(order_id="7")


def test_bybit_pump_native_wire_and_reverse_mapping() -> None:
    native = "PUMPFUNUSDT"
    meta = dict(_META["bybit"], symbol=native, baseCoin="PUMPFUN")
    client, req = _adapter(
        "bybit",
        {"marginMode": "ISOLATED_MARGIN"},
        {"list": [{"symbol": native, "positionIdx": 0}]},
        _ack("bybit"),
        meta={native: meta},
    )
    ack = client.place_order(symbol="PUMPUSDT", qty=1, side="buy")
    assert (
        ack["symbol"] == "PUMPUSDT" and req.call_args.kwargs["body"]["symbol"] == native
    )


def test_gate_holding_can_be_recovered_after_a_lost_entry_ack() -> None:
    order = dict(
        _order_row("gate", "t-a20short", filled=True),
        size=-20000,
        left=-10000,
        fee=".01",
    )
    stop = dict(
        _gate_stop(),
        create_time=_NOW,
        initial=dict(
            contract="BTC_USDT",
            size=10000,
            price="0",
            text=private._stop_client("gate", _SYMBOL, "7", "10000"),
            reduce_only=True,
        ),
    )
    client, req = _adapter("gate", requests.Timeout(), order, [stop], [stop], [stop])
    with pytest.raises(requests.Timeout):
        client.place_order(
            symbol=_SYMBOL, qty=2, side="sell", client_oid="a20short", stop_loss=120
        )
    result = client.order_info(client_oid="a20short", symbol=_SYMBOL)
    assert result["stopOrderId"] == "5" and not result["protection_pending"]
    assert sum(call.args[0] == "POST" for call in req.call_args_list) == 1


@pytest.mark.parametrize("venue", ["gate", "binance"])
def test_stop_timeout_keeps_known_fill_and_recovers_once(venue: str) -> None:
    order = dict(_order_row(venue, filled=True))
    if venue == "gate":
        order.update(size=-20000, left=-10000, status="finished", fee=".01")
    else:
        order.update(side="SELL", status="PARTIALLY_FILLED")
    active = []

    def respond(call: _Call) -> Any:
        if call.path.endswith("/userTrades"):
            return []
        if call.path.endswith(("/order", "/orders", "/orders/7")):
            return order
        if call.method == "GET":
            return active
        active.append(
            dict(call.body, id="19", create_time=_NOW)
            if venue == "gate"
            else dict(call.params, algoId="19", orderType="STOP_MARKET")
        )
        raise TimeoutError()

    wire = _Wire(venue, respond)
    client = wire.client()
    receipt = client.place_order(symbol=_SYMBOL, side="sell", qty=2, stop_loss=120)
    assert receipt["orderId"] == "7" and receipt["protection_pending"]
    result = client.order_info(order_id="7")
    assert result["cumExecQty"] == "1" and result["stopOrderId"] == "19"
    assert sum(c.method == "POST" for c in wire.calls) == 2


def test_bybit_already_registered_child_fails_on_wrong_hedge_index(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(private.time, "sleep", lambda _: None)
    parent = dict(
        _order_row("bybit", "a20entry", filled=True),
        side="Sell",
        stopLoss="120",
        positionIdx=1,
    )
    page = {"list": [_bybit_child(positionIdx=1)]}
    client, _ = _adapter("bybit", {"list": [parent]}, {"list": []}, page, page, page)
    client.register_client_oid_map(["a20entry"])
    assert client.order_info(order_id="7")["protection_pending"]


def test_okx_can_find_delayed_attached_stop_using_persisted_wire(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(private.time, "sleep", lambda _: None)
    parent = dict(
        _order_row("okx", "olderwire", filled=True),
        side="sell",
        sz="500",
        attachAlgoOrds=[
            dict(
                attachAlgoId="attachment",
                slTriggerPx="120",
                slTriggerPxType="mark",
                slOrdPx="-1",
            )
        ],
    )
    link = private._stop_client("okx", _SYMBOL, "olderwire")
    child = _okx_stop(
        algoClOrdId=link, algoId="23", state="live", ordType="conditional"
    )
    client, request = _adapter("okx", [parent], [], [child])
    client.register_protection_intent(
        symbol=_SYMBOL,
        client_oid="a20logical",
        wire_oid="olderwire",
        side="sell",
        qty=1,
        stop_loss=120,
    )
    result = client.order_info(symbol=_SYMBOL, client_oid="a20logical")
    assert result["algoId"] == "23" and result["clientOid"] == "a20logical"
    assert all(call.args[0] == "GET" for call in request.call_args_list)


def test_okx_mixed_rebate_preserves_known_usdt() -> None:
    raw = dict(
        _order_row("okx", filled=True),
        fee="-0.2",
        feeCcy="USDT",
        rebate="0.3",
        rebateCcy="OKB",
    )
    client, _ = _adapter("okx", [raw], [dict(raw, rebateCcy="USDT")])
    info = client.order_info(order_id="7")
    assert info["fee_usdt"] == 0.2 and info["fee_valuation_incomplete"]
    assert info["unvalued_fees"] == {"OKB": -0.3}
    info = client.order_info(order_id="7")
    assert info["fee_usdt"] == -0.1 and not info["fee_valuation_incomplete"]


def test_bybit_unsupported_account_generation_cannot_mutate_leverage() -> None:
    client, req = _adapter(
        "bybit", dict(unifiedMarginStatus=99, marginMode="ISOLATED_MARGIN"), {}
    )
    with pytest.raises(ValueError):
        client.set_leverage(_SYMBOL, 4)
    assert req.call_count == 1


def test_paper_exchange_native_grid_stays_authoritative() -> None:
    client = DryRunVenueTradingClient(
        "binance",
        contracts={_SYMBOL: _META["binance"]},
        orderbook={_SYMBOL: (99.99, 100.01)},
    )
    client.place_order(symbol=_SYMBOL, side="buy", qty=1)
    assert client.current_positions()[0]["avgPrice"] == "100.1"


def test_pending_binance_stop_from_wrong_symbol_cannot_confirm() -> None:
    stop = dict(
        symbol="ETHUSDT",
        algoId="7",
        clientAlgoId="a20trigger",
        side="BUY",
        quantity="1",
        triggerPrice="120",
        workingType="MARK_PRICE",
        orderType="STOP_MARKET",
        reduceOnly=True,
    )
    client, req = _adapter("binance", {"algoId": "7"}, [stop])
    with pytest.raises(ValueError, match="unconfirmed"):
        client.place_order(
            symbol=_SYMBOL,
            side="buy",
            qty=1,
            order_type="stop_market",
            stop_loss=120,
            client_oid="a20trigger",
        )
    assert req.call_count == 2


def test_gate_legacy_identity_cannot_match_same_logical_text_by_accident() -> None:
    client, _ = _adapter("gate", _order_row("gate", "t-a20abc"))
    client.register_client_oid_map({"a20abc": "t-different"})
    with pytest.raises(ValueError, match="identity"):
        client.order_info(symbol=_SYMBOL, client_oid="a20abc")


def test_bybit_position_im_by_mark_after_zeroes() -> None:
    position = dict(
        symbol=_SYMBOL,
        positionIdx=0,
        side="Buy",
        size=1,
        positionBalance="0",
        positionIM="0",
        positionIMByMp="12",
        leverage="4",
    )
    client, _ = _adapter(
        "bybit", {"list": [position]}, {"marginMode": "ISOLATED_MARGIN"}
    )
    assert client.current_positions()[0]["positionBalance"] == "12"


def test_bybit_unknown_instrument_is_read_only_without_a_grid() -> None:
    client, _ = _adapter("bybit")
    with pytest.raises(ValueError, match="grid|metadata"):
        client._contract("MISSINGUSDT").size("0.00000001")


def test_bybit_cancelled_history_with_incomplete_fee_retains_partial_size() -> None:
    row = _bybit_child(
        orderStatus="PartiallyFilledCanceled",
        cumExecQty="0.25",
        avgPrice="120",
        updatedTime=1234,
    )
    client, _ = _adapter("bybit", {"list": [row]}, {"list": []}, requests.Timeout())
    (result,) = client.strategy_order_history()
    assert (
        result["qty"] == "2"
        and result["cumExecQty"] == "0.25"
        and result["fee_pending"]
        and result["executeOrderId"] == "s7"
    )


def test_binance_algo_history_follows_id_within_window() -> None:
    raw = dict(
        symbol=_SYMBOL,
        algoId="5",
        clientAlgoId="a20stop",
        side="BUY",
        quantity="1",
        triggerPrice="120",
        workingType="MARK_PRICE",
        orderType="STOP_MARKET",
        reduceOnly=True,
        algoStatus="FINISHED",
        actualOrderId="9",
        triggerTime=1200,
    )
    client, req = _adapter("binance", [raw], [])
    (result,) = client.strategy_order_history(
        start_time_ms=1000, end_time_ms=2000, limit=1
    )
    assert (
        result["executeOrderId"] == "9"
        and req.call_args.kwargs["params"]["algoId"] == 6
    )


@pytest.mark.parametrize("venue", ["binance", "bybit", "okx"])
@pytest.mark.parametrize(
    "leg,side,qty", [("long", "sell", 0.006), ("short", "buy", 0.012)]
)
def test_cross_hedge_exit_requires_held_leg_and_bounded_size(
    venue: str,
    leg: str,
    side: str,
    qty: float,
) -> None:
    index = 1 if leg == "long" else 2
    if venue == "binance":
        responses = [
            {"dualSidePosition": True},
            [
                dict(
                    symbol=_SYMBOL,
                    positionSide=leg.upper(),
                    marginType="cross",
                    positionAmt="0.012" if leg == "long" else "-0.012",
                    leverage="4",
                )
            ],
        ]
    elif venue == "bybit":
        page = {
            "list": [
                dict(symbol=_SYMBOL, positionIdx=index, size="0.012", leverage="4")
            ]
        }
        responses = [page, page, {"marginMode": "REGULAR_MARGIN"}]
    else:
        responses = [
            [{"posMode": "long_short_mode"}],
            [
                dict(
                    instId="BTC-USDT-SWAP",
                    pos="6",
                    posSide=leg,
                    mgnMode="cross",
                    lever="4",
                )
            ],
        ]
    client, request = _adapter(venue, *responses, _ack(venue))
    assert client.hold_mode() == "hedge_mode"
    exit_order = dict(
        symbol=_SYMBOL,
        side=side,
        pos_side=leg,
        qty=qty,
        reduce_only=False,
        margin_mode="crossed",
    )
    with pytest.raises(ValueError):
        client.place_order(**exit_order)
    (held,) = client.current_positions()
    assert held["total"] == "0.012"
    if venue == "bybit":
        assert held["positionIdx"] == index
    other_side = "buy" if side == "sell" else "sell"
    other_leg = "short" if leg == "long" else "long"
    for change in [
        dict(side=other_side),
        dict(pos_side=other_leg),
        dict(qty=0.014),
        dict(pos_side=None),
        dict(side=other_side, pos_side=other_leg),
    ]:
        with pytest.raises(ValueError):
            client.place_order(**(exit_order | change))
    assert all(call.args[0] == "GET" for call in request.call_args_list)
    assert client.place_order(**exit_order)["orderId"] == "42"
    params = request.call_args.kwargs
    body = params.get("params") or params["body"]
    assert body["side"].lower() == side
    if venue == "binance":
        assert body["positionSide"] == leg.upper() and "reduceOnly" not in body
    elif venue == "bybit":
        assert body["positionIdx"] == index and body["reduceOnly"] is True
    else:
        assert body["posSide"] == leg and body["tdMode"] == "cross"


@pytest.mark.parametrize(
    "state,index,valid",
    [
        ("Untriggered", 2, True),
        ("Untriggered", 1, False),
        ("Untriggered", 0, False),
        ("Triggered", 2, False),
        ("Deactivated", 2, False),
        ("Rejected", 2, False),
        ("Cancelled", 2, False),
        ("PartiallyFilledCanceled", 2, False),
        ("Filled", 2, False),
        ("Unknown", 2, False),
        ("", 2, False),
    ],
)
def test_bybit_ongoing_stop_checks_status_and_hedge_leg(
    state: str,
    index: int,
    valid: bool,
) -> None:
    raw = _bybit_child(orderStatus=state, positionIdx=index, leavesQty="2")
    client, _ = _adapter(
        "bybit", {"list": [{"symbol": _SYMBOL, "positionIdx": 2}]}, {"list": [raw]}
    )
    assert client.hold_mode() == "hedge_mode"
    (stop,) = client.unfilled_strategy_orders()
    assert stop["positionIdx"] == index
    if index == 1:
        assert stop["posSide"] == "long"
    position = dict(symbol=_SYMBOL, total="2", posSide="short", liquidationPrice="150")
    issue = short_stop_symbol_issue(position, [stop], expected_stop=120, legacy=False)
    assert (issue is None) is valid


def test_bybit_partial_stop_retains_exact_remaining_size() -> None:
    raw = _bybit_child(
        orderStatus="PartiallyFilled",
        positionIdx=2,
        qty="2.4",
        cumExecQty="0.4",
        leavesQty="2",
    )
    client, _ = _adapter("bybit", {"list": [raw]})
    (stop,) = client.unfilled_strategy_orders()
    assert stop["orderStatus"] == "partially_filled"
    assert stop["qty"] == stop["leavesQty"] == "2"
    assert stop["origQty"] == "2.4" and stop["filledQty"] == "0.4"
    assert stop["positionIdx"] == 2 and stop["posSide"] == "short"
    position = dict(
        symbol=_SYMBOL,
        total="2",
        posSide="short",
        positionIdx=2,
        liquidationPrice="150",
    )
    # A working execution is no longer an armed conditional stop.
    assert short_stop_symbol_issue(position, [stop], expected_stop=120, legacy=False)


@pytest.mark.parametrize("venue", _VENUES)
@pytest.mark.parametrize("price", [0.000003915, 0.000000421])
@pytest.mark.parametrize("fallback_tick", [1e-6, 1e-8])
def test_paper_planner_micro_price_static_market(
    venue: str,
    price: float,
    fallback_tick: float,
) -> None:
    from scripts.plan_live_execution import _paper_contracts, _venue_spec

    (meta,) = _paper_contracts(venue, pd.DataFrame({"symbol": ["PEPE"]}))
    symbol = "PEPEUSDT"
    book = price * 0.9999, price * 1.0001
    contracts = {symbol: replace(meta, tick_size=fallback_tick)}
    client = DryRunVenueTradingClient(
        venue,
        contracts=contracts,
        initial_equity=2375,
        orderbook={symbol: book},
        maker_fee=0,
        taker_fee=0,
    )
    qty = 121328224.776
    ack = client.place_order(symbol=symbol, qty=qty, side="buy")
    (leg,) = client.current_positions()
    assert Decimal(leg["priceMultiplier"]) <= Decimal(str(price)) / 10000
    assert _venue_spec(contracts[symbol]).price_multiplier == float(
        leg["priceMultiplier"]
    )
    assert float(leg["avgPrice"]) == pytest.approx(book[1], rel=1e-9, abs=0)
    assert float(leg["markPrice"]) == pytest.approx(price, rel=1e-9, abs=0)
    assert client.order_info(order_id=ack["orderId"])["avgPrice"] == leg["avgPrice"]
    assert _account_equity(client.account_assets()) == pytest.approx(
        2375 - qty * price * 0.0001, abs=1e-7
    )
    client.close_position(symbol=symbol, qty=qty)
    assert _account_equity(client.account_assets()) == pytest.approx(
        2375 - qty * price * 0.0002, abs=1e-7
    )


@pytest.mark.parametrize("strategy", [False, True])
def test_bitget_exact_fortnight_skips_empty_history_tail(strategy: bool) -> None:
    client = BitgetPrivateClient(BitgetCredentials("key", "secret", "pass"))
    pages = Mock(side_effect=[[{"orderId": "1"}], [{"orderId": "2"}]])
    setattr(client, "_cursor_all", pages)
    start = 1700000000000
    week = 7 * 86400000
    read = client.strategy_order_history if strategy else client.order_history_all
    end = start + 2 * week
    # Replay the inclusive seven-day splitter, including its last boundary.
    rows = [
        row
        for lo in range(start, end + 1, week)
        for row in read(start_time_ms=lo, end_time_ms=min(lo + week - 1, end))
    ]
    assert [row["orderId"] for row in rows] == ["1", "2"]
    assert [
        (p.kwargs["params"]["startTime"], p.kwargs["params"]["endTime"])
        for p in pages.call_args_list
    ] == [
        (start, start + week - 1),
        (start + week, start + 2 * week - 1),
    ]
    assert read(start_time_ms=end, end_time_ms=end) == []
    with pytest.raises(ValueError):
        read(start_time_ms=start, end_time_ms=start - 1)


@pytest.mark.parametrize("child", [False, True])
def test_audit_symbol_local_order_ids_and_child_fills(child: bool) -> None:
    from scripts import audit_live_track as audit

    history = [
        dict(
            symbol=symbol,
            orderId="101",
            cumExecQty="1",
            avgPrice=price,
            cumExecValue=price,
            fee="0",
            feeCoin="USDT",
        )
        for symbol, price in [(_SYMBOL, "50"), ("ETHUSDT", "10")]
    ]
    trade = dict(order_id="101", qty=1, avg_price=50, notional=50, fee=0)
    btc = dict(trade, symbol=_SYMBOL)
    if child:
        btc.update(order_id="parent", child_order_ids=["101"], child_fills=[trade])
    journal = pd.DataFrame([{"trades": json.dumps([btc])}])
    assert audit._unjournaled_order_ids(history, journal) == ["101"]
    assert audit._unjournaled_order_ids(history[:1], journal) == []
    scoped = audit._order_index(history)
    assert set(scoped) == {(_SYMBOL, "101"), ("ETHUSDT", "101")}
    assert audit._indexed_order(scoped, "", "101") is None
    assert audit._indexed_order(scoped, "ETHUSDT", "101") == history[1]
    assert audit._indexed_order(scoped, "SOLUSDT", "101") is None
    issues, _, _ = audit._venue_order_reconciliation(
        btc,
        scoped,
        specs_by_symbol={},
        flag_missing_recent=True,
    )
    assert not issues
    legacy = pd.DataFrame([{"trades": json.dumps([trade])}])
    assert audit._unjournaled_order_ids(history[:1], legacy) == []
    assert audit._unjournaled_order_ids(history, legacy) == ["101", "101"]
    eth = dict(trade, symbol="ETHUSDT", avg_price=10, notional=10)
    trades = audit._order_index([dict(trade, symbol=_SYMBOL), eth], "order_id")
    assert audit._indexed_order(trades, _SYMBOL, 101)["avg_price"] == 50
    assert audit._indexed_order(trades, "ethusdt", 101)["avg_price"] == 10


@pytest.mark.parametrize("venue", ["binance", "bybit", "okx"])
def test_explicit_cross_close_only_is_enforced_on_wire(venue: str) -> None:
    client, request = _adapter(venue, _ack(venue))
    client.place_order(
        symbol=_SYMBOL,
        qty=0.012,
        side="buy",
        pos_side="short",
        close_only=True,
        margin_mode="cross",
    )
    params = request.call_args.kwargs
    assert (params.get("params") or params["body"])["reduceOnly"] in {True, "true"}


@pytest.mark.parametrize("venue", _VENUES)
@pytest.mark.parametrize("price", [0.000003915, 0.000000421])
def test_paper_flat_micro_maker_fill_has_zero_price_pnl(
    venue: str, price: float
) -> None:
    from scripts.plan_live_execution import _paper_contracts

    (meta,) = _paper_contracts(venue, pd.DataFrame({"symbol": ["PEPE"]}))
    symbol = "PEPEUSDT"
    book = (price * 0.9999, price * 1.0001)
    client = DryRunVenueTradingClient(
        venue,
        contracts={symbol: replace(meta, tick_size=1e-6)},
        initial_equity=2375,
        orderbook={symbol: book},
        maker_fee=0,
    )
    ack = client.place_order(
        symbol=symbol,
        qty=121328224.776,
        side="buy",
        order_type="limit",
        time_in_force="post_only",
        price=price,
    )
    client.set_book(symbol, price, price)
    client.set_book(symbol, *book)
    assert Decimal(client.order_info(order_id=ack["orderId"])["avgPrice"]) == Decimal(
        str(price)
    )
    assert Decimal(client.current_positions()[0]["markPrice"]) == Decimal(str(price))
    assert Decimal(client.account_assets()["usdtEquity"]) == 2375
