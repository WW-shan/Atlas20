"""CoinMarketCap historical market-cap client.

Uses CMC's public ``data-api`` endpoint, which exposes true daily market cap
and circulating supply. This replaces the price-scaled proxy that the pipeline
previously used for long-history market caps, because the proxy ignored supply
changes and therefore produced an incorrect historical Top-N universe.

The endpoint returns at most ``page_size`` rows per request, so the client
walks the requested range in pages and caches the merged result.
"""

from __future__ import annotations

import json
import time
from datetime import date, datetime, timezone
from functools import lru_cache
from math import isfinite, nan
from pathlib import Path
from typing import Any

import pandas as pd
import requests

from atlas20.config import CoinMarketCapConfig
from atlas20.data.cache_merge import FetchOrderMerge, describe_conflicts, merge_by_fetch_order
from atlas20.data.raw_windows import (
    EPOCH_ORDINAL, CacheDir, Observation, WindowMerge, WindowRows, daily_frame, merge_windows, window_index,
)
from atlas20.logging_utils import get_logger

COLUMNS = ["date", "close", "volume_usd", "market_cap", "circulating_supply"]
VALUE_COLUMNS = [column for column in COLUMNS if column != "date"]
CMC_HISTORY_COLUMNS = ["date", "price", "volume_usd", "market_cap", "circulating_supply"]


def _empty() -> pd.DataFrame:
    return pd.DataFrame(columns=COLUMNS)


def _read_rows(path: Path) -> list[dict[str, Any]] | None:
    """Quote rows of one cached window, or None when the file holds none.

    An empty answer, a truncated write and a non-list payload all mean the
    same thing: this window is *not* coverage. Counting such a file is how a
    0-row answer to a new entrant's backfill made ``has_backfill`` True for
    good and froze the coin on ~400 days of history.
    """
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError):
        return None
    if not isinstance(payload, list):
        return None
    rows = [row for row in payload if isinstance(row, dict) and row.get("timeOpen")]
    return rows or None


@lru_cache(maxsize=8192)
def cmc_utc_day(opening: str) -> int | None:
    # Every successive window repeats the same ISO strings. Keep only this
    # bounded calendar conversion, never a quote or a source file.
    try:
        stamp = datetime.fromisoformat(opening)
        if stamp.tzinfo is not None:
            stamp = stamp.astimezone(timezone.utc)
        return stamp.toordinal() - EPOCH_ORDINAL
    except (ValueError, OverflowError):
        return None


def cmc_number(value: Any) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        return float(pd.to_numeric(value, errors="coerce"))
    return nan


def cmc_rows(payload: list[Any]) -> WindowRows:
    """Keep valid closes through cap outages, including revisions to null.

    Unlike venues, repeated dates within a CMC file also count in the audit.
    """
    rows: list[Observation] = []
    for row in payload:
        if not isinstance(row, dict):
            continue
        quote, opened = row.get("quote"), row.get("timeOpen")
        if not isinstance(quote, dict) or not isinstance(opened, str):
            continue
        day = cmc_utc_day(opened)
        close = cmc_number(quote.get("close"))
        if day is None or not isfinite(close) or close <= 0:
            continue
        cap = cmc_number(quote.get("marketCap"))
        if cap <= 0 or not isfinite(cap):
            cap = nan
        rows.append((day, (close, cmc_number(quote.get("volume")), cap, cmc_number(quote.get("circulatingSupply")))))
    return WindowRows(rows)


def _frame_from_rows(rows: list[dict[str, Any]]) -> pd.DataFrame:
    frame = daily_frame(cmc_rows(rows).rows, COLUMNS)
    if not frame.empty:
        frame["date"] = frame["date"].dt.tz_localize("UTC")
    return frame


def _to_epoch(value: str | date | datetime) -> int:
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    elif isinstance(value, date):
        dt = datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    else:
        dt = datetime.fromisoformat(str(value))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


# CMC bills the trailing days after a coin's last print against the page, so a
# window that ends more than ``page_size`` days late comes back empty even
# though the series exists. Rewinding by one page per attempt finds the real
# end of a delisted series (MATIC, 2025-03-24) in a single extra request.
_EMPTY_PAGE_REWIND_SECONDS = 400 * 86_400


