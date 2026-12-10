"""CoinGecko fallback caches must not go stale indefinitely."""

from __future__ import annotations

import json
import os
import time

import pytest

from atlas20.config import CoinGeckoConfig
from atlas20.data.coingecko import MARKET_CHART_CACHE_MAX_AGE_SECONDS, CoinGeckoClient


def test_forced_refresh_does_not_force_coin_metadata(tmp_path, monkeypatch) -> None:
    """A daily catalog refresh must not re-request every coin's metadata."""

    config = CoinGeckoConfig(
        rate_limit_seconds=0.0,
        max_retries=1,
        retry_backoff_seconds=0.0,
    )
    client = CoinGeckoClient(config, tmp_path)
    cache = client._cache_path("coin_metadata", "bitcoin.json")
    cache.write_text(json.dumps({"id": "bitcoin"}), encoding="utf-8")

    calls: list[str] = []

    def fake_get(url, params, timeout):
        calls.append(url)
        raise AssertionError("cached metadata must not be fetched")

    monkeypatch.setattr(client.session, "get", fake_get)
    payload = client.fetch_coin_metadata("bitcoin", force=True)

    assert payload == {"id": "bitcoin"}
    assert calls == []


def test_stale_market_chart_cache_is_refreshed(tmp_path, monkeypatch) -> None:
    config = CoinGeckoConfig(
        rate_limit_seconds=0.0,
        max_retries=1,
        retry_backoff_seconds=0.0,
    )
    client = CoinGeckoClient(config, tmp_path)
    # Daily points sit on 00:00 UTC; an off-midnight point is the intraday
    # "now" print and is not a close (see daily_closes_from_market_chart).
    cache = client._cache_path("market_chart", "monero_365d.json")
    cache.write_text(
        json.dumps(
            {
                "prices": [[1_699_920_000_000, 100.0]],
                "market_caps": [[1_699_920_000_000, 1_000_000.0]],
                "total_volumes": [[1_699_920_000_000, 10_000.0]],
            }
        ),
        encoding="utf-8",
    )
    stale_mtime = time.time() - MARKET_CHART_CACHE_MAX_AGE_SECONDS - 60
    os.utime(cache, (stale_mtime, stale_mtime))

    class FakeResponse:
        ok = True

        @staticmethod
        def json():
            return {
                "prices": [[1_799_971_200_000, 200.0]],
                "market_caps": [[1_799_971_200_000, 2_000_000.0]],
                "total_volumes": [[1_799_971_200_000, 20_000.0]],
            }

    calls: list[str] = []

    def fake_get(url, params, timeout):
        calls.append(url)
        return FakeResponse()

    monkeypatch.setattr(client.session, "get", fake_get)

    frame = client.fetch_daily_market_chart("monero", 365)

    assert calls
    assert frame.iloc[-1]["cg_price"] == 200.0
    assert cache.stat().st_mtime > stale_mtime


# 00:00 UTC on 2026-09-22/23/24 and CoinGecko's intraday "now" point.
_MIDNIGHT_22 = 1_790_035_200_000
_MIDNIGHT_23 = _MIDNIGHT_22 + 86_400_000
_MIDNIGHT_24 = _MIDNIGHT_23 + 86_400_000
_NOW_24 = _MIDNIGHT_24 + (6 * 3600 + 30 * 60 + 50) * 1000


def _xmr_payload() -> dict:
    """Real XMR prints: CoinGecko's 2026-09-22T00:00 point is 590.79, while
    CMC closes 2026-09-21 at 589.42 and 2026-09-22 at 573.51 - the midnight
    snapshot is the *previous* day's close."""
    prices = [[_MIDNIGHT_22, 590.79], [_MIDNIGHT_23, 573.95], [_MIDNIGHT_24, 553.38], [_NOW_24, 560.22]]
    return {
        "prices": prices,
        "market_caps": [[ts, value * 18e6] for ts, value in prices],
        "total_volumes": [[ts, 1e8] for ts, _ in prices],
    }


