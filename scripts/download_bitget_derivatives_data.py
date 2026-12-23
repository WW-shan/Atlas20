"""Download Bitget USDT-M derivative research data for the PIT Top20.

The script is deliberately resumable.  It stores one CSV per
``<symbol>_<candle_type>.csv`` and a small ``state.json`` keyed by 89-day
window.  A completed or known-missing window is never fetched twice unless
``--force`` is passed.  ``--max-requests`` provides a bounded run for CI or an
initial coverage audit without hammering the public endpoint.

Usage::

    .venv/bin/python scripts/download_bitget_derivatives_data.py \
        --sample-windows 4 --max-requests 600

    .venv/bin/python scripts/download_bitget_derivatives_data.py \
        --start 2022-01-01 --end 2026-09-21
"""

# ruff: noqa: E402

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, time, timezone
import hashlib
import inspect
import json
import math
import os
from pathlib import Path
import sys
import tempfile
import threading
import time as time_module
from typing import Any, Callable

import numpy as np
import pandas as pd
import requests

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_ROOT / "src"
for path in (PROJECT_ROOT, SRC_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from atlas20.derivatives.bitget import BitgetClient, CANDLE_COLUMNS, _RateLimiter  # noqa: E402
from atlas20.derivatives.data_audit import funding_tail_was_observed, required_last_mark_time  # noqa: E402
from atlas20.derivatives.integrity import deduplicate_by_keys_or_raise  # noqa: E402
from atlas20.derivatives.mapping import build_symbol_map, cached_contracts, is_rwa_contract  # noqa: E402
from atlas20.logging_utils import (  # noqa: E402
    atomic_write_text,
    configure_logging,
    ensure_dir,
    get_logger,
)

LOGGER = get_logger(__name__)


def _archive_funding_publication(
    output_dir: Path, payload: dict[str, Any]
) -> Path | None:
    """Keep each distinct funding publication before its mutable file moves on."""

    body = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    history = output_dir / "funding_publication_history"
    relative = Path("snapshots") / f"{digest}.json"
    archive = history / relative
    index_path = history / "index.json"
    try:
        index = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        index = {"version": 1, "snapshots": []}
    snapshots = index.get("snapshots") if isinstance(index, dict) else None
    if not isinstance(snapshots, list):
        raise ValueError(f"invalid funding publication archive index: {index_path}")
    if any(
        isinstance(item, dict) and item.get("sha256") == digest
        for item in snapshots
    ):
        return None
    if archive.exists() and hashlib.sha256(archive.read_bytes()).hexdigest() != digest:
        raise ValueError(f"funding publication archive hash mismatch: {archive}")
    atomic_write_text(archive, body)
    snapshots.append({
        "sha256": digest,
        "path": (Path("funding_publication_history") / relative).as_posix(),
        "generated_at": payload.get("generated_at"),
    })
    snapshots.sort(key=lambda item: str(item.get("generated_at") or ""))
    atomic_write_text(
        index_path,
        json.dumps({"version": 1, "snapshots": snapshots}, indent=2, sort_keys=True) + "\n",
    )
    return archive


DEFAULT_TYPES = ("mark", "index", "market")
_WINDOW_DAYS = 89
DEFAULT_FUNDING_REFRESH_HOURS = 12.0
MAX_RETRYABLE_MARK_TAIL_LAG = pd.Timedelta(hours=3)
MAX_TRANSIENT_FAILURE_MARK_TAIL_LAG = pd.Timedelta(hours=72)
SHARED_WORKER_MIN_RATE_LIMIT_SECONDS = 0.10
TRANSIENT_SEQUENTIAL_RETRY_SPACING_SECONDS = 0.15
DEFAULT_MAX_WORKERS = 8
_STATE_FLUSH_INTERVAL = 32
_TRANSIENT_HTTP_STATUS_CODES = {429, 500, 502, 503, 504}
_TRANSIENT_ERROR_MARKERS = (
    "http 429",
    "too many requests",
    "http 500",
    "http 502",
    "http 503",
    "http 504",
    "timed out",
    "timeout",
    "connection reset",
    "connection refused",
    "connection aborted",
    "temporarily unavailable",
    "network is unreachable",
    "remote disconnected",
)


def _is_transient_fetch_error(exc: Exception | None) -> bool:
    """Return whether a candle download exception looks transient and retryable."""
    if exc is None:
        return False
    if isinstance(exc, requests.HTTPError):
        response = getattr(exc, "response", None)
        if response is not None:
            status_code = getattr(response, "status_code", None)
            if isinstance(status_code, int):
                return status_code in _TRANSIENT_HTTP_STATUS_CODES
        message = str(exc).lower()
        return any(marker in message for marker in _TRANSIENT_ERROR_MARKERS)
    if isinstance(exc, requests.RequestException):
        return True
    message = str(exc).lower()
    if isinstance(exc, OSError):
        return any(marker in message for marker in _TRANSIENT_ERROR_MARKERS)
    return any(marker in message for marker in _TRANSIENT_ERROR_MARKERS)


def _retry_transient_candle_jobs(
    client: Any,
    fetch_jobs: list[tuple[str, str, pd.Timestamp, pd.Timestamp, str]],
    prefetched_windows: dict[
        tuple[str, str, str], tuple[pd.DataFrame | None, Exception | None]
    ],
    *,
    max_requests: int = 0,
    spacing_seconds: float = TRANSIENT_SEQUENTIAL_RETRY_SPACING_SECONDS,
    sleep_fn: Callable[[float], None] = time_module.sleep,
) -> set[str]:
    """Retry transient parallel candle errors sequentially before recording errors.

    Returns the set of uppercase Bitget symbols that still failed transiently on
    a ``mark`` candle window after the sequential retry pass.
    """
    transient_jobs: list[tuple[str, str, pd.Timestamp, pd.Timestamp, str]] = []
    for job in fetch_jobs:
        _, sym, w_start, _, c_type = job
        job_key = (sym, c_type, w_start.isoformat())
        res = prefetched_windows.get(job_key)
        if res is None:
            continue
        _, err = res
        if _is_transient_fetch_error(err):
            transient_jobs.append(job)

    if not transient_jobs:
        return set()

    LOGGER.warning(
        "retrying %s transient candle job(s) sequentially with %.2fs spacing",
        len(transient_jobs),
        spacing_seconds,
    )
    remaining_transient_mark_symbols: set[str] = set()
    budget_exhausted = False
    for cid, sym, w_start, w_end, c_type in transient_jobs:
        job_key = (sym, c_type, w_start.isoformat())
        if max_requests > 0 and getattr(client, "request_count", 0) >= max_requests:
            if not budget_exhausted:
                LOGGER.warning(
                    "request budget reached during sequential retry at %s %s",
                    sym,
                    c_type,
                )
                budget_exhausted = True
            if c_type == "mark":
                remaining_transient_mark_symbols.add(sym.upper())
            continue
        if spacing_seconds > 0.0:
            sleep_fn(spacing_seconds)
        try:
            frame = client.fetch_history_candles(sym, c_type, w_start, w_end)
            prefetched_windows[job_key] = (frame, None)
            LOGGER.info(
                "sequential retry recovered %s %s %s (%s rows)",
                cid,
                sym,
                c_type,
                len(frame),
            )
        except Exception as retry_exc:  # noqa: BLE001
            prefetched_windows[job_key] = (None, retry_exc)
            LOGGER.warning(
                "sequential retry %s %s %s failed: %s",
                cid,
                sym,
                c_type,
                retry_exc,
            )
            if c_type == "mark" and _is_transient_fetch_error(retry_exc):
                remaining_transient_mark_symbols.add(sym.upper())
    return remaining_transient_mark_symbols


def _supports_parallel_client(client: Any, max_workers: int) -> bool:
    if max_workers <= 1:
        return False
    if getattr(client, "thread_safe", False):
        return True
    return isinstance(client, BitgetClient) and type(client.session) is requests.Session


def _make_worker_client_getter(
    client: Any,
) -> tuple[Callable[[], Any], Callable[[], None]]:
    """Create isolated thread-local ``BitgetClient`` instances sharing one rate limiter."""

    if not (isinstance(client, BitgetClient) and type(client.session) is requests.Session):
        return (lambda: client), (lambda: None)

    shared_limiter = getattr(client, "rate_limiter", None)
    if shared_limiter is None:
        shared_limiter = _RateLimiter(
            max(float(client.rate_limit_seconds), SHARED_WORKER_MIN_RATE_LIMIT_SECONDS)
        )

    tls = threading.local()
    lock = threading.Lock()
    clones: list[BitgetClient] = []

    def get_client() -> BitgetClient:
        worker_client = getattr(tls, "client", None)
        if worker_client is None:
            worker_client = BitgetClient(
                base_url=client.base_url,
                timeout_seconds=client.timeout_seconds,
                max_retries=client.max_retries,
                retry_backoff_seconds=client.retry_backoff_seconds,
                rate_limit_seconds=client.rate_limit_seconds,
                rate_limiter=shared_limiter,
            )
            tls.client = worker_client
            with lock:
                clones.append(worker_client)
        return worker_client

    def finalize() -> None:
        total_requests = sum(item.request_count for item in clones)
        client.request_count += total_requests
        req_times = [
            item.last_request_time_ms
            for item in clones
            if item.last_request_time_ms is not None
        ]
        if req_times:
            client.last_request_time_ms = max(req_times)
        for item in clones:
            item.session.close()

    return get_client, finalize


def _call_fetch_funding_history(
    client: Any,
    symbol: str,
    *,
    stop_before_timestamp: pd.Timestamp | None = None,
) -> pd.DataFrame:
    fetch_fn = client.fetch_funding_history
    if stop_before_timestamp is not None:
        try:
            params = inspect.signature(fetch_fn).parameters
            accepts_stop = "stop_before_timestamp" in params or any(
                param.kind == inspect.Parameter.VAR_KEYWORD
                for param in params.values()
            )
        except (TypeError, ValueError):
            accepts_stop = isinstance(client, BitgetClient)
        if accepts_stop:
            return fetch_fn(symbol, stop_before_timestamp=stop_before_timestamp)
    return fetch_fn(symbol)


def _read_panel(path: Path) -> pd.DataFrame:
    frame = pd.read_csv(path)
    required = {"coin_id", "symbol"}
    missing = required.difference(frame.columns)
    if missing:
        raise ValueError(f"panel {path} is missing columns {sorted(missing)}")
    columns = ["coin_id", "symbol"]
    if "name" in frame.columns:
        columns.append("name")
    if "date" in frame.columns:
        columns.append("date")
    frame = frame.loc[:, columns].copy()
    frame["coin_id"] = frame["coin_id"].astype(str)
    frame["symbol"] = frame["symbol"].astype(str)
    return frame


def _iter_windows(start: pd.Timestamp, end: pd.Timestamp) -> list[tuple[pd.Timestamp, pd.Timestamp]]:
    windows: list[tuple[pd.Timestamp, pd.Timestamp]] = []
    cursor = start
    while cursor < end:
        stop = min(cursor + pd.Timedelta(days=_WINDOW_DAYS), end)
        windows.append((cursor, stop))
        cursor = stop
    return windows


def _sample_windows(
    start: pd.Timestamp,
    end: pd.Timestamp,
    count: int,
) -> list[tuple[pd.Timestamp, pd.Timestamp]]:
    """Return ``count`` evenly spaced 7-day windows inside [start, end)."""
    if count <= 0:
        return _iter_windows(start, end)
    total_days = max((end - start).days, 1)
    window_days = min(7, max(total_days // max(count, 1), 1))
    offsets = [round(index * (total_days - window_days) / max(count - 1, 1)) for index in range(count)]
    return [
        (start + pd.Timedelta(days=offset), min(start + pd.Timedelta(days=offset + window_days), end))
        for offset in sorted(set(offsets))
    ]


def _load_state(path: Path) -> dict[str, dict[str, Any]]:
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _save_state(path: Path, state: dict[str, dict[str, Any]]) -> None:
    atomic_write_text(path, json.dumps(state, indent=2, sort_keys=True))


def _write_csv_atomic(frame: pd.DataFrame, path: Path) -> None:
    """Replace a cache CSV only after the complete new file is written."""

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    os.close(fd)
    temporary = Path(temporary_name)
    try:
        frame.to_csv(temporary, index=False)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _read_existing_cache(path: Path, label: str) -> pd.DataFrame:
    """Never replace an unreadable history with just the recent download."""

    try:
        # A recovered funding window must reproduce its original CSV hash.
        if label == "funding":
            return pd.read_csv(path, converters={"funding_rate": float})
        return pd.read_csv(path)
    except (OSError, ValueError) as exc:
        raise ValueError(f"cached {label} {path} is unreadable: {exc}") from exc


def _merge_candles(existing: pd.DataFrame, new: pd.DataFrame) -> pd.DataFrame:
    frames = [frame for frame in (existing, new) if frame is not None and not frame.empty]
    if not frames:
        return pd.DataFrame(columns=CANDLE_COLUMNS)
    combined = pd.concat(frames, ignore_index=True)
    missing = set(CANDLE_COLUMNS).difference(combined.columns)
    if missing:
        raise ValueError(f"candle merge is missing columns {sorted(missing)}")
    combined["open_time"] = pd.to_datetime(
        combined["open_time"], utc=True, format="mixed", errors="coerce"
    )
    if combined["open_time"].isna().any():
        raise ValueError("candle merge contains an invalid open_time")
    for column in CANDLE_COLUMNS[1:]:
        combined[column] = pd.to_numeric(combined[column], errors="coerce")
    if not np.isfinite(
        combined.loc[:, CANDLE_COLUMNS[1:]].to_numpy(dtype=float)
    ).all():
        raise ValueError("candle merge contains a missing or non-finite value")
    prices = combined.loc[:, ["open", "high", "low", "close"]]
    invalid_ohlc = (
        (prices <= 0.0).any(axis=1)
        | (combined["high"] < prices[["open", "close", "low"]].max(axis=1))
        | (combined["low"] > prices[["open", "close", "high"]].min(axis=1))
    )
    if invalid_ohlc.any():
        raise ValueError("candle merge contains an invalid OHLC row")
    if (combined.loc[:, ["volume", "quote_volume"]] < 0.0).any().any():
        raise ValueError("candle merge contains a negative volume")
    return deduplicate_by_keys_or_raise(
        combined,
        keys=["open_time"],
        values=CANDLE_COLUMNS,
        label="candle merge",
    ).sort_values("open_time", kind="stable").reset_index(drop=True)


def _merge_coverage_rows(
    existing: object,
    refreshed: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Replace refreshed coin/symbol/type rows without dropping aliases."""

    prior = [dict(row) for row in existing if isinstance(row, dict)] if isinstance(existing, list) else []
    by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in prior:
        coin_id = str(row.get("coin_id") or "").strip()
        symbol = str(row.get("bitget_symbol") or "").strip().upper()
        candle_type = str(row.get("candle_type") or "").strip().lower()
        if symbol and candle_type:
            by_key[(coin_id, symbol, candle_type)] = row
    for row in refreshed:
        coin_id = str(row.get("coin_id") or "").strip()
        symbol = str(row.get("bitget_symbol") or "").strip().upper()
        candle_type = str(row.get("candle_type") or "").strip().lower()
        if symbol and candle_type:
            by_key[(coin_id, symbol, candle_type)] = dict(row)
    return [by_key[key] for key in sorted(by_key)]



def _window_status(
    frame: pd.DataFrame,
    start: pd.Timestamp,
    end: pd.Timestamp,
) -> tuple[str, int]:
    """Classify a fetched window without calling a gapped frame complete."""
    expected = max(int((end - start).total_seconds() // 3600), 0)
    if frame.empty:
        return "missing", expected
    times = pd.to_datetime(frame["open_time"], utc=True, format="mixed")
    expected_index = pd.date_range(start, end, freq="h", inclusive="left")
    actual_index = pd.DatetimeIndex(times[(times >= start) & (times < end)])
    if actual_index.empty:
        return "missing", expected
    if len(actual_index) == expected and expected_index.difference(actual_index).empty:
        return "complete", expected
    return "partial", expected


def _cached_window_needs_refetch(cached_status: str | None, actual_status: str) -> bool:
    """Repair cached gaps instead of treating a stale status as final.

    Older caches were written before the page-boundary fix and can still say
    ``complete`` while the file is missing one hour per 100-row page.  A
    partial window is never final: fetch it once more and merge the exact API
    timestamps.  A known-missing listing window remains final.
    """

    if actual_status == "partial":
        return True
    return cached_status in {"partial", "complete"} and actual_status == "missing"


def _window_needs_refresh(window_end: pd.Timestamp, now: pd.Timestamp) -> bool:
    """Return whether a cached window can still grow with new hourly bars."""

    end = pd.Timestamp(window_end)
    current = pd.Timestamp(now)
    if end.tzinfo is None:
        end = end.tz_localize("UTC")
    else:
        end = end.tz_convert("UTC")
    if current.tzinfo is None:
        current = current.tz_localize("UTC")
    else:
        current = current.tz_convert("UTC")
    return bool(end > current.floor("h"))


def _mark_times(path: Path) -> pd.DatetimeIndex | None:
    """Read one cached mark file's open times, or ``None`` if unusable."""

    try:
        frame = pd.read_csv(path)
    except (OSError, ValueError, pd.errors.ParserError, pd.errors.EmptyDataError):
        return None
    if frame.empty or "open_time" not in frame.columns:
        return None
    times = pd.to_datetime(frame["open_time"], utc=True, format="mixed", errors="coerce")
    valid = times.dropna().drop_duplicates().sort_values()
    return pd.DatetimeIndex(valid) if not valid.empty else None


def _mark_tail_gaps(
    symbol_map: pd.DataFrame,
    output_dir: Path,
    *,
    required_last: pd.Timestamp,
    transient_failed_symbols: set[str] | None = None,
) -> tuple[list[str], list[str]]:
    """Split stale marks into retryable last-bar lag and deeper data gaps."""

    retryable: list[str] = []
    blocked: list[str] = []
    transient_set = {
        str(sym).strip().upper()
        for sym in (transient_failed_symbols or set())
        if str(sym).strip()
    }
    normal = symbol_map.loc[
        symbol_map["contract_status"].astype(str).str.lower().eq("normal")
    ]
    for record in normal.to_dict("records"):
        symbol = str(record.get("bitget_symbol") or "").strip().upper()
        if not symbol:
            continue
        times = _mark_times(output_dir / "candles" / f"{symbol}_mark.csv")
        if times is None:
            blocked.append(symbol)
            continue
        required = pd.Timestamp(required_last)
        if required in times:
            continue
        last = pd.Timestamp(times.max())
        lag = abs(last - required)
        max_lag = (
            MAX_TRANSIENT_FAILURE_MARK_TAIL_LAG
            if (symbol in transient_set and last < required)
            else MAX_RETRYABLE_MARK_TAIL_LAG
        )
        if lag <= max_lag:
            retryable.append(symbol)
        else:
            blocked.append(symbol)
    return sorted(set(retryable)), sorted(set(blocked))


def _refresh_mark_tails(
    client: BitgetClient,
    symbols: list[str],
    output_dir: Path,
    *,
    required_last: pd.Timestamp,
    max_workers: int = DEFAULT_MAX_WORKERS,
) -> None:
    """Fetch the missing tail through the required bar and merge it atomically."""

    default_start = pd.Timestamp(required_last) - pd.Timedelta(hours=2)
    end = pd.Timestamp(required_last) + pd.Timedelta(hours=1)
    starts_by_symbol: dict[str, pd.Timestamp] = {}
    for sym in symbols:
        times = _mark_times(output_dir / "candles" / f"{sym}_mark.csv")
        if times is not None:
            last_cached = pd.Timestamp(times.max())
            starts_by_symbol[sym] = min(
                last_cached + pd.Timedelta(hours=1),
                default_start,
            )
        else:
            starts_by_symbol[sym] = default_start

    fetched: dict[str, pd.DataFrame] = {}
    if len(symbols) > 1 and _supports_parallel_client(client, max_workers):
        get_worker_client, finalize_workers = _make_worker_client_getter(client)

        def _fetch_one(sym: str) -> tuple[str, pd.DataFrame | None, Exception | None]:
            try:
                return (
                    sym,
                    get_worker_client().fetch_history_candles(
                        sym, "mark", starts_by_symbol[sym], end
                    ),
                    None,
                )
            except Exception as exc:  # noqa: BLE001
                return sym, None, exc

        try:
            with ThreadPoolExecutor(max_workers=min(int(max_workers), len(symbols))) as pool:
                for sym, frame_res, err in pool.map(_fetch_one, symbols):
                    if err is not None:
                        LOGGER.warning("live mark tail refresh %s failed: %s", sym, err)
                    elif frame_res is not None:
                        fetched[sym] = frame_res
        finally:
            finalize_workers()
    else:
        for symbol in symbols:
            try:
                fetched[symbol] = client.fetch_history_candles(
                    symbol, "mark", starts_by_symbol[symbol], end
                )
            except Exception as exc:  # noqa: BLE001 - the next bounded poll can retry
                LOGGER.warning("live mark tail refresh %s failed: %s", symbol, exc)

    for symbol in symbols:
        frame = fetched.get(symbol)
        if frame is None or frame.empty:
            continue
        path = output_dir / "candles" / f"{symbol}_mark.csv"
        existing = _read_existing_cache(path, "candles")
        _write_csv_atomic(_merge_candles(existing, frame), path)


def _required_funding_cutoff(
    now: datetime | pd.Timestamp,
    *,
    execution_utc: time,
) -> pd.Timestamp:
    """Settlement coverage cutoff matching the upcoming fill clock (or now if later)."""

    moment = pd.Timestamp(now)
    if moment.tzinfo is None:
        moment = moment.tz_localize("UTC")
    else:
        moment = moment.tz_convert("UTC")
    scheduled = pd.Timestamp(
        datetime.combine(moment.date(), execution_utc, tzinfo=timezone.utc)
    )
    return max(moment, scheduled) - pd.Timedelta(hours=1)


def _missing_recent_settlements(
    times: pd.Series,
    *,
    cutoff: pd.Timestamp,
    expected_last: pd.Timestamp,
    step: pd.Timedelta,
) -> bool:
    """Check the trailing 48 hours on the settlement grid, bounded by listing history."""

    start = cutoff - pd.Timedelta(hours=48)
    recent = pd.DatetimeIndex(times[times <= expected_last]).unique().sort_values()
    if recent.empty or recent[-1] != expected_last:
        return True
    recent = recent[max(0, int(recent.searchsorted(start)) - 1):]
    hourly = pd.Timedelta(hours=1)
    tightened = False
    for left, right in zip(recent[:-1], recent[1:], strict=True):
        gap = right - left
        if gap == step:
            tightened = True
        elif (step == hourly and not tightened and gap in (4 * hourly, 8 * hourly)
              and left.floor(gap) == left):
            continue
        elif right - step >= start:
            return True
    return False


def _funding_settlement_gaps(
    symbol_map: pd.DataFrame,
    output_dir: Path,
    *,
    cutoff: pd.Timestamp,
) -> list[str]:
    """Return normal mapped coin_ids whose cached funding lags the required settlement."""

    normal = symbol_map.loc[
        symbol_map["contract_status"].astype(str).str.lower().eq("normal")
        & symbol_map["bitget_symbol"].fillna("").astype(str).str.strip().ne("")
    ]
    lagging: list[str] = []
    for record in normal.to_dict("records"):
        coin_id = str(record["coin_id"])
        interval_raw = pd.to_numeric(record.get("fund_interval"), errors="coerce")
        interval = float(interval_raw) if pd.notna(interval_raw) else float("nan")
        if not math.isfinite(interval) or interval <= 0.0:
            continue
        path = output_dir / "funding" / f"{coin_id}.csv"
        if not path.is_file():
            lagging.append(coin_id)
            continue
        try:
            frame = pd.read_csv(path, usecols=["funding_time"])
        except (OSError, ValueError, pd.errors.ParserError, pd.errors.EmptyDataError):
            lagging.append(coin_id)
            continue
        if frame.empty:
            lagging.append(coin_id)
            continue
        times = pd.to_datetime(frame["funding_time"], utc=True, format="mixed", errors="coerce").dropna()
        if times.empty:
            lagging.append(coin_id)
            continue
        times = times[times <= cutoff]
        if times.empty:
            continue
        last = pd.Timestamp(times.max())
        step = pd.Timedelta(hours=interval)
        expected_last = last + ((cutoff - last) // step) * step
        # A current-rate observation at the tail is no proof of the intervening
        # history. Only poll recent slots, never an entire legacy cadence.
        if _missing_recent_settlements(
            times, cutoff=cutoff, expected_last=expected_last, step=step,
        ):
            lagging.append(coin_id)
    return sorted(set(lagging))


def _wait_for_live_funding_settlement(
    client: BitgetClient,
    symbol_map: pd.DataFrame,
    output_dir: Path,
    *,
    cutoff: pd.Timestamp,
    max_wait_seconds: float,
    poll_seconds: float,
    max_workers: int = DEFAULT_MAX_WORKERS,
    sleep_fn: Callable[[float], None] = time_module.sleep,
    clock_fn: Callable[[], float] = time_module.monotonic,
) -> list[str]:
    """Poll only lagging contracts until the expected funding settlement is published."""

    if max_wait_seconds <= 0.0:
        raise ValueError("max_wait_seconds must be positive")
    if poll_seconds <= 0.0:
        raise ValueError("poll_seconds must be positive")
    deadline = clock_fn() + float(max_wait_seconds)
    while True:
        # Waiting for a new settlement cannot reconstruct an older, expired
        # window. The next normal refresh retries it. Readiness and the target
        # audit independently reject these contracts if they are required.
        entries = _load_funding_manifest(output_dir / "funding_manifest.json")
        unrecoverable = {
            (asset, entry.get("symbol")) for asset, entry in entries.items()
            if isinstance(entry, dict) and entry.get("refresh_error_kind") == "history_recovery"
        }
        excluded = {
            str(row.coin_id) for row in symbol_map.itertuples()
            if (str(row.coin_id), row.bitget_symbol) in unrecoverable
        }
        lagging = [asset for asset in _funding_settlement_gaps(symbol_map, output_dir, cutoff=cutoff)
                   if asset not in excluded]
        if not lagging:
            return []
        remaining = deadline - clock_fn()
        if remaining <= 0.0:
            return lagging
        wait_seconds = min(float(poll_seconds), remaining)
        LOGGER.warning(
            "waiting %.0fs for Bitget live funding through %s on %s asset(s)",
            wait_seconds,
            cutoff,
            len(lagging),
        )
        sleep_fn(wait_seconds)
        subset = symbol_map.loc[
            symbol_map["coin_id"].astype(str).isin(set(lagging))
        ].copy()
        _download_funding(
            client,
            subset,
            output_dir,
            force=True,
            max_workers=max_workers,
        )


def _wait_for_live_mark_tail(
    client: BitgetClient,
    symbol_map: pd.DataFrame,
    output_dir: Path,
    *,
    required_last: pd.Timestamp,
    max_wait_seconds: float,
    poll_seconds: float,
    max_workers: int = DEFAULT_MAX_WORKERS,
    transient_failed_symbols: set[str] | None = None,
    sleep_fn: Callable[[float], None] = time_module.sleep,
    clock_fn: Callable[[], float] = time_module.monotonic,
) -> list[str]:
    """Wait for the live exchange to publish its last completed hourly mark bar."""

    if max_wait_seconds <= 0.0:
        raise ValueError("max_wait_seconds must be positive")
    if poll_seconds <= 0.0:
        raise ValueError("poll_seconds must be positive")
    required = pd.Timestamp(required_last)
    deadline = clock_fn() + float(max_wait_seconds)
    while True:
        retryable, blocked = _mark_tail_gaps(
            symbol_map,
            output_dir,
            required_last=required,
            transient_failed_symbols=transient_failed_symbols,
        )
        if not retryable and not blocked:
            return []
        if blocked:
            return sorted(set(retryable) | set(blocked))
        remaining = deadline - clock_fn()
        if remaining <= 0.0:
            return retryable
        wait_seconds = min(float(poll_seconds), remaining)
        LOGGER.warning(
            "waiting %.0fs for Bitget live mark %s on %s symbol(s)",
            wait_seconds,
            required,
            len(retryable),
        )
        sleep_fn(wait_seconds)
        _refresh_mark_tails(
            client,
            retryable,
            output_dir,
            required_last=required,
            max_workers=max_workers,
        )


def _update_mark_tail_coverage(
    output_dir: Path,
    selected: pd.DataFrame,
    *,
    required_last: pd.Timestamp,
) -> None:
    """Refresh coverage metadata after a mark-only tail fetch."""

    coverage_path = output_dir / "coverage.json"
    try:
        raw_rows = json.loads(coverage_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raw_rows = []
    rows = [dict(row) for row in raw_rows if isinstance(row, dict)] if isinstance(raw_rows, list) else []
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        symbol = str(row.get("bitget_symbol") or "").strip().upper()
        candle_type = str(row.get("candle_type") or "").strip().lower()
        if symbol and candle_type:
            by_key[(symbol, candle_type)] = row

    normal = selected.loc[
        selected["contract_status"].astype(str).str.lower().eq("normal")
    ]
    for record in normal.to_dict("records"):
        coin_id = str(record.get("coin_id") or "").strip()
        symbol = str(record.get("bitget_symbol") or "").strip().upper()
        if not symbol:
            continue
        path = output_dir / "candles" / f"{symbol}_mark.csv"
        try:
            frame = pd.read_csv(path)
        except (OSError, ValueError, pd.errors.ParserError, pd.errors.EmptyDataError):
            continue
        row = by_key.get((symbol, "mark"), {})
        row.update(
            {
                "coin_id": coin_id,
                "bitget_symbol": symbol,
                "candle_type": "mark",
                "rows": int(len(frame)),
                "first": frame["open_time"].min() if not frame.empty else pd.NaT,
                "last": frame["open_time"].max() if not frame.empty else pd.NaT,
                "max_gap_hours": _max_gap_hours(frame),
                "tail_required_through": str(required_last),
            }
        )
        by_key[(symbol, "mark")] = row

    merged = [by_key[key] for key in sorted(by_key)]
    _write_csv_atomic(pd.DataFrame(merged), output_dir / "coverage.csv")
    atomic_write_text(
        coverage_path,
        json.dumps(merged, indent=2, sort_keys=True, default=str),
    )


def _max_gap_hours(frame: pd.DataFrame) -> float:
    if len(frame) < 2:
        return 0.0
    times = pd.to_datetime(frame["open_time"], utc=True).sort_values()
    gaps = times.diff().dropna().dt.total_seconds() / 3600.0
    return float(gaps.max()) if not gaps.empty else 0.0


def _max_gap_hours_within_windows(
    frame: pd.DataFrame,
    windows: list[tuple[pd.Timestamp, pd.Timestamp]],
) -> float:
    if frame.empty:
        return 0.0
    max_gap = 0.0
    times = pd.to_datetime(frame["open_time"], utc=True)
    for start, end in windows:
        subset = frame.loc[(times >= start) & (times < end)]
        max_gap = max(max_gap, _max_gap_hours(subset))
    return max_gap


def _coverage_row(
    coin_id: str,
    symbol: str,
    candle_type: str,
    frame: pd.DataFrame,
    window_state: dict[str, Any],
    windows: list[tuple[pd.Timestamp, pd.Timestamp]],
) -> dict[str, Any]:
    complete = sum(1 for value in window_state.values() if value.get("status") == "complete")
    missing = sum(1 for value in window_state.values() if value.get("status") == "missing")
    partial = sum(1 for value in window_state.values() if value.get("status") == "partial")
    return {
        "coin_id": coin_id,
        "bitget_symbol": symbol,
        "candle_type": candle_type,
        "rows": int(len(frame)),
        "first": frame["open_time"].min() if not frame.empty else pd.NaT,
        "last": frame["open_time"].max() if not frame.empty else pd.NaT,
        "complete_windows": complete,
        "missing_windows": missing,
        "partial_windows": partial,
        "window_coverage": (
            complete / (complete + missing + partial)
            if complete + missing + partial
            else 0.0
        ),
        "max_gap_hours": _max_gap_hours_within_windows(frame, windows),
    }


def _file_sha256(path: Path) -> str | None:
    if not path.is_file():
        return None
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _load_funding_manifest(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"cached funding manifest {path} is unreadable: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"cached funding manifest {path} must be a JSON object")
    return payload


@dataclass(frozen=True)
class _FundingHistory:
    first: pd.Timestamp
    last: pd.Timestamp
    rows: int
    sha256: str | None

    def covered_by(self, frame: pd.DataFrame, *, file_hash: str | None = None) -> bool:
        """Newer settlements must never compensate for loss of old history."""

        if len(frame) < self.rows:
            return False
        previous = frame.loc[frame["funding_time"].between(self.first, self.last)]
        times = previous["funding_time"]
        if len(previous) < self.rows or times.min() != self.first or times.max() != self.last:
            return False
        if self.sha256 is None or self.sha256 == file_hash:
            return True
        # A process can stop after writing an extended CSV, before replacing
        # the evidence. Verify only the original window in that case.
        body = previous.sort_values("funding_time").to_csv(index=False)
        return hashlib.sha256(body.encode("utf-8")).hexdigest() == self.sha256

    def require(self, frame: pd.DataFrame, coin_id: str) -> None:
        if not self.covered_by(frame):
            raise ValueError(
                f"{coin_id} funding history could not be restored: expected at least "
                f"{self.rows} settlements from {self.first} through {self.last} "
                "including both endpoints and the original hash when available. "
                "Preserving previous funding evidence."
            )


def _archive_rebranded_funding(path: Path, entry: dict[str, Any], publication: object) -> None:
    """Retain the former contract's bytes and commitments independently of its successor."""
    previous = str(entry["symbol"]).strip().upper()
    if not previous or Path(previous).name != previous or previous in {".", ".."}:
        raise ValueError(f"invalid archived funding symbol {previous!r}")
    directory = ensure_dir(path.parent / "archive")
    base = f"{path.stem}_{previous}"
    stem = base
    number = 0
    while (directory / f"{stem}.csv").exists() or (directory / f"{stem}.json").exists():
        number += 1
        stem = f"{base}_{number}"
    atomic_write_text(
        directory / f"{stem}.json",
        json.dumps({"manifest": entry, "publication": publication}, indent=2, sort_keys=True),
    )
    if path.exists():
        path.replace(directory / f"{stem}.csv")


def _funding_recovery_error(prior: dict[str, Any], error: ValueError) -> dict[str, Any]:
    """Keep the last commitment intact when this asset cannot be restored."""

    return {**prior, "refresh_error": str(error), "refresh_error_kind": "history_recovery"}


def _previous_funding_history(
    entry: object, publication: object, *, coin_id: str, symbol: str,
) -> _FundingHistory | None:
    if isinstance(entry, dict) and str(entry.get("symbol") or symbol).strip().upper() != symbol.strip().upper():
        return None  # Different contract. Its evidence belongs only in the archive.
    # First downloads, unavailable instruments and legacy last-only entries
    # have no complete historical window to enforce.
    if not isinstance(entry, dict) or not {"first", "last", "rows"}.issubset(entry):
        return None
    rows = entry["rows"]
    first = pd.to_datetime(entry["first"], utc=True, errors="coerce")
    last = pd.to_datetime(entry["last"], utc=True, errors="coerce")
    if rows == 0 and pd.isna(first) and pd.isna(last):
        return None
    if (
        isinstance(rows, bool) or not isinstance(rows, int) or rows <= 0
        or not isinstance(first, pd.Timestamp) or not isinstance(last, pd.Timestamp)
        or first > last
    ):
        raise ValueError(f"{coin_id} has an invalid funding history manifest for {symbol}")
    # The previous publication can lag the manifest after an interrupted run.
    # A digest only identifies this exact history when the boundaries agree.
    sha256 = None
    if (
        isinstance(publication, dict)
        and str(publication.get("symbol") or "").strip().upper() == symbol.strip().upper()
        and pd.to_datetime(publication.get("funding_last"), utc=True, errors="coerce") == last
    ):
        sha256 = str(publication.get("funding_sha256") or "") or None
    return _FundingHistory(first, last, rows, sha256)


def _load_funding_publication(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    assets = payload.get("assets")
    return dict(assets) if isinstance(assets, dict) else {}


def _funding_publication_covers_cache(
    entry: object,
    *,
    symbol: str,
    funding_last: pd.Timestamp,
    funding_rate: float,
    contract_interval_hours: float,
    now: pd.Timestamp,
) -> bool:
    """Return whether persisted publication evidence can satisfy the audit.

    A funding row and its publication proof are written separately.  A process
    interruption, or a current-fund-rate outage after history succeeded, can
    therefore leave a fresh CSV whose evidence lacks the venue interval.  Such
    a cache must be queried again instead of being skipped until the next
    settlement.
    """

    if not isinstance(entry, dict):
        return False
    if not funding_tail_was_observed(entry, symbol=symbol, funding_last=funding_last):
        return False
    try:
        evidence_last = pd.Timestamp(entry.get("funding_last"))
        evidence_rate = float(str(entry.get("funding_rate")))
        verified_at = pd.Timestamp(entry.get("verified_at"))
        publication_lag = float(str(entry.get("publication_lag_seconds")))
        api_interval = float(str(entry.get("api_interval_hours")))
    except (TypeError, ValueError):
        return False
    if pd.isna(evidence_last) or pd.isna(verified_at):
        return False
    if verified_at.tzinfo is None:
        verified_at = verified_at.tz_localize("UTC")
    evidence_last = (
        evidence_last.tz_localize("UTC")
        if evidence_last.tzinfo is None
        else evidence_last.tz_convert("UTC")
    )
    expected_last = (
        funding_last.tz_localize("UTC")
        if funding_last.tzinfo is None
        else funding_last.tz_convert("UTC")
    )
    if evidence_last != expected_last:
        return False
    if not math.isclose(evidence_rate, funding_rate, rel_tol=1e-12, abs_tol=1e-12):
        return False
    actual_lag = (verified_at - evidence_last).total_seconds()
    moment = (
        now.tz_localize("UTC") if now.tzinfo is None else now.tz_convert("UTC")
    )
    if (
        not math.isfinite(publication_lag)
        or actual_lag < 0.0
        or abs(actual_lag - publication_lag) > 1.0
        or verified_at > moment + pd.Timedelta(minutes=5)
    ):
        return False
    if (
        not math.isfinite(api_interval)
        or not math.isfinite(contract_interval_hours)
        or not math.isclose(api_interval, contract_interval_hours, abs_tol=1e-9)
        or entry.get("interval_matches_contract") is not True
    ):
        return False
    try:
        current_settlement = pd.Timestamp(entry.get("current_settlement_time"))
        current_rate = float(str(entry.get("current_funding_rate")))
    except (TypeError, ValueError):
        current_settlement = pd.NaT
        current_rate = float("nan")
    if not pd.isna(current_settlement):
        current_settlement = (
            current_settlement.tz_localize("UTC")
            if current_settlement.tzinfo is None
            else current_settlement.tz_convert("UTC")
        )
        if (
            current_settlement == evidence_last
            and np.isfinite(current_rate)
            and not math.isclose(
                current_rate,
                funding_rate,
                rel_tol=1e-12,
                abs_tol=1e-12,
            )
        ):
            return False
    return str(entry.get("rate_relation") or "").strip().lower() != "conflict"


def _timestamp_ms(value: object) -> pd.Timestamp | None:
    if value is None:
        return None
    try:
        milliseconds = int(float(str(value)))
    except (TypeError, ValueError, OverflowError):
        return None
    if milliseconds <= 0:
        return None
    return pd.Timestamp(milliseconds, unit="ms", tz="UTC")


def _current_funding_observation(
    row: dict[str, Any],
) -> tuple[pd.Timestamp | None, float | None, float | None]:
    """Derive the last settled timestamp/rate from Bitget current-fund-rate.

    ``nextUpdate`` is the next settlement instant and ``fundingRateInterval``
    is the exchange's declared cadence.  Therefore the most recently settled
    funding timestamp is exactly ``nextUpdate - interval``.  This endpoint is
    independent of the paginated history endpoint and has remained available
    when history publication lagged during the live incident.
    """

    next_update = _timestamp_ms(row.get("nextUpdate"))
    raw_interval = row.get("fundingRateInterval")
    raw_rate = row.get("lastFundingRate")
    if raw_interval is None or raw_rate is None:
        return None, None, None
    try:
        interval = float(raw_interval)
        rate = float(raw_rate)
    except (TypeError, ValueError):
        return None, None, None
    if (
        next_update is None
        or not math.isfinite(interval)
        or interval <= 0.0
        or not math.isfinite(rate)
    ):
        return None, None, None
    settlement = next_update - pd.Timedelta(hours=interval)
    return settlement, rate, interval


def _normalise_funding_frame(
    frame: pd.DataFrame,
    *,
    symbol: str,
    label: str,
) -> pd.DataFrame:
    """Validate one cached/API funding frame and reject conflicting repeats."""

    required = {"symbol", "funding_time", "funding_rate"}
    missing = required.difference(frame.columns)
    if missing:
        raise ValueError(f"{label} funding is missing columns {sorted(missing)}")
    normalised = frame.copy()
    expected_symbol = str(symbol).strip().upper()
    observed_symbols = set(normalised["symbol"].fillna("").astype(str).str.strip().str.upper())
    if not expected_symbol or observed_symbols != {expected_symbol}:
        raise ValueError(
            f"{label} funding symbol mismatch: "
            f"file={sorted(observed_symbols)} expected={expected_symbol or '<missing>'}"
        )
    normalised["symbol"] = expected_symbol
    normalised["funding_time"] = pd.to_datetime(
        normalised["funding_time"], utc=True, format="mixed", errors="coerce"
    )
    normalised["funding_rate"] = pd.to_numeric(
        normalised["funding_rate"], errors="coerce"
    )
    if normalised["funding_time"].isna().any() or not np.isfinite(
        normalised["funding_rate"].to_numpy(dtype=float)
    ).all():
        raise ValueError(f"{label} funding contains a missing or non-finite value")
    if normalised["funding_rate"].abs().max() > 0.10:
        raise ValueError(f"{label} funding exceeds 10% per settlement")
    return deduplicate_by_keys_or_raise(
        normalised.loc[:, ["symbol", "funding_time", "funding_rate"]],
        keys=["funding_time"],
        values=["symbol", "funding_rate"],
        label=f"{label} funding",
    )


def _fetch_funding_remote_pair(
    worker_client: Any,
    *,
    coin_id: str,
    symbol: str,
    stop_before_timestamp: pd.Timestamp | None,
) -> dict[str, Any]:
    history_request_time_ms: int | None = None
    history_frame = pd.DataFrame(columns=["symbol", "funding_time", "funding_rate"])
    history_error: str | None = None
    try:
        history_frame = _call_fetch_funding_history(
            worker_client,
            symbol,
            stop_before_timestamp=stop_before_timestamp,
        )
        raw_history_time = history_frame.attrs.get("request_time_ms")
        if raw_history_time is None:
            raw_history_time = getattr(worker_client, "last_request_time_ms", None)
        if raw_history_time is not None:
            history_request_time_ms = int(raw_history_time)
    except Exception as exc:  # noqa: BLE001 - one bad contract must not abort the audit
        history_error = str(exc)
        LOGGER.warning("funding history %s (%s) failed: %s", coin_id, symbol, exc)

    current_row: dict[str, Any] = {}
    current_request_time_ms: int | None = None
    current_error: str | None = None
    current_settlement: pd.Timestamp | None = None
    current_rate: float | None = None
    api_interval_hours: float | None = None
    current_funding_fn = getattr(worker_client, "fetch_current_funding", None)
    if callable(current_funding_fn):
        try:
            raw_current = current_funding_fn(symbol)
            if isinstance(raw_current, dict):
                current_row = dict(raw_current)
            if str(current_row.get("symbol") or "").strip().upper() != symbol.strip().upper():
                raise ValueError(f"current funding symbol does not match {symbol}")
            raw_current_time = getattr(worker_client, "last_request_time_ms", None)
            if raw_current_time is not None:
                current_request_time_ms = int(raw_current_time)
            current_settlement, current_rate, api_interval_hours = (
                _current_funding_observation(current_row)
            )
        except Exception as exc:  # noqa: BLE001 - history remains usable
            current_error = str(exc)
            LOGGER.warning("current funding %s (%s) failed: %s", coin_id, symbol, exc)
    else:
        current_error = "fetch_current_funding is unavailable"

    return {
        "history_frame": history_frame,
        "history_request_time_ms": history_request_time_ms,
        "history_error": history_error,
        "current_request_time_ms": current_request_time_ms,
        "current_error": current_error,
        "current_settlement": current_settlement,
        "current_rate": current_rate,
        "api_interval_hours": api_interval_hours,
    }


def _download_funding(
    client: BitgetClient,
    symbol_map: pd.DataFrame,
    output_dir: Path,
    *,
    force: bool,
    now: pd.Timestamp | None = None,
    max_workers: int = DEFAULT_MAX_WORKERS,
) -> dict[str, Any]:
    """Refresh stale funding caches while retaining older local history.

    The Bitget funding history endpoint returns a rolling window and can lag a
    settlement.  Every refresh therefore also reads the independent
    ``current-fund-rate`` endpoint: its ``lastFundingRate`` plus
    ``nextUpdate - fundingRateInterval`` identifies the latest settled row.
    The observation time and source are retained in ``funding_publication.json``
    so the data audit can prove that a required settlement was actually visible
    to this process, rather than inferring publication from wall-clock time.
    """

    current = pd.Timestamp.now(tz="UTC") if now is None else pd.Timestamp(now)
    if current.tzinfo is None:
        current = current.tz_localize("UTC")
    else:
        current = current.tz_convert("UTC")
    funding_dir = ensure_dir(output_dir / "funding")
    manifest_path = output_dir / "funding_manifest.json"
    persisted = _load_funding_manifest(manifest_path)
    publication_path = output_dir / "funding_publication.json"
    previous_publication = _load_funding_publication(publication_path)
    publication_entries: dict[str, Any] = {}
    manifest: dict[str, Any] = {}
    stale_items: list[dict[str, Any]] = []
    pending_writes: dict[str, tuple[Path, pd.DataFrame]] = {}

    for record in symbol_map.to_dict("records"):
        if not record.get("bitget_symbol") or is_rwa_contract(record):
            continue
        coin_id = str(record["coin_id"])
        symbol = str(record["bitget_symbol"]).strip().upper()
        path = funding_dir / f"{coin_id}.csv"
        prior = persisted.get(coin_id)
        if isinstance(prior, dict) and str(prior.get("symbol") or symbol).strip().upper() != symbol:
            _archive_rebranded_funding(path, prior, previous_publication.pop(coin_id, None))
            # Commit the identity change before a new CSV can exist. A crash
            # between CSV and manifest publication must never relabel the new
            # contract's first settlements as the old contract on the next run.
            persisted[coin_id] = {"symbol": symbol, "available": False, "refresh_error": "rebrand pending"}
            atomic_write_text(manifest_path, json.dumps(persisted, indent=2, sort_keys=True))
            prior = None
        cached_hash = _file_sha256(path)
        previous_entry = previous_publication.get(coin_id)
        if isinstance(previous_entry, dict) and str(previous_entry.get("symbol") or "").strip().upper() != symbol:
            # After a crash the pending manifest may still be paired with the
            # old publication. Never republish that evidence for the successor.
            previous_publication.pop(coin_id)
            previous_entry = None
        previous_history = _previous_funding_history(
            prior, previous_entry, coin_id=coin_id, symbol=symbol,
        )
        try:
            cached = _read_existing_cache(path, "funding") if path.exists() else pd.DataFrame()
            if not cached.empty:
                cached = _normalise_funding_frame(cached, symbol=symbol, label=f"cached {coin_id}")
        except ValueError as exc:
            if previous_history is None:
                raise
            if not previous_history.sha256:
                manifest[coin_id] = _funding_recovery_error(persisted[coin_id], exc)
                continue
            # Use only venue rows if the local CSV cannot be parsed. The
            # candidate still has to reproduce the previous file's SHA-256.
            LOGGER.warning("%s. Attempting verified recovery for %s", exc, coin_id)
            cached = pd.DataFrame()
        recovery = (
            previous_history
            if previous_history is not None and not previous_history.covered_by(cached, file_hash=cached_hash)
            else None
        )
        interval_raw = pd.to_numeric(record.get("fund_interval"), errors="coerce")
        interval_hours = float(interval_raw) if pd.notna(interval_raw) else 0.0
        last_cached = cached["funding_time"].max() if not cached.empty else pd.NaT
        preserved_entry = (
            previous_entry
            if isinstance(previous_entry, dict)
            and cached_hash is not None
            and previous_entry.get("funding_sha256") == cached_hash
            and str(previous_entry.get("funding_last") or "")
            == (str(last_cached) if not pd.isna(last_cached) else "")
            else None
        )
        if not pd.isna(last_cached) and interval_hours > 0.0:
            next_expected = pd.Timestamp(last_cached) + pd.Timedelta(
                hours=interval_hours
            )
            settlement_due = current >= next_expected
        elif not pd.isna(last_cached):
            next_expected = pd.Timestamp(last_cached) + pd.Timedelta(
                hours=DEFAULT_FUNDING_REFRESH_HOURS
            )
            settlement_due = current >= next_expected
        else:
            next_expected = pd.NaT
            settlement_due = True
        cached_is_fresh = not pd.isna(last_cached) and not settlement_due
        publication_covers_cache = bool(
            cached_is_fresh
            and preserved_entry is not None
            and _funding_publication_covers_cache(
                preserved_entry,
                symbol=symbol,
                funding_last=pd.Timestamp(last_cached),
                funding_rate=float(
                    cached.sort_values("funding_time")["funding_rate"].iloc[-1]
                ),
                contract_interval_hours=interval_hours,
                now=current,
            )
        )
        if (not force and recovery is None and cached_is_fresh and publication_covers_cache
                and not (persisted.get(coin_id) or {}).get("refresh_error")):
            if not cached.empty:
                manifest[coin_id] = {
                    "symbol": symbol,
                    "rows": int(len(cached)),
                    "first": str(cached["funding_time"].min()),
                    "last": str(cached["funding_time"].max()),
                    "cached": True,
                }
                if preserved_entry is not None:
                    publication_entries[coin_id] = preserved_entry
                continue
        stop_before = None
        if not force:
            if recovery is not None:
                stop_before = recovery.first
            elif not pd.isna(last_cached):
                stop_before = pd.Timestamp(last_cached)
        stale_items.append(
            {
                "coin_id": coin_id,
                "symbol": symbol,
                "path": path,
                "cached": cached,
                "interval_hours": interval_hours,
                "preserved_entry": preserved_entry,
                "recovery": recovery,
                "stop_before": stop_before,
            }
        )

    fetched_by_coin: dict[str, dict[str, Any]] = {}
    if len(stale_items) > 1 and _supports_parallel_client(client, max_workers):
        get_worker_client, finalize_workers = _make_worker_client_getter(client)

        def _run_item(item: dict[str, Any]) -> tuple[str, dict[str, Any]]:
            return (
                str(item["coin_id"]),
                _fetch_funding_remote_pair(
                    get_worker_client(),
                    coin_id=str(item["coin_id"]),
                    symbol=str(item["symbol"]),
                    stop_before_timestamp=item["stop_before"],
                ),
            )

        try:
            with ThreadPoolExecutor(
                max_workers=min(int(max_workers), len(stale_items))
            ) as pool:
                for cid, res in pool.map(_run_item, stale_items):
                    fetched_by_coin[cid] = res
        finally:
            finalize_workers()
    else:
        for item in stale_items:
            cid = str(item["coin_id"])
            fetched_by_coin[cid] = _fetch_funding_remote_pair(
                client,
                coin_id=cid,
                symbol=str(item["symbol"]),
                stop_before_timestamp=item["stop_before"],
            )

    for item in stale_items:
        coin_id = str(item["coin_id"])
        symbol = str(item["symbol"])
        path = item["path"]
        cached = item["cached"]
        interval_hours = float(item["interval_hours"])
        preserved_entry = item["preserved_entry"]
        recovery = item["recovery"]
        remote = fetched_by_coin[coin_id]

        def cached_entry(
            error: str | None = None,
            *,
            _sym: str = symbol,
            _cached: pd.DataFrame = cached,
        ) -> dict[str, Any]:
            entry: dict[str, Any] = {
                "symbol": _sym,
                "rows": int(len(_cached)),
                "first": str(_cached["funding_time"].min()),
                "last": str(_cached["funding_time"].max()),
                "cached": True,
            }
            if error is not None:
                entry["refresh_error"] = error
            return entry

        history_frame = remote["history_frame"]
        history_request_time_ms = remote["history_request_time_ms"]
        history_error = remote["history_error"]
        current_request_time_ms = remote["current_request_time_ms"]
        current_error = remote["current_error"]
        current_settlement = remote["current_settlement"]
        current_rate = remote["current_rate"]
        api_interval_hours = remote["api_interval_hours"]
        if current_settlement is not None and current_rate is not None:
            observed_at = (
                pd.Timestamp(current_request_time_ms, unit="ms", tz="UTC")
                if current_request_time_ms is not None else current
            )
            if current_settlement > observed_at or abs(current_rate) > 0.10:
                current_error = f"invalid current funding settlement {current_settlement} at {observed_at}"
                current_settlement = current_rate = api_interval_hours = None

        if not history_frame.empty and not history_error:
            try:
                history_frame = _normalise_funding_frame(
                    history_frame, symbol=symbol, label=f"history {coin_id}",
                ).sort_values("funding_time")
                observed_at = (
                    pd.Timestamp(history_request_time_ms, unit="ms", tz="UTC")
                    if history_request_time_ms is not None else current
                )
                if history_frame["funding_time"].max() > observed_at:
                    raise ValueError(f"history {coin_id} includes settlement after {observed_at}")
            except ValueError as exc:
                history_error = str(exc)
        if history_frame.empty or history_error:
            history_error = history_error or "no funding rows returned"
            history_frame = pd.DataFrame(columns=["symbol", "funding_time", "funding_rate"])
        history_last = (
            pd.Timestamp(history_frame["funding_time"].max())
            if not history_frame.empty
            else pd.NaT
        )
        retained = cached
        incoming = history_frame
        if recovery is not None and recovery.sha256 and not cached.empty and not history_frame.empty:
            # Only replace a conflicting cached row if the final candidate
            # can reproduce the exact hash committed before corruption.
            times = cached["funding_time"]
            replace = times.between(recovery.first, recovery.last) & times.isin(history_frame["funding_time"])
            retained = cached.loc[~replace]
        elif (
            recovery is None and preserved_entry is not None and not cached.empty
            and history_last > cached["funding_time"].max()
        ):
            # Paging stops after a whole page. Extend the hash-verified CSV
            # with missing settlements without revising its published rates.
            incoming = history_frame.loc[~history_frame["funding_time"].isin(cached["funding_time"])]
        frames = [part for part in (retained, incoming) if not part.empty]
        merged = (
            pd.concat(frames, ignore_index=True)
            if frames
            else pd.DataFrame(columns=["symbol", "funding_time", "funding_rate"])
        )
        try:
            merged = deduplicate_by_keys_or_raise(
                merged,
                keys=["funding_time"],
                values=["symbol", "funding_rate"],
                label=f"funding merge {coin_id}",
            )
        except ValueError as exc:
            if recovery is None:
                raise
            manifest[coin_id] = _funding_recovery_error(persisted[coin_id], exc)
            continue

        cached_tail_unobserved = (
            not cached.empty
            and (pd.isna(history_last) or history_last < cached["funding_time"].max())
            and (current_settlement is None or current_settlement < cached["funding_time"].max())
        )
        if cached_tail_unobserved or (history_frame.empty and current_settlement is None):
            if recovery is not None:
                try:
                    recovery.require(cached, coin_id)
                except ValueError as exc:
                    manifest[coin_id] = _funding_recovery_error(persisted[coin_id], exc)
                    continue
            errors = [error for error in (history_error, current_error) if error]
            if cached_tail_unobserved:
                errors.append("cached funding tail not observed by either venue endpoint")
            error = "; ".join(errors) or "no funding rows returned"
            manifest[coin_id] = (
                cached_entry(error)
                if not cached.empty
                else {"symbol": symbol, "available": False, "error": error}
            )
            if preserved_entry is not None:
                publication_entries[coin_id] = preserved_entry
            continue

        rate_relation = "unavailable"
        latest_source = (
            "history" if not history_frame.empty else "current_fund_rate"
        )
        history_rate_at_current: float | None = None
        if current_settlement is not None and current_rate is not None:
            existing = merged.loc[merged["funding_time"] == current_settlement]
            history_matches = history_frame.loc[
                history_frame["funding_time"] == current_settlement
            ]
            if not history_matches.empty:
                history_rate_at_current = float(
                    history_matches["funding_rate"].iloc[-1]
                )
            if current_settlement > history_last or history_last is pd.NaT:
                if existing.empty:
                    step = (
                        pd.Timedelta(hours=interval_hours)
                        if math.isfinite(interval_hours) and interval_hours > 0 else None
                    )
                    if not merged.empty and (
                        step is None or current_settlement - merged["funding_time"].max() > step
                        or _missing_recent_settlements(
                            merged["funding_time"], cutoff=current_settlement,
                            expected_last=current_settlement - step, step=step,
                        )
                    ):
                        error = f"funding gap before {current_settlement}, awaiting settlement history"
                        manifest[coin_id] = {
                            **(persisted.get(coin_id) or (cached_entry() if not cached.empty else
                                {"symbol": symbol, "available": False})),
                            "refresh_error": error,
                        }
                        continue
                    merged = pd.concat(
                        [
                            merged,
                            pd.DataFrame(
                                {
                                    "symbol": [symbol],
                                    "funding_time": [current_settlement],
                                    "funding_rate": [current_rate],
                                }
                            ),
                        ],
                        ignore_index=True,
                    )
                    rate_relation = "fallback"
                    latest_source = "current_fund_rate"
                else:
                    existing_rate = float(existing["funding_rate"].iloc[-1])
                    if math.isclose(
                        existing_rate,
                        current_rate,
                        rel_tol=1e-12,
                        abs_tol=1e-12,
                    ):
                        rate_relation = "match"
                    else:
                        rate_relation = "conflict"
                    latest_source = (
                        "history"
                        if not history_matches.empty
                        else "current_fund_rate"
                    )
            elif current_settlement == history_last:
                existing_rate_opt: float | None = (
                    float(existing["funding_rate"].iloc[-1])
                    if not existing.empty
                    else None
                )
                if existing_rate_opt is None:
                    merged = pd.concat(
                        [
                            merged,
                            pd.DataFrame(
                                {
                                    "symbol": [symbol],
                                    "funding_time": [current_settlement],
                                    "funding_rate": [current_rate],
                                }
                            ),
                        ],
                        ignore_index=True,
                    )
                    rate_relation = "fallback"
                    latest_source = "current_fund_rate"
                elif math.isclose(
                    existing_rate_opt,
                    current_rate,
                    rel_tol=1e-12,
                    abs_tol=1e-12,
                ):
                    rate_relation = "match"
                else:
                    rate_relation = "conflict"
                latest_source = (
                    "history" if not history_matches.empty else "current_fund_rate"
                )
            else:
                rate_relation = "history_ahead"

        merged = deduplicate_by_keys_or_raise(
            merged,
            keys=["funding_time"],
            values=["symbol", "funding_rate"],
            label=f"funding refresh {coin_id}",
        )
        merged = merged.sort_values("funding_time").reset_index(drop=True)
        if recovery is not None:
            try:
                recovery.require(merged, coin_id)
            except ValueError as exc:
                # Preserve the original boundaries and publication hash for a
                # later repair, even when the on-disk CSV is missing or corrupt.
                manifest[coin_id] = _funding_recovery_error(persisted[coin_id], exc)
                continue
        pending_writes[coin_id] = (path, merged)
        actual_last = pd.Timestamp(merged["funding_time"].max())
        actual_rate = float(merged["funding_rate"].iloc[-1])
        manifest[coin_id] = {
            "symbol": symbol,
            "rows": int(len(merged)),
            "first": str(merged["funding_time"].min()),
            "last": str(actual_last),
            "cached": False,
        }

        request_times = [
            value
            for value in (history_request_time_ms, current_request_time_ms)
            if value is not None
        ]
        verified_at = (
            pd.Timestamp(max(request_times), unit="ms", tz="UTC")
            if request_times
            else None
        )
        history_requested_at = (
            pd.Timestamp(history_request_time_ms, unit="ms", tz="UTC")
            if history_request_time_ms is not None
            else None
        )
        publication_entries[coin_id] = {
            "symbol": symbol,
            "funding_last": str(actual_last),
            "funding_rate": actual_rate,
            "history_last": None if pd.isna(history_last) else str(history_last),
            "history_request_time": (
                history_requested_at.isoformat() if history_requested_at else None
            ),
            "current_settlement_time": (
                current_settlement.isoformat() if current_settlement else None
            ),
            "current_funding_rate": current_rate,
            "current_request_time": (
                pd.Timestamp(current_request_time_ms, unit="ms", tz="UTC").isoformat()
                if current_request_time_ms is not None
                else None
            ),
            "api_interval_hours": api_interval_hours,
            "contract_interval_hours": interval_hours if interval_hours > 0.0 else None,
            "interval_matches_contract": bool(
                api_interval_hours is not None
                and interval_hours > 0.0
                and math.isclose(api_interval_hours, interval_hours, abs_tol=1e-9)
            ),
            "history_rate_at_current_settlement": history_rate_at_current,
            "rate_relation": rate_relation,
            "latest_source": latest_source,
            "verified_at": verified_at.isoformat() if verified_at else None,
            "publication_lag_seconds": (
                (verified_at - actual_last).total_seconds() if verified_at else None
            ),
            "history_lag_seconds": (
                (history_requested_at - history_last).total_seconds()
                if history_requested_at is not None and not pd.isna(history_last)
                else None
            ),
            "current_funding_error": current_error,
        }
    # Publish only candidates whose previous history was verified.
    for coin_id, (path, merged) in pending_writes.items():
        _write_csv_atomic(merged, path)
        publication_entries[coin_id]["funding_sha256"] = _file_sha256(path)
    persisted.update(manifest)
    atomic_write_text(
        manifest_path,
        json.dumps(persisted, indent=2, sort_keys=True),
    )
    publication_payload = {
        "version": 1,
        "generated_at": current.isoformat(),
        "assets": {
            **previous_publication,
            **publication_entries,
        },
    }
    _archive_funding_publication(output_dir, publication_payload)
    atomic_write_text(
        publication_path,
        json.dumps(publication_payload, indent=2, sort_keys=True),
    )
    return persisted


def _archive_contract_snapshot(
    output_dir: Path,
    contracts: list[dict[str, Any]],
    *,
    captured_at: pd.Timestamp,
    request_time_ms: int | None,
) -> dict[str, Any]:
    """Persist contract metadata change points with content identity.

    Repeated observations of unchanged metadata update ``last_seen_at`` in the
    index instead of writing a large duplicate file.  A changed payload creates
    a new immutable snapshot, which lets later research distinguish a genuine
    venue specification change from using today's contract table as history.
    """

    moment = pd.Timestamp(captured_at)
    if moment.tzinfo is None:
        moment = moment.tz_localize("UTC")
    else:
        moment = moment.tz_convert("UTC")
    canonical = json.dumps(contracts, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    snapshot_dir = ensure_dir(output_dir / "contract_snapshots")
    index_path = snapshot_dir / "index.json"
    payload: dict[str, Any] = {}
    if index_path.is_file():
        try:
            existing = json.loads(index_path.read_text(encoding="utf-8"))
            if isinstance(existing, dict):
                payload = existing
        except (OSError, json.JSONDecodeError):
            payload = {}
    snapshots = payload.get("snapshots")
    entries = list(snapshots) if isinstance(snapshots, list) else []
    request_time = (
        pd.Timestamp(request_time_ms, unit="ms", tz="UTC").isoformat()
        if request_time_ms is not None
        else None
    )
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict) or entry.get("sha256") != digest:
            continue
        updated = dict(entry)
        updated["last_seen_at"] = moment.isoformat()
        updated["last_request_time"] = request_time
        entries[index] = updated
        atomic_write_text(
            index_path,
            json.dumps(
                {"version": 1, "snapshots": entries}, indent=2, sort_keys=True
            )
            + "\n",
        )
        return updated

    filename = f"contracts_{moment.strftime('%Y%m%dT%H%M%SZ')}_{digest[:12]}.json"
    snapshot_path = snapshot_dir / filename
    snapshot_payload = {
        "captured_at": moment.isoformat(),
        "request_time": request_time,
        "contracts_sha256": digest,
        "rows": len(contracts),
        "contracts": contracts,
    }
    atomic_write_text(
        snapshot_path,
        json.dumps(snapshot_payload, indent=2, sort_keys=True) + "\n",
    )
    entry = {
        "path": str(snapshot_path.relative_to(output_dir)),
        "sha256": digest,
        "rows": len(contracts),
        "first_seen_at": moment.isoformat(),
        "last_seen_at": moment.isoformat(),
        "first_request_time": request_time,
        "last_request_time": request_time,
    }
    entries.append(entry)
    entries.sort(key=lambda item: str(item.get("first_seen_at") or ""))
    atomic_write_text(
        index_path,
        json.dumps({"version": 1, "snapshots": entries}, indent=2, sort_keys=True)
        + "\n",
    )
    return entry


def _parse_clock(value: str) -> time:
    try:
        hour, minute = value.split(":", 1)
        return time(int(hour), int(minute))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"{value!r} is not HH:MM") from exc


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--panel", type=Path, default=Path("data/processed/panel_daily.csv"))
    parser.add_argument("--output-dir", type=Path, default=Path("data/raw/bitget_derivatives"))
    parser.add_argument("--start", default="2022-01-01")
    parser.add_argument("--end", default="2026-09-21")
    parser.add_argument("--types", default=",".join(DEFAULT_TYPES))
    parser.add_argument("--symbols", default="", help="Comma-separated coin ids or Bitget symbols")
    parser.add_argument("--max-symbols", type=int, default=0)
    parser.add_argument("--sample-windows", type=int, default=0, help="0 downloads the full range")
    parser.add_argument("--max-requests", type=int, default=0, help="0 means unlimited")
    parser.add_argument("--rate-limit-seconds", type=float, default=0.05)
    parser.add_argument("--timeout-seconds", type=float, default=30.0)
    parser.add_argument("--client-retries", type=int, default=6)
    parser.add_argument("--retry-backoff-seconds", type=float, default=1.0)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--funding-only", action="store_true")
    parser.add_argument(
        "--mark-tail-only",
        action="store_true",
        help="refresh only the required live mark tail; do not fetch candle windows",
    )
    parser.add_argument(
        "--required-mark-time",
        default=None,
        help="explicit ISO-8601 mark bar required by a finalize run",
    )
    parser.add_argument("--skip-funding", action="store_true")
    parser.add_argument(
        "--wait-for-live-mark-seconds",
        type=float,
        default=0.0,
        help="bounded wait for the last completed live mark bar",
    )
    parser.add_argument(
        "--wait-for-live-mark-poll-seconds",
        type=float,
        default=30.0,
        help="poll interval used by --wait-for-live-mark-seconds",
    )
    parser.add_argument(
        "--wait-for-live-funding-seconds",
        type=float,
        default=0.0,
        help=(
            "bounded seconds to poll Bitget funding for contracts missing the "
            "settlement required at --execution-utc before failing"
        ),
    )
    parser.add_argument(
        "--max-workers",
        type=int,
        default=DEFAULT_MAX_WORKERS,
        help="bounded worker threads for public Bitget funding and candle GETs",
    )
    parser.add_argument(
        "--execution-utc",
        type=_parse_clock,
        default=time(1, 5),
        help="live fill clock used to derive the required completed mark bar",
    )
    args = parser.parse_args()
    configure_logging("INFO")

    start = pd.Timestamp(args.start, tz="UTC")
    end = pd.Timestamp(args.end, tz="UTC")
    if end <= start:
        raise SystemExit("--end must be after --start")
    if args.timeout_seconds <= 0:
        raise SystemExit("--timeout-seconds must be positive")
    if args.client_retries < 1:
        raise SystemExit("--client-retries must be at least 1")
    if args.retry_backoff_seconds < 0:
        raise SystemExit("--retry-backoff-seconds must be non-negative")
    if args.max_workers < 1:
        raise SystemExit("--max-workers must be at least 1")
    if args.wait_for_live_mark_seconds < 0:
        raise SystemExit("--wait-for-live-mark-seconds must be non-negative")
    if args.wait_for_live_funding_seconds < 0:
        raise SystemExit("--wait-for-live-funding-seconds must be non-negative")
    if args.wait_for_live_mark_poll_seconds <= 0:
        raise SystemExit("--wait-for-live-mark-poll-seconds must be positive")
    if args.mark_tail_only and args.funding_only:
        raise SystemExit("--mark-tail-only and --funding-only are mutually exclusive")
    if args.mark_tail_only and args.wait_for_live_mark_seconds <= 0.0:
        raise SystemExit("--mark-tail-only requires a positive --wait-for-live-mark-seconds")
    types = [item.strip() for item in args.types.split(",") if item.strip()]
    output_dir = ensure_dir(args.output_dir)
    candle_dir = ensure_dir(output_dir / "candles")
    state_path = output_dir / "state.json"
    state = _load_state(state_path)

    client = BitgetClient(
        timeout_seconds=args.timeout_seconds,
        max_retries=args.client_retries,
        retry_backoff_seconds=args.retry_backoff_seconds,
        rate_limit_seconds=args.rate_limit_seconds,
    )
    if args.mark_tail_only:
        symbol_map_path = output_dir / "symbol_map.csv"
        try:
            symbol_map = pd.read_csv(symbol_map_path)
        except (OSError, ValueError, pd.errors.ParserError, pd.errors.EmptyDataError) as exc:
            raise SystemExit(f"mark-tail-only requires a readable {symbol_map_path}: {exc}") from exc
        required_columns = {"coin_id", "bitget_symbol", "contract_status"}
        missing_columns = required_columns.difference(symbol_map.columns)
        if missing_columns:
            raise SystemExit(
                f"mark-tail-only symbol map is missing columns {sorted(missing_columns)}"
            )
        inventory = cached_contracts(output_dir / "contracts.json")
        symbol_map = symbol_map.loc[[
            not is_rwa_contract(row) and not is_rwa_contract(
                inventory.get(str(row["bitget_symbol"]).strip().upper(), {})
            ) for row in symbol_map.to_dict("records")
        ]]
        selected = symbol_map.loc[
            symbol_map["bitget_symbol"].fillna("").astype(str).str.strip().ne("")
            & symbol_map["contract_status"].astype(str).str.lower().eq("normal")
        ].copy()
        if args.symbols:
            wanted = {item.strip().lower() for item in args.symbols.split(",") if item.strip()}
            selected = selected[
                selected["coin_id"].astype(str).str.lower().isin(wanted)
                | selected["bitget_symbol"].astype(str).str.lower().isin(wanted)
            ]
        if args.max_symbols > 0:
            selected = selected.head(args.max_symbols)
        if selected.empty:
            raise SystemExit("mark-tail-only has no cached normal Bitget contracts selected")
        if args.required_mark_time:
            required_last = pd.Timestamp(args.required_mark_time, tz="UTC")
        else:
            required_last = required_last_mark_time(
                pd.Timestamp.now(tz="UTC").to_pydatetime(),
                execution_utc=args.execution_utc,
            )
        LOGGER.info("final execution mark requirement: %s", required_last)
        stale_marks = _wait_for_live_mark_tail(
            client,
            selected,
            output_dir,
            required_last=required_last,
            max_wait_seconds=float(args.wait_for_live_mark_seconds),
            poll_seconds=float(args.wait_for_live_mark_poll_seconds),
            max_workers=int(args.max_workers),
        )
        if stale_marks:
            raise SystemExit(
                "Bitget live mark feed is still missing the required completed bar "
                f"{required_last} for {len(stale_marks)} symbol(s): "
                + ", ".join(stale_marks[:10])
            )
        _update_mark_tail_coverage(
            output_dir,
            selected,
            required_last=required_last,
        )
        print(f"wrote {output_dir} (mark tail through {required_last})")
        return

    panel = _read_panel(args.panel)
    contracts = client.fetch_contracts()
    symbols = [str(item.get("symbol") or "").strip().upper() for item in contracts]
    if not symbols or not all(symbols) or len(set(symbols)) != len(symbols):
        raise SystemExit("Bitget returned empty, missing or duplicate contract symbols")
    symbol_map = build_symbol_map(panel, contracts)
    if not symbol_map["bitget_symbol"].ne("").any():
        raise SystemExit("no Bitget contracts matched the panel")
    _write_csv_atomic(symbol_map, output_dir / "symbol_map.csv")
    atomic_write_text(
        output_dir / "contracts.json", json.dumps(contracts, indent=2, sort_keys=True)
    )
    _archive_contract_snapshot(
        output_dir,
        contracts,
        captured_at=pd.Timestamp.now(tz="UTC"),
        request_time_ms=getattr(client, "last_request_time_ms", None),
    )
    LOGGER.info("Bitget contracts: %s; mapped coins: %s", len(contracts), int(symbol_map["bitget_symbol"].ne("").sum()))

    selected = symbol_map[symbol_map["bitget_symbol"].ne("")].copy()
    if args.symbols:
        wanted = {item.strip().lower() for item in args.symbols.split(",") if item.strip()}
        selected = selected[
            selected["coin_id"].str.lower().isin(wanted)
            | selected["bitget_symbol"].str.lower().isin(wanted)
        ]
    if args.max_symbols > 0:
        selected = selected.head(args.max_symbols)
    if selected.empty:
        raise SystemExit("no Bitget contracts selected")

    if not args.skip_funding:
        _download_funding(
            client,
            selected,
            output_dir,
            force=args.force,
            max_workers=int(args.max_workers),
        )
        if args.wait_for_live_funding_seconds > 0.0:
            funding_cutoff = _required_funding_cutoff(
                pd.Timestamp.now(tz="UTC"),
                execution_utc=args.execution_utc,
            )
            LOGGER.info("live funding settlement cutoff: %s", funding_cutoff)
            stale_funding = _wait_for_live_funding_settlement(
                client,
                selected,
                output_dir,
                cutoff=funding_cutoff,
                max_wait_seconds=float(args.wait_for_live_funding_seconds),
                poll_seconds=float(args.wait_for_live_mark_poll_seconds),
                max_workers=int(args.max_workers),
            )
            if stale_funding:
                raise SystemExit(
                    "Bitget live funding feed is still missing the required settlement through "
                    f"{funding_cutoff} for {len(stale_funding)} asset(s): "
                    + ", ".join(stale_funding[:10])
                )
    if args.funding_only:
        print(f"wrote {output_dir} (funding only)")
        return

    windows = (
        _sample_windows(start, end, args.sample_windows)
        if args.sample_windows > 0
        else _iter_windows(start, end)
    )
    now = pd.Timestamp.now(tz="UTC")
    LOGGER.info("candle windows: %s x %s symbols x %s types", len(windows), len(selected), len(types))

    coverage_rows: list[dict[str, Any]] = []
    state_dirty = False
    dirty_updates = 0
    series_items: list[dict[str, Any]] = []
    fetch_jobs: list[tuple[str, str, pd.Timestamp, pd.Timestamp, str]] = []
    transient_failed_mark_symbols: set[str] = set()

    try:
        for record in selected.to_dict("records"):
            coin_id = str(record["coin_id"])
            symbol = str(record["bitget_symbol"])
            for candle_type in types:
                state_key = f"{symbol}_{candle_type}"
                window_state: dict[str, Any] = state.setdefault(state_key, {})
                path = candle_dir / f"{symbol}_{candle_type}.csv"
                # --force re-fetches requested windows. Preserve all prior
                # history, including windows outside the current request.
                if path.exists():
                    existing = _read_existing_cache(path, "candles")
                else:
                    existing = pd.DataFrame(columns=CANDLE_COLUMNS)

                existing_times = (
                    pd.to_datetime(existing["open_time"], utc=True, format="mixed")
                    if not existing.empty and "open_time" in existing.columns
                    else pd.Series(dtype="datetime64[ns, UTC]")
                )
                pending_windows: list[tuple[pd.Timestamp, pd.Timestamp]] = []
                for window_start, window_end in windows:
                    key = window_start.isoformat()
                    cached_status = window_state.get(key, {}).get("status")
                    if _window_needs_refresh(window_end, now):
                        cached_status = None
                    if not args.force and cached_status in {"complete", "missing", "partial"}:
                        cached_frame = existing.loc[
                            (existing_times >= window_start) & (existing_times < window_end)
                        ]
                        actual_status, _ = _window_status(
                            cached_frame,
                            window_start,
                            window_end,
                        )
                        if not _cached_window_needs_refetch(cached_status, actual_status):
                            if window_state[key].get("status") != actual_status:
                                window_state[key]["status"] = actual_status
                                state_dirty = True
                                dirty_updates += 1
                            continue
                    pending_windows.append((window_start, window_end))
                    fetch_jobs.append((coin_id, symbol, window_start, window_end, candle_type))

                series_items.append(
                    {
                        "coin_id": coin_id,
                        "symbol": symbol,
                        "candle_type": candle_type,
                        "window_state": window_state,
                        "path": path,
                        "existing": existing,
                        "pending_windows": pending_windows,
                    }
                )

        prefetched_windows: dict[
            tuple[str, str, str], tuple[pd.DataFrame | None, Exception | None]
        ] = {}
        use_parallel_candles = (
            args.max_requests == 0
            and len(fetch_jobs) > 1
            and _supports_parallel_client(client, int(args.max_workers))
        )
        if use_parallel_candles:
            get_worker_client, finalize_workers = _make_worker_client_getter(client)

            def _fetch_candle_job(
                job: tuple[str, str, pd.Timestamp, pd.Timestamp, str],
            ) -> tuple[tuple[str, str, str], tuple[pd.DataFrame | None, Exception | None]]:
                cid, sym, w_start, w_end, c_type = job
                job_key = (sym, c_type, w_start.isoformat())
                try:
                    frm = get_worker_client().fetch_history_candles(
                        sym, c_type, w_start, w_end
                    )
                    return job_key, (frm, None)
                except Exception as exc:  # noqa: BLE001
                    LOGGER.warning("%s %s %s failed: %s", cid, sym, c_type, exc)
                    return job_key, (None, exc)

            try:
                with ThreadPoolExecutor(
                    max_workers=min(int(args.max_workers), len(fetch_jobs))
                ) as pool:
                    for job_key, job_res in pool.map(_fetch_candle_job, fetch_jobs):
                        prefetched_windows[job_key] = job_res
            finally:
                finalize_workers()

            transient_failed_mark_symbols.update(
                _retry_transient_candle_jobs(
                    client,
                    fetch_jobs,
                    prefetched_windows,
                    max_requests=int(args.max_requests),
                )
            )

        for item in series_items:
            coin_id = str(item["coin_id"])
            symbol = str(item["symbol"])
            candle_type = str(item["candle_type"])
            window_state = item["window_state"]
            path = item["path"]
            existing = item["existing"]
            pending_windows = item["pending_windows"]
            wrote_changes = not path.exists()

            for window_start, window_end in pending_windows:
                key = window_start.isoformat()
                if args.max_requests > 0 and client.request_count >= args.max_requests:
                    LOGGER.warning("request budget reached at %s %s", symbol, candle_type)
                    break
                job_key = (symbol, candle_type, key)
                if use_parallel_candles and job_key in prefetched_windows:
                    frame_opt, err = prefetched_windows[job_key]
                    if err is not None:
                        window_state[key] = {"status": "error", "error": str(err)}
                        state_dirty = True
                        dirty_updates += 1
                        continue
                    assert frame_opt is not None
                    frame = frame_opt
                else:
                    try:
                        frame = client.fetch_history_candles(
                            symbol, candle_type, window_start, window_end
                        )
                    except Exception as exc:  # noqa: BLE001 - keep the audit moving across contracts
                        LOGGER.warning("%s %s %s failed: %s", coin_id, symbol, candle_type, exc)
                        if candle_type == "mark" and _is_transient_fetch_error(exc):
                            transient_failed_mark_symbols.add(symbol.upper())
                        window_state[key] = {"status": "error", "error": str(exc)}
                        state_dirty = True
                        dirty_updates += 1
                        if dirty_updates >= _STATE_FLUSH_INTERVAL:
                            _save_state(state_path, state)
                            state_dirty = False
                            dirty_updates = 0
                        continue
                existing = _merge_candles(existing, frame)
                wrote_changes = True
                status, expected_rows = _window_status(frame, window_start, window_end)
                window_state[key] = {
                    "status": status,
                    "rows": int(len(frame)),
                    "expected_rows": int(expected_rows),
                }
                state_dirty = True
                dirty_updates += 1
                if dirty_updates >= _STATE_FLUSH_INTERVAL:
                    _save_state(state_path, state)
                    state_dirty = False
                    dirty_updates = 0

            if wrote_changes:
                _write_csv_atomic(existing, path)
            coverage_rows.append(
                _coverage_row(coin_id, symbol, candle_type, existing, window_state, windows)
            )
            last_open = existing["open_time"].max() if not existing.empty else "missing"
            LOGGER.info(
                "%s %s: %s rows, last=%s, %s complete windows, %s missing",
                symbol,
                candle_type,
                len(existing),
                last_open,
                window_state and sum(1 for value in window_state.values() if value.get("status") == "complete"),
                sum(1 for value in window_state.values() if value.get("status") == "missing"),
            )
    finally:
        if state_dirty:
            _save_state(state_path, state)

    if args.wait_for_live_mark_seconds > 0.0:
        required_last = required_last_mark_time(
            pd.Timestamp.now(tz="UTC").to_pydatetime(),
            execution_utc=args.execution_utc,
        )
        LOGGER.info("live mark requirement: %s", required_last)
        stale_marks = _wait_for_live_mark_tail(
            client,
            selected,
            output_dir,
            required_last=required_last,
            max_wait_seconds=float(args.wait_for_live_mark_seconds),
            poll_seconds=float(args.wait_for_live_mark_poll_seconds),
            max_workers=int(args.max_workers),
            transient_failed_symbols=transient_failed_mark_symbols,
        )
        for row in coverage_rows:
            if row.get("candle_type") != "mark":
                continue
            path = candle_dir / f"{row['bitget_symbol']}_mark.csv"
            try:
                refreshed = pd.read_csv(path)
            except (OSError, ValueError, pd.errors.ParserError, pd.errors.EmptyDataError):
                continue
            row["rows"] = int(len(refreshed))
            row["first"] = refreshed["open_time"].min() if not refreshed.empty else pd.NaT
            row["last"] = refreshed["open_time"].max() if not refreshed.empty else pd.NaT
            row["max_gap_hours"] = _max_gap_hours_within_windows(refreshed, windows)
        try:
            existing_coverage = json.loads(
                (output_dir / "coverage.json").read_text(encoding="utf-8")
            )
        except (OSError, json.JSONDecodeError):
            existing_coverage = []
        coverage_rows = _merge_coverage_rows(existing_coverage, coverage_rows)
        coverage = pd.DataFrame(coverage_rows)
        _write_csv_atomic(coverage, output_dir / "coverage.csv")
        atomic_write_text(
            output_dir / "coverage.json",
            json.dumps(coverage_rows, indent=2, sort_keys=True, default=str),
        )
        if stale_marks:
            raise SystemExit(
                "Bitget live mark feed is still missing the required completed bar "
                f"{required_last} for {len(stale_marks)} symbol(s): "
                + ", ".join(stale_marks[:10])
            )
    try:
        existing_coverage = json.loads(
            (output_dir / "coverage.json").read_text(encoding="utf-8")
        )
    except (OSError, json.JSONDecodeError):
        existing_coverage = []
    coverage_rows = _merge_coverage_rows(existing_coverage, coverage_rows)
    coverage = pd.DataFrame(coverage_rows)
    _write_csv_atomic(coverage, output_dir / "coverage.csv")
    atomic_write_text(
        output_dir / "coverage.json",
        json.dumps(coverage_rows, indent=2, sort_keys=True, default=str),
    )
    print(f"wrote {output_dir} ({len(selected)} symbols, {client.request_count} requests)")


if __name__ == "__main__":
    main()
