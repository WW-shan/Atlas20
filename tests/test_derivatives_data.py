from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from atlas20.derivatives.data import (
    load_binance_funding,
    load_bitget_funding,
    load_mark_candles,
)


def _symbol_map() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "coin_id": ["bitcoin", "near"],
            "bitget_symbol": ["BTCUSDT", "NEARUSDT"],
        }
    )


def _market_rows(tmp_path: Path) -> tuple[Path, pd.DataFrame]:
    path = tmp_path / "candles" / "BTCUSDT_market.csv"
    path.parent.mkdir()
    return path, pd.DataFrame({
        "open_time": ["2026-01-01T00:00:00Z", "2026-01-01T09:00:00+08:00"],
        "open": [100.0, 100.0], "high": [105.0, 105.0],
        "low": [99.0, 99.0], "close": [104.0, 104.0],
        "quote_volume": [0.0, 150.25],
    })


def test_market_loader_includes_quote_volume_only_when_requested(tmp_path: Path) -> None:
    path, rows = _market_rows(tmp_path)
    rows.to_csv(path, index=False)
    market = load_mark_candles(
        tmp_path, _symbol_map(), candle_type="market", include_quote_volume=True
    )["bitcoin"]
    assert market["quote_volume"].tolist() == [0.0, 150.25]
    assert market.index[1] == pd.Timestamp("2026-01-01T01:00Z")
    default = load_mark_candles(tmp_path, _symbol_map(), candle_type="market")["bitcoin"]
    pd.testing.assert_frame_equal(default, market.drop(columns="quote_volume"))


@pytest.mark.parametrize("bad", [-1.0, float("nan"), float("inf"), "conflict", "missing"])
def test_market_loader_rejects_bad_requested_quote_volume(tmp_path: Path, bad: object) -> None:
    path, rows = _market_rows(tmp_path)
    if bad == "conflict":
        rows.loc[1, "open_time"] = "2026-01-01T08:00:00+08:00"
    elif bad == "missing":
        rows = rows.drop(columns="quote_volume")
    else:
        rows.loc[1, "quote_volume"] = bad
    rows.to_csv(path, index=False)
    with pytest.raises(ValueError, match="quote_volume|conflicting duplicate|non-finite"):
        load_mark_candles(tmp_path, _symbol_map(), candle_type="market", include_quote_volume=True)


@pytest.mark.parametrize(("column", "bad"), [("open_time", ""), ("high", 101), ("low", -1)])
def test_warmup_loader_rejects_invalid_timestamp_or_prices(
    tmp_path: Path, column: str, bad: object
) -> None:
    path, rows = _market_rows(tmp_path)
    rows.loc[0, column] = bad
    rows.to_csv(path, index=False)
    with pytest.raises(ValueError, match="open_time|OHLC"):
        load_mark_candles(tmp_path, _symbol_map(), candle_type="market")


@pytest.mark.parametrize(
    ("column", "bad"), [("funding_time", "bad-time"), ("funding_time", ""), ("symbol", "ETHUSDT")]
)
def test_bitget_funding_loader_rejects_invalid_timestamp_or_contract(
    tmp_path: Path, column: str, bad: str
) -> None:
    path = tmp_path / "funding" / "bitcoin.csv"
    path.parent.mkdir()
    rows = pd.DataFrame({
        "symbol": ["BTCUSDT", "BTCUSDT"],
        "funding_time": ["2026-01-01T00:00Z", "2026-01-01T08:00Z"],
        "funding_rate": [0.0001, -0.0001],
    })
    rows.loc[0, column] = bad
    rows.to_csv(path, index=False)
    with pytest.raises(ValueError, match="funding_time|symbol"):
        load_bitget_funding(tmp_path, _symbol_map())


def test_load_mark_candles_maps_symbol_files_to_coin_ids(tmp_path: Path) -> None:
    candles = tmp_path / "candles"
    candles.mkdir()
    pd.DataFrame(
        {
            "open_time": ["2026-01-02T00:00:00+00:00", "2026-01-01T00:00:00+00:00"],
            "open": [101.0, 100.0],
            "high": [102.0, 101.0],
            "low": [100.0, 99.0],
            "close": [101.5, 100.5],
            "volume": [1.0, 2.0],
            "quote_volume": [10.0, 20.0],
        }
    ).to_csv(candles / "BTCUSDT_mark.csv", index=False)

    loaded = load_mark_candles(tmp_path, _symbol_map())

    assert set(loaded) == {"bitcoin"}
    frame = loaded["bitcoin"]
    assert list(frame.columns) == ["open", "high", "low", "close"]
    assert frame.index.is_monotonic_increasing
    assert frame.iloc[0]["open"] == 100.0


def test_load_mark_candles_rejects_conflicting_duplicate_timestamps(
    tmp_path: Path,
) -> None:
    candles = tmp_path / "candles"
    candles.mkdir()
    pd.DataFrame(
        {
            "open_time": ["2026-01-01T00:00:00+00:00"] * 2,
            "open": [100.0, 100.0],
            "high": [102.0, 103.0],
            "low": [99.0, 99.0],
            "close": [101.0, 102.0],
            "volume": [2.0, 3.0],
            "quote_volume": [20.0, 30.0],
        }
    ).to_csv(candles / "BTCUSDT_mark.csv", index=False)

    with pytest.raises(ValueError, match="conflicting duplicate"):
        load_mark_candles(tmp_path, _symbol_map())


def test_load_binance_funding_returns_wide_coin_columns(tmp_path: Path) -> None:
    pd.DataFrame(
        {
            "calc_time": [1767225600000, 1767254400000],
            "funding_interval_hours": [8, 8],
            "last_funding_rate": [0.0001, -0.0002],
        }
    ).to_csv(tmp_path / "bitcoin.csv", index=False)

    loaded = load_binance_funding(tmp_path, coins=["bitcoin", "near"])

    assert list(loaded.columns) == ["bitcoin"]
    assert loaded.index.is_monotonic_increasing
    assert loaded.iloc[0]["bitcoin"] == 0.0001


def test_load_bitget_funding_returns_wide_coin_columns(tmp_path: Path) -> None:
    funding = tmp_path / "funding"
    funding.mkdir()
    pd.DataFrame(
        {
            "symbol": ["BTCUSDT", "BTCUSDT"],
            "funding_time": ["2026-01-02T00:00:00+00:00", "2026-01-02T08:00:00+00:00"],
            "funding_rate": [0.0001, 0.0002],
        }
    ).to_csv(funding / "bitcoin.csv", index=False)

    loaded = load_bitget_funding(tmp_path, _symbol_map(), coins=["bitcoin", "near"])

    assert list(loaded.columns) == ["bitcoin"]
    assert loaded.iloc[-1]["bitcoin"] == 0.0002


def test_load_bitget_funding_rejects_conflicting_duplicate_timestamps(
    tmp_path: Path,
) -> None:
    funding = tmp_path / "funding"
    funding.mkdir()
    pd.DataFrame(
        {
            "symbol": ["BTCUSDT", "BTCUSDT"],
            "funding_time": [
                "2026-01-02T00:00:00+00:00",
                "2026-01-02T00:00:00+00:00",
            ],
            "funding_rate": [0.0001, 0.0002],
        }
    ).to_csv(funding / "bitcoin.csv", index=False)

    with pytest.raises(ValueError, match="conflicting duplicate"):
        load_bitget_funding(tmp_path, _symbol_map(), coins=["bitcoin"])