def test_market_chart_midnight_point_is_the_previous_day_close(tmp_path) -> None:
    import pandas as pd

    client = CoinGeckoClient(CoinGeckoConfig(rate_limit_seconds=0.0, max_retries=1), tmp_path)
    cache = client._cache_path("market_chart", "monero_365d.json")
    cache.write_text(json.dumps(_xmr_payload()), encoding="utf-8")

    frame = client.fetch_daily_market_chart("monero", 365)

    assert frame["date"].tolist() == list(pd.to_datetime(["2026-09-21", "2026-09-22", "2026-09-23"]))
    assert frame["cg_price"].tolist() == [590.79, 573.95, 553.38]
    # The intraday "now" point is a partial day, not a close: it never
    # overwrites or extends the daily series.
    assert 560.22 not in frame["cg_price"].tolist()


def test_connection_timeout_is_retried_before_failing(tmp_path, monkeypatch) -> None:
    """A transport-level failure must use the configured retry budget.

    The 2026-12-05 08:30 data node died on a single ConnectTimeout to
    api.coingecko.com.  The retry loop only handled HTTP status codes, so a
    connection error escaped on the first attempt and the whole panel refresh
    failed.  A transient proxy/network blip must not stop the daily chain.
    """
    import requests

    config = CoinGeckoConfig(
        rate_limit_seconds=0.0,
        max_retries=3,
        retry_backoff_seconds=0.0,
    )
    client = CoinGeckoClient(config, tmp_path)
    attempts: list[str] = []

    class _Response:
        ok = True
        status_code = 200
        text = "{}"

        def json(self):
            return [{"id": "bitcoin"}]

    def flaky_get(url, params, timeout):
        attempts.append(url)
        if len(attempts) < 3:
            raise requests.exceptions.ConnectTimeout("connect timeout")
        return _Response()

    monkeypatch.setattr(client.session, "get", flaky_get)
    payload = client._request_json(
        endpoint="coins/markets",
        params={"vs_currency": "usd"},
        cache_path=tmp_path / "markets.json",
        force=True,
    )

    assert len(attempts) == 3
    assert payload == [{"id": "bitcoin"}]


def test_persistent_connection_timeout_still_fails_closed(tmp_path, monkeypatch) -> None:
    """Retrying must not turn a real outage into a silent empty result."""
    import requests

    config = CoinGeckoConfig(
        rate_limit_seconds=0.0,
        max_retries=2,
        retry_backoff_seconds=0.0,
    )
    client = CoinGeckoClient(config, tmp_path)
    attempts: list[str] = []

    def always_timeout(url, params, timeout):
        attempts.append(url)
        raise requests.exceptions.ConnectTimeout("connect timeout")

    monkeypatch.setattr(client.session, "get", always_timeout)

    with pytest.raises(requests.exceptions.ConnectTimeout):
        client._request_json(
            endpoint="coins/markets",
            params={"vs_currency": "usd"},
            cache_path=tmp_path / "markets.json",
            force=True,
        )

    assert len(attempts) == 2


def test_fresh_market_chart_cache_is_bypassed_when_lagging_min_latest_date(
    tmp_path, monkeypatch
) -> None:
    """A newly cached 00:08 UTC chart missing the midnight close must not pin retries for 3h."""

    import pandas as pd

    config = CoinGeckoConfig(
        rate_limit_seconds=0.0,
        max_retries=1,
        retry_backoff_seconds=0.0,
    )
    client = CoinGeckoClient(config, tmp_path)
    cache = client._cache_path("market_chart", "monero_365d.json")
    # Fresh mtime, but closes only reach 2026-09-23 (midnight 2026-09-24).
    cache.write_text(json.dumps(_xmr_payload()), encoding="utf-8")

    midnight_25 = _MIDNIGHT_24 + 86_400_000
    calls: list[str] = []

    class _FreshResponse:
        ok = True

        @staticmethod
        def json():
            return {
                "prices": [[_MIDNIGHT_24, 553.38], [midnight_25, 565.0]],
                "market_caps": [[_MIDNIGHT_24, 1e10], [midnight_25, 1e10]],
                "total_volumes": [[_MIDNIGHT_24, 1e8], [midnight_25, 1e8]],
            }

    def fake_get(url, params, timeout):
        del params, timeout
        calls.append(url)
        return _FreshResponse()

    monkeypatch.setattr(client.session, "get", fake_get)

    frame = client.fetch_daily_market_chart(
        "monero", 365, min_latest_date=pd.Timestamp("2026-09-24")
    )

    assert len(calls) == 1
    assert pd.Timestamp(frame["date"].max()) == pd.Timestamp("2026-09-24")
    assert frame.iloc[-1]["cg_price"] == 565.0


