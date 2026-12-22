"""Regression tests for Bitget HTTP 429 pacing, jittered backoff, and transient mark recovery."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import threading

import pandas as pd
import pytest
import requests

from atlas20.derivatives.bitget import (
    BitgetAPIError,
    BitgetClient,
    _RateLimiter,
    candle_frame,
)
from scripts import download_bitget_derivatives_data as downloader


class _FakeResponse:
    def __init__(
        self,
        payload: object,
        *,
        status_code: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        self._payload = payload
        self.status_code = status_code
        self.headers = headers or {}
        self.text = json.dumps(payload) if not isinstance(payload, str) else payload

    @property
    def ok(self) -> bool:
        return self.status_code < 400

    def json(self) -> object:
        return self._payload


def _candle_row(stamp: str, close: float = 100.0) -> list[object]:
    millis = int(pd.Timestamp(stamp, tz="UTC").timestamp() * 1000)
    return [millis, "99", "101", "98", str(close), "1", "100"]


def test_shared_rate_limiter_paces_concurrent_threads_and_worker_clones() -> None:
    now = 100.0
    sleeps: list[float] = []
    lock = threading.Lock()

    def clock_fn() -> float:
        with lock:
            return now

    def sleep_fn(seconds: float) -> None:
        with lock:
            sleeps.append(seconds)

    limiter = _RateLimiter(0.10, clock_fn=clock_fn, sleep_fn=sleep_fn)
    with ThreadPoolExecutor(max_workers=8) as pool:
        waits = list(pool.map(lambda _: limiter.acquire(), range(8)))

    assert sorted(round(w, 6) for w in waits) == [
        0.0,
        0.1,
        0.2,
        0.3,
        0.4,
        0.5,
        0.6,
        0.7,
    ]
    assert sorted(round(s, 6) for s in sleeps) == [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7]

    parent = BitgetClient(rate_limit_seconds=0.05)
    get_worker, finalize = downloader._make_worker_client_getter(parent)
    barrier = threading.Barrier(4)
    clones: list[BitgetClient] = []
    clones_lock = threading.Lock()

    def _grab(_: int) -> None:
        barrier.wait()
        worker = get_worker()
        worker.request_count += 2
        worker.last_request_time_ms = 1_700_000_000_000
        with clones_lock:
            clones.append(worker)

    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(_grab, range(4)))
    finally:
        finalize()

    assert len(clones) == 4
    limiters = {id(clone.rate_limiter) for clone in clones}
    assert len(limiters) == 1, "all worker clones must share one rate limiter"
    shared = clones[0].rate_limiter
    assert isinstance(shared, _RateLimiter)
    assert shared.min_interval_seconds == pytest.approx(0.10)
    assert parent.request_count == 8
    assert parent.last_request_time_ms == 1_700_000_000_000

    # A caller configured with a slower interval (> 0.10s) must keep that slower pace.
    slow_parent = BitgetClient(rate_limit_seconds=0.25)
    get_slow, finalize_slow = downloader._make_worker_client_getter(slow_parent)
    try:
        slow_clone = get_slow()
        assert isinstance(slow_clone.rate_limiter, _RateLimiter)
        assert slow_clone.rate_limiter.min_interval_seconds == pytest.approx(0.25)
    finally:
        finalize_slow()


def test_bitget_client_default_retries_and_jittered_429_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert BitgetClient().max_retries == 6

    sleeps: list[float] = []
    monkeypatch.setattr("atlas20.derivatives.bitget.time.sleep", lambda seconds: sleeps.append(seconds))
    monkeypatch.setattr("atlas20.derivatives.bitget.random.uniform", lambda lo, hi: 1.1)

    attempts = 0

    class _RateLimitedSession:
        def get(self, url: str, params: dict[str, object], timeout: float) -> _FakeResponse:
            nonlocal attempts
            del url, params, timeout
            attempts += 1
            if attempts < 6:
                return _FakeResponse("Too Many Requests", status_code=429)
            return _FakeResponse({"code": "00000", "data": []})

    limiter_calls = 0

    def _limiter() -> None:
        nonlocal limiter_calls
        limiter_calls += 1

    client = BitgetClient(
        session=_RateLimitedSession(),  # type: ignore[arg-type]
        retry_backoff_seconds=2.0,
        rate_limit_seconds=0.05,
        rate_limiter=_limiter,
    )

    assert client.fetch_contracts() == []
    assert attempts == 6
    assert limiter_calls == 6
    # Expected base delays before jitter: 2, 4, 8, 16, min(20, 32)=20 -> * 1.1
    assert sleeps == pytest.approx([2.2, 4.4, 8.8, 17.6, 22.0])


def test_bitget_client_honors_numeric_retry_after_header_on_429(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr("atlas20.derivatives.bitget.time.sleep", lambda seconds: sleeps.append(seconds))
    monkeypatch.setattr("atlas20.derivatives.bitget.random.uniform", lambda lo, hi: 1.0)

    responses = iter(
        [
            _FakeResponse("rate limited", status_code=429, headers={"Retry-After": "3.5"}),
            _FakeResponse("rate limited", status_code=429, headers={"retry-after": "120"}),
            _FakeResponse("rate limited", status_code=429, headers={"Retry-After": "invalid"}),
            _FakeResponse({"code": "00000", "data": []}),
        ]
    )

    class _Session:
        def get(self, url: str, params: dict[str, object], timeout: float) -> _FakeResponse:
            del url, params, timeout
            return next(responses)

    client = BitgetClient(
        session=_Session(),  # type: ignore[arg-type]
        max_retries=5,
        retry_backoff_seconds=1.0,
        rate_limit_seconds=0.0,
    )

    assert client.fetch_contracts() == []
    # Attempt 0: max(1.0, 3.5) = 3.5
    # Attempt 1: max(2.0, min(120, 60.0)) = 60.0
    # Attempt 2: Retry-After invalid -> fallback to 1.0 * 2^2 = 4.0
    assert sleeps == pytest.approx([3.5, 60.0, 4.0])


def test_sequential_retry_pass_recovers_429_and_respects_budget_and_non_transient() -> None:
    w_start = pd.Timestamp("2026-12-19T00:00:00Z")
    w_end = pd.Timestamp("2026-12-23T00:00:00Z")
    key_ts = w_start.isoformat()

    fetch_jobs = [
        ("bitcoin", "BTCUSDT", w_start, w_end, "mark"),
        ("basic-attention-token", "BATUSDT", w_start, w_end, "mark"),
        ("ethereum", "ETHUSDT", w_start, w_end, "market"),
        ("broken", "BADUSDT", w_start, w_end, "mark"),
    ]

    resp_429 = _FakeResponse("Too Many Requests", status_code=429)
    err_429 = requests.HTTPError("Bitget HTTP 429: Too Many Requests", response=resp_429)
    err_timeout = requests.ReadTimeout("read timed out")
    err_permanent = BitgetAPIError("Bitget candle payload is malformed")

    prefetched: dict[tuple[str, str, str], tuple[pd.DataFrame | None, Exception | None]] = {
        ("BTCUSDT", "mark", key_ts): (
            candle_frame([_candle_row("2026-12-21T23:00:00Z")]),
            None,
        ),
        ("BATUSDT", "mark", key_ts): (None, err_429),
        ("ETHUSDT", "market", key_ts): (None, err_timeout),
        ("BADUSDT", "mark", key_ts): (None, err_permanent),
    }

    retried_calls: list[tuple[str, str]] = []
    sleeps: list[float] = []

    class _RetryClient:
        request_count = 0

        def fetch_history_candles(
            self,
            symbol: str,
            candle_type: str,
            start: pd.Timestamp,
            end: pd.Timestamp,
        ) -> pd.DataFrame:
            del start, end
            self.request_count += 1
            retried_calls.append((symbol, candle_type))
            return candle_frame([_candle_row("2026-12-21T23:00:00Z")])

    client = _RetryClient()
    still_failing = downloader._retry_transient_candle_jobs(
        client,
        fetch_jobs,
        prefetched,
        max_requests=0,
        spacing_seconds=0.15,
        sleep_fn=sleeps.append,
    )

    assert still_failing == set()
    assert retried_calls == [("BATUSDT", "mark"), ("ETHUSDT", "market")]
    assert sleeps == pytest.approx([0.15, 0.15])
    bat_frame, bat_err = prefetched[("BATUSDT", "mark", key_ts)]
    assert bat_err is None and bat_frame is not None and len(bat_frame) == 1
    eth_frame, eth_err = prefetched[("ETHUSDT", "market", key_ts)]
    assert eth_err is None and eth_frame is not None and len(eth_frame) == 1
    assert prefetched[("BADUSDT", "mark", key_ts)][1] is err_permanent

    # Now verify max_requests budget cap & persistent transient mark failure tracking.
    prefetched_budget: dict[
        tuple[str, str, str], tuple[pd.DataFrame | None, Exception | None]
    ] = {
        ("BATUSDT", "mark", key_ts): (None, err_429),
        ("ETHUSDT", "market", key_ts): (None, err_timeout),
    }

    class _BudgetClient:
        request_count = 5

        def fetch_history_candles(self, *args: object, **kwargs: object) -> pd.DataFrame:
            del args, kwargs
            raise AssertionError("must not exceed max_requests budget")

    remaining = downloader._retry_transient_candle_jobs(
        _BudgetClient(),
        [
            ("basic-attention-token", "BATUSDT", w_start, w_end, "mark"),
            ("ethereum", "ETHUSDT", w_start, w_end, "market"),
        ],
        prefetched_budget,
        max_requests=5,
        spacing_seconds=0.15,
        sleep_fn=lambda _: None,
    )
    assert remaining == {"BATUSDT"}


def test_wait_for_live_mark_tail_recovers_24h_transient_gap_while_blocking_deep_gaps(
    tmp_path: Path,
) -> None:
    candle_dir = tmp_path / "candles"
    candle_dir.mkdir()
    required_last = pd.Timestamp("2026-12-21T23:00:00Z")

    # BATUSDT lags by 24h due to a transient 429 in this run (<= 72h -> retryable!).
    pd.DataFrame(
        {
            "open_time": [pd.Timestamp("2026-12-20T23:00:00Z")],
            "open": [100.0],
            "high": [101.0],
            "low": [99.0],
            "close": [100.0],
            "volume": [1.0],
            "quote_volume": [100.0],
        }
    ).to_csv(candle_dir / "BATUSDT_mark.csv", index=False)

    # DELISTEDUSDT lags by 96h (> 72h -> must stay blocked even if marked transient!).
    pd.DataFrame(
        {
            "open_time": [pd.Timestamp("2026-12-17T23:00:00Z")],
            "open": [100.0],
            "high": [101.0],
            "low": [99.0],
            "close": [100.0],
            "volume": [1.0],
            "quote_volume": [100.0],
        }
    ).to_csv(candle_dir / "DELISTEDUSDT_mark.csv", index=False)

    bat_map = pd.DataFrame(
        [
            {
                "coin_id": "basic-attention-token",
                "bitget_symbol": "BATUSDT",
                "contract_status": "normal",
            }
        ]
    )

    # Without transient failure signal, a 24h lag remains fail-closed blocked.
    retryable_default, blocked_default = downloader._mark_tail_gaps(
        bat_map,
        tmp_path,
        required_last=required_last,
    )
    assert retryable_default == []
    assert blocked_default == ["BATUSDT"]

    # With transient failure signal, a 24h lag is retryable and fetches [last+1h, req+1h).
    fetch_windows: list[tuple[str, pd.Timestamp, pd.Timestamp]] = []

    class _RecoveryClient:
        def fetch_history_candles(
            self,
            symbol: str,
            candle_type: str,
            start: pd.Timestamp,
            end: pd.Timestamp,
        ) -> pd.DataFrame:
            assert candle_type == "mark"
            fetch_windows.append((symbol, start, end))
            hours = pd.date_range(start, end, freq="h", inclusive="left")
            return candle_frame([_candle_row(str(ts)) for ts in hours])

    stale = downloader._wait_for_live_mark_tail(
        _RecoveryClient(),  # type: ignore[arg-type]
        bat_map,
        tmp_path,
        required_last=required_last,
        max_wait_seconds=60.0,
        poll_seconds=10.0,
        transient_failed_symbols={"BATUSDT"},
        sleep_fn=lambda _: None,
    )

    assert stale == []
    assert fetch_windows == [
        (
            "BATUSDT",
            pd.Timestamp("2026-12-21T00:00:00Z"),
            pd.Timestamp("2026-12-22T00:00:00Z"),
        )
    ]
    merged = pd.read_csv(candle_dir / "BATUSDT_mark.csv")
    merged_times = pd.to_datetime(merged["open_time"], utc=True)
    assert len(merged_times) == 25
    assert merged_times.max() == required_last

    # Genuine multi-day (> 72h) gap stays fail-closed blocked even if marked transient.
    delisted_map = pd.DataFrame(
        [
            {
                "coin_id": "delisted",
                "bitget_symbol": "DELISTEDUSDT",
                "contract_status": "normal",
            }
        ]
    )
    retryable_deep, blocked_deep = downloader._mark_tail_gaps(
        delisted_map,
        tmp_path,
        required_last=required_last,
        transient_failed_symbols={"DELISTEDUSDT"},
    )
    assert retryable_deep == []
    assert blocked_deep == ["DELISTEDUSDT"]
