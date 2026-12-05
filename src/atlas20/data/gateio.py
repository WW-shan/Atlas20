"""Gate.io exchange-candle client used for independent price validation.

Gate.io is the preferred second source because it is an exchange venue, has a
generous public API budget, and still serves historical daily candles for
delisted assets such as Celsius (CEL) and Huobi Token (HT).  The panel remains
100% CoinMarketCap; this client only supplies an independent vote and never
rewrites a panel value.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pandas as pd
import requests

from atlas20.config import GateIOConfig
from atlas20.data.cache_merge import describe_conflicts, fetch_ordered, merge_by_fetch_order
from atlas20.logging_utils import get_logger

GATE_COLUMNS = ["date", "gate_price", "gate_volume_usd"]


class GateIOClient:
    """Cache-aware client for Gate.io spot daily candles."""

    def __init__(self, config: GateIOConfig, raw_dir: Path) -> None:
        self.config = config
        self.base_url = config.base_url.rstrip("/")
        self.raw_dir = raw_dir / "gateio"
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        self.logger = get_logger(self.__class__.__name__)
        self.session = requests.Session()
        # Conflicting duplicate dates found by the latest cache merge per pair.
        self.duplicate_conflicts: dict[str, int] = {}

    def _cache_path(
        self,
        pair: str,
        limit: int,
        *,
        start: pd.Timestamp | None = None,
        end: pd.Timestamp | None = None,
    ) -> Path:
        directory = self.raw_dir / "candles"
        directory.mkdir(parents=True, exist_ok=True)
        if start is None and end is None:
            return directory / f"{pair}_{limit}.json"
        window = f"{pd.Timestamp(start).date().isoformat()}_{pd.Timestamp(end).date().isoformat()}"
        return directory / f"{pair}_{limit}_{window}.json"

    def continuation_symbol(self, symbol: str) -> str | None:
        """Return the configured successor ticker for a migrated asset."""
        upper = symbol.upper()
        continuation = self.config.continuation_symbols.get(upper) or self.config.continuation_symbols.get(symbol)
        return str(continuation).upper() if continuation else None

    def resolve_pair(self, symbol: str) -> str:
        """Return the configured Gate.io pair for a CoinGecko ticker."""
        upper = symbol.upper()
        alias = self.config.pair_aliases.get(upper) or self.config.pair_aliases.get(symbol)
        if alias:
            return str(alias)
        return f"{upper}_{self.config.quote_currency.upper()}"

    def _request_json(self, endpoint: str, params: dict[str, Any], cache_path: Path, *, force: bool = False) -> Any:
        if cache_path.exists() and not force:
            try:
                cached = json.loads(cache_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                cached = None
            if isinstance(cached, list):
                if cached:
                    return cached
                # An empty list is not evidence of covered history. It is
                # common before a continuation pair's listing date, and caching
                # it makes an otherwise valid provider look like a broken feed.
                try:
                    cache_path.unlink()
                except OSError:
                    pass

        url = f"{self.base_url}/{endpoint.lstrip('/')}"
        last_error: Exception | None = None
        for attempt in range(self.config.max_retries):
            self.logger.info("Gate.io request: %s", url)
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
                    "Gate.io retry %s/%s for %s after %s",
                    attempt + 1,
                    self.config.max_retries,
                    endpoint,
                    type(exc).__name__,
                )
                time.sleep(self.config.retry_backoff_seconds * (2**attempt))
                continue
            if response.ok:
                payload = response.json()
                if isinstance(payload, dict) and (payload.get("label") or payload.get("message")):
                    raise ValueError(f"Gate.io pair unavailable: {payload}")
                if payload:
                    cache_path.parent.mkdir(parents=True, exist_ok=True)
                    cache_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
                if self.config.rate_limit_seconds > 0:
                    time.sleep(self.config.rate_limit_seconds)
                return payload

            if response.status_code not in {429, 500, 502, 503, 504}:
                response.raise_for_status()
            last_error = requests.HTTPError(
                f"Gate.io request failed with status {response.status_code}: {response.text[:200]}",
                response=response,
            )
            delay = max(self.config.rate_limit_seconds, self.config.retry_backoff_seconds * (2**attempt))
            self.logger.warning(
                "Gate.io retry %s/%s for %s after status %s",
                attempt + 1,
                self.config.max_retries,
                endpoint,
                response.status_code,
            )
            time.sleep(delay)

        if last_error is not None:
            raise last_error
        raise RuntimeError(f"Gate.io request failed unexpectedly for {endpoint}")

    @staticmethod
    def _frame_from_payload(payload: object) -> pd.DataFrame:
        if not isinstance(payload, list) or not payload:
            return pd.DataFrame(columns=GATE_COLUMNS)
        rows: list[dict[str, Any]] = []
        for row in payload:
            if not isinstance(row, (list, tuple)) or len(row) < 3:
                continue
            rows.append(
                {
                    "date": pd.to_datetime(int(row[0]), unit="s", utc=True).tz_localize(None).normalize(),
                    "gate_price": row[2],
                    "gate_volume_usd": row[1],
                }
            )
        if not rows:
            return pd.DataFrame(columns=GATE_COLUMNS)
        frame = pd.DataFrame(rows)
        frame["gate_price"] = pd.to_numeric(frame["gate_price"], errors="coerce")
        frame["gate_volume_usd"] = pd.to_numeric(frame["gate_volume_usd"], errors="coerce")
        frame = frame.dropna(subset=["date", "gate_price"])
        frame = frame[frame["gate_price"] > 0]
        # Stable sort: a date repeated inside one payload resolves to its later
        # row deterministically instead of to whatever quicksort leaves last.
        return (
            frame[GATE_COLUMNS]
            .sort_values("date", kind="mergesort")
            .drop_duplicates("date", keep="last")
            .reset_index(drop=True)
        )

    def fetch_daily_candles(
        self,
        symbol: str,
        *,
        limit: int = 400,
        start: pd.Timestamp | None = None,
        end: pd.Timestamp | None = None,
        force: bool = False,
    ) -> pd.DataFrame:
        """Fetch daily candles for ``<SYMBOL>_USDT``.

        Without a window this returns the most recent ``limit`` candles, which
        is what a live asset needs. An asset whose feed has ended needs the
        window that covers *its* series instead: the trailing-400-days window
        holds nothing for a pair the venue delisted months ago.
        """
        pair = self.resolve_pair(symbol)
        if start is None or end is None:
            params: dict[str, Any] = {"currency_pair": pair, "interval": "1d", "limit": limit}
            if start is not None:
                params["from"] = int(pd.Timestamp(start).timestamp())
            if end is not None:
                params["to"] = int(pd.Timestamp(end).timestamp())
            payload = self._request_json(
                "spot/candlesticks",
                params,
                self._cache_path(pair, limit, start=start, end=end),
                force=force,
            )
            return self._frame_from_payload(payload)

        # Gate rejects a from/to span longer than one page with HTTP 400,
        # rather than truncating it. An ended series needs its whole history,
        # so walk the range in page-sized windows and merge the responses. A
        # normal live 400-day refresh remains one request.
        start_ts = pd.Timestamp(start)
        end_ts = pd.Timestamp(end)
        if start_ts.tzinfo is None:
            start_ts = start_ts.tz_localize("UTC")
        else:
            start_ts = start_ts.tz_convert("UTC")
        if end_ts.tzinfo is None:
            end_ts = end_ts.tz_localize("UTC")
        else:
            end_ts = end_ts.tz_convert("UTC")
        if end_ts < start_ts:
            raise ValueError(f"Gate.io window ends before it starts: {start_ts} > {end_ts}")
        total_days = int((end_ts.normalize() - start_ts.normalize()).days) + 1
        if total_days <= limit:
            windows = [(start_ts, end_ts)]
        else:
            windows = []
            cursor = start_ts
            step = pd.Timedelta(days=max(int(limit) - 1, 1))
            while cursor <= end_ts:
                window_end = min(end_ts, cursor + step)
                windows.append((cursor, window_end))
                cursor = window_end + pd.Timedelta(days=1)

        frames: list[pd.DataFrame] = []
        errors: list[Exception] = []
        for window_start, window_end in windows:
            params = {
                "currency_pair": pair,
                "interval": "1d",
                "limit": limit,
                "from": int(window_start.timestamp()),
                "to": int(window_end.timestamp()),
            }
            try:
                payload = self._request_json(
                    "spot/candlesticks",
                    params,
                    self._cache_path(pair, limit, start=window_start, end=window_end),
                    force=force,
                )
            except (requests.RequestException, ValueError) as exc:
                # A delisted pair is often absent from its earliest pages even
                # though the later order-book history is present. Do not let
                # one unlisted prefix erase the whole ended-series window.
                errors.append(exc)
                self.logger.info(
                    "Gate.io %s has no candle page %s..%s: %s",
                    pair,
                    window_start.date(),
                    window_end.date(),
                    exc,
                )
                continue
            frame = self._frame_from_payload(payload)
            if not frame.empty:
                frames.append(frame)
        if not frames:
            if errors:
                raise errors[-1]
            return self._frame_from_payload([])
        return (
            pd.concat(frames, ignore_index=True)
            .sort_values("date", kind="mergesort")
            .drop_duplicates("date", keep="last")
            .reset_index(drop=True)
        )

    def load_daily_candles(self, symbol: str) -> pd.DataFrame:
        """Load every cached Gate.io candle window for a symbol.

        The processor caches a fresh 400-day window every day, so a date sits
        in many files. The newest fetch wins (files are merged in fetch order,
        see ``fetch_ordered``): a window fetched while a day was still trading
        carries a provisional candle that a later window replaces. Copies that
        disagree are logged and counted in ``duplicate_conflicts``.
        """
        pair = self.resolve_pair(symbol)
        directory = self.raw_dir / "candles"
        if not directory.exists():
            return pd.DataFrame(columns=GATE_COLUMNS)
        frames: list[pd.DataFrame] = []
        for path in fetch_ordered(directory.glob(f"{pair}_*.json")):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            frame = self._frame_from_payload(payload)
            if not frame.empty:
                frames.append(frame)
        result = merge_by_fetch_order(
            frames, value_columns=["gate_price", "gate_volume_usd"], columns=GATE_COLUMNS
        )
        self.duplicate_conflicts[pair] = result.conflicting_dates
        if result.conflicting_dates:
            self.logger.warning("Gate.io %s: %s", pair, describe_conflicts(result))
        return result.frame
