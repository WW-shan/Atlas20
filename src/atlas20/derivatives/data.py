"""Loading helpers for Bitget mark candles and historical funding proxies."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

import numpy as np
import pandas as pd

from atlas20.derivatives.integrity import deduplicate_by_keys_or_raise

_MARK_COLUMNS = ["open", "high", "low", "close"]


def _as_utc_index(values: Iterable[object]) -> pd.DatetimeIndex:
    if isinstance(values, pd.DatetimeIndex):
        return (
            values.tz_localize("UTC")
            if values.tz is None
            else values.tz_convert("UTC")
        )
    seq: object = (
        values
        if isinstance(values, (pd.Series, pd.Index, np.ndarray, list, tuple))
        else list(values)
    )
    if isinstance(seq, (list, tuple)) and not seq:
        return pd.DatetimeIndex([], tz="UTC")
    try:
        return pd.DatetimeIndex(pd.to_datetime(seq, utc=True, format="ISO8601"))
    except (TypeError, ValueError):
        return pd.DatetimeIndex(pd.to_datetime(seq, utc=True, format="mixed"))


def _selected_map(symbol_map: pd.DataFrame, coins: Iterable[str] | None) -> pd.DataFrame:
    required = {"coin_id", "bitget_symbol"}
    missing = required.difference(symbol_map.columns)
    if missing:
        raise ValueError(f"symbol_map is missing columns {sorted(missing)}")
    frame = symbol_map.loc[:, ["coin_id", "bitget_symbol"]].copy()
    frame["coin_id"] = frame["coin_id"].astype(str)
    frame["bitget_symbol"] = frame["bitget_symbol"].fillna("").astype(str)
    frame = frame[frame["bitget_symbol"].ne("")].drop_duplicates("coin_id", keep="last")
    if coins is not None:
        wanted = {str(coin) for coin in coins}
        frame = frame[frame["coin_id"].isin(wanted)]
    return frame.sort_values("coin_id").reset_index(drop=True)


def mapped_candle_files(
    raw_dir: Path, symbol_map: pd.DataFrame, *, candle_type: str,
) -> tuple[set[Path], set[str]]:
    """Use the same file universe for building and checking the live manifest."""

    missing_columns = {"coin_id", "bitget_symbol"}.difference(symbol_map.columns)
    if missing_columns:
        raise ValueError(f"symbol map missing columns {sorted(missing_columns)}")
    paths: set[Path] = set()
    missing_symbols: set[str] = set()
    for raw_symbol in symbol_map["bitget_symbol"].dropna():
        symbol = str(raw_symbol).strip()
        if not symbol or symbol.lower() in {"nan", "none"}:
            continue
        path = raw_dir / "candles" / f"{symbol}_{candle_type}.csv"
        if path.is_file():
            paths.add(path)
        else:
            missing_symbols.add(symbol)
    return paths, missing_symbols


def load_mark_candles(
    raw_dir: Path,
    symbol_map: pd.DataFrame,
    *,
    coins: Iterable[str] | None = None,
    candle_type: str = "mark",
    include_quote_volume: bool = False,
) -> dict[str, pd.DataFrame]:
    """Load ``<symbol>_<candle_type>.csv`` files keyed by point-in-time coin id.

    A contract without a downloaded file is omitted rather than replaced with
    another asset.  Callers can compare the returned keys with the symbol map
    to report unavailable weights.  ``candle_type="market"`` loads the
    last-price candles used for execution-price sensitivity. Requesting
    quote volume also checks that all values are finite and non-negative.
    """
    raw_dir = Path(raw_dir)
    selected = _selected_map(symbol_map, coins)
    columns = [*_MARK_COLUMNS, "quote_volume"] if include_quote_volume else _MARK_COLUMNS
    loaded: dict[str, pd.DataFrame] = {}
    for record in selected.to_dict("records"):
        coin_id = str(record["coin_id"])
        symbol = str(record["bitget_symbol"])
        path = raw_dir / "candles" / f"{symbol}_{candle_type}.csv"
        if not path.exists():
            continue
        frame = pd.read_csv(path)
        if frame.empty or "open_time" not in frame.columns:
            continue
        missing = set(columns).difference(frame.columns)
        if missing:
            raise ValueError(f"{path}: missing mark columns {sorted(missing)}")
        open_times = _as_utc_index(frame["open_time"])
        if open_times.isna().any():
            raise ValueError(f"{path}: invalid open_time")
        if all(pd.api.types.is_numeric_dtype(frame[col]) for col in columns):
            frame = frame.loc[:, columns].astype(float)
        else:
            frame = frame.loc[:, columns].apply(pd.to_numeric, errors="coerce")
        values = frame.to_numpy(dtype=float)
        if not np.isfinite(values).all():
            raise ValueError(
                f"{path}: mark values contain a missing or non-finite value"
            )
        opening, high, low, close = values[:, :4].T
        if ((low <= 0.0) | (high < np.maximum(opening, close))
                | (low > np.minimum(opening, close))).any():
            raise ValueError(f"{path}: invalid OHLC row")
        if include_quote_volume and (frame["quote_volume"] < 0.0).any():
            raise ValueError(f"{path}: negative quote_volume")
        frame["_open_time"] = open_times
        frame = deduplicate_by_keys_or_raise(
            frame,
            keys=["_open_time"],
            values=columns,
            label=str(path),
        )
        frame.index = pd.DatetimeIndex(frame.pop("_open_time"))
        frame = frame.sort_index()
        if frame.empty:
            continue
        loaded[coin_id] = frame
    return loaded


def load_binance_funding(
    funding_dir: Path,
    *,
    coins: Iterable[str],
) -> pd.DataFrame:
    """Load Binance monthly-archive funding as a wide point-in-time proxy.

    The caller is responsible for labelling this as a proxy; the Phase 1
    overlap audit does not permit it to be treated as exact Bitget history.
    """
    funding_dir = Path(funding_dir)
    series: dict[str, pd.Series] = {}
    for coin_id in sorted({str(coin) for coin in coins}):
        path = funding_dir / f"{coin_id}.csv"
        if not path.exists():
            continue
        frame = pd.read_csv(path)
        if frame.empty or not {"calc_time", "last_funding_rate"}.issubset(frame.columns):
            continue
        stamp = pd.to_numeric(frame["calc_time"], errors="coerce")
        rate = pd.to_numeric(frame["last_funding_rate"], errors="coerce")
        index = pd.to_datetime(stamp, unit="ms", utc=True, errors="coerce")
        values = pd.Series(rate.to_numpy(dtype=float), index=index, name=coin_id).dropna()
        values = values[~values.index.duplicated(keep="last")].sort_index()
        if not values.empty:
            series[coin_id] = values
    if not series:
        return pd.DataFrame()
    return pd.DataFrame(series).sort_index()


def load_bitget_funding(
    raw_dir: Path,
    symbol_map: pd.DataFrame,
    *,
    coins: Iterable[str] | None = None,
) -> pd.DataFrame:
    """Load the exact recent Bitget funding files, keyed by coin id."""
    raw_dir = Path(raw_dir)
    selected = _selected_map(symbol_map, coins)
    series: dict[str, pd.Series] = {}
    for coin_id, symbol in selected.itertuples(index=False, name=None):
        path = raw_dir / "funding" / f"{coin_id}.csv"
        if not path.exists():
            continue
        frame = pd.read_csv(path)
        if frame.empty or not {"funding_time", "funding_rate"}.issubset(frame.columns):
            continue
        if "symbol" in frame.columns:
            symbols = frame["symbol"].fillna("").astype(str).str.strip().str.upper()
            if not symbols.eq(symbol.strip().upper()).all():
                raise ValueError(f"{path}: funding symbol does not match {symbol}")
        index = pd.to_datetime(frame["funding_time"], utc=True, format="mixed", errors="coerce")
        if index.isna().any():
            raise ValueError(f"{path}: invalid funding_time")
        rate = pd.to_numeric(frame["funding_rate"], errors="coerce")
        if not np.isfinite(rate.to_numpy(dtype=float)).all():
            raise ValueError(f"{path}: funding contains a missing or non-finite value")
        checked = pd.DataFrame(
            {"funding_time": index, "funding_rate": rate.astype(float)}
        )
        checked = deduplicate_by_keys_or_raise(
            checked,
            keys=["funding_time"],
            values=["funding_rate"],
            label=str(path),
        )
        values = checked.set_index("funding_time")["funding_rate"].rename(coin_id)
        values = values.sort_index()
        if not values.empty:
            series[coin_id] = values
    if not series:
        return pd.DataFrame()
    return pd.DataFrame(series).sort_index()


__all__ = ["load_binance_funding", "load_bitget_funding", "load_mark_candles"]
