"""Offline A1 regressions. Exercise adapters at the native request boundary."""

import hashlib
import hmac
from decimal import Decimal as D
from typing import Any
from unittest.mock import Mock

import pytest

from atlas20.derivatives import live_executor as executor
from atlas20.derivatives import venues_private as p
from atlas20.derivatives import venues_public as public
from atlas20.derivatives.account import (
    BitgetCredentials,
    BitgetPrivateClient,
    isolated_margin_capability_error,
)

S = "BTCUSDT"
DAY = 86400000
NOW = 1797897600000
BTC = dict(symbol=S, qty_step=".001", min_order_qty=".001", tickSize=".1")
OKX = dict(
    instId="BTC-USDT-SWAP", instCategory="1", ctVal=".01", lotSz="1", tickSz=".1"
)
GATE = dict(name="BTC_USDT", quanto_multiplier=".01", order_price_round=".1")
SHIB = dict(
    symbol="1000SHIBUSDT",
    baseCoin="1000SHIB",
    quoteCoin="USDT",
    symbolStatus="normal",
    symbolType="perpetual",
    sizeMultiplier="1",
    minTradeNum="1",
    priceEndStep="1",
    pricePlace="8",
)
CREDS = BitgetCredentials("fixture", "fixture", "fixture")


def live(venue: str, *responses: Any, contracts: Any = None) -> Any:
    if contracts is None:
        contracts = {S: {"gate": GATE, "okx": OKX}.get(venue, BTC)}
    c: Any = p.create_live_trading_client(
        venue,
        contracts=contracts,
        allow_live_orders=True,
        credentials=CREDS,
        session=Mock(),
        environ={},
        now_seconds=NOW / 1000,
    )
    c._request = Mock(side_effect=responses)
    return c


@pytest.mark.parametrize("symbol", ["SHIBUSDT", "1000SHIBUSDT"])
def test_bitget_factory_order_close_and_amend_convert_once(symbol: str) -> None:
    meta = public.BitgetVenuePublicClient()._metadata(SHIB)
    c = live(
        "bitget",
        {"orderId": "9"},
        {"orderId": "10"},
        [dict(orderId="7", symbol=SHIB["symbol"], qty="1000", stopLoss=".012")],
        {"orderId": "7"},
        contracts=[meta],
    )
    c.place_order(
        symbol=symbol,
        side="sell",
        qty=1000000,
        order_type="limit",
        price=D(".00001"),
        stop_loss=D(".000012"),
        pos_side=None,
    )
    body = c._request.call_args.kwargs["body"]
    assert (body["symbol"], body["qty"], body["price"], body["stopLoss"]) == (
        "1000SHIBUSDT",
        "1000",
        "0.01",
        "0.012",
    )
    c.close_position(
        symbol=symbol, qty=1000000, pos_side="short", hold_mode="hedge_mode"
    )
    assert c._request.call_args.kwargs["body"]["qty"] == "1000"
    c.unfilled_strategy_orders()
    c.modify_strategy_order(order_id="7", qty=500000, stop_loss=0.000011)
    body = c._request.call_args.kwargs["body"]
    assert (body["qty"], body["stopLoss"]) == ("500", "0.011")
    direct = BitgetPrivateClient(CREDS, session=Mock())
    send = Mock(return_value={"orderId": "8"})
    setattr(direct, "_request", send)
    direct.place_order(
        symbol=SHIB["symbol"], qty=1000, side="buy", order_type="limit", price=0.01
    )
    assert send.call_args.kwargs["body"]["qty"] == "1000"


@pytest.mark.parametrize(
    "method",
    [
        "current_positions",
        "order_info",
        "order_detail",
        "order_history",
        "order_history_all",
        "open_orders",
        "unfilled_orders",
        "unfilled_strategy_orders",
        "strategy_order_history",
        "position_history",
    ],
)
def test_bitget_factory_inverts_native_views(method: str) -> None:
    raw = dict(
        symbol=SHIB["symbol"],
        orderId="7",
        qty="1000",
        total="1000",
        cumExecQty="500",
        leavesQty="500",
        avgPrice=".01",
        markPrice=".011",
        liquidationPrice=".02",
        stopLoss=".012",
        price=".01",
        triggerPrice=".012",
        takeProfit=".009",
        cumExecValue="5",
        fee=".01",
    )
    detail = method in ("order_info", "order_detail")
    c = live("bitget", raw if detail else [raw], contracts={"SHIBUSDT": SHIB})
    if detail:
        row = getattr(c, method)(order_id="7")
    else:
        args: dict[str, Any] = (
            {} if method == "unfilled_strategy_orders" else {"symbol": "SHIBUSDT"}
        )
        if method == "order_history_all":
            args.update(start_time_ms=1, end_time_ms=2)
        (row,) = getattr(c, method)(**args)
        if "symbol" in args:
            assert c._request.call_args.kwargs["params"]["symbol"] == SHIB["symbol"]
    assert row["symbol"] == "SHIBUSDT"
    assert [row[k] for k in ("qty", "total", "cumExecQty", "leavesQty")] == [
        "1000000",
        "1000000",
        "500000",
        "500000",
    ]
    assert [
        row[k]
        for k in (
            "avgPrice",
            "markPrice",
            "liquidationPrice",
            "stopLoss",
            "price",
            "triggerPrice",
            "takeProfit",
        )
    ] == [
        "0.00001",
        "0.000011",
        "0.00002",
        "0.000012",
        "0.00001",
        "0.000012",
        "0.000009",
    ]
    assert row["cumExecValue"] == "5" and row["fee"] == ".01"


@pytest.mark.parametrize(
    "catalog", [{}, {S: BTC}, {"SHIBUSDT": {"symbol": "1000SHIBUSDT"}}]
)
def test_bitget_unknown_or_incomplete_bundle_fails_before_transport(
    catalog: Any,
) -> None:
    if catalog == {"SHIBUSDT": {"symbol": "1000SHIBUSDT"}}:
        with pytest.raises(ValueError, match="baseCoin"):
            live("bitget", {"orderId": "9"}, contracts=catalog)
        return
    c = live("bitget", {"orderId": "9"}, contracts=catalog)
    with pytest.raises(ValueError):
        c.place_order(symbol="1000SHIBUSDT", side="buy", qty=1000000)
    c._request.assert_not_called()


