from __future__ import annotations

import base64
import hashlib
import hmac
import json

import pytest

from atlas20.derivatives.account import (
    BitgetCredentials,
    BitgetCredentialsError,
    BitgetPrivateClient,
    account_fingerprint,
    account_state_binding_issue,
    sign_request,
)
from atlas20.derivatives.bitget import BitgetAPIError


class _FakeResponse:
    def __init__(self, payload: dict, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code
        self.ok = status_code < 400
        self.text = json.dumps(payload)

    def json(self) -> dict:
        return self._payload


class _FakeSession:
    def __init__(self, responses: list[_FakeResponse]) -> None:
        self.responses = list(responses)
        self.calls: list[dict] = []
        self.headers: dict[str, str] = {}

    def request(self, method: str, url: str, *, headers: dict, data=None, timeout=30.0):
        self.calls.append(
            {"method": method, "url": url, "headers": dict(headers), "data": data, "timeout": timeout}
        )
        if not self.responses:
            raise AssertionError("no fake responses left")
        return self.responses.pop(0)


def _client(session: _FakeSession, *, demo: bool = False, **kwargs) -> BitgetPrivateClient:
    credentials = BitgetCredentials(
        api_key="key-1", secret_key="secret-1", passphrase="pass-1", demo=demo
    )
    return BitgetPrivateClient(
        credentials, session=session, max_retries=1, retry_backoff_seconds=0.0, **kwargs
    )


def test_signature_matches_the_documented_hmac_construction() -> None:
    timestamp = 1659076670000
    method = "POST"
    path = "/api/v3/trade/place-order"
    body = '{"symbol":"BTCUSDT"}'
    message = f"{timestamp}{method}{path}{body}"
    expected = base64.b64encode(
        hmac.new(b"secret-1", message.encode(), hashlib.sha256).digest()
    ).decode()

    assert sign_request("secret-1", timestamp, method, path, body) == expected


def test_headers_carry_credentials_and_the_demo_flag() -> None:
    session = _FakeSession([_FakeResponse({"code": "00000", "data": {}})])
    client = _client(session, demo=True, now_seconds=1_700_000_000.0)

    client.account_assets()

    headers = session.calls[0]["headers"]
    assert headers["ACCESS-KEY"] == "key-1"
    assert headers["ACCESS-PASSPHRASE"] == "pass-1"
    assert headers["ACCESS-TIMESTAMP"] == "1700000000000"
    assert headers["paptrading"] == "1"
    assert headers["locale"] == "en-US"
    assert (
        headers["ACCESS-SIGN"]
        == sign_request("secret-1", 1700000000000, "GET", "/api/v3/account/assets", "")
    )


def test_isolated_capability_detects_a_copy_trading_elite_account() -> None:
    from atlas20.derivatives.account import isolated_margin_capability_error

    error = isolated_margin_capability_error(
        {
            "permType": "read_and_write",
            "permissions": ["copy_futures_order", "copy_futures_position", "uta_trade"],
            "traderType": "trader",
        }
    )

    assert error is not None
    assert "copy-trading/elite" in error


def test_isolated_capability_accepts_a_normal_trading_account() -> None:
    from atlas20.derivatives.account import isolated_margin_capability_error

    assert (
        isolated_margin_capability_error(
            {
                "permType": "read_and_write",
                "permissions": ["uta_trade", "uta_mgt"],
                "traderType": "user",
            }
        )
        is None
    )


def test_isolated_capability_accepts_a_trader_label_without_copy_permissions() -> None:
    from atlas20.derivatives.account import isolated_margin_capability_error

    assert (
        isolated_margin_capability_error(
            {
                "permType": "read_and_write",
                "permissions": ["uta_trade", "uta_mgt"],
                "traderType": "trader",
            }
        )
        is None
    )


def test_account_info_exposes_api_key_permissions_and_trader_type() -> None:
    payload = {
        "permType": "read_and_write",
        "permissions": ["copy_futures_order", "uta_trade", "uta_mgt"],
        "traderType": "trader",
    }
    session = _FakeSession([_FakeResponse({"code": "00000", "data": payload})])
    client = _client(session)

    assert client.account_info() == payload
    assert "/api/v3/account/info" in session.calls[0]["url"]


def test_account_fingerprint_is_stable_and_does_not_expose_the_user_id() -> None:
    fingerprint = account_fingerprint({"userId": "8886176695"})

    assert fingerprint == "cb05dac7a33ea24f"
    assert "8886176695" not in fingerprint


def test_account_state_binding_rejects_a_different_or_unbound_legacy_account() -> None:
    fingerprint = account_fingerprint({"userId": "8886176695"})

    assert account_state_binding_issue({"account_fingerprint": fingerprint}, fingerprint) is None
    assert "different" in str(
        account_state_binding_issue({"account_fingerprint": "old-account"}, fingerprint)
    )
    assert "not bound" in str(
        account_state_binding_issue({"runs": [{"key": "legacy"}]}, fingerprint)
    )


def test_non_demo_requests_omit_the_paper_header() -> None:
    session = _FakeSession([_FakeResponse({"code": "00000", "data": {}})])
    client = _client(session, now_seconds=1_700_000_000.0)

    client.account_assets()

    assert "paptrading" not in session.calls[0]["headers"]


def test_query_parameters_are_signed_as_part_of_the_path() -> None:
    session = _FakeSession([_FakeResponse({"code": "00000", "data": {"list": []}})])
    client = _client(session, now_seconds=1_700_000_000.0)

    client.current_positions(symbol="NEARUSDT")

    call = session.calls[0]
    assert "category=USDT-FUTURES" in call["url"]
    assert "symbol=NEARUSDT" in call["url"]
    path = call["url"].split("api.bitget.com", 1)[1]
    assert (
        call["headers"]["ACCESS-SIGN"]
        == sign_request("secret-1", 1700000000000, "GET", path, "")
    )


def test_body_is_signed_and_sent_for_orders() -> None:
    session = _FakeSession([_FakeResponse({"code": "00000", "data": {"orderId": "1"}})])
    client = _client(session, now_seconds=1_700_000_000.0)

    client.place_order(symbol="NEARUSDT", qty=12.5, side="buy")

    call = session.calls[0]
    body = call["data"]
    assert body is not None and "NEARUSDT" in body
    assert (
        call["headers"]["ACCESS-SIGN"]
        == sign_request("secret-1", 1700000000000, "POST", "/api/v3/trade/place-order", body)
    )


def test_api_error_code_raises() -> None:
    session = _FakeSession([_FakeResponse({"code": "40006", "msg": "Invalid ACCESS_KEY"})])
    client = _client(session)

    with pytest.raises(BitgetAPIError, match="40006"):
        client.account_assets()


def test_server_errors_are_retried() -> None:
    session = _FakeSession(
        [
            _FakeResponse({"code": "50000", "msg": "oops"}, status_code=500),
            _FakeResponse({"code": "00000", "data": {"accountEquity": "100"}}),
        ]
    )
    credentials = BitgetCredentials("k", "s", "p")
    client = BitgetPrivateClient(
        credentials, session=session, max_retries=2, retry_backoff_seconds=0.0
    )

    assert client.account_assets()["accountEquity"] == "100"
    assert len(session.calls) == 2


def test_market_order_omits_price_and_formats_qty() -> None:
    session = _FakeSession([_FakeResponse({"code": "00000", "data": {}})])
    client = _client(session)

    client.place_order(symbol="NEARUSDT", qty=12.5000, side="sell", reduce_only=True)

    body = json.loads(session.calls[0]["data"])
    assert body["qty"] == "12.5"
    assert body["side"] == "sell"
    assert body["reduceOnly"] == "yes"
    assert "price" not in body
    assert "marginMode" not in body


def test_market_order_carries_an_attached_short_stop_loss() -> None:
    session = _FakeSession([_FakeResponse({"code": "00000", "data": {}})])
    client = _client(session)

    client.place_order(
        symbol="NEARUSDT",
        qty=12.5,
        side="sell",
        pos_side="short",
        stop_loss=2.4,
    )

    body = json.loads(session.calls[0]["data"])
    assert body["stopLoss"] == "2.4"
    assert body["slTriggerBy"] == "mark"
    assert body["slOrderType"] == "market"


def test_stop_loss_requires_a_positive_price() -> None:
    session = _FakeSession([])
    client = _client(session)

    with pytest.raises(ValueError, match="stop_loss"):
        client.place_order(symbol="NEARUSDT", qty=1.0, side="sell", stop_loss=0.0)


def test_stop_loss_rejects_the_legacy_bitget_v2_trigger_enum() -> None:
    session = _FakeSession([])
    client = _client(session)

    with pytest.raises(ValueError, match="sl_trigger_by"):
        client.place_order(
            symbol="NEARUSDT",
            qty=1.0,
            side="sell",
            stop_loss=6.0,
            sl_trigger_by="mark_price",
        )


def test_limit_order_requires_a_price() -> None:
    session = _FakeSession([])
    client = _client(session)

    with pytest.raises(ValueError, match="limit orders require"):
        client.place_order(symbol="NEARUSDT", qty=1.0, side="buy", order_type="limit")


def test_set_margin_validates_and_formats_the_amount() -> None:
    session = _FakeSession([_FakeResponse({"code": "00000", "data": "success"})])
    client = _client(session)

    client.set_margin("NEARUSDT", 7.50, operation="add")

    body = json.loads(session.calls[0]["data"])
    assert body == {
        "category": "USDT-FUTURES",
        "symbol": "NEARUSDT",
        "posSide": "long",
        "operation": "add",
        "amount": "7.5",
    }

    with pytest.raises(ValueError, match="operation"):
        client.set_margin("NEARUSDT", 1.0, operation="replace")
    with pytest.raises(ValueError, match="positive"):
        client.set_margin("NEARUSDT", 0.0)


def test_set_leverage_sends_isolated_mode() -> None:
    session = _FakeSession([_FakeResponse({"code": "00000", "data": {}})])
    client = _client(session)

    client.set_leverage("NEARUSDT", 2)

    body = json.loads(session.calls[0]["data"])
    assert body["leverage"] == "2"
    assert body["marginMode"] == "isolated"
    assert body["posSide"] == "long"


def test_credentials_from_env_reports_missing_names() -> None:
    with pytest.raises(BitgetCredentialsError, match="ATLAS20_BITGET_SECRET_KEY"):
        BitgetCredentials.from_env({"ATLAS20_BITGET_API_KEY": "k"})

    credentials = BitgetCredentials.from_env(
        {
            "ATLAS20_BITGET_API_KEY": "k",
            "ATLAS20_BITGET_SECRET_KEY": "s",
            "ATLAS20_BITGET_PASSPHRASE": "p",
            "ATLAS20_BITGET_DEMO": "yes",
        }
    )
    assert credentials.demo is True


def test_hedge_mode_leverage_uses_per_side_fields() -> None:
    session = _FakeSession([_FakeResponse({"code": "00000", "data": {}})])
    client = _client(session)

    client.set_leverage("NEARUSDT", 2, long_leverage=2, short_leverage=2)

    body = json.loads(session.calls[0]["data"])
    assert body["longLeverage"] == "2"
    assert body["shortLeverage"] == "2"
    assert "posSide" not in body


def test_order_can_opt_into_an_explicit_margin_mode() -> None:
    session = _FakeSession([_FakeResponse({"code": "00000", "data": {}})])
    client = _client(session)

    client.place_order(symbol="NEARUSDT", qty=1.0, side="buy", margin_mode="isolated")

    assert json.loads(session.calls[0]["data"])["marginMode"] == "isolated"


def test_place_order_can_omit_pos_side_for_one_way_accounts() -> None:
    session = _FakeSession([_FakeResponse({"code": "00000", "data": {}})])
    client = _client(session)

    client.place_order(symbol="NEARUSDT", qty=1.0, side="buy", pos_side=None)

    body = json.loads(session.calls[0]["data"])
    assert "posSide" not in body
    assert body["side"] == "buy"


def test_hold_mode_reads_the_settings_endpoint() -> None:
    session = _FakeSession(
        [_FakeResponse({"code": "00000", "data": {"accountLevel": "basic", "holdMode": "hedge_mode"}})]
    )
    client = _client(session)

    assert client.hold_mode() == "hedge_mode"
    assert session.calls[0]["url"].endswith("/api/v3/account/settings")


def test_close_position_matches_the_hedge_mode_convention() -> None:
    session = _FakeSession([_FakeResponse({"code": "00000", "data": {}})])
    client = _client(session)

    client.close_position(symbol="NEARUSDT", qty=2.0, hold_mode="hedge_mode")

    body = json.loads(session.calls[0]["data"])
    assert body["side"] == "sell"
    assert body["posSide"] == "long"
    assert "reduceOnly" not in body


def test_close_position_uses_reduce_only_in_one_way_mode() -> None:
    session = _FakeSession([_FakeResponse({"code": "00000", "data": {}})])
    client = _client(session)

    client.close_position(symbol="NEARUSDT", qty=2.0, hold_mode="one_way_mode")

    body = json.loads(session.calls[0]["data"])
    assert body["side"] == "sell"
    assert body["reduceOnly"] == "yes"
    assert "posSide" not in body


def test_close_position_flattens_a_short_with_a_buy() -> None:
    session = _FakeSession([_FakeResponse({"code": "00000", "data": {}})])
    client = _client(session)

    client.close_position(symbol="NEARUSDT", qty=2.0, pos_side="short", hold_mode="hedge_mode")

    body = json.loads(session.calls[0]["data"])
    assert body["side"] == "buy"
    assert body["posSide"] == "short"


def test_hold_mode_is_looked_up_once_when_closing() -> None:
    session = _FakeSession(
        [
            _FakeResponse({"code": "00000", "data": {"holdMode": "one_way_mode"}}),
            _FakeResponse({"code": "00000", "data": {}}),
        ]
    )
    client = _client(session)

    client.close_position(symbol="NEARUSDT", qty=1.0)

    assert session.calls[0]["url"].endswith("/api/v3/account/settings")
    assert json.loads(session.calls[1]["data"])["reduceOnly"] == "yes"


def test_set_margin_can_omit_pos_side() -> None:
    session = _FakeSession([_FakeResponse({"code": "00000", "data": "success"})])
    client = _client(session)

    client.set_margin("NEARUSDT", 1.25, pos_side=None, operation="remove")

    body = json.loads(session.calls[0]["data"])
    assert "posSide" not in body
    assert body["operation"] == "remove"
    assert body["amount"] == "1.25"


def test_whole_float_leverage_never_goes_out_as_2_dot_0() -> None:
    session = _FakeSession([_FakeResponse({"code": "00000", "data": {}})])
    client = _client(session)

    client.set_leverage("NEARUSDT", 2.0, long_leverage=2.0, short_leverage=2.0)

    body = json.loads(session.calls[0]["data"])
    assert body["leverage"] == "2"
    assert body["longLeverage"] == "2"
    assert body["shortLeverage"] == "2"


def test_fractional_leverage_keeps_its_decimals() -> None:
    session = _FakeSession([_FakeResponse({"code": "00000", "data": {}})])
    client = _client(session)

    client.set_leverage("NEARUSDT", 1.25)

    assert json.loads(session.calls[0]["data"])["leverage"] == "1.25"


def test_unfilled_orders_follow_cursor_until_exhausted() -> None:
    session = _FakeSession(
        [
            _FakeResponse(
                {
                    "code": "00000",
                    "data": {"list": [{"orderId": "1"}], "cursor": "next-1"},
                }
            ),
            _FakeResponse(
                {
                    "code": "00000",
                    "data": {"list": [{"orderId": "2"}], "cursor": None},
                }
            ),
        ]
    )
    client = _client(session)

    rows = client.unfilled_orders(category="USDT-FUTURES", symbol="NEARUSDT")

    assert [row["orderId"] for row in rows] == ["1", "2"]
    assert "cursor=next-1" in session.calls[1]["url"]


def test_paginated_rows_reject_a_non_object_entry() -> None:
    session = _FakeSession(
        [_FakeResponse({"code": "00000", "data": {"list": ["oops"], "cursor": None}})]
    )
    client = _client(session)

    with pytest.raises(BitgetAPIError, match="row 0"):
        client.unfilled_orders(category="USDT-FUTURES")


def test_cancel_order_uses_one_identifier_and_the_futures_category() -> None:
    session = _FakeSession(
        [_FakeResponse({"code": "00000", "data": {"orderId": "123"}})]
    )
    client = _client(session)

    client.cancel_order(order_id="123", category="USDT-FUTURES")

    body = json.loads(session.calls[0]["data"])
    assert body == {"category": "USDT-FUTURES", "orderId": "123"}


def test_modify_strategy_order_updates_qty_and_mark_stop() -> None:
    session = _FakeSession([_FakeResponse({"code": "00000", "data": {"orderId": "s1"}})])
    client = _client(session)

    result = client.modify_strategy_order(
        order_id="s1",
        qty=4.0,
        stop_loss=6.25,
    )

    assert result == {"orderId": "s1"}
    assert "/api/v3/trade/modify-strategy-order" in session.calls[0]["url"]
    body = json.loads(session.calls[0]["data"])
    assert body == {
        "orderId": "s1",
        "qty": "4",
        "stopLoss": "6.25",
        "slTriggerBy": "mark",
        "slOrderType": "market",
    }


def test_cancel_strategy_order_uses_only_its_exact_identity() -> None:
    session = _FakeSession([_FakeResponse({"code": "00000", "data": None})])
    client = _client(session)

    client.cancel_strategy_order(order_id="s1")

    assert "/api/v3/trade/cancel-strategy-order" in session.calls[0]["url"]
    body = json.loads(session.calls[0]["data"])
    assert body == {"orderId": "s1"}


def test_order_history_all_splits_queries_into_thirty_day_windows() -> None:
    session = _FakeSession(
        [
            _FakeResponse(
                {"code": "00000", "data": {"list": [{"orderId": "old"}], "cursor": None}}
            ),
            _FakeResponse(
                {"code": "00000", "data": {"list": [{"orderId": "middle"}], "cursor": None}}
            ),
            _FakeResponse(
                {"code": "00000", "data": {"list": [{"orderId": "new"}], "cursor": None}}
            ),
        ]
    )
    client = _client(session)
    end_ms = 1_800_000_000_000
    start_ms = end_ms - 61 * 86_400_000

    rows = client.order_history_all(start_time_ms=start_ms, end_time_ms=end_ms)

    assert [row["orderId"] for row in rows] == ["old", "middle", "new"]
    assert len(session.calls) == 3
    assert all("/api/v3/trade/history-orders" in call["url"] for call in session.calls)


def test_order_history_rejects_an_identifier_pair() -> None:
    session = _FakeSession([])
    client = _client(session)

    with pytest.raises(ValueError, match="exactly one"):
        client.order_info(order_id="1", client_oid="both")


def test_position_history_uses_the_v3_endpoint_and_cursor_pages() -> None:
    session = _FakeSession(
        [
            _FakeResponse(
                {
                    "code": "00000",
                    "data": {
                        "list": [
                            {
                                "symbol": "NEARUSDT",
                                "posSide": "long",
                                "totalFunding": "-0.04",
                            }
                        ],
                        "cursor": None,
                    },
                }
            )
        ]
    )
    client = _client(session)

    rows = client.position_history(start_time_ms=1000, end_time_ms=2000)

    assert rows[0]["symbol"] == "NEARUSDT"
    assert "/api/v3/position/history-position" in session.calls[0]["url"]


def test_current_positions_rejects_a_malformed_success_payload() -> None:
    session = _FakeSession([_FakeResponse({"code": "00000", "data": {}})])
    client = _client(session)

    with pytest.raises(BitgetAPIError, match="current-position"):
        client.current_positions()


def test_current_positions_rejects_a_non_object_position_row() -> None:
    session = _FakeSession(
        [_FakeResponse({"code": "00000", "data": {"list": ["oops"]}})]
    )
    client = _client(session)

    with pytest.raises(BitgetAPIError, match="row 0"):
        client.current_positions()


def test_account_settings_missing_hold_mode_fails_closed() -> None:
    session = _FakeSession([_FakeResponse({"code": "00000", "data": {}})])
    client = _client(session)

    with pytest.raises(BitgetAPIError, match="holdMode"):
        client.hold_mode()


def test_unfilled_strategy_orders_accepts_the_v3_list_payload() -> None:
    session = _FakeSession(
        [
            _FakeResponse(
                {
                    "code": "00000",
                    "data": [
                        {
                            "symbol": "NEARUSDT",
                            "posSide": "short",
                            "stopLoss": "6",
                            "slTriggerBy": "mark",
                            "slOrderType": "market",
                        }
                    ],
                }
            )
        ]
    )
    client = _client(session)

    rows = client.unfilled_strategy_orders()

    assert rows[0]["symbol"] == "NEARUSDT"
    assert "/api/v3/trade/unfilled-strategy-orders" in session.calls[0]["url"]


def test_strategy_order_history_uses_the_v3_history_endpoint() -> None:
    session = _FakeSession(
        [
            _FakeResponse(
                {
                    "code": "00000",
                    "data": {
                        "list": [
                            {
                                "symbol": "NEARUSDT",
                                "posSide": "short",
                                "status": "success",
                                "stopLoss": "6",
                            }
                        ],
                        "cursor": None,
                    },
                }
            )
        ]
    )
    client = _client(session)

    rows = client.strategy_order_history(
        start_time_ms=1000,
        end_time_ms=2000,
        limit=100,
    )

    assert rows[0]["status"] == "success"
    assert "/api/v3/trade/history-strategy-orders" in session.calls[0]["url"]
    assert "startTime=1000" in session.calls[0]["url"]


def test_stop_loss_is_serialized_without_binary_float_noise() -> None:
    """A rounded stop must not regain float noise on the wire.

    ``ContractSpec.round_up_price`` returns a value that is exactly on the
    venue grid, but formatting it with ``:.12f`` re-expands the binary
    representation: 53007.8 becomes ``53007.800000000003``.  Bitget rejected
    that with ``25610 Order amount does not meet precision requirements`` when
    the 2026-12-06 BTC stop was normalized, so the serialized stop must stay
    within the price grid it was rounded onto.
    """
    session = _FakeSession([_FakeResponse({"code": "00000", "data": {}})])
    client = _client(session)

    client.place_order(
        symbol="BTCUSDT",
        qty=0.0015,
        side="sell",
        pos_side="short",
        stop_loss=53007.8,
    )

    body = json.loads(session.calls[0]["data"])
    assert body["stopLoss"] == "53007.8"


def test_modify_strategy_order_stop_loss_is_serialized_without_float_noise() -> None:
    """The modify path formats stops exactly like place-order and must match."""
    session = _FakeSession([_FakeResponse({"code": "00000", "data": {}})])
    client = _client(session)

    client.modify_strategy_order(order_id="1", qty=0.0015, stop_loss=53007.8)

    body = json.loads(session.calls[0]["data"])
    assert body["stopLoss"] == "53007.8"
    assert body["qty"] == "0.0015"


@pytest.mark.parametrize("value", [float("nan"), float("inf")])
@pytest.mark.parametrize("method", ["qty", "price", "stop", "modify", "margin", "leverage"])
def test_nonfinite_order_fields_never_reach_the_exchange(method: str, value: float) -> None:
    session = _FakeSession([])
    client = _client(session)
    with pytest.raises(ValueError):
        if method == "modify":
            client.modify_strategy_order(order_id="1", stop_loss=value)
        elif method == "margin":
            client.set_margin("BTCUSDT", value)
        elif method == "leverage":
            client.set_leverage("BTCUSDT", value)
        else:
            client.place_order(
                symbol="BTCUSDT", side="buy", qty=value if method == "qty" else 1,
                order_type="limit", price=value if method == "price" else 100,
                stop_loss=value if method == "stop" else None,
            )
    assert not session.calls


def test_wire_precision_cannot_turn_positive_numbers_into_zero() -> None:
    session = _FakeSession([_FakeResponse({"code": "00000", "data": {}})])
    client = _client(session)
    client.place_order(symbol="BTCUSDT", qty=1e-13, side="buy")
    assert json.loads(session.calls[0]["data"])["qty"] == "0.0000000000001"
    with pytest.raises(ValueError, match="amount"):
        client.set_margin("BTCUSDT", 1e-12)


def test_current_positions_follows_all_pages_to_find_legacy_shorts() -> None:
    session = _FakeSession([
        _FakeResponse({"code": "00000", "data": {"list": [{"symbol": "A"}], "cursor": "two"}}),
        _FakeResponse({"code": "00000", "data": {"list": [{"symbol": "B", "posSide": "short"}]}}),
    ])
    assert [row["symbol"] for row in _client(session).current_positions()] == ["A", "B"]
    assert "cursor=two" in session.calls[1]["url"]


@pytest.mark.parametrize("mode, side", [("unknown", "long"), ("hedge_mode", "invalid")])
def test_close_rejects_an_ambiguous_direction(mode: str, side: str) -> None:
    session = _FakeSession([])
    with pytest.raises(ValueError):
        _client(session).close_position(symbol="BTCUSDT", qty=1, hold_mode=mode, pos_side=side)
    assert not session.calls


def test_order_history_cannot_overwrite_conflicting_fills_from_overlapping_windows() -> None:
    session = _FakeSession([
        _FakeResponse({'code': '00000', 'data': {'list': [{'orderId': 'same', 'cumExecQty': qty}]}})
        for qty in ('8', '0')
    ])
    with pytest.raises(ValueError, match='conflicting'):
        _client(session).order_history_all(start_time_ms=1, end_time_ms=31 * 86_400_000)