class CoinMarketCapClient:
    """Cache-aware client for daily historical market-cap data."""

    def __init__(self, config: CoinMarketCapConfig, raw_dir: Path, *, cache_dir: CacheDir = None) -> None:
        self.config = config
        self.base_url = config.base_url.rstrip("/")
        # The listing endpoint lives under v3 while historical lives under v3.1.
        self.listing_base_url = self.base_url.replace("/v3.1", "/v3")
        self.raw_dir = raw_dir / "coinmarketcap"
        self._index = window_index(self.raw_dir / "history")
        self._cache_dir = cache_dir
        self.logger = get_logger(self.__class__.__name__)
        self.session = requests.Session()
        # Conflicting duplicate dates found by the latest merge of each coin's
        # cache windows, so a caller can report them next to the history.
        self.duplicate_conflicts: dict[int, int] = {}

    def _cache_path(self, coin_id: int, start: int, end: int) -> Path:
        directory = self.raw_dir / "history"
        directory.mkdir(parents=True, exist_ok=True)
        return directory / f"{coin_id}_{start}_{end}.json"

    def _id_map_path(self) -> Path:
        return self.raw_dir / "id_map.json"

    @staticmethod
    def _merge_id_map(cached: dict[str, int], discovered: dict[str, int]) -> dict[str, int]:
        """Additive merge: a symbol is never dropped by a refresh.

        Only new symbols are added, so a coin that has since rebranded keeps
        the id it was first mapped to.
        """
        merged = dict(cached)
        for symbol, coin_id in discovered.items():
            merged.setdefault(symbol, coin_id)
        return merged

    def fetch_id_map(self, *, force: bool = False, max_pages: int = 6) -> dict[str, int]:
        """Return a SYMBOL -> CMC id mapping.

        The listing endpoint is paginated; symbols already seen are kept so a
        later page never overwrites an earlier (higher market cap) match.

        A refresh is *additive*: it merges into the existing map instead of
        replacing it. Coins rebrand and fall off the listing - EOS became
        Vaulta, MKR became SKY, FTM became Sonic - and a replacing refresh
        would silently drop their ids, making every retired-but-still-tradable
        asset disappear from the candidate pool. That is precisely the
        survivorship bias this cache exists to avoid.
        """
        path = self._id_map_path()
        cached: dict[str, int] = {}
        if path.exists():
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(payload, dict):
                    cached = {str(k): int(v) for k, v in payload.items()}
            except (json.JSONDecodeError, OSError, TypeError, ValueError):
                cached = {}
        if cached and not force:
            return cached

        mapping: dict[str, int] = dict(cached)
        for page in range(max_pages):
            start = 1 + page * 200
            response = self.session.get(
                f"{self.listing_base_url}/cryptocurrency/listing",
                params={
                    "start": str(start),
                    "limit": "200",
                    "sortBy": "market_cap",
                    "sortType": "desc",
                    "convert": "USD",
                    "cryptoType": "all",
                    "tagType": "all",
                },
                timeout=self.config.timeout_seconds,
            )
            response.raise_for_status()
            payload = response.json()
            rows = (payload.get("data") or {}).get("cryptoCurrencyList") or []
            if not rows:
                break
            for row in rows:
                symbol = str(row.get("symbol", "")).upper()
                coin_id = row.get("id")
                if symbol and coin_id is not None and symbol not in mapping:
                    mapping[symbol] = int(coin_id)
            if len(rows) < 200:
                break
            time.sleep(self.config.request_interval_seconds)

        if mapping:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(mapping, indent=2, sort_keys=True), encoding="utf-8")
        return mapping

    def _fetch_page(self, coin_id: int, start: int, end: int) -> list[dict[str, Any]]:
        response: requests.Response | None = None
        last_error: Exception | None = None
        for attempt in range(max(1, int(self.config.max_retries))):
            try:
                response = self.session.get(
                    f"{self.base_url}/cryptocurrency/historical",
                    params={
                        "id": coin_id,
                        "convertId": self.config.convert_id,
                        "timeStart": start,
                        "timeEnd": end,
                        "interval": "1d",
                    },
                    timeout=self.config.timeout_seconds,
                )
                if response.status_code not in {429, 500, 502, 503, 504}:
                    response.raise_for_status()
                    break
                last_error = requests.HTTPError(
                    f"CoinMarketCap id={coin_id} returned HTTP {response.status_code}",
                    response=response,
                )
            except (requests.ConnectionError, requests.Timeout) as exc:
                last_error = exc
            if attempt + 1 >= max(1, int(self.config.max_retries)):
                break
            self.logger.warning(
                "CoinMarketCap id=%s retry %s/%s after transient failure: %s",
                coin_id,
                attempt + 1,
                self.config.max_retries,
                last_error,
            )
            if self.config.retry_backoff_seconds > 0:
                time.sleep(self.config.retry_backoff_seconds * (2**attempt))
        if response is None or response.status_code in {429, 500, 502, 503, 504}:
            assert last_error is not None
            raise last_error
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError(f"CoinMarketCap returned an unexpected payload for id={coin_id}: {str(payload)[:200]}")
        status = payload.get("status")
        if not isinstance(status, dict):
            status = {}
        # The status block is authoritative even when a ``data`` key is present:
        # an error answered as ``{"data": {"quotes": []}, "status": {"error_code":
        # "500"}}`` used to read as "no rows", which the rewind logic then took
        # for a delisted series and the cache stored as an empty backfill.
        error_code = status.get("error_code")
        if error_code is not None and str(error_code).strip() not in {"", "0"}:
            raise ValueError(
                f"CoinMarketCap error for id={coin_id}: error_code={error_code} "
                f"({status.get('error_message') or 'no message'})"
            )
        data = payload.get("data")
        if not isinstance(data, dict):
            message = status.get("error_message")
            raise ValueError(f"CoinMarketCap returned no data for id={coin_id}: {message or str(payload)[:200]}")
        return list(data.get("quotes") or [])

    def _fetch_range(self, coin_id: int, start: int, end: int) -> list[dict[str, Any]]:
        """Walk backwards from ``end`` until ``start`` is covered.

        The endpoint returns the most recent ``page_size`` rows ending at
        ``timeEnd`` regardless of ``timeStart``, so paging must move the end
        cursor backwards rather than the start cursor forwards.

        An empty page is *not* proof that the coin has no history. The provider
        charges the trailing empty days against the page: a coin whose last
        print is 2025-03-24 returns nothing for a window ending today (547 days
        later, more than one page), but 253 rows for a window ending 400 days
        earlier. Reading that first empty page as "no data" is what erased
        MATIC - a Top-20 member on 123 of the strategy's rebalance dates - from
        the panel, so an empty page rewinds the cursor and retries before the
        coin is written off.
        """
        rows: list[dict[str, Any]] = []
        cursor_end = end
        guard = 0
        max_requests = 200
        while cursor_end > start and guard < max_requests:
            guard += 1
            page = self._fetch_page(coin_id, start, cursor_end)
            if not page:
                rewind = cursor_end - _EMPTY_PAGE_REWIND_SECONDS
                if rewind <= start:
                    break
                self.logger.info(
                    "CoinMarketCap id=%s: no rows ending %s, rewinding to %s",
                    coin_id,
                    pd.Timestamp(cursor_end, unit="s").date(),
                    pd.Timestamp(rewind, unit="s").date(),
                )
                cursor_end = rewind
                time.sleep(self.config.request_interval_seconds)
                continue
            rows.extend(page)
            earliest = page[0].get("timeOpen")
            if not earliest:
                break
            earliest_ts = _to_epoch(earliest)
            if earliest_ts <= start:
                break
            if earliest_ts >= cursor_end:
                break
            cursor_end = earliest_ts - 86_400
            # Do not stop on a short page: the endpoint caps at page_size but
            # may return slightly fewer rows for the requested window, so the
            # only reliable stop conditions are covering `start` or making no
            # progress.
            time.sleep(self.config.request_interval_seconds)
        return rows

    def _load(self, coin_id: int) -> WindowMerge:
        return merge_windows(
            self._index, str(coin_id), COLUMNS, cmc_rows, cache_dir=self._cache_dir,
        )

    @staticmethod
    def _backfilled(covered: list[str], start_ts: int) -> bool:
        # Only files with an actual usable row may establish coverage.
        for name in covered:
            try:
                _, start, end = Path(name).stem.split("_")
                int(end)
                if int(start) <= start_ts:
                    return True
            except ValueError:
                continue
        return False

    def _report(self, coin_id: int, result: FetchOrderMerge) -> pd.DataFrame:
        self.duplicate_conflicts[int(coin_id)] = result.conflicting_dates
        if result.conflicting_dates:
            self.logger.warning("CoinMarketCap id=%s: %s", coin_id, describe_conflicts(result))
        return result.frame

    def _merged_cache(self, coin_id: int, loaded: WindowMerge | None = None) -> pd.DataFrame:
        result = (loaded or self._load(coin_id)).result
        frame = self._report(coin_id, result)
        if not frame.empty:
            frame["date"] = frame["date"].dt.tz_localize("UTC")
        return frame

    def cached_history(self, coin_id: int) -> pd.DataFrame:
        """Return the merged on-disk history without making a network request."""
        return self._merged_cache(coin_id)

    def has_backfill(self, coin_id: int, *, start: str | date | datetime) -> bool:
        """True when a cached window with usable rows reaches back to the start."""
        return self._backfilled(self._load(coin_id).covered, _to_epoch(start))

    def ensure_history(
        self,
        coin_id: int,
        *,
        start: str | date | datetime,
        end: str | date | datetime,
        force: bool = False,
    ) -> pd.DataFrame:
        """Guarantee the cache covers ``[start, end]`` for ``coin_id``.

        A coin that newly enters the Top-N must be fully backfilled on the same
        run - it cannot be scored on partial history. An already-onboarded coin
        must not be re-downloaded in full every day, so a fresh cache triggers
        no request at all and a stale one triggers only a short tail pull.
        """
        start_ts = _to_epoch(start)
        end_ts = _to_epoch(end)
        loaded = None if force else self._load(coin_id)
        if loaded is None or not self._backfilled(loaded.covered, start_ts):
            self.fetch_history(coin_id, start=start, end=end, force=force)
            return self._merged_cache(coin_id)

        merged = self._merged_cache(coin_id, loaded)
        if self._lags_last_completed_day(merged, end_ts):
            # Only the tail is missing; pull a short window instead of
            # re-downloading the coin's whole history. ``force`` is required:
            # an earlier run today already wrote a window with this exact name
            # *before* the provider published the newest close, so an ordinary
            # cache read would hand back that stale payload and the cache would
            # never advance past it.
            tail_start = max(
                pd.Timestamp(end_ts, unit="s").normalize() - pd.Timedelta(days=self.config.tail_refresh_days),
                pd.Timestamp(start_ts, unit="s").normalize(),
            )
            self.fetch_history(coin_id, start=tail_start.date(), end=end, force=True)
            merged = self._merged_cache(coin_id)

        return merged

    @staticmethod
    def _lags_last_completed_day(merged: pd.DataFrame, end_ts: int) -> bool:
        """True when the cached payload stops before the last completed day.

        Window *filenames* record the requested end (today's midnight), not the
        last row actually stored. A run that executes before the provider has
        published day D's close writes a window named for today but holding
        data only through D-1; comparing filenames then reports a false
        "already covered" and the cache freezes a day behind. The real last row
        date is what has to be checked, and the newest completed day is
        ``end - 1`` (the current UTC day is still in progress).
        """
        if merged.empty:
            return True
        last_completed_day = pd.Timestamp(end_ts, unit="s", tz="UTC").normalize() - pd.Timedelta(days=1)
        days = pd.to_datetime(merged["date"], utc=True).dt.normalize()
        completed = days == last_completed_day
        if not completed.any():
            return True
        if "market_cap" not in merged:
            return False
        # A provisional D-1 price can arrive before its cap. Avoid retrying
        # long-standing supply outages with no positive print on D-8..D-2.
        caps = merged["market_cap"]
        if pd.notna(caps.loc[completed].iloc[-1]) and caps.loc[completed].iloc[-1] > 0:
            return False
        recent = days.between(last_completed_day - pd.Timedelta(days=7), last_completed_day, inclusive="left")
        return bool((caps.loc[recent] > 0).any())

    def fetch_history(
        self,
        coin_id: int,
        *,
        start: str | date | datetime,
        end: str | date | datetime,
        force: bool = False,
    ) -> pd.DataFrame:
        """Return daily close, volume, market cap and supply for a CMC id."""
        start_ts = _to_epoch(start)
        end_ts = _to_epoch(end)
        cache_path = self._cache_path(coin_id, start_ts, end_ts)

        # An empty or unreadable cached window is a miss, not a hit: serving it
        # would hand back "no history" for a window that was never answered.
        cached = _read_rows(cache_path) if cache_path.exists() and not force else None
        if cached is not None and cmc_rows(cached).rows:
            payload = cached
        else:
            payload = self._fetch_range(coin_id, start_ts, end_ts)
            # Paging walks backwards, so the merged rows arrive newest-first.
            # Persist them chronologically: downstream dedupe/merge logic
            # assumes ascending order.
            payload = sorted(payload, key=lambda row: row.get("timeOpen", ""))
            if payload:
                self._index.write(cache_path, json.dumps(payload))
            else:
                # Never persist an empty answer. Under the full-range name it
                # would count as a finished backfill and a new entrant would
                # stay truncated forever; under a tail name it records nothing
                # that the next (forced) tail pull would not ask again anyway.
                self.logger.warning(
                    "CoinMarketCap id=%s returned no rows for %s..%s; not caching the empty answer",
                    coin_id,
                    pd.Timestamp(start_ts, unit="s").date(),
                    pd.Timestamp(end_ts, unit="s").date(),
                )

        if not payload:
            return _empty()
        # One fetch, but pages can overlap at their boundaries: resolve any
        # repeated date with the same stable, reported merge as the cache.
        return self._report(coin_id, merge_by_fetch_order(
            [_frame_from_rows(payload)], value_columns=VALUE_COLUMNS, columns=COLUMNS
        ))
