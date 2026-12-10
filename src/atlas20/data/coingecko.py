"""CoinGecko client for current market snapshots and metadata."""

from __future__ import annotations

from collections.abc import Callable
import hashlib
import json
import time
from pathlib import Path
from typing import Any

import pandas as pd
import requests
from requests import Response

from atlas20.config import CoinGeckoConfig
from atlas20.logging_utils import get_logger

# CoinGecko market-chart payloads are the fallback independent source for
# assets Gate.io does not list. They must not be cached forever: a two-day-old
# chart can no longer verify the latest CMC print and causes the fail-closed
# cross-check to remove an otherwise healthy asset from the whole panel.
MARKET_CHART_CACHE_MAX_AGE_SECONDS = 3 * 60 * 60

_DAY_MS = 86_400_000
MARKET_CHART_COLUMNS = ["date", "cg_price", "cg_market_cap", "cg_volume_usd"]
_MARKET_CHART_SERIES = ("prices", "market_caps", "total_volumes")


def merge_market_chart_payloads(
    existing: dict[str, Any] | None,
    fresh: dict[str, Any],
) -> dict[str, Any]:
    """Retain previously observed midnight closes when a rolling 365d chart advances.

    CoinGecko's free ``market_chart`` endpoint returns only the trailing 365
    days. Overwriting the single cache file in-place erases verified midnight
    closes as soon as they turn 366 days old, while cumulative venue caches
    (Gate.io/Binance/KuCoin) still retain those days. Preserving exact-midnight
    rows from the prior cache while letting the newer fetch win on every
    overlapping timestamp keeps CoinGecko history cumulative without ever
    retaining stale intraday "now" prints.
    """
    if not isinstance(fresh, dict):
        return fresh
    merged: dict[str, Any] = dict(fresh)
    existing_dict = existing if isinstance(existing, dict) else {}
    for key in _MARKET_CHART_SERIES:
        by_ts: dict[int, Any] = {}
        raw_existing = existing_dict.get(key)
        if isinstance(raw_existing, list):
            for row in raw_existing:
                if not isinstance(row, (list, tuple)) or len(row) < 2:
                    continue
                try:
                    ts = int(row[0])
                except (TypeError, ValueError):
                    continue
                if ts % _DAY_MS == 0:
                    by_ts[ts] = row[1]
        raw_fresh = fresh.get(key)
        if isinstance(raw_fresh, list):
            for row in raw_fresh:
                if not isinstance(row, (list, tuple)) or len(row) < 2:
                    continue
                try:
                    ts = int(row[0])
                except (TypeError, ValueError):
                    continue
                by_ts[ts] = row[1]
        if by_ts or key in fresh:
            merged[key] = [[ts, value] for ts, value in sorted(by_ts.items())]
    return merged


def daily_closes_from_market_chart(payload: dict[str, Any] | None) -> pd.DataFrame:
    """Turn a ``market_chart`` payload into one close per UTC day.

    CoinGecko stamps its daily point for day D at 00:00 UTC of D+1: it is the
    snapshot taken the moment D closes. Labelling it D+1 - which a plain
    ``normalize()`` does - compares it with the wrong CMC close. On the cached
    universe that one-day slip put the median CMC-vs-CoinGecko gap at 2.61%
    (XMR: CoinGecko 2026-09-22T00:00 = 590.79 against CMC closes of 589.42 on
    09-21 and 573.51 on 09-22); shifted back a day it is 0.079%, the same as
    the correctly aligned exchange venues. The payload also ends with an
    intraday "now" point, which is a partial day and never a close, so only
    exact-midnight points are kept.
    """
    payload = payload or {}
    prices = pd.DataFrame(payload.get("prices") or [], columns=["timestamp_ms", "cg_price"])
    if prices.empty:
        return pd.DataFrame(columns=MARKET_CHART_COLUMNS)
    market_caps = pd.DataFrame(payload.get("market_caps") or [], columns=["timestamp_ms", "cg_market_cap"])
    volumes = pd.DataFrame(payload.get("total_volumes") or [], columns=["timestamp_ms", "cg_volume_usd"])
    frame = prices.merge(market_caps, on="timestamp_ms", how="left").merge(volumes, on="timestamp_ms", how="left")
    frame["timestamp_ms"] = pd.to_numeric(frame["timestamp_ms"], errors="coerce")
    frame = frame.dropna(subset=["timestamp_ms"])
    frame = frame[frame["timestamp_ms"].astype("int64") % _DAY_MS == 0]
    if frame.empty:
        return pd.DataFrame(columns=MARKET_CHART_COLUMNS)
    frame["date"] = pd.to_datetime(frame["timestamp_ms"].astype("int64") - _DAY_MS, unit="ms").dt.normalize()
    for column in ("cg_price", "cg_market_cap", "cg_volume_usd"):
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    return (
        frame.sort_values("timestamp_ms", kind="mergesort")
        .drop_duplicates("date", keep="last")[MARKET_CHART_COLUMNS]
        .reset_index(drop=True)
    )


