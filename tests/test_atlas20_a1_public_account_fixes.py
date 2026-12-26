"""Offline regressions for the A1 public adapters and native Bitget UTA client."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pandas as pd
import pytest

from atlas20.derivatives import venues_public as public
from atlas20.derivatives.account import (
    BitgetCredentials,
    BitgetPrivateClient,
    isolated_margin_capability_error,
)
from atlas20.derivatives.bitget import BitgetAPIError, BitgetClient
from atlas20.derivatives.data_audit import GateSafeAuditCache, audit_derivatives_data
from atlas20.derivatives.mapping import LiveSymbolMap, build_symbol_map


def _bitget_row(base: str = "BTC", **fields: Any) -> dict[str, Any]:
    return {
        "symbol": base + "USDT",
        "baseCoin": base,
        "quoteCoin": "USDT",
        "symbolType": "perpetual",
        "symbolStatus": "normal",
        "sizeMultiplier": "0.01",
        "minTradeNum": "1",
        "minTradeUSDT": "5",
        "priceEndStep": "5",
        "pricePlace": "1",
        **fields,
    }


@pytest.mark.parametrize(
    ("ticker", "base"), [("ıcp", "ICP"), ("ß", "SS"), ("ſol", "SOL"), (" BTC", "BTC")]
)
def test_non_ascii_tickers_never_bind_to_an_ascii_contract(
    ticker: str, base: str
) -> None:
    raw = _bitget_row(base)
    meta = public.BitgetVenuePublicClient()._metadata(raw)
    panel = pd.DataFrame([{"coin_id": "other", "symbol": ticker}])
    row = build_symbol_map(panel, [raw]).iloc[0]
    assert row.bitget_symbol == ""
    assert row.panel_symbol == ticker.strip()
    for assets in (panel, [ticker], {"other": {"ticker": ticker}}):
        assert public.build_venue_symbol_map("bitget", [meta], assets) == ({}, {})


def test_unmapped_unicode_panel_symbol_passes_data_audit(tmp_path: Path) -> None:
    panel = pd.DataFrame(
        [
            {
                "date": "2026-12-25",
                "coin_id": "bianrensheng",
                "symbol": "币安人生",
                "price": 0.5453355116,
                "volume_usd": 1_000_000,
                "market_cap": 100_000_000,
            }
        ]
    )
    contracts = [_bitget_row("BIANRENSHENG")]
    mapping = build_symbol_map(panel, contracts)
    panel_path = tmp_path / "panel_daily.csv"
    panel.to_csv(panel_path, index=False)
    mapping.to_csv(tmp_path / "symbol_map.csv", index=False)
    (tmp_path / "contracts.json").write_text(json.dumps(contracts), encoding="utf-8")
    (tmp_path / "funding_manifest.json").write_text("{}", encoding="utf-8")

    report = audit_derivatives_data(
        tmp_path,
        panel_path,
        now=pd.Timestamp("2026-12-26T00:30:00Z"),
        min_panel_assets=1,
        cache=GateSafeAuditCache(),
    )
    checks = {check["name"]: check["passed"] for check in report.checks}
    assert checks["symbol_map.latest_panel_symbols"], report.hard_failures
    assert report.passed, report.hard_failures
    row = mapping.set_index("coin_id").loc["bianrensheng"]
    assert row.panel_symbol == "币安人生"
    assert row.bitget_symbol == ""
    assert row.contract_status == "missing"


def test_non_ascii_ticker_cannot_use_bitway_id_only_alias() -> None:
    panel = pd.DataFrame([{"coin_id": "bitway", "symbol": " ВTW "}])
    row = build_symbol_map(panel, [_bitget_row("BTW")]).iloc[0]
    assert row.bitget_symbol == ""
    assert row.panel_symbol == "ВTW"  # Cyrillic В


def test_unicode_native_ids_are_rejected_before_live_lookup() -> None:
    with pytest.raises(ValueError):
        LiveSymbolMap({"other": "ıcpUSDT"})
    with pytest.raises(ValueError):
        LiveSymbolMap({}, {"ıcpUSDT": "other"})


@pytest.mark.parametrize(
    "fields",
    [
        {"baseCoin": "ıcp"},
        {"symbol": "ıcpUSDT"},
        {"symbol": "ETHUSDT"},
        {"symbol": "ICPUSDC"},
        {"symbol": "1000ICPUSDT"},
        {"multiplier": 1000},
        {"contract_multiplier": "2"},
        {"quoteCoin": "UſDT"},
    ],
)
def test_legacy_mapping_quarantines_contradictory_bitget_identity(
    fields: dict[str, Any],
) -> None:
    panel = pd.DataFrame([{"coin_id": "internet-computer", "symbol": "ICP"}])
    raw = _bitget_row("ICP", **fields)
    assert build_symbol_map(panel, [raw]).iloc[0].bitget_symbol == ""


def test_legacy_bundle_must_match_the_declared_divisor() -> None:
    panel = pd.DataFrame([{"coin_id": "shiba-inu", "symbol": "SHIB"}])
    raw = _bitget_row("1000SHIB", price_divisor="1000")
    assert build_symbol_map(panel, [raw]).iloc[0].bitget_symbol == "1000SHIBUSDT"
    assert (
        build_symbol_map(panel, [dict(raw, price_divisor=1)]).iloc[0].bitget_symbol
        == ""
    )


def test_close_mode_prefers_active_contract_across_rebrand_aliases() -> None:
    client = public.BitgetVenuePublicClient()
    old = client._metadata(_bitget_row("MATIC"))
    new = client._metadata(_bitget_row("POL", symbolStatus="off"))
    for choices, expected in (([new, old], old), ([old, new], old), ([new], new)):
        mapping, selected = public.build_venue_symbol_map(
            "bitget", choices, ["matic-network"], include_inactive_for_close=True
        )
        assert mapping == {"matic-network": expected.symbol}
        assert selected == {expected.symbol: expected}
    assert public.build_venue_symbol_map("bitget", [new], ["matic-network"]) == ({}, {})


START = pd.Timestamp("2026-01-01", tz="UTC")
END = START + pd.Timedelta(days=90)


def _funding_row(hour: int, symbol: str = "BTCUSDT") -> dict[str, Any]:
    return {
        "symbol": symbol,
        "fundingTime": 1767225600000 + hour * 3600000,
        "fundingRate": "0.0001",
    }


def test_bitget_funding_covers_hourly_history_and_old_subranges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = public.BitgetVenuePublicClient()

    def get(path: str, params: dict[str, Any]) -> dict[str, Any]:
        assert path.endswith("/history-fund-rate")
        size = params["pageSize"]
        end = 2160 - (params["pageNo"] - 1) * size
        return {
            "data": {
                "resultList": [
                    _funding_row(i) for i in reversed(range(max(0, end - size), end))
                ]
            }
        }

    monkeypatch.setattr(client._client, "_get", get)
    full = client.fetch_funding_history("BTCUSDT", START, END)
    assert len(full) == 2160
    assert full.funding_time.tolist() == list(
        pd.date_range(START, END, freq="h", inclusive="left")
    )
    subset = client.fetch_funding_history(
        "BTCUSDT", START, START + pd.Timedelta(hours=2)
    )
    assert subset.funding_time.tolist() == [START, START + pd.Timedelta(hours=1)]
    assert len(client._client.fetch_funding_history("BTCUSDT")) == 2160


def test_explicit_funding_cap_distinguishes_sampling_from_incomplete_ranges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = public.BitgetVenuePublicClient()
    monkeypatch.setattr(
        client._client, "_get", Mock(return_value={"data": [_funding_row(4)]})
    )
    assert len(client.fetch_funding_history("BTCUSDT", page_size=1, max_pages=1)) == 1
    with pytest.raises(BitgetAPIError, match="incomplete|limit"):
        client.fetch_funding_history("BTCUSDT", START, END, page_size=1, max_pages=1)


@pytest.mark.parametrize("cutoff", [None, START])
def test_repeated_funding_page_fails_without_progress(
    monkeypatch: pytest.MonkeyPatch, cutoff: pd.Timestamp | None
) -> None:
    client = BitgetClient()
    page = {"data": [_funding_row(1)]}
    monkeypatch.setattr(client, "_get", Mock(side_effect=[page, page, {"data": []}]))
    with pytest.raises(BitgetAPIError, match="progress|older|repeated"):
        client.fetch_funding_history(
            "BTCUSDT", page_size=1, stop_before_timestamp=cutoff
        )


@pytest.mark.parametrize("method", ["current", "history", "time"])
@pytest.mark.parametrize(
    "bad", [{"symbol": "ETHUSDT"}, {"symbol": "BTCUSDT", "instId": "ETHUSDT"}, {}]
)
def test_funding_rejects_missing_or_conflicting_instrument(
    monkeypatch: pytest.MonkeyPatch, method: str, bad: dict[str, Any]
) -> None:
    client = public.BitgetVenuePublicClient()
    row = {"fundingTime": 1767225600000, "fundingRate": "0.01", **bad}
    # Even a row outside the requested slice must be checked.
    data = [_funding_row(1), row] if method == "history" else [row]
    monkeypatch.setattr(client._client, "_get", Mock(return_value={"data": data}))
    with pytest.raises(BitgetAPIError, match="instrument|symbol"):
        if method == "current":
            client.fetch_current_funding("BTCUSDT")
        elif method == "time":
            client._client.fetch_funding_time("BTCUSDT")
        else:
            client.fetch_funding_history("BTCUSDT", START + pd.Timedelta(hours=1), END)


def test_current_funding_rejects_ambiguous_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = BitgetClient()
    monkeypatch.setattr(
        client, "_get", Mock(return_value={"data": [_funding_row(1), _funding_row(2)]})
    )
    with pytest.raises(BitgetAPIError):
        client.fetch_current_funding("BTCUSDT")


def test_bitget_only_advertises_locally_supported_candles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = public.BitgetVenuePublicClient()
    get = Mock(return_value={"data": []})
    monkeypatch.setattr(client._client, "_get", get)
    for interval in public._CANDLE_INTERVALS["bitget"]:
        client.fetch_history_candles(
            "BTCUSDT", START, START + pd.Timedelta(days=1), interval=interval
        )
        assert get.call_args.args[1]["interval"] == interval
    for unsupported in ("2H", "2h", "8h"):
        with pytest.raises(ValueError, match="interval"):
            client.fetch_history_candles("BTCUSDT", START, END, interval=unsupported)


@pytest.mark.parametrize(
    ("venue", "symbol", "extra"),
    [
        ("bitget", "BTCUSDT", {"symbolType": "delivery"}),
        ("bitget", "BTCUSDT", {"productType": "COIN-FUTURES"}),
        ("bitget", "BTCUSDT", {"settleCoin": "USDC"}),
        ("bitget", "BTCUSDT", {"supportMarginCoins": ["USD"]}),
        ("bitget", "BTCUSDT", {"baseCoin": "ETH", "quoteCoin": "USDT"}),
        ("bitget", "BTCUSDT", {"baseCoin": "BıC", "quoteCoin": "USDT"}),
        ("bitget", "BTCUSDT", {"isRwa": "YES"}),
        ("binance", "BTCUSDT", {"contractType": "CURRENT_QUARTER"}),
        ("binance", "BTCUSDT", {"marginAsset": "USDC"}),
        ("binance", "BTCUSDT", {"quoteAsset": "USD"}),
        ("bybit", "BTCUSDT", {"contractType": "InversePerpetual"}),
        ("bybit", "BTCUSDT", {"settleCoin": "BTC"}),
        ("bybit", "BTCUSDT", {"quoteCoin": "USDC"}),
        ("gate", "BTC_USDT", {"type": "inverse"}),
        ("gate", "BTC_USDT", {"settle": "USD"}),
        ("okx", "BTC-USDT-SWAP", {"instType": "FUTURES"}),
        ("okx", "BTC-USDT-SWAP", {"ctType": "inverse"}),
        ("okx", "BTC-USDT-SWAP", {"settleCcy": "USD"}),
    ],
)
def test_raw_product_conflicts_cannot_enter_even_via_close_mode(
    venue: str, symbol: str, extra: dict[str, Any]
) -> None:
    row = {"symbol": symbol, "instCategory": "1", **extra}
    meta = public._contract(
        venue, row, symbol, active=True, step=1, minimum=1, tick="0.1"
    )
    assert not meta.is_active
    assert public.build_venue_symbol_map(
        venue, [meta], ["bitcoin"], include_inactive_for_close=True
    ) == ({}, {})


@pytest.mark.parametrize(
    "conflict",
    [{"productType": "USDC-FUTURES"}, {"settleCoin": "BTC"}, {"is_active": False}],
)
def test_legacy_mapping_excludes_explicitly_ineligible_products(
    conflict: dict[str, Any],
) -> None:
    panel = pd.DataFrame([{"coin_id": "bitcoin", "symbol": "BTC"}])
    assert not build_symbol_map(panel, [_bitget_row(**conflict)]).iloc[0].bitget_symbol


@pytest.mark.parametrize(
    ("fields", "active"),
    [
        ({"symbolStatus": "off"}, False),
        ({"status": "off"}, False),
        ({"is_active": False}, False),
        ({"is_active": "false"}, False),
        ({"symbolStatus": "normal"}, True),
    ],
)
def test_bitget_raw_metadata_keeps_status_tick_and_notional(
    fields: dict[str, Any], active: bool
) -> None:
    raw = _bitget_row(**fields)
    meta = public.BitgetVenuePublicClient()._metadata(raw)
    assert meta.is_active is active
    assert meta.raw == raw
    assert meta.tick_size == 0.5
    assert meta.min_notional == 5


def test_bitget_normalized_metadata_survives_without_native_grid_fields() -> None:
    raw = {
        "symbol": "BTCUSDT",
        "status": "normal",
        "tick_size": "0.05",
        "min_notional": "6.5",
    }
    meta = public.BitgetVenuePublicClient()._metadata(raw)
    assert (meta.tick_size, meta.min_notional, meta.is_active) == (0.05, 6.5, True)


def test_min_notional_survives_binance_filters_and_flat_metadata() -> None:
    client = public.BinanceFuturesPublicClient()
    client._funding_intervals = {}
    row = {"symbol": "BTCUSDT", "status": "TRADING"}
    for fields in (
        {"filters": [{"filterType": "MIN_NOTIONAL", "notional": "5"}]},
        {"filters": [{"filterType": "NOTIONAL", "minNotional": "5"}]},
        {"min_notional": "5"},
    ):
        assert client._metadata({**row, **fields}).min_notional == 5


@pytest.fixture
def account() -> BitgetPrivateClient:
    return BitgetPrivateClient(
        BitgetCredentials("fixture", "fixture", "fixture"),
        session=Mock(),
        now_seconds=1,
    )


@pytest.mark.parametrize("days", [1, 31])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("winner", "other"),
    [
        ("success", "cancelled"),
        ("triggered", "live"),
        ("filled", "failed"),
        ("cancelled", "pending"),
    ],
)
def test_stop_history_keeps_terminal_evidence_across_pages_and_windows(
    account: BitgetPrivateClient,
    monkeypatch: pytest.MonkeyPatch,
    days: int,
    reverse: bool,
    winner: str,
    other: str,
) -> None:
    stop = {"orderId": "42", "symbol": "BTCUSDT", "status": winner}
    if winner != "cancelled":
        stop["executeOrderId"] = "child"
    stale = {"orderId": "42", "symbol": "BTCUSDT", "status": other}
    first, second = (stale, stop) if reverse else (stop, stale)
    page1 = {"list": [first], "cursor": "next" if days == 1 else None}
    page2 = {"list": [second, dict(second), dict(stale, symbol="ETHUSDT")]}
    monkeypatch.setattr(account, "_request", Mock(side_effect=[page1, page2]))
    result = account.strategy_order_history(
        start_time_ms=0, end_time_ms=days * 86_400_000
    )
    assert result == [stop, dict(stale, symbol="ETHUSDT")]


def test_stop_history_does_not_guess_between_distinct_executions(
    account: BitgetPrivateClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    stop = {
        "orderId": "42",
        "symbol": "BTCUSDT",
        "status": "success",
        "executeOrderId": "A",
    }
    monkeypatch.setattr(
        account, "_request", Mock(return_value=[stop, dict(stop, executeOrderId="B")])
    )
    with pytest.raises(ValueError, match="conflicting"):
        account.strategy_order_history()


def test_stop_history_keeps_child_from_an_overlapping_snapshot(
    account: BitgetPrivateClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    stop = {"orderId": "42", "symbol": "BTCUSDT", "orderStatus": "triggered"}
    cancel = {
        "orderId": "42",
        "symbol": "BTCUSDT",
        "status": "cancelled",
        "executeOrderId": "A",
    }
    monkeypatch.setattr(account, "_request", Mock(return_value=[cancel, stop]))
    assert account.strategy_order_history() == [dict(stop, executeOrderId="A")]


@pytest.mark.parametrize(
    ("selector", "returned"),
    [
        ({"order_id": "42"}, {"orderId": "17"}),
        ({"order_id": "42"}, {"clientOid": "42"}),
        ({"client_oid": "client"}, {"clientOid": "another"}),
        ({"client_oid": "client"}, {"orderId": "client"}),
        (
            {"order_id": "42", "symbol": "BTCUSDT"},
            {"orderId": "42", "symbol": "ETHUSDT"},
        ),
        ({"client_oid": "client", "symbol": "BTCUSDT"}, {"clientOid": "client"}),
    ],
)
def test_order_detail_rejects_unverified_identity(
    account: BitgetPrivateClient,
    monkeypatch: pytest.MonkeyPatch,
    selector: dict[str, str],
    returned: dict[str, str],
) -> None:
    monkeypatch.setattr(
        account, "_request", Mock(return_value={"orderStatus": "filled", **returned})
    )
    with pytest.raises(ValueError, match="identity"):
        account.order_info(**selector)


def test_order_detail_symbol_is_a_local_guard_on_the_original_query(
    account: BitgetPrivateClient,
) -> None:
    response = {"orderId": 42, "symbol": "BTCUSDT", "clientOid": "a"}
    session = account.session
    session.request.return_value.json.return_value = {"code": "00000", "data": response}
    assert account.order_info(order_id="42", symbol="btcusdt") == response
    assert session.request.call_args.args[1].endswith(
        "/api/v3/trade/order-info?orderId=42"
    )
    assert account.order_info(client_oid="a", symbol="BTCUSDT") == response
    assert session.request.call_args.args[1].endswith(
        "/api/v3/trade/order-info?clientOid=a"
    )
    session.request.return_value.json.return_value = {"code": "00000", "data": None}
    assert account.order_info(order_id="42") == {}


@pytest.mark.parametrize(
    ("qty", "expected"),
    [
        (Decimal("123456.123456789123"), "123456.123456789123"),
        ("123456.12345678912300", "123456.123456789123"),
        (9007199254740993, "9007199254740993"),
        ("1.2300E-14", "0.0000000000000123"),
        (1e-13, "0.0000000000001"),
    ],
)
def test_quantity_price_and_stop_keep_exact_wire_values(
    account: BitgetPrivateClient, qty: Any, expected: str
) -> None:
    session = account.session
    session.request.return_value.json.return_value = {
        "code": "00000",
        "data": {"orderId": "42"},
    }
    price = Decimal("53007.800000000000123456789123456789")
    stop = "53607.123456789123456789"
    account.place_order(
        symbol="BTCUSDT",
        side="sell",
        order_type="limit",
        qty=qty,
        price=price,
        stop_loss=stop,
    )
    account.modify_strategy_order(order_id="42", qty=qty, stop_loss=price)
    account.close_position(
        symbol="BTCUSDT",
        qty=qty,
        hold_mode="one_way_mode",
        order_type="limit",
        price=price,
    )
    placed, modified, closed = [
        json.loads(call.kwargs["data"]) for call in session.request.call_args_list
    ]
    assert placed["qty"] == modified["qty"] == closed["qty"] == expected
    assert (
        placed["price"]
        == modified["stopLoss"]
        == closed["price"]
        == "53007.800000000000123456789123456789"
    )
    assert placed["stopLoss"] == "53607.123456789123456789"
    assert closed["reduceOnly"] == "yes"


@pytest.mark.parametrize(
    "value", ["-1", "0", "NaN", "Infinity", "foo", Decimal("NaN"), True]
)
def test_invalid_exact_numbers_fail_before_submission(
    account: BitgetPrivateClient, value: Any
) -> None:
    with pytest.raises(ValueError):
        account.place_order(symbol="BTCUSDT", side="buy", qty=value)
    with pytest.raises(ValueError):
        account.modify_strategy_order(order_id="42", stop_loss=value)
    account.session.request.assert_not_called()


@pytest.mark.parametrize(
    "fields",
    [
        {"permissions": ["spot_trade"], "canTrade": True},
        {"permissions": ["uta_mgt"]},
        {"permissions": ["futures_order"]},
        {"permissions": ["futures_position"]},
        {"permissions": []},
        {"permissions": ["uta_trade"], "permType": None},
        {"permissions": ["uta_trade"], "permType": "read_only"},
        {"permissions": ["uta_trade"], "permissionsKnown": False},
        {"permissions": ["uta_trade", "copy_futures_order"]},
    ],
)
def test_general_account_capabilities_do_not_establish_key_permissions(
    account: BitgetPrivateClient,
    monkeypatch: pytest.MonkeyPatch,
    fields: dict[str, Any],
) -> None:
    info = {"permType": "read_and_write", **fields}
    monkeypatch.setattr(account, "_request", Mock(return_value=info))
    assert isolated_margin_capability_error(account.account_info())


@pytest.mark.parametrize(
    "grants",
    [["uta_trade", "uta_mgt"], ["futures_order", "futures_position"], ["futures"]],
)
def test_verified_trading_key_grants_are_accepted(grants: list[str]) -> None:
    info = {
        "permissions": grants,
        "permType": "read_and_write",
        "permissionsKnown": True,
    }
    assert isolated_margin_capability_error(info) is None


def test_native_decimal_qty_is_not_rounded_to_a_float(
    account: BitgetPrivateClient,
) -> None:
    account.session.request.return_value.json.return_value = {
        "code": "00000",
        "data": {"orderId": "42"},
    }
    account.place_order(
        symbol="BTCUSDT", side="buy", qty=Decimal("123456.123456789123")
    )
    assert (
        json.loads(account.session.request.call_args.kwargs["data"])["qty"]
        == "123456.123456789123"
    )


def test_generic_futures_capability_without_key_evidence_is_unverified() -> None:
    assert isolated_margin_capability_error(
        {"permType": "read_and_write", "permissions": ["futures"], "canTrade": True}
    )


@pytest.mark.parametrize("reader", ["candles", "funding", "current", "time"])
def test_native_bitget_rejects_unicode_before_request(
    monkeypatch: pytest.MonkeyPatch, reader: str
) -> None:
    client = BitgetClient()
    get = Mock(return_value={"data": []})
    monkeypatch.setattr(client, "_get", get)
    with pytest.raises(ValueError, match="symbol"):
        if reader == "candles":
            client.fetch_history_candles("ıcpUSDT", "mark", START, END)
        elif reader == "funding":
            client.fetch_funding_history("ıcpUSDT")
        elif reader == "current":
            client.fetch_current_funding("ıcpUSDT")
        else:
            client.fetch_funding_time("ıcpUSDT")
    get.assert_not_called()
