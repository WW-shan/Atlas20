"""Binance exchange-candle client used as a second independent venue.

Gate.io is the preferred venue vote, but one venue cannot corroborate itself.
When CoinMarketCap disagrees with Gate.io there is no way to tell which side is
wrong without a second order book.

``api.binance.com`` (and its ``api1-4`` mirrors) answer HTTP 451 from this
host, and ``api.binance.us`` is a different, much thinner market: of the 73
panel pairs it quoted, 51 traded under $10k a day and 27 under $1k, so its
"close" was frequently a stale print rather than a market (it reported ENJ
14.25% away from CMC purely from illiquidity).  ``data-api.binance.vision`` is
Binance's official public market-data mirror: same venue, same books, no key,
no geo-block.

Like the Gate.io client this never rewrites a panel value: it only supplies an
independent vote over the requested window.  A symbol the venue does not carry
(HT and CEL answer ``Invalid symbol``) yields an empty frame, so the
adjudicator can fall through to another provider instead of aborting the
refresh for one delisted ticker.  Days below the configured dollar-volume floor
are dropped for the same reason: a thin print is not evidence about the current
price, so it must read as "this venue cannot certify today" rather than as a
disagreement with CoinMarketCap.
"""

from __future__ import annotations

from dataclasses import replace
import json
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import requests

from atlas20.config import BinanceConfig
from atlas20.data.cache_merge import describe_conflicts
from atlas20.data.raw_windows import (
    CacheDir, WindowMerge, WindowRows, cached_daily_rows, candle_rows, daily_frame, merge_windows, window_index,
)
from atlas20.logging_utils import get_logger

BINANCE_COLUMNS = ["date", "binance_price", "binance_volume_usd"]

# Binance caps a klines page at 1000 rows and asks for millisecond timestamps.
_PAGE_LIMIT = 1000
_DAY_MS = 86_400_000
# Stop paging well before a bad cursor could loop forever.
_MAX_PAGES = 40
# Returned with HTTP 400 when the venue has no such pair.
_INVALID_SYMBOL_CODE = -1121