class CoinGeckoClient:
    """Thin cache-aware client around the public CoinGecko API."""

    def __init__(self, config: CoinGeckoConfig, raw_dir: Path) -> None:
        self.config = config
        self.base_url = config.base_url.rstrip("/")
        self.raw_dir = raw_dir / "coingecko"
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        self.logger = get_logger(self.__class__.__name__)
        self.session = requests.Session()

    def _cache_path(self, namespace: str, name: str) -> Path:
        directory = self.raw_dir / namespace
        directory.mkdir(parents=True, exist_ok=True)
        return directory / name

    def _sleep_after_response(self, response: Response | None, attempt: int) -> None:
        retry_after = response.headers.get("Retry-After") if response is not None else None
        if retry_after is not None:
            try:
                delay = max(float(retry_after), self.config.rate_limit_seconds)
            except ValueError:
                delay = self.config.rate_limit_seconds
        else:
            delay = max(
                self.config.rate_limit_seconds,
                self.config.retry_backoff_seconds * (2**attempt),
            )
        time.sleep(delay)

    @staticmethod
    def _cache_is_fresh(cache_path: Path, max_age_seconds: float | None) -> bool:
        if not cache_path.exists():
            return False
        if max_age_seconds is None:
            return True
        return (time.time() - cache_path.stat().st_mtime) <= max_age_seconds

    def _request_json(
        self,
        endpoint: str,
        params: dict[str, Any],
        cache_path: Path,
        force: bool = False,
        max_age_seconds: float | None = None,
        merge_cached: Callable[[Any, Any], Any] | None = None,
    ) -> Any:
        existing_cached: Any = None
        if cache_path.exists():
            try:
                existing_cached = json.loads(cache_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                existing_cached = None
        if not force and existing_cached is not None and self._cache_is_fresh(cache_path, max_age_seconds):
            return existing_cached

        url = f"{self.base_url}/{endpoint.lstrip('/')}"
        response: Response | None = None
        last_error: Exception | None = None
        for attempt in range(self.config.max_retries):
            self.logger.info("CoinGecko request: %s", url)
            try:
                response = self.session.get(
                    url, params=params, timeout=self.config.timeout_seconds
                )
            except requests.RequestException as exc:
                # A transport-level failure (connect/read timeout, DNS, proxy
                # refused) escaped the retry loop entirely on 2026-12-05 and
                # killed the whole 08:30 data node.  It must consume the same
                # retry budget as an HTTP 5xx, and still fail closed when the
                # budget is exhausted.
                if attempt + 1 >= self.config.max_retries:
                    raise
                self.logger.warning(
                    "CoinGecko retry %s/%s for %s after %s",
                    attempt + 1,
                    self.config.max_retries,
                    endpoint,
                    type(exc).__name__,
                )
                time.sleep(self.config.retry_backoff_seconds * (2**attempt))
                continue
            if response.ok:
                payload = response.json()
                if merge_cached is not None and existing_cached is not None:
                    payload = merge_cached(existing_cached, payload)
                cache_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
                time.sleep(self.config.rate_limit_seconds)
                return payload

            if response.status_code not in {429, 500, 502, 503, 504}:
                response.raise_for_status()

            last_error = requests.HTTPError(
                f"CoinGecko request failed with status {response.status_code}: {response.text[:200]}",
                response=response,
            )
            self.logger.warning(
                "CoinGecko retry %s/%s for %s after status %s",
                attempt + 1,
                self.config.max_retries,
                endpoint,
                response.status_code,
            )
            self._sleep_after_response(response, attempt)

        if last_error is not None:
            raise last_error
        raise RuntimeError(f"CoinGecko request failed unexpectedly for {endpoint}")

    def fetch_top_markets(self, per_page: int, force: bool = False) -> pd.DataFrame:
        """Fetch the current top assets ranked by market cap."""
        payload = self._request_json(
            endpoint="coins/markets",
            params={
                "vs_currency": self.config.vs_currency,
                "order": "market_cap_desc",
                "per_page": per_page,
                "page": 1,
                "sparkline": "false",
                "price_change_percentage": "24h",
            },
            cache_path=self._cache_path("snapshots", f"top_markets_{per_page}.json"),
            force=force,
        )
        return pd.DataFrame(payload)

    def fetch_markets_by_ids(self, coin_ids: list[str], force: bool = False) -> pd.DataFrame:
        """Fetch current market snapshot rows for specific CoinGecko ids."""
        if not coin_ids:
            return pd.DataFrame()

        chunks: list[pd.DataFrame] = []
        for idx in range(0, len(coin_ids), 100):
            chunk = sorted(set(coin_ids[idx : idx + 100]))
            digest = hashlib.md5(",".join(chunk).encode("utf-8")).hexdigest()[:12]
            payload = self._request_json(
                endpoint="coins/markets",
                params={
                    "vs_currency": self.config.vs_currency,
                    "ids": ",".join(chunk),
                    "order": "market_cap_desc",
                    "per_page": len(chunk),
                    "page": 1,
                    "sparkline": "false",
                },
                cache_path=self._cache_path("snapshots", f"markets_by_ids_{digest}.json"),
                force=force,
            )
            chunks.append(pd.DataFrame(payload))
        return pd.concat(chunks, ignore_index=True) if chunks else pd.DataFrame()

    def fetch_coin_metadata(self, coin_id: str, force: bool = False) -> dict[str, Any]:
        """Fetch CoinGecko metadata for a coin.

        Metadata is not a price/catalog fact and does not need a new network
        request on every scheduled data run.  A cached document remains valid
        even when the caller is forcing the market data refresh; otherwise a
        temporary CoinGecko 429 can turn 135 cheap cache reads into an
        hour-long retry storm before the execution clock.
        """
        return self._request_json(
            endpoint=f"coins/{coin_id}",
            params={
                "localization": "false",
                "tickers": "false",
                "market_data": "false",
                "community_data": "false",
                "developer_data": "false",
                "sparkline": "false",
            },
            cache_path=self._cache_path("coin_metadata", f"{coin_id}.json"),
            force=False,
        )

    def fetch_daily_market_chart(
        self,
        coin_id: str,
        days: int,
        force: bool = False,
        min_latest_date: pd.Timestamp | str | None = None,
    ) -> pd.DataFrame:
        """Fetch recent daily closes, market caps and volumes for a coin.

        Each row is labelled with the UTC day it closes; see
        :func:`daily_closes_from_market_chart`. When ``min_latest_date`` is
        given and a recently cached payload still stops before that day (for
        example a 00:05 UTC fetch before CoinGecko emits the 00:00 UTC close),
        bypass the 3-hour TTL so a retry can immediately observe the published
        close instead of reusing the incomplete file.
        """
        cache_path = self._cache_path("market_chart", f"{coin_id}_{days}d.json")
        effective_force = force
        if (
            not effective_force
            and min_latest_date is not None
            and self._cache_is_fresh(cache_path, MARKET_CHART_CACHE_MAX_AGE_SECONDS)
        ):
            try:
                cached_payload = json.loads(cache_path.read_text(encoding="utf-8"))
                cached_frame = daily_closes_from_market_chart(cached_payload)
                target = pd.Timestamp(min_latest_date)
                if target.tzinfo is not None:
                    target = target.tz_convert("UTC").tz_localize(None)
                target = target.normalize()
                if cached_frame.empty or pd.Timestamp(cached_frame["date"].max()).normalize() < target:
                    effective_force = True
            except (json.JSONDecodeError, OSError, TypeError, ValueError):
                effective_force = True
        payload = self._request_json(
            endpoint=f"coins/{coin_id}/market_chart",
            params={
                "vs_currency": self.config.vs_currency,
                "days": days,
                "interval": "daily",
            },
            cache_path=cache_path,
            force=effective_force,
            max_age_seconds=MARKET_CHART_CACHE_MAX_AGE_SECONDS,
            merge_cached=merge_market_chart_payloads,
        )
        return daily_closes_from_market_chart(payload)