@pytest.mark.parametrize(
    "raw",
    [
        {k: v for k, v in SHIB.items() if k != "baseCoin"},
        dict(SHIB, contract_multiplier=".001"),
        dict(SHIB, unit=".001"),
    ],
)
def test_bitget_bundle_metadata_conflicts_fail_closed(raw: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        live("bitget", contracts={"SHIBUSDT": raw})


def test_bitget_private_status_off_blocks_opening_order() -> None:
    raw = dict(SHIB, symbolStatus="off")
    c = live("bitget", {"orderId": "1"}, contracts={"SHIBUSDT": raw})
    with pytest.raises(ValueError, match="inactive"):
        c.place_order(symbol="SHIBUSDT", side="buy", qty=1000)
    c._request.assert_not_called()


@pytest.mark.parametrize("raw_list", [False, True])
@pytest.mark.parametrize(
    "status",
    [
        "off",
        "limit_open",
        "restrictedAPI",
        "closed",
        "offline",
        "maintain",
        "listed",
        "trading",
        "online",
    ],
)
def test_bitget_raw_inactive_status_blocks_opening_order(
    raw_list: bool, status: str
) -> None:
    raw = {
        **BTC,
        "symbol": S,
        "symbolStatus": "normal",
        "status": status,
        "symbolType": "perpetual",
        "productType": "USDT-FUTURES",
        "quoteCoin": "USDT",
        "settleCoin": "USDT",
        "sizeMultiplier": ".001",
        "minTradeNum": ".001",
        "priceEndStep": "1",
        "pricePlace": "1",
    }
    assert not public.BitgetVenuePublicClient()._metadata(raw).is_active
    contracts = [raw] if raw_list else {S: raw}
    c = p.create_live_trading_client(
        "bitget",
        contracts=contracts,
        allow_live_orders=True,
        credentials=CREDS,
        session=Mock(),
        environ={},
        now_seconds=NOW / 1000,
    )
    c._request = Mock(return_value={"orderId": "1"})
    with pytest.raises(ValueError, match="inactive"):
        c.place_order(symbol=S, side="buy", qty=".001")
    c._request.assert_not_called()


def test_bitget_close_only_requires_bounded_held_leg() -> None:
    meta = public.BitgetVenuePublicClient()._metadata(
        dict(SHIB, symbol="TSLAUSDT", baseCoin="TSLA", isRwa="YES")
    )
    assert not meta.is_active
    pos = dict(symbol="TSLAUSDT", total="1", posSide="long")
    c = live("bitget", [pos], [pos], {"orderId": "9"}, contracts=[meta])
    with pytest.raises(ValueError):
        c.place_order(symbol="TSLAUSDT", qty=1, side="buy")
    c._request.assert_not_called()
    with pytest.raises(ValueError):
        c.close_position(symbol="TSLAUSDT", qty=2, hold_mode="one_way_mode")
    c.close_position(symbol="TSLAUSDT", qty=1, hold_mode="one_way_mode")
    assert c._request.call_args.kwargs["body"]["reduceOnly"] == "yes"


@pytest.mark.parametrize(
    "parent,child,valid",
    [
        ({}, {}, True),
        ({}, {"tdMode": "cross"}, False),
        ({}, {"tdMode": None}, False),
        ({}, {"posSide": None}, False),
        ({}, {"posSide": "short"}, False),
        ({"tdMode": None}, {}, False),
        ({"posSide": None}, {}, False),
        ({"tdMode": "cross"}, {"tdMode": "cross"}, False),
        ({"posSide": "short"}, {"posSide": "short"}, True),
        ({"posSide": "short"}, {"posSide": "net"}, False),
    ],
)
def test_okx_attachment_requires_affirmative_mode_and_leg(
    parent: dict[str, Any], child: dict[str, Any], valid: bool
) -> None:
    raw = (
        dict(
            instId=OKX["instId"],
            ordId="19",
            clOrdId="parent",
            tdMode="isolated",
            posSide="net",
            state="filled",
            side="sell",
            sz="10",
            accFillSz="10",
            avgPx="100",
        )
        | parent
    )
    stop = (
        dict(
            instId=OKX["instId"],
            algoId="12",
            algoClOrdId=p._stop_client("okx", S, "parent"),
            tdMode="isolated",
            posSide="net",
            ordType="conditional",
            sz="10",
            side="buy",
            reduceOnly=True,
            state="live",
            slTriggerPx="120",
            slTriggerPxType="mark",
            slOrdPx="-1",
        )
        | child
    )
    c = live("okx", [raw], [stop])
    c.register_protection_intent(
        symbol=S,
        client_oid="parent",
        side="sell",
        qty=0.1,
        stop_loss=120,
        order_id="19",
    )
    result = c.order_info(symbol=S, order_id="19")
    assert result["protection_pending"] is not valid
    assert executor._short_stop_confirmed(120, result) is valid
    assert bool(result.get("stopOrderId")) is valid


@pytest.mark.parametrize(
    "venue,conflict",
    [
        ("binance", {"contractType": "CURRENT_QUARTER"}),
        ("binance", {"marginAsset": "USDC"}),
        ("bybit", {"settleCoin": "USDC"}),
        ("bybit", {"contractType": "InversePerpetual"}),
        ("gate", {"type": "inverse"}),
        ("okx", {"ctType": "inverse"}),
        ("okx", {"settleCcy": "USD"}),
        ("bitget", {"symbolType": "delivery"}),
        ("bitget", {"quoteCoin": "BTC"}),
    ],
)
def test_raw_product_conflicts(venue: str, conflict: dict[str, str]) -> None:
    raw = {"gate": GATE, "okx": OKX}.get(venue, BTC)
    with pytest.raises(ValueError):
        live(venue, contracts={S: raw | conflict})


@pytest.mark.parametrize("as_meta", [False, True])
def test_minimum_notional_applies_after_rounding(as_meta: bool) -> None:
    raw = dict(
        symbol=S,
        status="TRADING",
        filters=[
            dict(filterType="PRICE_FILTER", tickSize=".1"),
            dict(filterType="LOT_SIZE", stepSize=".001", minQty=".001"),
            dict(filterType="MIN_NOTIONAL", notional="5"),
        ],
    )
    pub = public.BinanceFuturesPublicClient()
    pub._funding_intervals = {}
    contracts = {S: pub._metadata(raw) if as_meta else raw}
    c = live("binance", {"orderId": 1}, contracts=contracts)
    paper = p.DryRunVenueTradingClient(
        "binance", contracts=contracts, orderbook={S: (99, 101)}
    )
    for client in (c, paper):
        with pytest.raises(ValueError, match="notional"):
            client.place_order(
                symbol=S, qty=0.05, side="buy", order_type="limit", price=99.99
            )
    c._request.assert_not_called()
    c.place_order(
        symbol=S, qty=0.001, side="buy", reduce_only=True, order_type="limit", price=100
    )


@pytest.mark.parametrize(
    "venue,bad",
    [
        ("binance", "a" * 37),
        ("gate", "t-" + "a" * 29),
        ("gate", "t-"),
        ("bybit", "a" * 37),
        ("okx", "a_b-01"),
        ("okx", "a" * 33),
    ],
)
def test_invalid_wire_rejects_entire_batch(venue: str, bad: str) -> None:
    c = live(venue)
    with pytest.raises(ValueError):
        c.register_client_oid_map(
            {"first": "t-old" if venue == "gate" else "old", "second": bad}, symbol=S
        )
    assert c.wire_client_oid("first") == p.wire_client_oid(venue, "first")


@pytest.mark.parametrize(
    "venue,mode,pos,ack",
    [
        (
            "binance",
            {"dualSidePosition": True},
            [
                dict(
                    symbol=S,
                    positionSide="SHORT",
                    positionAmt="-.01",
                    marginType="cross",
                    leverage=4,
                )
            ],
            dict(orderId="1"),
        ),
        (
            "okx",
            [dict(posMode="long_short_mode")],
            [
                dict(
                    instId=OKX["instId"],
                    pos="1",
                    posSide="short",
                    mgnMode="cross",
                    lever=4,
                )
            ],
            [dict(ordId="1")],
        ),
    ],
)
def test_explicit_cross_hedge_exits_bounded(
    venue: str, mode: Any, pos: Any, ack: Any
) -> None:
    c = live(venue, mode, pos, ack)
    c.hold_mode()
    c.current_positions()
    with pytest.raises(ValueError):
        c.close_position(symbol=S, qty=0.1, pos_side="short")
    with pytest.raises(ValueError):
        c.place_order(
            symbol=S,
            qty=0.02,
            side="buy",
            pos_side="short",
            margin_mode="cross",
            close_only=True,
        )
    assert c._request.call_count == 2
    c.close_position(symbol=S, qty=0.01, pos_side="short")


def test_rejected_hedge_close_does_not_poison_binance_mode() -> None:
    c = live("binance")
    c._dual = False
    c._mode_known = False

    def reject(method: str, path: str, params: Any = None, **kw: Any) -> Any:
        if method == "POST":
            if not params or params.get("newClientOrderId") != "later":
                raise p.VenueAPIError("binance", path, "-2022", "rejected")
            return {"orderId": "8", "status": "NEW"}
        return {
            "orderId": "7",
            "symbol": S,
            "clientOrderId": "later",
            "side": "BUY",
            "origQty": "2",
            "executedQty": "0",
            "status": "NEW",
        }

    calls: list[tuple[str, Any]] = []

    def recording_reject(method: str, path: str, params: Any = None, **kw: Any) -> Any:
        calls.append((path, params))
        return reject(method, path, params, **kw)

    c._request = recording_reject
    with pytest.raises(p.VenueAPIError):
        c.close_position(symbol=S, qty=1, pos_side="short", hold_mode="hedge_mode")
    assert c._dual is False
    c.place_order(symbol=S, qty=2, side="buy", client_oid="later")
    assert c._dual is False
    assert "positionSide" not in calls[-1][1]


@pytest.mark.parametrize(
    "venue,mode,pos,ack",
    [
        (
            "binance",
            {"dualSidePosition": False},
            [
                dict(
                    symbol=S,
                    positionSide="BOTH",
                    positionAmt="-.01",
                    marginType="cross",
                    leverage=4,
                )
            ],
            dict(orderId="1"),
        ),
        (
            "gate",
            {"in_dual_mode": False},
            [dict(contract=GATE["name"], mode="single", size=-1, leverage=0)],
            dict(id="1"),
        ),
    ],
)
def test_net_cross_cannot_reverse(venue: str, mode: Any, pos: Any, ack: Any) -> None:
    c = live(venue, mode, pos, ack)
    c.hold_mode()
    c.current_positions()
    for extra in ({}, {"reduce_only": True}, {"pos_side": "short"}):
        with pytest.raises(ValueError):
            c.place_order(symbol=S, qty=0.02, side="buy", **extra)
    c.close_position(symbol=S, qty=0.01, pos_side="short")
    kw = c._request.call_args.kwargs
    assert (kw.get("params") or kw["body"]).get(
        "reduceOnly" if venue == "binance" else "reduce_only"
    ) in ("true", True)


@pytest.mark.parametrize(
    "venue,key,leg,ack",
    [
        ("binance", "positionSide", "SHORT", {"orderId": 1}),
        ("bybit", "positionIdx", 2, {"orderId": "1"}),
        ("okx", "posSide", "short", [{"ordId": "1"}]),
    ],
)
def test_close_carries_explicit_hedge_mode(
    venue: str, key: str, leg: Any, ack: Any
) -> None:
    c = live(venue, ack)
    c.close_position(symbol=S, qty=0.1, pos_side="short", hold_mode="hedge_mode")
    kw = c._request.call_args.kwargs
    assert (kw.get("params") or kw["body"])[key] == leg


def test_close_mode_conflict_and_hedge_margin_require_leg() -> None:
    c = live("binance", {"dualSidePosition": True}, {}, {})
    c.hold_mode()
    with pytest.raises(ValueError):
        c.close_position(symbol=S, qty=1, hold_mode="one_way_mode")
    for operation in ("add", "remove"):
        with pytest.raises(ValueError):
            c.set_margin(S, 1, operation=operation)
        c.set_margin(S, 1, pos_side="short", operation=operation)
        assert c._request.call_args.kwargs["params"]["positionSide"] == "SHORT"


@pytest.mark.parametrize("venue", ["bybit", "okx"])
def test_flat_hedge_leg_leverage_readback(venue: str) -> None:
    if venue == "okx":
        long = dict(
            instId=OKX["instId"], pos="1", posSide="long", mgnMode="isolated", lever=2
        )
        c = live(
            venue,
            [dict(posMode="long_short_mode")],
            [{}],
            [long],
            [long, dict(long, posSide="short", pos="0", lever=4)],
        )
    else:
        long = dict(symbol=S, positionIdx=1, size="1", leverage="2", side="Buy")
        c = live(
            venue,
            dict(list=[long]),
            dict(marginMode="ISOLATED_MARGIN"),
            {},
            dict(list=[long]),
            dict(
                list=[long, dict(long, positionIdx=2, size="0", side="", leverage="4")]
            ),
        )
    c.hold_mode()
    c.set_leverage(S, 4, pos_side="short")
    cfg = c.account_settings()
    assert len(cfg["symbolConfigList"]) == 2
    assert (
        executor._leverage_error_from_settings(
            cfg, symbol=S, pos_side="short", leverage=4
        )
        is None
    )


@pytest.mark.parametrize("venue", ["binance", "gate"])
@pytest.mark.parametrize("mismatch", ["id", "client", "symbol", "side", "qty"])
def test_wrong_detail_cannot_place_protection(venue: str, mismatch: str) -> None:
    c = live(venue)
    c.register_protection_intent(
        symbol=S, client_oid="known", side="sell", qty=1, stop_loss=120, order_id="42"
    )

    def reply(method: str, path: str, **kw: Any) -> Any:
        if path.endswith("/order"):
            return dict(
                orderId=17 if mismatch == "id" else 42,
                symbol="ETHUSDT" if mismatch == "symbol" else S,
                clientOrderId="other" if mismatch == "client" else "known",
                side="BUY" if mismatch == "side" else "SELL",
                origQty="2" if mismatch == "qty" else "1",
                executedQty="1",
                status="FILLED",
                avgPrice="100",
            )
        if path.endswith("/orders/42"):
            return dict(
                id=17 if mismatch == "id" else 42,
                contract="ETH_USDT" if mismatch == "symbol" else GATE["name"],
                text="t-other" if mismatch == "client" else "t-known",
                size=100
                if mismatch == "side"
                else (-200 if mismatch == "qty" else -100),
                left=-100 if mismatch == "qty" else 0,
                status="finished",
                fee=".1",
            )
        return []

    c._request = Mock(side_effect=reply)
    with pytest.raises(ValueError):
        c.order_info(symbol=S, order_id="42")
    assert all(call.args[0] == "GET" for call in c._request.call_args_list)


def test_delayed_readback_retires_all_predecessors() -> None:
    c = live("binance")
    active: dict[str, Any] = {}
    progress = iter([2, 3])
    cancelled = []

    def request(method: str, path: str, params: Any = None) -> Any:
        if path.endswith("/order"):
            return dict(
                orderId=73,
                symbol=S,
                origQty="3",
                side="SELL",
                clientOrderId="entry",
                executedQty="1" if method == "POST" else str(next(progress)),
                status="PARTIALLY_FILLED",
                avgPrice="100",
            )
        if path.endswith("/userTrades"):
            return []
        if path.endswith("/openAlgoOrders"):
            return [r for k, r in active.items() if k != "2" or "3" in active]
        if method == "DELETE":
            cancelled.append(params["algoId"])
            return active.pop(params["algoId"])
        assert path.endswith("/algoOrder") and method == "POST"
        oid = str(len(active) + 1)
        active[oid] = dict(
            params, algoId=oid, orderType=params["type"], algoStatus="NEW"
        )
        return active[oid]

    c._request = request
    ack = c.place_order(symbol=S, qty=3, side="sell", client_oid="entry", stop_loss=120)
    assert not ack["protection_pending"]
    assert c.order_info(order_id="73")["protection_pending"]
    assert not c.order_info(order_id="73")["protection_pending"]
    assert sorted(cancelled) == ["1", "2"] and list(active) == ["3"]


def test_lost_ack_stop_replacement_retires_unconfirmed_stop() -> None:
    c = live("binance")
    active: dict[str, Any] = {}
    cancelled: list[str] = []
    lost = False

    def request(method: str, path: str, params: Any = None) -> Any:
        nonlocal lost
        if path.endswith("/openAlgoOrders"):
            return list(active.values())
        if method == "DELETE":
            cancelled.append(str(params["algoId"]))
            return active.pop(str(params["algoId"]))
        if method == "POST":
            oid = str(len(active) + 1)
            row = dict(params, algoId=oid, orderType=params["type"], algoStatus="NEW")
            active[oid] = row
            if params.get("quantity") == "2" and not lost:
                lost = True
                raise TimeoutError("ack lost after exchange acceptance")
            return row
        raise AssertionError((method, path, params))

    c._request = request
    contract = c._contract(S)
    entry = p._Order(contract, "sell", D(3), None, "gtc", False, "entry", D(120))
    c._protection[(S, "73")] = p._Protection(entry)

    def fill(total: str) -> dict[str, Any]:
        return {
            "symbol": S,
            "orderId": "73",
            "side": "sell",
            "clientOid": "entry",
            "wireClientOid": "entry",
            "qty": "3",
            "cumExecQty": total,
            "orderStatus": "partially_filled",
        }

    assert not c._read_protection(fill("1"))["protection_pending"]
    assert c._read_protection(fill("2"))["protection_pending"]
    final = c._read_protection(fill("3"))
    if final["protection_pending"]:
        raise AssertionError(final.get("protection_error"))
    assert sorted(cancelled) == ["1", "2"] and list(active) == ["3"]


def test_okx_mixed_position_margin_modes_keep_stop_pending() -> None:
    positions = [
        dict(instId=OKX["instId"], pos="0.1", posSide="short", mgnMode=mode, lever=3)
        for mode in ("isolated", "cross")
    ]
    stop = dict(
        instId=OKX["instId"],
        algoId="12",
        algoClOrdId=p._stop_client("okx", S, "parent"),
        tdMode="cross",
        posSide="short",
        ordType="conditional",
        sz="10",
        side="buy",
        reduceOnly=True,
        state="live",
        slTriggerPx="120",
        slTriggerPxType="mark",
        slOrdPx="-1",
    )
    c = live("okx", [dict(posMode="long_short_mode")], positions)

    def reply(method: str, path: str, params: Any = None, **kw: Any) -> Any:
        if path.endswith("/account/config"):
            return [dict(posMode="long_short_mode")]
        if path.endswith("/account/positions"):
            return positions
        return [stop] if params and params.get("ordType") == "conditional" else []

    c._request = reply
    c.hold_mode()
    c.current_positions()
    result = c._algo(stop, "conditional")
    strategies = c._strategies()
    assert len(strategies) == 1 and strategies[0]["protection_pending"]
    assert result["tdMode"] == "cross"


@pytest.mark.parametrize("state", ["canceled", "order_failed"])
def test_okx_recovery_finds_terminal_states(state: str) -> None:
    c = live("okx")
    c.register_client_oid_map(["sl42"], symbol=S)

    def reply(method: str, path: str, params: Any = None, **kw: Any) -> Any:
        if method == "POST":
            return [dict(algoId="15", algoClOrdId="sl42")]
        if params.get("state") == state:
            return [
                dict(
                    instId=OKX["instId"],
                    algoId="12",
                    algoClOrdId="sl42",
                    state=state,
                    uTime=NOW,
                )
            ]
        return []

    c._request = Mock(side_effect=reply)
    with pytest.raises(ValueError, match="terminal"):
        c.place_order(
            symbol=S,
            side="buy",
            qty=0.1,
            order_type="stop_market",
            stop_loss=120,
            client_oid="sl42",
        )
    assert all(call.args[0] == "GET" for call in c._request.call_args_list)


def test_okx_archive_for_end_only() -> None:
    c = live("okx", [])
    c.order_history_all(end_time_ms=NOW - 20 * DAY)
    assert c._request.call_args.args[1].endswith("orders-history-archive")


@pytest.mark.parametrize("count", [101, 201])
@pytest.mark.parametrize("key", ["orderId", "algoId"])
def test_binance_newest_page_exhausts_dense_timestamp(count: int, key: str) -> None:
    c = live("binance")

    def reply(method: str, path: str, params: Any) -> list[dict[str, Any]]:
        ids = list(range(1, count + 1))
        batch = (
            [i for i in ids if i >= params[key]][:100]
            if params.get(key)
            else ids[-100:]
        )
        return [
            {
                key: i,
                "symbol": S,
                "time": NOW - 1,
                "updateTime": NOW - 1,
                "status": "CANCELED",
                "origQty": "1",
                "executedQty": "0",
                "side": "BUY",
                "quantity": "1",
                "triggerPrice": "120",
                "workingType": "MARK_PRICE",
                "orderType": "STOP_MARKET",
                "algoStatus": "CANCELED",
                "reduceOnly": True,
            }
            for i in batch
        ]

    c._request = reply
    history = c.order_history_all if key == "orderId" else c.strategy_order_history
    rows = history(start_time_ms=NOW - 1000, end_time_ms=NOW)
    assert sorted(int(r["orderId"]) for r in rows) == list(range(1, count + 1))


@pytest.mark.parametrize("venue", ["binance", "gate"])
def test_paginated_execution_fees(venue: str) -> None:
    c = live(venue)

    def trades(method: str, path: str, params: Any) -> list[dict[str, Any]]:
        ids = list(range(1, 1002))
        if venue == "gate":
            batch = ids[params.get("offset", 0) :][:1000]
        else:
            assert "fromId" not in params or not {"startTime", "endTime"}.intersection(
                params
            )
            batch = (
                ids[-1000:]
                if "fromId" not in params
                else [i for i in ids if i >= params["fromId"]][:1000]
            )
        return [
            dict(
                id=i,
                order_id=8,
                orderId=8,
                qty=1,
                size=1,
                fee=".001",
                commission=".001",
                commissionAsset="USDT",
            )
            for i in batch
        ]

    c._request = trades
    raw = (
        dict(
            symbol=S,
            orderId=8,
            origQty="1001",
            executedQty="1001",
            avgPrice="100",
            side="BUY",
            status="FILLED",
        )
        if venue == "binance"
        else dict(
            contract="BTC_USDT",
            id=8,
            size="1001",
            left="0",
            fill_price="100",
            status="finished",
        )
    )
    row = c._normalize(raw)
    assert row["fee"] == "1.001" and not row["fee_pending"]


def test_binance_fees_cover_old_order_lifetime() -> None:
    c = live("binance")

    def trades(method: str, path: str, params: Any) -> list[dict[str, Any]]:
        if path.endswith("/order"):
            return dict(
                symbol=S,
                orderId=1,
                origQty="1",
                executedQty="1",
                side="BUY",
                status="FILLED",
                time=NOW - 12 * DAY,
                updateTime=NOW - 2 * DAY,
                avgPrice="100",
            )  # type: ignore[return-value]
        assert (
            "fromId" not in params and params["endTime"] - params["startTime"] < 7 * DAY
        )
        return [
            dict(orderId=1, id=i, qty=".5", commissionAsset="USDT", commission=".1")
            for i in (3, 10)
            if params["startTime"] <= NOW - i * DAY <= params["endTime"]
        ]

    c._request = trades
    row = c.order_info(order_id="1", symbol=S)
    assert not row["fee_pending"] and row["fee"] == "0.2"


def bybit_stop(state: str) -> dict[str, Any]:
    return dict(
        orderId="previous",
        orderStatus=state,
        orderLinkId="known",
        updatedTime=str(NOW - 3600000),
        positionIdx=0,
        symbol=S,
        side="Buy",
        qty="1",
        cumExecQty="0",
        triggerPrice="120",
        triggerBy="MarkPrice",
        triggerDirection=1,
        orderType="Market",
        reduceOnly=True,
    )


@pytest.mark.parametrize("state", ["Cancelled", "Rejected", "Deactivated"])
def test_bybit_terminal_history_prevents_resubmission(state: str) -> None:
    c = live("bybit")
    c.register_client_oid_map(["known"], symbol=S)

    def reply(method: str, path: str, params: Any = None, **kw: Any) -> Any:
        if method == "POST":
            return dict(orderId="fresh", orderLinkId="known")
        if path.endswith("/realtime"):
            return dict(list=[])
        if state in params.get("orderStatus", ""):
            assert int(params["startTime"]) >= NOW - DAY
            return dict(list=[bybit_stop(state)])
        return dict(
            list=[]
            if params.get("orderFilter")
            else [dict(bybit_stop("Filled"), orderId="other")]
        )

    c._request = Mock(side_effect=reply)
    rows = c.order_history_all(start_time_ms=NOW - 9 * DAY, end_time_ms=NOW)
    assert {r["orderId"] for r in rows} == {"previous", "other"}
    with pytest.raises(ValueError, match="terminal"):
        c.place_order(
            symbol=S,
            side="buy",
            qty=1,
            stop_loss=120,
            order_type="stop_market",
            client_oid="known",
        )
    assert all(call.args[0] == "GET" for call in c._request.call_args_list)


def test_bybit_open_history_stays_live() -> None:
    c = live("bybit", {"list": [bybit_stop("Untriggered")]}, {"list": []})
    (row,) = c.strategy_order_history()
    assert row["status"] == row["orderStatus"] == "live" and not row.get(
        "executeOrderId"
    )


def test_bybit_protected_entry_requires_parent_link() -> None:
    c = live(
        "bybit",
        dict(marginMode="ISOLATED_MARGIN"),
        dict(list=[dict(positionIdx=0, symbol=S)]),
        dict(orderId="9", orderLinkId=""),
    )
    with pytest.raises(ValueError):
        c.place_order(symbol=S, qty=1, side="sell", stop_loss=120)
    assert all(call.args[0] == "GET" for call in c._request.call_args_list)


def assert_futures_grant(info: dict[str, Any], expected: bool | None) -> None:
    known, grants, access = {
        True: (True, ["futures"], "read_and_write"),
        False: (True, [], "read_only"),
        None: (False, None, "unknown"),
    }[expected]
    assert info["permissionsKnown"] is known
    assert info["permissions"] == grants
    assert info["permType"] == access
    assert (isolated_margin_capability_error(info) is None) is (expected is True)


@pytest.mark.parametrize(
    "account,restrictions,expected",
    [
        (dict(canTrade=True), dict(enableFutures=True), True),
        (
            dict(canTrade=True, multiAssetsMargin=False),
            dict(
                enableFutures=True, enableReading=True, enableSpotAndMarginTrading=False
            ),
            True,
        ),
        (dict(canTrade=True), dict(enableFutures=True, enableReading=False), None),
        (dict(canTrade=True), dict(enableFutures=True, enableReading="true"), None),
        (dict(canTrade=True, multiAssetsMargin=True), dict(enableFutures=True), False),
        (
            dict(canTrade=True, multiAssetsMargin="false"),
            dict(enableFutures=True),
            None,
        ),
        (dict(canTrade=True), dict(enableFutures=False, enableReading=True), False),
        (
            dict(canTrade=True),
            dict(enableFutures=False, enableSpotAndMarginTrading=True),
            False,
        ),
        (dict(canTrade=False), dict(enableFutures=True), False),
        (dict(canTrade=True), dict(enableSpotAndMarginTrading=True), None),
        (dict(canTrade=True), dict(enableFutures="true"), None),
        (dict(canTrade=True), dict(enableFutures=1), None),
        (dict(canTrade=True), [], None),
        (dict(canTrade="true"), dict(enableFutures=True), None),
        (dict(canTrade=None), dict(enableFutures=True), None),
        ({}, dict(enableFutures=True), None),
    ],
)
def test_binance_account_permissions_need_both_affirmative_grants(
    account: dict[str, Any], restrictions: Any, expected: bool | None
) -> None:
    info = live("binance", dict(account, uid="5"), restrictions).account_info()
    assert_futures_grant(info, expected)


@pytest.mark.parametrize(
    "failure",
    [
        TimeoutError(),
        Mock(status_code=403, json=lambda: {"enableFutures": True}),
        Mock(status_code=200, json=lambda: {"code": -2015, "enableFutures": True}),
        Mock(status_code=200, json=Mock(side_effect=ValueError())),
    ],
    ids=["timeout", "http-error", "api-error", "invalid-json"],
)
def test_binance_restriction_error_does_not_reuse_last_grant(failure: Any) -> None:
    session = Mock()
    account = Mock(
        status_code=200,
        json=lambda: dict(canTrade=True, totalMarginBalance="12", availableBalance="7"),
    )
    balance = Mock(
        status_code=200, json=lambda: [dict(asset="USDT", accountAlias="abc")]
    )
    session.request.side_effect = [
        account,
        Mock(status_code=200, json=lambda: {"enableFutures": True}),
        balance,
        account,
        failure,
        balance,
    ]
    client = p.BinancePrivateClient(
        "key", "secret", session=session, environ={}, now_seconds=NOW / 1000
    )
    assert_futures_grant(client.account_info(), True)
    info = client.account_info()
    assert_futures_grant(info, None)
    assert (info["userId"], info["usdtEquity"], info["available"]) == ("abc", "12", "7")
    assert [
        (c.args[0], c.args[1].split("?")[0]) for c in session.request.call_args_list
    ] == [
        ("GET", "https://fapi.binance.com/fapi/v2/account"),
        ("GET", "https://api.binance.com/sapi/v1/account/apiRestrictions"),
        ("GET", "https://fapi.binance.com/fapi/v2/balance"),
    ] * 2


def test_binance_api_restrictions_use_signed_configurable_sapi_origin() -> None:
    session = Mock()
    account = Mock(status_code=200, json=lambda: {"uid": "5", "canTrade": True})
    restrictions = Mock(status_code=200, json=lambda: {"enableFutures": True})
    session.request.side_effect = [account, restrictions]
    client = p.create_live_trading_client(
        "binance",
        api_key="key",
        api_secret="secret",
        session=session,
        now_seconds=NOW / 1000,
        sapi_base_url="https://sapi-test.binance.com/",
    )
    assert_futures_grant(client.account_info(), True)
    fapi_call, sapi_call = session.request.call_args_list
    assert fapi_call.args[1].startswith("https://fapi.binance.com/fapi/v2/account?")
    assert sapi_call.args[0] == "GET" and sapi_call.kwargs["data"] is None
    assert sapi_call.kwargs["allow_redirects"] is False
    sapi_url = sapi_call.args[1]
    assert sapi_url.startswith(
        "https://sapi-test.binance.com/sapi/v1/account/apiRestrictions?"
    )
    payload, signature = sapi_url.split("?", 1)[1].split("&signature=")
    assert (
        signature == hmac.new(b"secret", payload.encode(), hashlib.sha256).hexdigest()
    )
    assert sapi_call.kwargs["headers"]["X-MBX-APIKEY"] == "key"
    assert payload == f"timestamp={NOW}&recvWindow=5000"


@pytest.mark.parametrize("url", ["http://example.org", "https://a@b", "https://a/?x"])
def test_binance_requires_https_sapi_origin(url: str) -> None:
    with pytest.raises(ValueError):
        p.BinancePrivateClient("key", "secret", sapi_base_url=url)


WALLET = dict(
    currency="USDT",
    total="500",
    available="500",
    in_dual_mode=False,
    position_mode="single",
    margin_mode=0,
)


def test_gate_documented_id_required_and_checked() -> None:
    c = live("gate", WALLET, {"user_id": 217})
    info = c.account_info()
    assert info["userId"] == "217" and p.venue_account_fingerprint(
        "gate", info
    ).startswith("gate:")
    assert c._request.call_args.args == ("GET", "/account/detail")
    for wallet, detail in [
        (WALLET, {}),
        (WALLET, {"user_id": 0}),
        (dict(WALLET, user=75), {"user_id": 76}),
    ]:
        with pytest.raises(ValueError):
            live("gate", wallet, detail).account_info()


GATE_DETAIL = dict(
    user_id=217, key=dict(mode=1), tier=2, ip_whitelist=[], copy_trading_role=0
)
GATE_WRITE = dict(name="futures", read_only=False)
GATE_READ = dict(name="futures", read_only=True)
GATE_SIGNER = "fixturekey12" + "0" * 20
GATE_OTHER_SIGNER = GATE_SIGNER[:12] + "1" * 20
GATE_KEY = dict(state=1, mode=1, user_id=217, key=GATE_SIGNER, perms=[GATE_WRITE])
GATE_MASKED_KEY = dict(GATE_KEY, key=GATE_SIGNER[:12] + "*****")


@pytest.mark.parametrize(
    "signer", [GATE_SIGNER, GATE_OTHER_SIGNER], ids=["first", "second"]
)
@pytest.mark.parametrize(
    "filters",
    [{}, dict(ip_whitelist=["192.0.2.1"], currency_pairs=[])],
    ids=["prefix-only", "matching-restrictions"],
)
def test_gate_masked_inventory_cannot_identify_either_signer(
    signer: str, filters: dict[str, Any]
) -> None:
    client = p.GatePrivateClient(signer, "fixture", session=Mock(), environ={})
    detail = dict(GATE_DETAIL, **filters)
    record = dict(GATE_MASKED_KEY, **filters)
    request = Mock(side_effect=[WALLET, detail, [record]])
    setattr(client, "_request", request)
    assert_futures_grant(client.account_info(), None)


@pytest.mark.parametrize(
    "detail_key,record",
    [
        pytest.param(
            dict(permissions=["futures"], read_only=False, perms=[GATE_READ]),
            GATE_KEY,
            id="detail-aliases-disagree",
        ),
        pytest.param(
            dict(key=GATE_OTHER_SIGNER, permissions=["futures"], read_only=False),
            GATE_KEY,
            id="detail-names-another-signer",
        ),
        pytest.param(
            dict(perms=[dict(GATE_WRITE, write=False)]),
            GATE_KEY,
            id="detail-conflicting-write-flag",
        ),
        pytest.param({}, dict(GATE_KEY, read_only=True), id="inventory-read-only"),
        pytest.param(
            {},
            dict(GATE_KEY, perms=[GATE_WRITE, dict(name="spot", read_only=True)]),
            id="second-grant-read-only",
        ),
        pytest.param(
            {},
            dict(GATE_KEY, perms=[dict(GATE_WRITE, write=1)]),
            id="malformed-grant-write-flag",
        ),
        pytest.param(
            dict(perms=[GATE_WRITE, GATE_READ]), GATE_KEY, id="detail-duplicate-futures"
        ),
        pytest.param(
            dict(read_only=True, perms=[GATE_WRITE]), GATE_KEY, id="detail-read-only"
        ),
        pytest.param(
            dict(perms=[GATE_WRITE]),
            dict(GATE_KEY, perms=[GATE_READ]),
            id="inventory-denies-detail-grant",
        ),
        pytest.param(
            dict(perms=[GATE_READ]), GATE_KEY, id="detail-denies-inventory-grant"
        ),
        pytest.param(dict(futures=dict(write=True)), GATE_MASKED_KEY, id="masked-only"),
        pytest.param(
            {}, dict(GATE_KEY, permissions=[GATE_READ]), id="inventory-aliases"
        ),
        pytest.param(
            {}, dict(GATE_KEY, futures=False), id="inventory-futures-disabled"
        ),
        pytest.param(
            {},
            dict(GATE_KEY, perms=[dict(GATE_WRITE, write=False)]),
            id="inventory-write-flag",
        ),
    ],
)
def test_gate_conflicting_permission_evidence_blocks_open(
    detail_key: dict[str, Any], record: dict[str, Any]
) -> None:
    detail = dict(GATE_DETAIL, key=dict(mode=1, **detail_key))
    client = p.GatePrivateClient(GATE_SIGNER, "fixture", session=Mock(), environ={})
    setattr(client, "_request", Mock(side_effect=[WALLET, detail, [record]]))
    info = client.account_info()
    assert (info["userId"], info["usdtEquity"], info["available"]) == (
        "217",
        "500",
        "500",
    )
    assert info["permType"] in {"unknown", "read_only"}
    assert info["permissions"] in (None, [])
    assert isolated_margin_capability_error(info)


@pytest.mark.parametrize(
    "records,expected",
    [
        ([GATE_KEY], True),
        ([dict(GATE_KEY, key=GATE_OTHER_SIGNER)], None),
        ([dict(GATE_KEY, key=GATE_OTHER_SIGNER), GATE_KEY], True),
        ([dict(GATE_KEY, key="other"), GATE_KEY], True),
        ([dict(GATE_KEY, perms=[dict(name="spot", read_only=False)])], False),
        ([dict(GATE_KEY, perms=[dict(name="delivery", read_only=False)])], False),
        (
            [
                dict(GATE_KEY, key="other"),
                dict(GATE_KEY, perms=[dict(GATE_WRITE, read_only=True)]),
            ],
            False,
        ),
        ([dict(GATE_KEY, perms=[dict(name="copy", read_only=False)])], False),
        (
            [dict(GATE_KEY, perms=[GATE_WRITE, dict(name="copy", read_only=False)])],
            False,
        ),
        ([dict(GATE_KEY, perms=[GATE_WRITE, dict(GATE_WRITE, read_only=True)])], None),
        ([dict(GATE_KEY, perms=[dict(name="futures")])], None),
        ([dict(GATE_KEY, perms=[dict(GATE_WRITE, read_only=0)])], None),
        ([dict(GATE_KEY, perms=[dict(GATE_WRITE, read_only="false")])], None),
        ([dict(GATE_KEY, perms=[GATE_WRITE, None])], None),
        ([dict(GATE_KEY, perms=None)], None),
        ([dict(GATE_KEY, perms=["futures"])], None),
        ([dict(GATE_KEY, state=2)], None),
        ([dict(GATE_KEY, state=3)], None),
        ([dict(GATE_KEY, state=True)], None),
        ([dict(GATE_KEY, user_id=218)], None),
        ([dict(GATE_KEY, mode=2)], None),
        ([dict(GATE_KEY, key=dict(mode=1))], None),
        ([dict(GATE_KEY, key="other")], None),
        ([dict(GATE_KEY, key=GATE_SIGNER[:3] + "*****")], None),
        ([dict(GATE_KEY, key=GATE_SIGNER[:12] + "*")], None),
        ([GATE_KEY, GATE_KEY], None),
        ([GATE_MASKED_KEY, GATE_MASKED_KEY], None),
        ([GATE_KEY, GATE_MASKED_KEY], None),
        ([GATE_MASKED_KEY, dict(GATE_KEY, state=2)], None),
        ([GATE_KEY, {}], None),
        ([], None),
        (None, None),
        (dict(key=dict(mode=1), perms=[GATE_WRITE]), None),
    ],
)
def test_gate_grant_requires_futures_write_on_the_calling_key(
    records: Any, expected: bool | None
) -> None:
    client = p.GatePrivateClient(GATE_SIGNER, "fixture", session=Mock(), environ={})
    request = Mock(side_effect=[WALLET, GATE_DETAIL, records])
    setattr(client, "_request", request)
    assert_futures_grant(client.account_info(), expected)
    assert request.call_args.args == ("GET", "/account/main_keys")


@pytest.mark.parametrize(
    "detail,expected",
    [
        (
            dict(
                GATE_DETAIL, key=dict(mode=1, permissions=["futures"], read_only=False)
            ),
            None,
        ),
        (dict(GATE_DETAIL, copy_trading_role=1), False),
        (dict(GATE_DETAIL, copy_trading_role=2), False),
        (dict(GATE_DETAIL, copy_trading_role=3), False),
        (dict(GATE_DETAIL, read_only=True), None),
        (dict(GATE_DETAIL, write=False), None),
        (dict(GATE_DETAIL, permissions=["spot"]), None),
        (dict(GATE_DETAIL, perms=[GATE_READ]), None),
        (dict(GATE_DETAIL, futures=dict(read_only=True)), None),
        (dict(GATE_DETAIL, key=dict(mode=1, futures=dict(write=True))), None),
        (dict(GATE_DETAIL, key=dict(mode=1, perms=[GATE_WRITE])), None),
        (dict(GATE_DETAIL, key=dict(mode=1, read_only=True)), None),
        (dict(GATE_DETAIL, key=dict(mode=2)), None),
        (dict(GATE_DETAIL, key=None), None),
    ],
)
@pytest.mark.parametrize(
    "wallet",
    [WALLET, dict(WALLET, permissions=["futures"], read_only=False)],
    ids=["plain-wallet", "wallet-claims-write"],
)
def test_gate_detail_and_wallet_permission_evidence(
    wallet: dict[str, Any], detail: dict[str, Any], expected: bool | None
) -> None:
    client = p.GatePrivateClient(GATE_SIGNER, "fixture", session=Mock(), environ={})
    setattr(client, "_request", Mock(side_effect=[wallet, detail, [GATE_KEY]]))
    assert_futures_grant(client.account_info(), expected)


@pytest.mark.parametrize(
    "field,value",
    [
        ("read_only", True),
        ("permissions", ["spot"]),
        ("perms", [GATE_READ]),
        ("write", False),
        ("futures", dict(read_only=True)),
        ("copy_trading_role", 1),
        ("copy_trading_role", False),
    ],
)
def test_gate_wallet_permission_conflict_blocks_open(field: str, value: Any) -> None:
    wallet = {**WALLET, field: value}
    client = p.GatePrivateClient(GATE_SIGNER, "fixture", session=Mock(), environ={})
    setattr(client, "_request", Mock(side_effect=[wallet, GATE_DETAIL, [GATE_KEY]]))
    assert_futures_grant(client.account_info(), None)


@pytest.mark.parametrize(
    "role,expected",
    [(1, None), (False, None), (0.0, None), ("0", None), (None, None), (0, True)],
)
def test_gate_matching_key_requires_strict_zero_copy_trading_role(
    role: Any, expected: bool | None
) -> None:
    record = dict(GATE_KEY, copy_trading_role=role)
    client = p.GatePrivateClient(GATE_SIGNER, "fixture", session=Mock(), environ={})
    setattr(client, "_request", Mock(side_effect=[WALLET, GATE_DETAIL, [record]]))
    assert_futures_grant(client.account_info(), expected)


def test_gate_unified_mode_cannot_authorize_isolated_open() -> None:
    client = p.GatePrivateClient(GATE_SIGNER, "fixture", session=Mock(), environ={})
    detail = dict(GATE_DETAIL, key=dict(mode=2))
    record = dict(GATE_KEY, mode=2)
    setattr(
        client,
        "_request",
        Mock(side_effect=[dict(WALLET, margin_mode=1), detail, [record]]),
    )
    info = client.account_info()
    assert_futures_grant(info, None)
    assert info["isolatedMarginSupported"] is False


@pytest.mark.parametrize(
    "changes,expected",
    [
        ({}, True),
        (dict(perms=[GATE_READ]), False),
        (dict(perms=[dict(name="spot", read_only=False)]), False),
        (dict(key="z" * 12 + "*****"), None),
        (dict(ip_whitelist=[]), None),
        (dict(currency_pairs=["ETH_USDT"]), None),
        (dict(user_id=999), None),
        (dict(mode=2), None),
        (dict(state=2), None),
    ],
)
def test_gate_main_key_inventory_matches_signer_restrictions(
    changes: dict[str, Any], expected: bool | None
) -> None:
    # Both fields are supplied by the signed /account/detail and by main_keys.
    filters = dict(ip_whitelist=["192.0.2.1"], currency_pairs=[])
    detail = dict(GATE_DETAIL, **filters)
    row = dict(GATE_KEY, **filters, name="fixture", created_at=1753030929)
    row.update(changes)
    client = p.GatePrivateClient(GATE_SIGNER, "fixture", session=Mock(), environ={})
    other = dict(row, key="b" * 12 + "*****", perms=[GATE_READ])
    setattr(client, "_request", Mock(side_effect=[WALLET, detail, [other, row]]))
    assert_futures_grant(client.account_info(), expected)


def test_gate_duplicate_masked_keys_fail_closed_even_with_matching_restrictions() -> (
    None
):
    filters = dict(ip_whitelist=["192.0.2.1"], currency_pairs=[])
    detail = dict(GATE_DETAIL, **filters)
    row = dict(GATE_MASKED_KEY, **filters)
    client = p.GatePrivateClient(GATE_SIGNER, "fixture", session=Mock(), environ={})
    setattr(
        client,
        "_request",
        Mock(side_effect=[WALLET, detail, [row, dict(row, perms=[GATE_READ])]]),
    )
    assert_futures_grant(client.account_info(), None)


def test_gate_main_keys_signed_lookup_does_not_cache_or_export_grants() -> None:
    session = Mock()
    session.request.side_effect = [
        Mock(status_code=200, json=Mock(return_value=response))
        for response in (WALLET, GATE_DETAIL, [GATE_KEY], WALLET, GATE_DETAIL)
    ] + [Mock(status_code=403, json=lambda: {"label": "FORBIDDEN"})]
    client = p.GatePrivateClient(
        GATE_SIGNER, "fixture", session=session, now_seconds=NOW / 1000, environ={}
    )
    info = client.account_info()
    assert_futures_grant(info, True)
    assert "fixturekey12" not in repr(info)
    denied = client.account_info()
    assert_futures_grant(denied, None)
    assert denied["userId"] == "217" and denied["usdtEquity"] == "500"
    paths = ["/futures/usdt/accounts", "/account/detail", "/account/main_keys"]
    assert [call.args for call in session.request.call_args_list] == [
        ("GET", "https://api.gateio.ws/api/v4" + path) for path in paths * 2
    ]
    headers = session.request.call_args.kwargs["headers"]
    digest = hashlib.sha512(b"").hexdigest()
    payload = f"GET\n/api/v4/account/main_keys\n\n{digest}\n{NOW // 1000}"
    assert headers["KEY"] == GATE_SIGNER
    assert (
        headers["SIGN"] == hmac.new(b"fixture", payload.encode(), "sha512").hexdigest()
    )


@pytest.mark.parametrize(
    "inventory,expected",
    [
        ([GATE_KEY], True),
        (
            [
                dict(GATE_KEY, key="z" * 12 + "*****"),
                dict(GATE_KEY, perms=[dict(GATE_WRITE, read_only=True)]),
            ],
            False,
        ),
        ([dict(GATE_KEY, perms=[dict(GATE_WRITE, read_only=True)])], False),
        ([dict(GATE_KEY, perms=[dict(name="spot", read_only=False)])], False),
        ([dict(GATE_KEY, user_id=218)], None),
        ([dict(GATE_KEY, state=2)], None),
        ([dict(GATE_KEY, key="otherkey1234*****")], None),
        ([dict(GATE_KEY, key=GATE_SIGNER[:4] + "*****")], None),
        ([dict(GATE_KEY, key=dict(mode=1))], None),
        ([dict(GATE_KEY, perms=[dict(name="futures")])], None),
        ([GATE_KEY, dict(GATE_KEY, perms=[])], None),
        ([GATE_MASKED_KEY, dict(GATE_KEY, perms=[])], None),
        ([GATE_KEY, {}], None),
        ([], None),
    ],
)
def test_gate_main_keys_requires_unique_active_signer(
    inventory: list[dict[str, Any]], expected: bool | None
) -> None:
    session = Mock()
    session.request.side_effect = [
        Mock(status_code=200, json=Mock(return_value=body))
        for body in (WALLET, GATE_DETAIL, inventory)
    ]
    client = p.GatePrivateClient(
        GATE_SIGNER, "fixture", session=session, now_seconds=NOW / 1000, environ={}
    )
    assert_futures_grant(client.account_info(), expected)


def test_gate_order_value_min_enforces_minimum_notional() -> None:
    raw = dict(GATE, order_value_min=5)
    c = live("gate", contracts={S: raw})
    assert c._contract(S).min_notional == D(5)
    with pytest.raises(ValueError, match="notional"):
        c.place_order(symbol=S, side="buy", qty=0.01, order_type="limit", price=100)
    c._request.assert_not_called()


@pytest.mark.parametrize(
    "venue,responses",
    [
        ("binance", [dict(uid="5", canTrade=True), {}]),
        ("gate", [WALLET, {"user_id": 5}]),
        ("okx", [[dict(uid="5", acctLv="2")]]),
        ("bitget", [dict(permissions=["spot_trade"], permType="read_and_write")]),
        ("bitget", [dict(permissions=[])]),
    ],
)
def test_account_capability_does_not_prove_key_grant(
    venue: str, responses: list[Any]
) -> None:
    info = live(venue, *responses).account_info()
    assert info.get("permType") != "read_and_write" and "futures" not in (
        info.get("permissions") or []
    )
    assert isolated_margin_capability_error(info)


@pytest.mark.parametrize(
    "permissions,access,expected",
    [
        (["uta_trade"], "read_and_write", True),
        (["futures_order", "futures_position"], "read_and_write", True),
        (["uta_trade"], "read_only", False),
        (["spot_trade"], "read_and_write", False),
        (["futures_order"], "read_and_write", False),
        (["uta_trade", "copy_futures_order"], "read_and_write", False),
        (["uta_trade", "copy_futures_position"], "read_and_write", False),
        (["uta_trade", None], "read_and_write", None),
        (["uta_trade"], None, None),
        (["uta_trade"], "unknown", None),
        ("uta_trade", "read_and_write", None),
        (None, "read_and_write", None),
        ([], "read_and_write", None),
    ],
)
def test_bitget_futures_key_permissions(
    permissions: Any, access: str | None, expected: bool | None
) -> None:
    key: dict[str, Any] = dict(userId="5", permType=access)
    if permissions is not None:
        key["permissions"] = permissions
    client = live("bitget", key)
    info = client.account_info()
    assert info["permissionsKnown"] is (expected is not None)
    assert (info["permType"] == "read_and_write") is (expected is True)
    assert (isolated_margin_capability_error(info) is None) is (expected is True)
    client._request.assert_called_once_with("GET", "/api/v3/account/info")


@pytest.mark.parametrize(
    "key,expected",
    [
        (dict(readOnly=0, permissions={"ContractTrade": ["Order", "Position"]}), True),
        (dict(readOnly=0, permissions={"Derivatives": ["DerivativesTrade"]}), True),
        (dict(readOnly=1, permissions={"ContractTrade": ["Order", "Position"]}), False),
        (dict(readOnly=0, permissions={"Spot": ["SpotTrade"]}), False),
        (dict(readOnly=0, permissions={"ContractTrade": ["Order"]}), False),
        (
            dict(
                readOnly=0,
                permissions={
                    "Derivatives": ["DerivativesTrade"],
                    "ContractTrade": [],
                    "CopyTrading": [],
                },
            ),
            True,
        ),
        (dict(readOnly=0, permissions={"CopyTrading": ["CopyTradingTrade"]}), False),
        (
            dict(
                readOnly=0,
                permissions={
                    "CopyTrading": ["CopyTradingTrade"],
                    "ContractTrade": ["Order", "Position"],
                },
            ),
            False,
        ),
        (
            dict(readOnly=0, permissions={"ContractTrade": ["Order", "Position", {}]}),
            None,
        ),
        (dict(readOnly=0, permissions={"Derivatives": "DerivativesTrade"}), None),
        (
            dict(
                readOnly=0,
                permissions={
                    "ContractTrade": ["Order", "Position"],
                    "Derivatives": None,
                },
            ),
            None,
        ),
        (
            dict(
                readOnly=0,
                permissions={
                    "ContractTrade": ["Order", "Position"],
                    "CopyTrading": False,
                },
            ),
            None,
        ),
        (dict(readOnly=False, permissions={"Derivatives": ["DerivativesTrade"]}), None),
        (dict(readOnly="0", permissions={"Derivatives": ["DerivativesTrade"]}), None),
        (dict(permissions={"Derivatives": ["DerivativesTrade"]}), None),
        (dict(readOnly=0), None),
    ],
)
def test_bybit_futures_key_permissions(
    key: dict[str, Any], expected: bool | None
) -> None:
    info = live(
        "bybit",
        dict(marginMode="ISOLATED_MARGIN", unifiedMarginStatus=5),
        dict(key, userID=5),
    ).account_info()
    assert_futures_grant(info, expected)


@pytest.mark.parametrize(
    "config,expected",
    [
        (
            dict(acctLv="2", posMode="net_mode", perm="read_only,trade", roleType="0"),
            True,
        ),
        (dict(acctLv="3", posMode="long_short_mode", perm="trade"), True),
        (dict(acctLv="2", posMode="net_mode", perm="read_only"), False),
        (dict(acctLv="1", posMode="net_mode", perm="read_only,trade"), False),
        (dict(acctLv="4", posMode="net_mode", perm="read_only,trade"), False),
        (dict(acctLv="2", posMode="net_mode", perm="trade", roleType="1"), False),
        (dict(acctLv="2", posMode="net_mode", perm="trade", roleType="2"), False),
        (dict(acctLv="2", posMode="net_mode", perm="copy_trade"), False),
        (dict(acctLv="2", posMode="net_mode", perm=""), None),
        (dict(acctLv="2", posMode="net_mode", perm=["trade"]), None),
        (dict(acctLv="2", posMode="net_mode"), None),
        (dict(acctLv="2", posMode="unknown", perm="trade"), None),
        (dict(acctLv="2", posMode=[], perm="trade"), None),
        (dict(acctLv="2", perm="trade"), None),
        (dict(posMode="net_mode", perm="trade"), None),
        (dict(acctLv="2"), None),
    ],
)
def test_okx_futures_key_permissions(
    config: dict[str, Any], expected: bool | None
) -> None:
    info = live("okx", [dict(config, uid="5")]).account_info()
    assert_futures_grant(info, expected)


@pytest.mark.parametrize(
    "margin,mode,reported,hold",
    [
        (2, "single", "portfolio", "one_way_mode"),
        (1, "dual", "multi_currency", "hedge_mode"),
        (0, "dual_plus", "classic", "split"),
        (3, "dual_plus", "single_currency", "split"),
    ],
)
def test_gate_unsupported_account_modes_block_open(
    margin: int, mode: str, reported: str, hold: str
) -> None:
    raw = dict(
        WALLET, margin_mode=margin, position_mode=mode, in_dual_mode=mode == "dual"
    )
    c = live("gate", raw, {"user_id": 88}, raw, {"id": 12})
    assert c.account_info()["marginMode"] == reported
    assert c.hold_mode() == hold
    with pytest.raises(ValueError):
        c.place_order(symbol=S, qty=1, side="sell")
    assert all(call.args[0] == "GET" for call in c._request.call_args_list)


def gate_stop(**kwargs: Any) -> dict[str, Any]:
    return (
        dict(
            id=7,
            status="open",
            initial=dict(
                text="t-protect",
                contract=GATE["name"],
                size=100,
                price="0",
                reduce_only=True,
            ),
            trigger=dict(price="120", price_type=1, rule=1),
        )
        | kwargs
    )


def test_gate_confirm_rejects_wire_alias() -> None:
    c = live("gate", [], [], dict(id=7), [gate_stop()])
    c.register_client_oid_map({"protect": "t-different"}, symbol=S)
    with pytest.raises(ValueError):
        c.place_order(
            symbol=S,
            qty=1,
            side="buy",
            order_type="stop_market",
            stop_loss=120,
            client_oid="protect",
        )
    assert not c._owned(c._price_order(gate_stop()))


@pytest.mark.parametrize("field,value", [("contract", "ETH_USDT"), ("id", "13")])
def test_gate_cancel_checks_identity_before_delete(field: str, value: str) -> None:
    c = live(
        "gate", dict(id="12", contract=GATE["name"], text="t-abcd") | {field: value}
    )
    with pytest.raises(ValueError):
        c.cancel_order(symbol=S, order_id="12")
    assert [call.args[0] for call in c._request.call_args_list] == ["GET"]


def test_gate_cancel_client_uses_verified_order_number() -> None:
    row = dict(id=12, contract=GATE["name"], text="t-abcd")
    c = live("gate", row, row)
    assert c.cancel_order(symbol=S, client_oid="abcd")["orderId"] == "12"
    assert c._request.call_args.args == ("DELETE", "/futures/usdt/orders/12")


def test_gate_close_all_resolves_exact_child() -> None:
    raw = gate_stop(
        status="finished",
        finish_as="succeeded",
        finish_time=NOW // 1000,
        order_type="close-short-position",
        trade_id=2,
        initial=dict(
            contract=GATE["name"], size=0, close=True, price="0", reduce_only=True
        ),
    )
    child = dict(
        id=2,
        contract=GATE["name"],
        size=10,
        left=0,
        fill_price="120",
        status="finished",
        fee="0.1",
        is_reduce_only=True,
    )
    c = live("gate", [raw], child)
    (stop,) = c.strategy_order_history()
    assert (stop["qty"], stop["cumExecQty"], stop["executeOrderId"]) == (
        "0.1",
        "0.1",
        "2",
    )
    fills, issues = executor.match_venue_stop_fills(
        [stop], [c._normalize(child)], known_order_ids=set(), venue="gate"
    )
    assert len(fills) == 1 and not issues
    for wrong in [dict(id=4), dict(contract="ETH_USDT"), dict(size=-10)]:
        with pytest.raises(ValueError):
            live("gate", [raw], child | wrong).strategy_order_history()


def test_gate_cancelled_zero_close_and_unknown_expiry() -> None:
    c = live(
        "gate",
        [
            dict(
                id="1",
                contract=GATE["name"],
                size=0,
                left=0,
                is_close=True,
                finish_as="cancelled",
                status="finished",
                fill_price=0,
            )
        ],
    )
    (row,) = c.order_history()
    assert (
        row["orderStatus"] == "cancelled"
        and row["cumExecQty"] == "0"
        and not row["side"]
    )
    for ttl in (30, 604800):
        raw = gate_stop()
        raw["trigger"]["expiration"] = ttl
        stop = c._price_order(raw)
        assert stop["expiring"] and stop["orderStatus"] != "live"


@pytest.mark.parametrize("venue,raw", [("binance", BTC), ("gate", GATE), ("okx", OKX)])
def test_paper_live_retry_and_terminal_replay_are_generation_bound(
    venue: str, raw: dict[str, Any]
) -> None:
    c = p.DryRunVenueTradingClient(venue, contracts={S: raw}, orderbook={S: (99, 101)})
    c.place_order(symbol=S, side="sell", qty=1)
    stop: dict[str, Any] = dict(
        symbol=S,
        side="buy",
        qty=1,
        order_type="stop_market",
        stop_loss=120,
        client_oid="protect-1",
    )
    ack = c.place_order(**stop)
    c = p.DryRunVenueTradingClient(venue, checkpoint=c.checkpoint())
    assert c.place_order(**stop)["orderId"] == ack["orderId"]
    assert len(c.unfilled_strategy_orders()) == 1
    c.set_book(S, 121, 122)
    c = p.DryRunVenueTradingClient(venue, checkpoint=c.checkpoint())
    c.set_book(S, 99, 101)
    with pytest.raises(ValueError):
        c.place_order(**stop)
    c.place_order(symbol=S, qty=1, side="sell", stop_loss=140)
    with pytest.raises(ValueError):
        c.place_order(**stop)
    c.set_book(S, 121, 122)
    assert c.current_positions()[0]["total"] == "1"
    assert [s["stopLoss"] for s in c.unfilled_strategy_orders()] == ["140"]


def test_paper_stop_cannot_be_transplanted_to_new_leg() -> None:
    c = p.DryRunVenueTradingClient("binance", orderbook={S: (99, 101)})
    c.place_order(symbol=S, side="sell", qty=1, stop_loss=120)
    stale = c.checkpoint()["stops"]
    c.close_position(symbol=S, qty=1, pos_side="short")
    c.place_order(symbol=S, side="sell", qty=1)
    saved = c.checkpoint()
    saved.update(stops=stale, stop_history=[])
    with pytest.raises(ValueError):
        c.restore_checkpoint(saved)
    assert not c.unfilled_strategy_orders()


def test_paper_failed_resting_fill_still_executes_crossed_stop() -> None:
    c = p.DryRunVenueTradingClient("binance", orderbook={S: (99, 101)})
    c.place_order(symbol=S, side="sell", qty=1, stop_loss=120)
    c.place_order(
        symbol=S, side="sell", qty=1, price=110, order_type="limit", stop_loss=115
    )
    with pytest.raises(ValueError):
        c.set_book(S, 121, 122)
    assert not c.current_positions() and not c.unfilled_strategy_orders()
    assert c.strategy_order_history()[0]["status"] == "success"
    assert any(r["orderStatus"] == "cancelled" for r in c.order_history())


def test_paper_reduction_checked_on_admission_and_after_shrink() -> None:
    c = p.DryRunVenueTradingClient("binance", orderbook={S: (99, 101)})
    c.place_order(symbol=S, side="sell", qty=1, stop_loss=120)
    with pytest.raises(ValueError):
        c.place_order(
            symbol=S,
            side="sell",
            qty=1,
            price=110,
            order_type="limit",
            reduce_only=True,
        )
    c.place_order(
        symbol=S, side="buy", qty=1, price=90, order_type="limit", reduce_only=True
    )
    c.close_position(symbol=S, pos_side="short", qty=0.2)
    assert not c.unfilled_orders()
    c.set_book(S, 89, 90)
    assert c.current_positions()[0]["total"] == "0.8"
    c.set_book(S, 121, 122)
    assert not c.current_positions()


@pytest.mark.parametrize(
    "side,price",
    [
        ("buy", D("90")),
        ("buy", D("99")),
        ("buy", D("100.01")),
        ("sell", D("99.99")),
        ("sell", D("110")),
    ],
)
def test_paper_maker_limit_reservation_and_price(side: str, price: D) -> None:
    c = p.DryRunVenueTradingClient(
        "binance", orderbook={S: (99, 101)}, initial_equity=price + D("0.5")
    )
    c.place_order(
        symbol=S,
        side=side,
        qty=1,
        price=price,
        order_type="limit",
        time_in_force="post_only",
    )
    free = c.account_assets()["available"]
    c.simulate_maker_fills()
    assert c.order_history()[0]["avgPrice"] == str(price)
    assert c.account_assets()["available"] == free


def test_paper_forced_maker_revalidates_restored_size_and_notional() -> None:
    raw = dict(BTC, maxQty="1", min_notional=5, max_limit_notional_usd=100)
    c = p.DryRunVenueTradingClient(
        "binance", contracts={S: raw}, orderbook={S: (99, 101)}
    )
    ack = c.place_order(
        symbol=S,
        side="buy",
        qty=1,
        order_type="limit",
        time_in_force="post_only",
        price=90,
    )
    for qty, price in [("2", "90"), (".001", "90"), ("1", "101")]:
        state = c.checkpoint()
        state["resting"][ack["orderId"]].update(size=qty, price=price)
        with pytest.raises(ValueError):
            copy = p.DryRunVenueTradingClient("binance", checkpoint=state)
            copy.simulate_maker_fills()


def test_paper_decimal_stop_fills_every_lot() -> None:
    c = p.DryRunVenueTradingClient("binance", orderbook={S: (0.001, 0.00101)})
    c.place_order(symbol=S, side="sell", qty=D("123456.123456789123"), stop_loss=0.0012)
    c.set_book(S, 0.0013, 0.00131)
    assert c.order_history()[0]["cumExecQty"] == "123456.123456789123"
    assert not c.current_positions()


def test_paper_bitget_raw_status_and_tick() -> None:
    raw = dict(
        symbol=S,
        symbolStatus="off",
        pricePlace="1",
        priceEndStep="5",
        sizeMultiplier=".01",
        minTradeNum="1",
    )
    c = p.DryRunVenueTradingClient(
        "bitget", contracts={S: raw}, orderbook={S: (100.01, 100.02)}
    )
    with pytest.raises(ValueError):
        c.place_order(symbol=S, qty=1, side="buy")
    c = p.DryRunVenueTradingClient(
        "bitget",
        contracts={S: dict(raw, symbolStatus="normal")},
        orderbook={S: (100.01, 100.02)},
    )
    c.place_order(symbol=S, qty=1, side="buy")
    assert c.order_history()[0]["avgPrice"] == "100.5"


@pytest.mark.parametrize("side,limit", [("buy", D("99.99")), ("sell", D("100.01"))])
def test_paper_synthetic_maker_fill_respects_limit(side: str, limit: D) -> None:
    equity = D("99.995") if side == "buy" else D("101")
    c = p.DryRunVenueTradingClient(
        "binance",
        orderbook={S: (99, 101)},
        initial_equity=equity,
        maker_fee=0,
        taker_fee=0,
    )
    c.place_order(
        symbol=S,
        side=side,
        qty=1,
        order_type="limit",
        price=limit,
        time_in_force="post_only",
    )
    c.simulate_maker_fills()
    row = c.order_history()[0]
    assert row["orderStatus"] == "filled"
    assert D(row["avgPrice"]) <= limit if side == "buy" else D(row["avgPrice"]) >= limit


def test_cli_paper_partial_reduction_checkpoint_restart_keeps_generation() -> None:
    from scripts.plan_live_execution import restore_paper_account

    c = p.DryRunVenueTradingClient("binance", orderbook={S: (99, 101)})
    c.place_order(symbol=S, side="sell", qty=1, stop_loss=120)
    c.close_position(symbol=S, pos_side="short", qty=D("0.4"))
    leg = c._legs[S]
    assert c.checkpoint()["legs"][S]["generation"] == "paper1"
    saved = {
        "paper_account": {
            "venue": "binance",
            "version": 1,
            "balance": str(c._balance),
            "serial": c._serial,
            "levels": {k: str(v) for k, v in c._levels.items()},
            "legs": {S: (str(leg.qty), str(leg.entry), str(leg.margin))},
            "orders": list(c._receipts.values()),
            "stops": list(c._stops.values()),
            "stop_history": list(c._stop_history),
            "resting": {},
        }
    }
    restored = p.DryRunVenueTradingClient("binance")
    restore_paper_account(restored, saved, {S: (99, 101)})
    assert restored._legs[S].qty == D("-0.6")
    assert restored._legs[S].generation == "paper1"
    restored.set_book(S, 121, 122)
    assert not restored.current_positions()


def test_locked_paper_book_checkpoint_roundtrips() -> None:
    c = p.DryRunVenueTradingClient("binance", orderbook={S: (100, 100)})
    restored = p.DryRunVenueTradingClient("binance", checkpoint=c.checkpoint())
    assert restored.checkpoint()["books"][S] == ["100", "100"]


def test_flat_rejected_paper_stop_allows_same_id_after_opening() -> None:
    c = p.DryRunVenueTradingClient("binance", orderbook={S: (99, 101)})
    with pytest.raises(ValueError, match="reduce-only"):
        c.place_order(
            symbol=S,
            side="buy",
            qty=1,
            order_type="stop_market",
            stop_loss=120,
            client_oid="same",
        )
    c.place_order(symbol=S, side="sell", qty=1)
    ack = c.place_order(
        symbol=S,
        side="buy",
        qty=1,
        order_type="stop_market",
        stop_loss=120,
        client_oid="same",
    )
    assert ack["orderId"] and len(c.unfilled_strategy_orders()) == 1


def test_bitget_order_detail_requires_native_symbol_evidence() -> None:
    c = live("bitget", {"orderId": "7", "qty": "1000"}, contracts={"SHIBUSDT": SHIB})
    with pytest.raises(ValueError, match="native symbol"):
        c.order_info(order_id="7", symbol="SHIBUSDT")


def test_paper_order_reads_detached_and_bitget_identity_roundtrips() -> None:
    c = p.DryRunVenueTradingClient("bitget", orderbook={S: (99, 101)})
    c.place_order(symbol=S, qty=1, side="buy", client_oid="legacy.1")
    saved = c.checkpoint()
    c.order_history()[0]["feeDetail"][0]["fee"] = "300"
    c.order_info(client_oid="legacy.1")["unvalued_fees"]["bad"] = 7
    assert c.checkpoint() == saved
    restored = p.DryRunVenueTradingClient("bitget", checkpoint=saved)
    assert restored.order_info(client_oid="legacy.1")["qty"] == "1"


@pytest.mark.parametrize("damage", ["cross", "serial", "stop_serial", "duplicate"])
def test_checkpoint_validation_is_atomic(damage: str) -> None:
    c = p.DryRunVenueTradingClient("binance", orderbook={S: (99, 101)})
    c.place_order(symbol=S, qty=1, side="buy", stop_loss=80)
    original = c.checkpoint()
    saved = c.checkpoint()
    if damage == "cross":
        saved["books"][S] = ["103", "101"]
    elif damage == "duplicate":
        saved["receipts"]["paper2"] = dict(
            saved["receipts"]["paper1"], orderId="paper2"
        )
    else:
        saved["serial"] = 0 if damage == "serial" else 1
    with pytest.raises(ValueError):
        c.restore_checkpoint(saved)
    assert c.checkpoint() == original


def test_paper_crossed_stop_rejected_before_fill_and_amend() -> None:
    c = p.DryRunVenueTradingClient("binance", orderbook={S: (99, 101)})
    for stop in (90, 100):
        with pytest.raises(ValueError):
            c.place_order(symbol=S, side="sell", qty=1, stop_loss=stop)
    assert not c.current_positions() and not c.order_history()
    c.place_order(symbol=S, side="sell", qty=1, stop_loss=120)
    oid = c.unfilled_strategy_orders()[0]["orderId"]
    with pytest.raises(ValueError):
        c.modify_strategy_order(order_id=oid, stop_loss=95)
    assert c.unfilled_strategy_orders()[0]["stopLoss"] == "120"


def test_paper_take_profit_outcomes() -> None:
    c = p.DryRunVenueTradingClient("binance", orderbook={S: (99, 101)})
    c.place_order(symbol=S, side="sell", qty=1)
    for i in (1, 2):
        ack = c.place_order(
            symbol=S, side="buy", qty=1, order_type="take_profit_market", price=90
        )
        if i == 1:
            c.cancel_strategy_order(order_id=ack["orderId"])
    c.set_book(S, 89, 90)
    rows = c.strategy_order_history()
    assert [(r["status"], r["orderStatus"]) for r in rows] == [
        ("cancelled", "cancelled"),
        ("success", "triggered"),
    ]
    assert (
        rows[-1]["strategyType"] == "take_profit"
        and rows[-1]["executeOrderId"] == c.order_history()[0]["orderId"]
    )