def test_fresh_market_chart_cache_is_reused_when_covering_min_latest_date(
    tmp_path, monkeypatch
) -> None:
    import pandas as pd

    config = CoinGeckoConfig(
        rate_limit_seconds=0.0,
        max_retries=1,
        retry_backoff_seconds=0.0,
    )
    client = CoinGeckoClient(config, tmp_path)
    cache = client._cache_path("market_chart", "monero_365d.json")
    cache.write_text(json.dumps(_xmr_payload()), encoding="utf-8")

    def fail_get(url, params, timeout):
        raise AssertionError("fresh cache covering min_latest_date must not trigger network")

    monkeypatch.setattr(client.session, "get", fail_get)

    frame = client.fetch_daily_market_chart(
        "monero", 365, min_latest_date=pd.Timestamp("2026-09-23")
    )
    assert pd.Timestamp(frame["date"].max()) == pd.Timestamp("2026-09-23")


def test_market_chart_refresh_preserves_older_midnight_closes_and_drops_stale_intraday(
    tmp_path, monkeypatch
) -> None:
    """Rolling 365-day CoinGecko refreshes must not erase previously observed midnight closes."""

    import pandas as pd

    config = CoinGeckoConfig(
        rate_limit_seconds=0.0,
        max_retries=1,
        retry_backoff_seconds=0.0,
    )
    client = CoinGeckoClient(config, tmp_path)
    cache = client._cache_path("market_chart", "beldex_365d.json")
    # Prior cache holds 2026-09-21..23 (midnights 22, 23, 24) plus stale intraday _NOW_24.
    cache.write_text(json.dumps(_xmr_payload()), encoding="utf-8")

    midnight_25 = _MIDNIGHT_24 + 86_400_000
    now_25 = midnight_25 + 3600 * 1000

    class _RolledResponse:
        ok = True

        @staticmethod
        def json():
            # Rolled window drops _MIDNIGHT_22, revises _MIDNIGHT_24, adds _MIDNIGHT_25 + now_25.
            return {
                "prices": [[_MIDNIGHT_23, 573.95], [_MIDNIGHT_24, 554.0], [midnight_25, 560.0], [now_25, 561.5]],
                "market_caps": [[_MIDNIGHT_23, 1e10], [_MIDNIGHT_24, 1e10], [midnight_25, 1e10], [now_25, 1e10]],
                "total_volumes": [[_MIDNIGHT_23, 1e8], [_MIDNIGHT_24, 1e8], [midnight_25, 1e8], [now_25, 1e8]],
            }

    monkeypatch.setattr(client.session, "get", lambda *_, **__: _RolledResponse())

    frame = client.fetch_daily_market_chart(
        "beldex", 365, min_latest_date=pd.Timestamp("2026-09-24")
    )

    assert frame["date"].tolist() == list(
        pd.to_datetime(["2026-09-21", "2026-09-22", "2026-09-23", "2026-09-24"])
    )
    # Preserved oldest midnight close (2026-09-21 -> 590.79) AND newest fetch wins on overlap (554.0).
    assert frame["cg_price"].tolist() == [590.79, 573.95, 554.0, 560.0]
    persisted = json.loads(cache.read_text(encoding="utf-8"))
    persisted_ts = [row[0] for row in persisted["prices"]]
    assert _MIDNIGHT_22 in persisted_ts
    assert _NOW_24 not in persisted_ts
    assert now_25 in persisted_ts


def test_kucoin_config_includes_bdx_order_book() -> None:
    from atlas20.config import load_config

    cfg = load_config("config/base.yaml")
    assert cfg.providers.kucoin.pair_aliases.get("BDX") == "BDX-USDT"