class BinanceClient:
    """Cache-aware client for Binance spot daily klines."""

    def __init__(self, config: BinanceConfig, raw_dir: Path, *, cache_dir: CacheDir = None) -> None:
        self.config = config
        self.base_url = config.base_url.rstrip("/")
        self.raw_dir = raw_dir / "binance"
        self._index = window_index(self.raw_dir / "candles")
        self._cache_dir = cache_dir
        self.logger = get_logger(self.__class__.__name__)
        self.session = requests.Session()
        # Conflicting duplicate dates found by the latest cache merge per pair.
        self.duplicate_conflicts: dict[str, int] = {}

    def _cache_path(self, pair: str, start: str, end: str) -> Path:
        directory = self.raw_dir / "candles"
        directory.mkdir(parents=True, exist_ok=True)
        return directory / f"{pair}_{start}_{end}.json"

    def continuation_symbol(self, symbol: str) -> str | None:
        """Return the configured successor ticker for a migrated asset."""
        upper = symbol.upper()
        continuation = self.config.continuation_symbols.get(upper) or self.config.continuation_symbols.get(symbol)
        return str(continuation).upper() if continuation else None

    def resolve_pair(self, symbol: str) -> str:
        """Return the configured Binance pair for a ticker."""
        upper = symbol.upper()
        alias = self.config.pair_aliases.get(upper) or self.config.pair_aliases.get(symbol)
        if alias:
            return str(alias)
        return f"{upper}{self.config.quote_currency.upper()}"

    def _request(self, params: dict[str, Any]) -> list[Any] | None:
        """Return one klines page, or None when the venue has no such pair."""
        url = f"{self.base_url}/klines"
        last_error: Exception | None = None
        for attempt in range(self.config.max_retries):
            try:
                response = self.session.get(
                    url, params=params, timeout=self.config.timeout_seconds
                )
            except requests.RequestException as exc:
                # A transport-level failure (connect/read timeout, DNS, proxy
                # refused) escaped this retry loop entirely on 2026-12-05 and
                # killed the whole 08:30 data node.  It must consume the same
                # retry budget as an HTTP 5xx, and still fail closed when the
                # budget is exhausted.
                if attempt + 1 >= self.config.max_retries:
                    raise
                self.logger.warning(
                    "Binance retry %s/%s for %s after %s",
                    attempt + 1,
                    self.config.max_retries,
                    url,
                    type(exc).__name__,
                )
                time.sleep(self.config.retry_backoff_seconds * (2**attempt))
                continue
            if response.ok:
                payload = response.json()
                if self.config.rate_limit_seconds > 0:
                    time.sleep(self.config.rate_limit_seconds)
                return payload if isinstance(payload, list) else []
            if response.status_code == 400:
                payload = response.json()
                if isinstance(payload, dict) and payload.get("code") == _INVALID_SYMBOL_CODE:
                    # Not an error condition: the venue simply does not list it.
                    return None
                raise ValueError(f"Binance rejected the request: {payload}")
            if response.status_code not in {418, 429, 500, 502, 503, 504}:
                response.raise_for_status()
            last_error = requests.HTTPError(
                f"Binance request failed with status {response.status_code}: {response.text[:200]}",
                response=response,
            )
            delay = max(self.config.rate_limit_seconds, self.config.retry_backoff_seconds * (2**attempt))
            self.logger.warning(
                "Binance retry %s/%s after status %s",
                attempt + 1,
                self.config.max_retries,
                response.status_code,
            )
            time.sleep(delay)

        if last_error is not None:
            raise last_error
        raise RuntimeError("Binance request failed unexpectedly")

    def _fetch_range(self, pair: str, start_ms: int, end_ms: int) -> list[Any]:
        """Walk ``[start_ms, end_ms]`` in pages, oldest first."""
        rows: list[Any] = []
        cursor = start_ms
        for _ in range(_MAX_PAGES):
            if cursor > end_ms:
                break
            page = self._request(
                {
                    "symbol": pair,
                    "interval": "1d",
                    "startTime": cursor,
                    "endTime": end_ms,
                    "limit": _PAGE_LIMIT,
                }
            )
            if page is None:
                return []
            if not page:
                break
            rows.extend(page)
            if len(page) < _PAGE_LIMIT:
                break
            try:
                last_open = int(page[-1][0])
            except (TypeError, ValueError, IndexError):
                break
            next_cursor = last_open + _DAY_MS
            if next_cursor <= cursor:
                break
            cursor = next_cursor
        return rows

    @staticmethod
    def _rows(payload: list[Any]) -> WindowRows:
        return candle_rows(payload, price=4, volume=7, units_per_day=_DAY_MS)

    def _log_drop(self, pair: str, dropped: int, total: int) -> None:
        self.logger.info(
            "Binance %s: dropped %s/%s day(s) below the $%.0f volume floor",
            pair or "pair", dropped, total, float(self.config.min_daily_dollar_volume),
        )

    def _apply_liquidity_floor(self, frame: pd.DataFrame, *, pair: str | None = None) -> pd.DataFrame:
        """Only the newest observation can vote, even if that means no vote."""
        floor = float(self.config.min_daily_dollar_volume)
        if frame.empty:
            return frame
        volume = frame["binance_volume_usd"]
        keep = np.isfinite(volume) & (volume >= floor)
        if keep.all():
            return frame
        if pair is not None:
            self._log_drop(pair, len(frame) - int(keep.sum()), len(frame))
        return frame.loc[keep].reset_index(drop=True)

    def _frame_from_payload(self, payload: object, *, pair: str = "") -> pd.DataFrame:
        batch = self._rows(payload) if isinstance(payload, list) else WindowRows([])
        return self._apply_liquidity_floor(daily_frame(sorted(batch.rows), BINANCE_COLUMNS), pair=pair)

    def _load(self, pair: str) -> WindowMerge:
        return merge_windows(
            self._index, pair, BINANCE_COLUMNS, self._rows, cache_dir=self._cache_dir,
            audit_volume_floor=float(self.config.min_daily_dollar_volume),
        )

    def cached_candles_for_refresh(self, symbol: str) -> tuple[pd.DataFrame, pd.DatetimeIndex]:
        """A thin day proves coverage, but cannot vote in the price check."""
        frame = self._load(self.resolve_pair(symbol)).result.frame
        return self._apply_liquidity_floor(frame), pd.DatetimeIndex(frame["date"])

    def load_daily_candles(self, symbol: str) -> pd.DataFrame:
        """Load every cached Binance candle window for a symbol.

        Restatements overlap backfills and the newest fetch wins on each date
        (files are merged in fetch order, see ``fetch_ordered``). Copies that
        disagree are logged and counted in ``duplicate_conflicts``.
        """
        pair = self.resolve_pair(symbol)
        merged = self._load(pair)
        for dropped, total in merged.thin_windows:
            self._log_drop(pair, dropped, total)
        result = merged.result
        self.duplicate_conflicts[pair] = result.conflicting_dates
        if result.conflicting_dates:
            audit = replace(result, duplicate_dates=result.duplicate_dates - merged.unchanged_thin_duplicates)
            self.logger.warning("Binance %s: %s", pair, describe_conflicts(audit))
        return self._apply_liquidity_floor(result.frame)

    def fetch_daily_candles(
        self,
        symbol: str,
        *,
        start: str | pd.Timestamp,
        end: str | pd.Timestamp,
        force: bool = False,
    ) -> pd.DataFrame:
        """Fetch daily closes for ``<SYMBOL><quote>`` over ``[start, end]``."""
        pair = self.resolve_pair(symbol)
        start_label = pd.to_datetime(start, utc=True).date().isoformat()
        end_label = pd.to_datetime(end, utc=True).date().isoformat()
        cache_path = self._cache_path(pair, start_label, end_label)

        if not force:
            payload = cached_daily_rows(cache_path, pd.Timestamp(end_label), units_per_day=_DAY_MS)
            if payload is not None:
                return self._frame_from_payload(payload, pair=pair)

        start_ms = int(pd.Timestamp(start_label, tz="UTC").timestamp() * 1000)
        # Cover the whole of the end day, not just its midnight boundary.
        end_ms = int(pd.Timestamp(end_label, tz="UTC").timestamp() * 1000) + _DAY_MS - 1
        rows = self._fetch_range(pair, start_ms, end_ms)
        if rows:
            self._index.write(cache_path, json.dumps(rows))
        return self._frame_from_payload(rows, pair=pair)
