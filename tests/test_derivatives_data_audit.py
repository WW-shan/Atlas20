from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from atlas20.derivatives import data_audit
from atlas20.derivatives.data_audit import audit_derivatives_data

NOW = datetime(2026, 11, 14, 2, 0, tzinfo=timezone.utc)


def _fixture(tmp_path: Path) -> dict[str, Path]:
    raw = tmp_path / "raw"
    candles = raw / "candles"
    funding = raw / "funding"
    candles.mkdir(parents=True)
    funding.mkdir(parents=True)

    symbol_map = raw / "symbol_map.csv"
    pd.DataFrame(
        [
            {
                "coin_id": "bitcoin",
                "panel_symbol": "BTC",
                "bitget_symbol": "BTCUSDT",
                "base_coin": "BTC",
                "contract_status": "normal",
                "reason": "direct",
                "fund_interval": 8,
                "min_trade_usdt": 5,
                "size_multiplier": 0.001,
            },
            {
                "coin_id": "ethereum",
                "panel_symbol": "ETH",
                "bitget_symbol": "",
                "base_coin": "",
                "contract_status": "missing",
                "reason": "no Bitget USDT-M perpetual",
                "fund_interval": None,
                "min_trade_usdt": None,
                "size_multiplier": None,
            },
        ]
    ).to_csv(symbol_map, index=False)

    contracts = raw / "contracts.json"
    contracts.write_text(
        json.dumps(
            [
                {
                    "symbol": "BTCUSDT",
                    "baseCoin": "BTC",
                    "quoteCoin": "USDT",
                    "symbolStatus": "normal",
                    "symbolType": "perpetual",
                    "minLever": "1",
                    "maxLever": "125",
                    "minTradeNum": "0.001",
                    "minTradeUSDT": "5",
                    "sizeMultiplier": "0.001",
                    "pricePlace": "1",
                    "priceEndStep": "1",
                    "takerFeeRate": "0.0006",
                    "fundInterval": "8",
                }
            ]
        ),
        encoding="utf-8",
    )

    index = pd.date_range("2026-11-13T00:00:00Z", "2026-11-14T01:00:00Z", freq="1h")
    pd.DataFrame(
        {
            "open_time": index,
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.0,
            "volume": 10.0,
            "quote_volume": 1_000.0,
        }
    ).to_csv(candles / "BTCUSDT_mark.csv", index=False)

    funding_times = pd.date_range("2026-11-12T00:00:00Z", "2026-11-13T16:00:00Z", freq="8h")
    pd.DataFrame(
        {
            "symbol": "BTCUSDT",
            "funding_time": funding_times,
            "funding_rate": 0.0001,
        }
    ).to_csv(funding / "bitcoin.csv", index=False)
    funding_manifest = raw / "funding_manifest.json"
    funding_manifest.write_text(
        json.dumps(
            {
                "bitcoin": {
                    "cached": True,
                    "first": str(funding_times[0]),
                    "last": str(funding_times[-1]),
                    "rows": len(funding_times),
                    "symbol": "BTCUSDT",
                }
            }
        ),
        encoding="utf-8",
    )

    publication = raw / "funding_publication.json"
    publication.write_text(
        json.dumps(
            {
                "version": 1,
                "generated_at": "2026-11-14T01:05:00+00:00",
                "assets": {
                    "bitcoin": {
                        "symbol": "BTCUSDT",
                        "funding_sha256": hashlib.sha256(
                            (funding / "bitcoin.csv").read_bytes()
                        ).hexdigest(),
                        "funding_last": str(funding_times[-1]),
                        "funding_rate": 0.0001,
                        "history_last": str(funding_times[-1]),
                        "history_request_time": "2026-11-14T01:00:00+00:00",
                        "current_settlement_time": str(funding_times[-1]),
                        "current_funding_rate": 0.0001,
                        "current_request_time": "2026-11-14T01:05:00+00:00",
                        "api_interval_hours": 8.0,
                        "contract_interval_hours": 8.0,
                        "interval_matches_contract": True,
                        "history_rate_at_current_settlement": 0.0001,
                        "rate_relation": "match",
                        "latest_source": "history",
                        "verified_at": "2026-11-14T01:05:00+00:00",
                        "publication_lag_seconds": 32700.0,
                        "history_lag_seconds": 32400.0,
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    coverage = raw / "coverage.json"
    coverage.write_text(
        json.dumps(
            [
                {
                    "coin_id": "bitcoin",
                    "bitget_symbol": "BTCUSDT",
                    "candle_type": "mark",
                    "first": str(index[0]),
                    "last": str(index[-1]),
                    "rows": len(index),
                    "max_gap_hours": 1.0,
                    "missing_windows": 0,
                }
            ]
        ),
        encoding="utf-8",
    )

    panel = tmp_path / "panel.csv"
    panel_rows = []
    for day in ("2026-11-12", "2026-11-13"):
        for coin in ("bitcoin", "ethereum"):
            panel_rows.append(
                {
                    "date": day,
                    "coin_id": coin,
                    "symbol": "BTC" if coin == "bitcoin" else "ETH",
                    "price": 100.0,
                    "volume_usd": 1_000_000.0,
                    "market_cap": 10_000_000_000.0,
                }
            )
    pd.DataFrame(panel_rows).to_csv(panel, index=False)

    return {
        "raw": raw,
        "panel": panel,
        "symbol_map": symbol_map,
        "manifest": raw / "manifest.json",
    }


def _audit(paths: dict[str, Path], **kwargs):
    return audit_derivatives_data(
        paths["raw"],
        paths["panel"],
        paths["symbol_map"],
        paths["manifest"],
        now=NOW,
        min_panel_assets=1,
        **kwargs,
    )


def test_valid_fixture_passes_and_has_a_stable_fingerprint(tmp_path: Path) -> None:
    paths = _fixture(tmp_path)
    first = _audit(paths)
    second = _audit(paths)

    assert first.passed is True
    assert first.hard_failures == []
    assert first.provenance["fingerprint"] == second.provenance["fingerprint"]
    assert first.provenance["fingerprint"].startswith("sha256:")


@pytest.mark.parametrize("issue", ["hash-unavailable", "replaced-during-audit"])
def test_audit_requires_stable_input_files_and_complete_hashes(tmp_path, monkeypatch, issue):
    paths = _prefill_snapshot(tmp_path)
    market = paths["raw"] / "candles" / "BTCUSDT_market.csv"
    original = data_audit._file_sha256

    def hash_file(path, *, cache=None):
        if path == market:
            if issue == "hash-unavailable":
                return None
            market.write_text("open_time,open,high,low,close\n")
        return original(path, cache=cache)

    monkeypatch.setattr(data_audit, "_file_sha256", hash_file)
    report = _audit(paths)
    assert not report.passed
    assert any("provenance" in item for item in report.hard_failures)


@pytest.mark.parametrize("malformed", ["{", "[]"])
def test_a_present_but_malformed_manifest_cannot_disable_the_market_gate(tmp_path, malformed):
    paths = _fixture(tmp_path)
    paths["manifest"].write_text(malformed)
    report = _audit(paths)
    assert not report.passed
    assert any("manifest" in item for item in report.hard_failures)


def test_snapshot_interval_cache_detects_same_size_backdated_revisions(tmp_path):
    import os
    from atlas20.derivatives.funding_cadence import load_snapshot_funding_intervals

    path = tmp_path / "contracts.json"
    path.write_text('[{"symbol": "BTCUSDT", "fundInterval": "4"}]')
    original = path.stat()
    assert load_snapshot_funding_intervals(tmp_path)["BTCUSDT"] == {4.0}
    path.write_text(path.read_text().replace('"4"', '"8"'))
    os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert load_snapshot_funding_intervals(tmp_path)["BTCUSDT"] == {8.0}


@pytest.mark.parametrize("historical", [False, True])
@pytest.mark.parametrize(
    ("series", "failure"),
    [
        ("panel", "panel."),
        ("mark", "marks.bitcoin."),
        ("market", "marks.bitcoin.market."),
    ],
)
def test_header_only_csv_cannot_satisfy_completed_day_audit(
    tmp_path: Path, series: str, failure: str, historical: bool
) -> None:
    paths = _fixture(tmp_path)
    candles = paths["raw"] / "candles"
    mark = candles / "BTCUSDT_mark.csv"
    market = candles / "BTCUSDT_market.csv"
    market.write_bytes(mark.read_bytes())
    path = {"panel": paths["panel"], "mark": mark, "market": market}[series]
    pd.read_csv(path, nrows=0).to_csv(path, index=False)
    cache = data_audit.GateSafeAuditCache()
    for _ in range(2):
        report = _audit(
            paths,
            require_market_candles=True,
            historical_panel_day=pd.Timestamp("2026-11-13").date() if historical else None,
            cache=cache,
        )
        assert not report.passed
        assert any(item.startswith(failure) for item in report.hard_failures)


@pytest.mark.parametrize("historical", [False, True])
def test_a_previous_observation_before_the_recent_window_exposes_a_gap(
    tmp_path: Path, historical: bool
) -> None:
    paths = _fixture(tmp_path)
    path = paths["raw"] / "candles" / "BTCUSDT_mark.csv"
    frame = pd.read_csv(path).iloc[[0, -3, -2, -1]].copy()
    frame.iloc[0, 0] = "2026-11-10T00:00:00+00:00"
    frame.to_csv(path, index=False)
    report = _audit(
        paths,
        historical_panel_day=pd.Timestamp("2026-11-13").date() if historical else None,
    )
    assert not report.passed
    assert any("marks.bitcoin.recent_gap" in item for item in report.hard_failures)


def test_single_funding_print_cannot_hide_a_due_settlement(tmp_path: Path) -> None:
    paths = _fixture(tmp_path)
    path = paths["raw"] / "funding" / "bitcoin.csv"
    frame = pd.read_csv(path).tail(1)
    frame.to_csv(path, index=False)
    manifest_path = paths["raw"] / "funding_manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["bitcoin"].update(first=manifest["bitcoin"]["last"], rows=1)
    manifest_path.write_text(json.dumps(manifest))
    publication_path = paths["raw"] / "funding_publication.json"
    publication = json.loads(publication_path.read_text())
    publication["assets"]["bitcoin"]["funding_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    publication_path.write_text(json.dumps(publication))

    report = _audit(paths, required_funding_assets={"bitcoin"})
    assert not report.passed
    assert any("funding.bitcoin.settlement_coverage" in item for item in report.hard_failures)

    # A new listing with no second settlement due yet is eligible.
    fresh = _audit(paths, required_funding_assets={"bitcoin"}, required_through=datetime(
        2026, 11, 13, 23, 0, tzinfo=timezone.utc
    ))
    assert fresh.passed, fresh.hard_failures


def test_unmapped_required_funding_asset_is_not_silently_skipped(tmp_path: Path) -> None:
    report = _audit(_fixture(tmp_path), required_funding_assets={"ethereum"})
    assert not report.passed
    assert any("ethereum" in item and "funding" in item for item in report.hard_failures)


def test_explicit_funding_list_cannot_exclude_a_required_short(tmp_path: Path) -> None:
    report = _audit(_fixture(tmp_path), required_short_assets={"bitcoin"}, required_funding_assets=set())
    assert not report.passed
    assert any("funding.bitcoin.settlement_coverage" in item for item in report.hard_failures)


def test_funding_symbol_must_be_present_on_every_row(tmp_path: Path) -> None:
    paths = _fixture(tmp_path)
    path = paths["raw"] / "funding" / "bitcoin.csv"
    frame = pd.read_csv(path)
    frame.loc[2, "symbol"] = ""
    frame.to_csv(path, index=False)
    report = _audit(paths)
    assert not report.passed
    assert any("funding.bitcoin.symbol" in item for item in report.hard_failures)


def _prefill_snapshot(tmp_path: Path) -> dict[str, Path]:
    paths = _fixture(tmp_path)
    raw = paths["raw"]
    mark = raw / "candles" / "BTCUSDT_mark.csv"
    pd.read_csv(mark).iloc[:-2].to_csv(mark, index=False)
    (mark.parent / "BTCUSDT_market.csv").write_bytes(mark.read_bytes())
    paths["manifest"].write_text(json.dumps({
        "fill_price_source": "bitget_market_1h_open", "final_execution_provisional": True,
    }))
    funding = raw / "funding" / "bitcoin.csv"
    rates = pd.read_csv(funding)
    rates.loc[len(rates)] = ["BTCUSDT", "2026-11-14T00:00:00Z", 0.0001]
    rates.to_csv(funding, index=False)
    manifest_path = raw / "funding_manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["bitcoin"].update(last="2026-11-14T00:00:00Z", rows=len(rates))
    manifest_path.write_text(json.dumps(manifest))
    pub = raw / "funding_publication.json"
    publication = json.loads(pub.read_text())
    publication["assets"]["bitcoin"].update(
        funding_last="2026-11-14T00:00:00Z", history_last="2026-11-14T00:00:00Z",
        current_settlement_time="2026-11-14T00:00:00Z", verified_at="2026-11-14T00:17:00Z",
        current_request_time="2026-11-14T00:17:00Z", history_request_time="2026-11-14T00:17:00Z",
        funding_sha256=hashlib.sha256(funding.read_bytes()).hexdigest(),
        publication_lag_seconds=1020.0, history_lag_seconds=1020.0,
    )
    pub.write_text(json.dumps(publication))
    return paths


def test_recovered_funding_proof_uses_its_own_observation_clock(tmp_path: Path) -> None:
    from scripts.recover_ready_snapshot import reverify_funding

    paths = _prefill_snapshot(tmp_path)
    raw = paths["raw"]
    path = raw / "funding" / "bitcoin.csv"
    history = pd.read_csv(path)
    history["funding_time"] = pd.to_datetime(history["funding_time"], utc=True, format="mixed")
    history.to_csv(path, index=False)
    cutoff = pd.Timestamp("2026-11-14T01:05Z")
    recovery = pd.Timestamp("2026-11-15T05:00Z")

    class Venue:
        last_request_time_ms = int(recovery.timestamp() * 1000)

        def fetch_funding_history(self, symbol: str):
            return history.copy()

        def fetch_funding_time(self, symbol: str):
            return {"ratePeriod": "8"}

    _, proof, entry = reverify_funding(
        client=Venue(), path=path, coin_id="bitcoin", symbol="BTCUSDT", cutoff=cutoff,
        observed_at=recovery, declared_interval_hours=8.0,
    )
    (raw / "funding_manifest.json").write_text(json.dumps({"bitcoin": entry}))
    (raw / "funding_publication.json").write_text(json.dumps({"assets": {"bitcoin": proof}}))

    def audit_at(observation: pd.Timestamp):
        return audit_derivatives_data(
            raw, paths["panel"], paths["symbol_map"], paths["manifest"], min_panel_assets=1,
            now=cutoff.to_pydatetime(), publication_now=observation.to_pydatetime(),
            expected_panel_day=pd.Timestamp("2026-11-13").date(), required_funding_assets={"bitcoin"},
        )

    report = audit_at(recovery)
    assert report.passed, report.hard_failures
    assert any("publication_time" in item for item in audit_at(cutoff).hard_failures)


@pytest.mark.parametrize("cash", [True, False])
def test_frozen_prefill_at_execution_preserves_identity_and_rejects_old_fill_gaps(
    tmp_path: Path, cash: bool
) -> None:
    paths = _prefill_snapshot(tmp_path)
    prepared = datetime(2026, 11, 14, 0, 18, tzinfo=timezone.utc)
    execution = datetime(2026, 11, 14, 1, 5, tzinfo=timezone.utc)
    assets = set() if cash else {"bitcoin"}
    cache = data_audit.GateSafeAuditCache()

    def audit(at: datetime):
        return audit_derivatives_data(
            paths["raw"], paths["panel"], paths["symbol_map"], paths["manifest"],
            now=at, publication_now=at, min_panel_assets=1, cache=cache,
            required_through=execution if at < execution else None,
            required_leverage=4.0, required_leverage_assets=assets, required_funding_assets=assets,
        )

    first, second = audit(prepared), audit(execution)
    assert first.passed and second.passed, (first.hard_failures, second.hard_failures)
    assert first.provenance == second.provenance
    market = paths["raw"] / "candles" / "BTCUSDT_market.csv"
    pd.read_csv(market).drop(index=1).to_csv(market, index=False)
    assert not audit(execution).passed


@pytest.mark.parametrize("bad", ["symbol", "tail", "source-time"])
def test_publication_requires_venue_observation_of_the_actual_contract_and_tail(
    tmp_path: Path, bad: str
) -> None:
    paths = _prefill_snapshot(tmp_path)
    pub = paths["raw"] / "funding_publication.json"
    publication = json.loads(pub.read_text())
    entry = publication["assets"]["bitcoin"]
    if bad == "symbol":
        entry.update(symbol="ETHUSDT")
    elif bad == "tail":
        entry.update(history_last="2026-11-13T16:00Z", current_settlement_time="2026-11-13T16:00Z")
    else:
        entry.update(history_request_time="2026-11-13T23:59Z", current_request_time=None)
    pub.write_text(json.dumps(publication))
    report = _audit(paths, required_funding_assets={"bitcoin"})
    assert not report.passed
    assert any("publication" in item for item in report.hard_failures)


def test_historical_gap_is_measured_relative_to_requested_day(tmp_path: Path) -> None:
    paths = _fixture(tmp_path)
    mark = paths["raw"] / "candles" / "BTCUSDT_mark.csv"
    frame = pd.read_csv(mark)
    future = pd.concat([frame] * 2, ignore_index=True)
    future["open_time"] = pd.date_range("2026-11-14T02:00:00Z", periods=len(future), freq="h")
    pd.concat([frame.drop(index=5), future], ignore_index=True).to_csv(mark, index=False)
    report = audit_derivatives_data(
        paths["raw"], paths["panel"], paths["symbol_map"],
        now=datetime(2026, 11, 18, 1, 5, tzinfo=timezone.utc), min_panel_assets=1,
        historical_panel_day=pd.Timestamp("2026-11-13").date(),
    )
    assert not report.passed
    assert any("marks.bitcoin.recent_gap" in item for item in report.hard_failures)


def test_partial_funding_manifest_cannot_hide_a_truncated_head(tmp_path: Path) -> None:
    paths = _fixture(tmp_path)
    path = paths["raw"] / "funding" / "bitcoin.csv"
    pd.read_csv(path).iloc[1:].to_csv(path, index=False)
    report = _audit(paths)
    assert not report.passed
    assert any("funding.bitcoin.manifest_matches" in item for item in report.hard_failures)


def test_top50_prefill_requires_the_0000_settlement_for_the_0105_execution(tmp_path: Path) -> None:
    from atlas20.derivatives.top50_readiness import audit_selected_top50, select_executable_top50

    paths = _fixture(tmp_path)
    mark = paths["raw"] / "candles" / "BTCUSDT_mark.csv"
    pd.read_csv(mark).iloc[:-2].to_csv(mark, index=False)
    ranked = pd.DataFrame([{"coin_id": "bitcoin", "symbol": "BTC", "universe_rank": 1}])
    selection = select_executable_top50(
        ranked, pd.read_csv(paths["symbol_map"]), as_of=pd.Timestamp("2026-11-13").date(), size=1
    )
    result = audit_selected_top50(
        raw_dir=paths["raw"], scoped_panel=paths["panel"], scoped_symbol_map=paths["symbol_map"],
        selection=selection, now=pd.Timestamp("2026-11-14T00:18Z"),
    )
    assert any("funding.bitcoin.settlement_coverage" in item for item in result.hard_failures)


def test_funding_csv_bytes_are_part_of_the_provenance_fingerprint(
    tmp_path: Path,
) -> None:
    paths = _fixture(tmp_path)
    first = _audit(paths)

    path = paths["raw"] / "funding" / "bitcoin.csv"
    frame = pd.read_csv(path)
    frame.loc[0, "funding_rate"] = 0.0002
    frame.to_csv(path, index=False)

    second = _audit(paths)

    assert first.passed is True
    assert second.passed is True
    assert "funding/bitcoin.csv" in second.provenance["files"]
    assert second.provenance["fingerprint"] != first.provenance["fingerprint"]


def test_funding_publication_observation_time_does_not_change_data_fingerprint(
    tmp_path: Path,
) -> None:
    """A read-only audit may refresh observation evidence, not data identity."""

    paths = _fixture(tmp_path)
    first = _audit(paths)
    publication_path = paths["raw"] / "funding_publication.json"
    publication = json.loads(publication_path.read_text(encoding="utf-8"))
    publication["assets"]["bitcoin"]["verified_at"] = "2026-11-14T02:00:30+00:00"
    publication["assets"]["bitcoin"]["publication_lag_seconds"] = 12630.0
    publication_path.write_text(json.dumps(publication), encoding="utf-8")

    second = _audit(paths)

    assert first.passed is True
    assert second.passed is True
    assert first.provenance["fingerprint"] == second.provenance["fingerprint"]


def test_zero_latest_market_cap_is_invalid_not_treated_as_a_real_value(
    tmp_path: Path,
) -> None:
    paths = _fixture(tmp_path)
    panel = pd.read_csv(paths["panel"])
    mask = (panel["date"] == "2026-11-13") & (panel["coin_id"] == "bitcoin")
    panel.loc[mask, "market_cap"] = 0.0
    panel.to_csv(paths["panel"], index=False)

    report = _audit(paths)

    assert report.passed is False
    assert any("panel.latest_market_cap" in item for item in report.hard_failures)
    assert any("panel.valid_market_cap" in item for item in report.warnings)


def test_historical_market_cap_gap_is_unrankable_but_not_a_warning(
    tmp_path: Path,
) -> None:
    paths = _fixture(tmp_path)
    panel = pd.read_csv(paths["panel"])
    mask = (panel["date"] == "2026-11-12") & (panel["coin_id"] == "bitcoin")
    panel.loc[mask, "market_cap"] = float("nan")
    panel.to_csv(paths["panel"], index=False)

    report = _audit(paths)

    assert report.passed is True
    assert report.hard_failures == []
    assert not any("panel.valid_market_cap" in item for item in report.warnings)


def test_required_last_mark_time_tracks_the_completed_daily_close() -> None:
    before_fill = data_audit.required_last_mark_time(
        datetime(2026, 11, 14, 1, 4, tzinfo=timezone.utc)
    )
    after_fill = data_audit.required_last_mark_time(
        datetime(2026, 11, 14, 1, 5, tzinfo=timezone.utc)
    )

    # The daily signal does not consume the 00:00 hourly mark bar.  The 01:05
    # clock is execution-only; both moments require the same completed daily
    # close.  The 01:00 market bar is audited separately as the fill anchor.
    assert before_fill == pd.Timestamp("2026-11-13T23:00:00Z")
    assert after_fill == pd.Timestamp("2026-11-13T23:00:00Z")


def test_missing_completed_daily_mark_close_fails_even_when_a_newer_bar_exists(
    tmp_path: Path,
) -> None:
    paths = _fixture(tmp_path)
    path = paths["raw"] / "candles" / "BTCUSDT_mark.csv"
    frame = pd.read_csv(path)
    frame = frame.loc[
        pd.to_datetime(frame["open_time"], utc=True)
        != pd.Timestamp("2026-11-13T23:00:00Z")
    ]
    frame.to_csv(path, index=False)

    report = _audit(paths)

    assert report.passed is False
    assert any("required mark bar" in item for item in report.hard_failures)


def test_duplicate_mark_timestamp_fails(tmp_path: Path) -> None:
    paths = _fixture(tmp_path)
    path = paths["raw"] / "candles" / "BTCUSDT_mark.csv"
    frame = pd.read_csv(path)
    frame = pd.concat([frame, frame.iloc[[-1]]], ignore_index=True)
    frame.to_csv(path, index=False)

    report = _audit(paths)

    assert report.passed is False
    assert any("duplicate mark timestamp" in item for item in report.hard_failures)


def test_future_mark_timestamp_fails(tmp_path: Path) -> None:
    paths = _fixture(tmp_path)
    path = paths["raw"] / "candles" / "BTCUSDT_mark.csv"
    frame = pd.read_csv(path)
    frame.loc[len(frame)] = [
        "2026-11-14T03:00:00+00:00",
        100,
        101,
        99,
        100,
        10,
        1_000,
    ]
    frame.to_csv(path, index=False)

    report = _audit(paths)

    assert report.passed is False
    assert any("future mark timestamp" in item for item in report.hard_failures)


def test_invalid_ohlc_fails(tmp_path: Path) -> None:
    paths = _fixture(tmp_path)
    path = paths["raw"] / "candles" / "BTCUSDT_mark.csv"
    frame = pd.read_csv(path)
    frame.loc[0, "high"] = 90.0
    frame.to_csv(path, index=False)

    report = _audit(paths)

    assert report.passed is False
    assert any("invalid OHLC" in item for item in report.hard_failures)


def test_non_hourly_mark_timestamp_fails(tmp_path: Path) -> None:
    paths = _fixture(tmp_path)
    path = paths["raw"] / "candles" / "BTCUSDT_mark.csv"
    frame = pd.read_csv(path)
    frame.loc[0, "open_time"] = "2026-11-13T00:30:00+00:00"
    frame.to_csv(path, index=False)

    report = _audit(paths)

    assert report.passed is False
    assert any("non-hourly mark open_time" in item for item in report.hard_failures)


def test_non_finite_mark_ohlc_fails(tmp_path: Path) -> None:
    paths = _fixture(tmp_path)
    path = paths["raw"] / "candles" / "BTCUSDT_mark.csv"
    frame = pd.read_csv(path)
    frame.loc[0, "high"] = float("inf")
    frame.to_csv(path, index=False)

    report = _audit(paths)

    assert report.passed is False
    assert any("invalid row" in item for item in report.hard_failures)


def test_invalid_mark_volume_fails(tmp_path: Path) -> None:
    paths = _fixture(tmp_path)
    path = paths["raw"] / "candles" / "BTCUSDT_mark.csv"
    frame = pd.read_csv(path)
    frame.loc[0, "volume"] = -1.0
    frame.to_csv(path, index=False)

    report = _audit(paths)

    assert report.passed is False
    assert any("invalid mark volume" in item for item in report.hard_failures)


def test_zero_mark_volume_is_valid(tmp_path: Path) -> None:
    paths = _fixture(tmp_path)
    path = paths["raw"] / "candles" / "BTCUSDT_mark.csv"
    frame = pd.read_csv(path)
    frame.loc[:, ["volume", "quote_volume"]] = 0.0
    frame.to_csv(path, index=False)

    report = _audit(paths)

    assert report.passed is True, report.hard_failures


def test_stale_funding_fails_when_short_is_required(tmp_path: Path) -> None:
    paths = _fixture(tmp_path)
    path = paths["raw"] / "funding" / "bitcoin.csv"
    frame = pd.read_csv(path)
    frame = frame.loc[pd.to_datetime(frame["funding_time"], utc=True) <= pd.Timestamp("2026-11-12T16:00:00Z")]
    frame.to_csv(path, index=False)

    report = _audit(paths, required_short_assets={"bitcoin"})

    assert report.passed is False
    # The hard proof is the missing scheduled settlement, not the redundant
    # wall-clock age warning.
    assert any("settlement_coverage" in item for item in report.hard_failures)
    assert any("funding is stale" in item for item in report.warnings)


def test_all_funding_is_checked_for_complete_coverage_when_requested(
    tmp_path: Path,
) -> None:
    paths = _fixture(tmp_path)
    path = paths["raw"] / "funding" / "bitcoin.csv"
    frame = pd.read_csv(path)
    stale = pd.to_datetime(frame["funding_time"], utc=True) <= pd.Timestamp(
        "2026-11-12T16:00:00Z"
    )
    frame.loc[stale].to_csv(path, index=False)

    report = _audit(paths, require_all_funding_fresh=True)

    assert report.passed is False
    assert any("settlement_coverage" in item for item in report.hard_failures)


def test_non_monotonic_funding_fails(tmp_path: Path) -> None:
    paths = _fixture(tmp_path)
    path = paths["raw"] / "funding" / "bitcoin.csv"
    frame = pd.read_csv(path)
    frame = frame.iloc[[1, 0, 2, 3]]
    frame.to_csv(path, index=False)

    report = _audit(paths)

    assert report.passed is False
    assert any("not monotonic" in item for item in report.hard_failures)


def test_required_through_keeps_the_frozen_execution_boundary(
    tmp_path: Path,
) -> None:
    """A post-close monitor must not demand a settlement after the frozen run."""

    paths = _fixture(tmp_path)
    # The manifest snapshot was captured through the completed 00:00 bar.  A
    # settlement exactly on that boundary was fetched concurrently and is not
    # yet a complete public settlement at the snapshot cutoff.
    report = audit_derivatives_data(
        paths["raw"],
        paths["panel"],
        paths["symbol_map"],
        paths["manifest"],
        now=NOW,
        required_through=pd.Timestamp(
            "2026-11-13T23:59:59.999999Z"
        ).to_pydatetime(),
        min_panel_assets=1,
        required_funding_assets={"bitcoin"},
    )

    assert report.passed is True, report.hard_failures
    assert not any("settlement_coverage" in item for item in report.hard_failures)


def test_required_through_accepts_funding_published_after_the_frozen_boundary(
    tmp_path: Path,
) -> None:
    """A retrospective audit must not call cumulative later funding future."""

    paths = _fixture(tmp_path)
    path = paths["raw"] / "funding" / "bitcoin.csv"
    frame = pd.read_csv(path)
    extra = pd.DataFrame(
        {
            "symbol": ["BTCUSDT"],
            "funding_time": ["2026-11-14T00:00:00+00:00"],
            "funding_rate": [0.0001],
        }
    )
    pd.concat([frame, extra], ignore_index=True).to_csv(path, index=False)
    manifest_path = paths["raw"] / "funding_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["bitcoin"]["last"] = "2026-11-14T00:00:00+00:00"
    manifest["bitcoin"]["rows"] += 1
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    report = audit_derivatives_data(
        paths["raw"],
        paths["panel"],
        paths["symbol_map"],
        paths["manifest"],
        now=NOW,
        required_through=pd.Timestamp(
            "2026-11-13T22:59:59.999999Z"
        ).to_pydatetime(),
        min_panel_assets=1,
        required_funding_assets={"bitcoin"},
    )

    assert not any(
        item.startswith("funding.bitcoin.no_future:")
        for item in report.hard_failures
    )


def test_live_audit_still_rejects_funding_beyond_its_publication_grace(
    tmp_path: Path,
) -> None:
    """The frozen-boundary exception must not weaken pre-execution audits."""

    paths = _fixture(tmp_path)
    path = paths["raw"] / "funding" / "bitcoin.csv"
    frame = pd.read_csv(path)
    extra = pd.DataFrame(
        {
            "symbol": ["BTCUSDT"],
            "funding_time": ["2026-11-14T08:00:00+00:00"],
            "funding_rate": [0.0001],
        }
    )
    pd.concat([frame, extra], ignore_index=True).to_csv(path, index=False)
    manifest_path = paths["raw"] / "funding_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["bitcoin"]["last"] = "2026-11-14T08:00:00+00:00"
    manifest["bitcoin"]["rows"] += 1
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    report = _audit(paths, required_funding_assets={"bitcoin"})

    assert any(
        item.startswith("funding.bitcoin.no_future:")
        for item in report.hard_failures
    )


def test_missing_recent_funding_settlement_fails(tmp_path: Path) -> None:
    paths = _fixture(tmp_path)
    path = paths["raw"] / "funding" / "bitcoin.csv"
    frame = pd.read_csv(path)
    frame = frame.drop(index=1).reset_index(drop=True)
    frame.to_csv(path, index=False)

    report = _audit(paths, require_all_funding_fresh=True)

    assert report.passed is False
    assert any("funding gap" in item for item in report.hard_failures)


def test_required_funding_asset_must_cover_every_scheduled_settlement(
    tmp_path: Path,
) -> None:
    """A fresh last row cannot hide an omitted settlement earlier in the window."""

    paths = _fixture(tmp_path)
    path = paths["raw"] / "funding" / "bitcoin.csv"
    frame = pd.read_csv(path)
    frame = frame.drop(index=1).reset_index(drop=True)
    # Add the settlement that should have been published by the audit time so
    # the remaining failure is specifically the interior omission.
    frame = pd.concat(
        [
            frame,
            pd.DataFrame(
                {
                    "symbol": ["BTCUSDT"],
                    "funding_time": ["2026-11-14T00:00:00+00:00"],
                    "funding_rate": [0.0001],
                }
            ),
        ],
        ignore_index=True,
    ).sort_values("funding_time")
    frame.to_csv(path, index=False)

    report = _audit(
        paths,
        required_funding_assets={"bitcoin"},
    )

    assert report.passed is False
    assert any("settlement_coverage" in item for item in report.hard_failures)


def test_latest_panel_market_cap_must_be_finite(tmp_path: Path) -> None:
    paths = _fixture(tmp_path)
    frame = pd.read_csv(paths["panel"])
    latest = frame["date"] == "2026-11-13"
    frame.loc[latest, "market_cap"] = float("nan")
    frame.to_csv(paths["panel"], index=False)

    report = _audit(paths)

    assert report.passed is False
    assert any("latest market-cap" in item for item in report.hard_failures)


def test_contract_base_identity_must_match_the_symbol_map(tmp_path: Path) -> None:
    paths = _fixture(tmp_path)
    contracts = paths["raw"] / "contracts.json"
    payload = json.loads(contracts.read_text(encoding="utf-8"))
    payload[0]["baseCoin"] = "XBT"
    contracts.write_text(json.dumps(payload), encoding="utf-8")

    report = _audit(paths)

    assert report.passed is False
    assert any("base coin" in item for item in report.hard_failures)


def test_panel_symbol_drift_invalidates_a_stale_symbol_map(tmp_path: Path) -> None:
    paths = _fixture(tmp_path)
    panel = pd.read_csv(paths["panel"])
    latest = panel["date"] == "2026-11-13"
    panel.loc[latest & panel["coin_id"].eq("bitcoin"), "symbol"] = "BTX"
    panel.to_csv(paths["panel"], index=False)

    report = _audit(paths)

    assert report.passed is False
    assert any("panel symbol drift" in item for item in report.hard_failures)


def test_panel_missing_symbol_fails_closed(tmp_path: Path) -> None:
    paths = _fixture(tmp_path)
    panel = pd.read_csv(paths["panel"])
    latest = panel["date"] == "2026-11-13"
    panel.loc[latest & panel["coin_id"].eq("bitcoin"), "symbol"] = ""
    panel.to_csv(paths["panel"], index=False)

    report = _audit(paths)

    assert report.passed is False
    assert any("panel.valid_symbols" in item for item in report.hard_failures)


def test_non_normal_map_row_cannot_keep_a_tradeable_symbol(tmp_path: Path) -> None:
    paths = _fixture(tmp_path)
    frame = pd.read_csv(paths["symbol_map"])
    frame.loc[frame["coin_id"].eq("bitcoin"), "contract_status"] = "offline"
    frame.to_csv(paths["symbol_map"], index=False)

    report = _audit(paths)

    assert report.passed is False
    assert any("non-normal row" in item for item in report.hard_failures)


def test_ambiguous_symbol_mapping_fails(tmp_path: Path) -> None:
    paths = _fixture(tmp_path)
    frame = pd.read_csv(paths["symbol_map"])
    duplicate = frame.iloc[[0]].copy()
    duplicate.loc[:, "coin_id"] = "wrapped-bitcoin"
    duplicate.loc[:, "reason"] = "direct"
    pd.concat([frame, duplicate], ignore_index=True).to_csv(paths["symbol_map"], index=False)

    report = _audit(paths)

    assert report.passed is False
    assert any("ambiguous Bitget symbol" in item for item in report.hard_failures)


def test_panel_missing_last_completed_day_fails(tmp_path: Path) -> None:
    paths = _fixture(tmp_path)
    frame = pd.read_csv(paths["panel"])
    frame = frame.loc[frame["date"] != "2026-11-13"]
    frame.to_csv(paths["panel"], index=False)

    report = _audit(paths)

    assert report.passed is False
    assert any("panel does not reach the last completed UTC day" in item for item in report.hard_failures)


def test_historical_panel_day_accepts_a_later_complete_panel(tmp_path: Path) -> None:
    """A historical replay must not reject a newer, still-valid panel."""

    from datetime import date

    paths = _fixture(tmp_path)
    panel = pd.read_csv(paths["panel"])
    extra = panel.loc[panel["date"] == "2026-11-13"].copy()
    extra["date"] = "2026-11-14"
    pd.concat([panel, extra], ignore_index=True).to_csv(paths["panel"], index=False)

    report = audit_derivatives_data(
        paths["raw"],
        paths["panel"],
        paths["symbol_map"],
        paths["manifest"],
        now=datetime(2026, 11, 15, 2, 0, tzinfo=timezone.utc),
        historical_panel_day=date(2026, 11, 13),
        min_panel_assets=1,
    )

    assert report.passed is True, report.hard_failures
    assert report.summary["panel_audited_day"] == "2026-11-13"


def test_historical_panel_day_rejects_a_panel_that_starts_after_the_requested_day(
    tmp_path: Path,
) -> None:
    from datetime import date

    paths = _fixture(tmp_path)
    panel = pd.read_csv(paths["panel"])
    panel = panel.loc[panel["date"] == "2026-11-13"]
    panel["date"] = "2026-11-14"
    panel.to_csv(paths["panel"], index=False)

    report = audit_derivatives_data(
        paths["raw"],
        paths["panel"],
        paths["symbol_map"],
        paths["manifest"],
        now=datetime(2026, 11, 15, 2, 0, tzinfo=timezone.utc),
        historical_panel_day=date(2026, 11, 13),
        min_panel_assets=1,
    )

    assert report.passed is False
    assert any("historical day" in item for item in report.hard_failures)


def test_historical_panel_day_uses_that_days_completed_mark_close(tmp_path: Path) -> None:
    """Historical marks are judged at the requested close, not wall-clock now."""

    from datetime import date

    paths = _fixture(tmp_path)
    mark = paths["raw"] / "candles" / "BTCUSDT_mark.csv"
    frame = pd.read_csv(mark)
    extra = frame.loc[frame["open_time"] == "2026-11-13T23:00:00+00:00"].copy()
    extra["open_time"] = "2026-11-14T23:00:00+00:00"
    pd.concat([frame, extra], ignore_index=True).to_csv(mark, index=False)

    report = audit_derivatives_data(
        paths["raw"],
        paths["panel"],
        paths["symbol_map"],
        paths["manifest"],
        now=datetime(2026, 11, 15, 2, 0, tzinfo=timezone.utc),
        historical_panel_day=date(2026, 11, 13),
        min_panel_assets=1,
    )

    assert report.passed is True, report.hard_failures
    assert report.summary["required_through"] == "2026-11-14T00:00:00+00:00"


def test_historical_panel_day_ignores_funding_published_after_its_boundary(
    tmp_path: Path,
) -> None:
    """Archived funding rows are history, not "future" data for a replay."""

    from datetime import date

    paths = _fixture(tmp_path)
    path = paths["raw"] / "funding" / "bitcoin.csv"
    frame = pd.read_csv(path)
    future = pd.DataFrame(
        {
            "symbol": ["BTCUSDT"],
            "funding_time": ["2026-11-14T08:00:00+00:00"],
            "funding_rate": [0.0001],
        }
    )
    pd.concat([frame, future], ignore_index=True).to_csv(path, index=False)
    manifest_path = paths["raw"] / "funding_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["bitcoin"]["last"] = "2026-11-14T08:00:00+00:00"
    manifest["bitcoin"]["rows"] += 1
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    report = audit_derivatives_data(
        paths["raw"],
        paths["panel"],
        paths["symbol_map"],
        paths["manifest"],
        now=datetime(2026, 11, 15, 2, 0, tzinfo=timezone.utc),
        historical_panel_day=date(2026, 11, 13),
        min_panel_assets=1,
    )

    assert not any(item.startswith("funding.bitcoin.no_future:") for item in report.hard_failures)


def test_required_short_leverage_must_be_supported_by_the_venue(tmp_path: Path) -> None:
    paths = _fixture(tmp_path)
    contract_path = paths["raw"] / "contracts.json"
    contracts = json.loads(contract_path.read_text(encoding="utf-8"))
    contracts[0]["maxLever"] = "3"
    contract_path.write_text(json.dumps(contracts), encoding="utf-8")

    report = _audit(
        paths,
        required_short_assets={"bitcoin"},
        required_leverage=4.0,
    )

    assert report.passed is False
    assert any("leverage" in item and "bitcoin" in item for item in report.hard_failures)


def test_required_leverage_is_checked_for_every_target_asset(tmp_path: Path) -> None:
    paths = _fixture(tmp_path)
    contract_path = paths["raw"] / "contracts.json"
    contracts = json.loads(contract_path.read_text(encoding="utf-8"))
    contracts[0]["maxLever"] = "3"
    contract_path.write_text(json.dumps(contracts), encoding="utf-8")

    report = _audit(
        paths,
        required_leverage_assets={"bitcoin"},
        required_leverage=4.0,
    )

    assert report.passed is False
    assert any(
        item.startswith("contracts.bitcoin.required_leverage:")
        for item in report.hard_failures
    )


@pytest.mark.parametrize('content', [
    None, 'signal_date,asset\n', 'signal_date,asset,target_weight\n2026-12-20,bitcoin,NaN\n',
    'signal_date,asset,target_weight\n2026-12-20,bitcoin,0.2\nbad,near,0.2\n',
    'signal_date,asset,target_weight\n2026-12-20,bitcoin,0.2\n2026-12-20,BITCOIN,0.2\n',
    'signal_date,asset,target_weight\n0,bitcoin,0.1\n',
])
def test_malformed_target_evidence_is_not_a_cash_book(tmp_path, content) -> None:
    from scripts.audit_derivatives_data import _target_assets

    path = tmp_path / 'targets.csv'
    if content is not None:
        path.write_text(content)
    with pytest.raises(SystemExit, match='targets file'):
        _target_assets(path)
    path.write_text('signal_date,asset,target_weight\n')
    assert _target_assets(path) == set()


def test_target_asset_reader_covers_latest_longs_and_shorts_separately(tmp_path: Path) -> None:
    from scripts.audit_derivatives_data import _required_short_assets, _target_assets

    targets = tmp_path / "targets.csv"
    pd.DataFrame(
        [
            {"signal_date": "2026-11-12", "asset": "old", "target_weight": -0.25},
            {"signal_date": "2026-11-13", "asset": "bitcoin", "target_weight": 0.75},
            {"signal_date": "2026-11-13", "asset": "near", "target_weight": -0.50},
        ]
    ).to_csv(targets, index=False)

    assert _target_assets(targets) == {"bitcoin", "near"}
    assert _required_short_assets(targets) == {"near"}


def test_required_leverage_asset_without_a_live_mapping_fails_closed(tmp_path: Path) -> None:
    paths = _fixture(tmp_path)

    report = _audit(
        paths,
        required_leverage_assets={"ethereum"},
        required_leverage=4.0,
    )

    assert report.passed is False
    assert any(
        "required_leverage" in item and "ethereum" in item
        for item in report.hard_failures
    )


def test_required_funding_freshness_is_informational_when_calendar_is_complete(
    tmp_path: Path,
) -> None:
    """A complete settlement calendar is the hard gate; wall-clock age is a warning.

    At 01:05 UTC the newest normal 8h settlement (00:00) is legitimately only
    minutes old in a freshly downloaded tree, but at 08:59 UTC it can look
    older than the declared interval while still being the newest settlement
    the provider should have published.  The audit must not call that a second
    hard failure after proving every scheduled row exists.
    """

    paths = _fixture(tmp_path)
    path = paths["raw"] / "funding" / "bitcoin.csv"
    frame = pd.read_csv(path)
    frame = pd.concat(
        [
            frame,
            pd.DataFrame(
                {
                    "symbol": ["BTCUSDT"],
                    "funding_time": ["2026-11-14T00:00:00+00:00"],
                    "funding_rate": [0.0001],
                }
            ),
        ],
        ignore_index=True,
    ).sort_values("funding_time")
    frame.to_csv(path, index=False)
    manifest_path = paths["raw"] / "funding_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["bitcoin"]["last"] = "2026-11-14 00:00:00+00:00"
    manifest["bitcoin"]["rows"] = len(frame)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    publication_path = paths["raw"] / "funding_publication.json"
    publication = json.loads(publication_path.read_text(encoding="utf-8"))
    entry = publication["assets"]["bitcoin"]
    entry["funding_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    entry["funding_last"] = "2026-11-14 00:00:00+00:00"
    entry["history_last"] = "2026-11-14 00:00:00+00:00"
    entry["current_settlement_time"] = "2026-11-14 00:00:00+00:00"
    entry["publication_lag_seconds"] = 3900.0
    entry["history_lag_seconds"] = 3600.0
    publication_path.write_text(json.dumps(publication), encoding="utf-8")

    report = audit_derivatives_data(
        paths["raw"],
        paths["panel"],
        paths["symbol_map"],
        paths["manifest"],
        now=datetime(2026, 11, 14, 8, 59, tzinfo=timezone.utc),
        min_panel_assets=1,
        required_funding_assets={"bitcoin"},
        funding_stale_hours=1.0,
    )

    assert report.passed is True
    stale_checks = [
        item for item in report.warnings if item.startswith("funding.bitcoin.fresh:")
    ]
    assert stale_checks, report.warnings
    assert not any("settlement_coverage" in item for item in report.hard_failures)


def test_funding_file_symbol_must_match_the_mapped_contract(tmp_path: Path) -> None:
    paths = _fixture(tmp_path)
    path = paths["raw"] / "funding" / "bitcoin.csv"
    frame = pd.read_csv(path)
    frame["symbol"] = "ETHUSDT"
    frame.to_csv(path, index=False)

    report = _audit(paths, required_funding_assets={"bitcoin"})

    assert report.passed is False
    assert any("funding.bitcoin.symbol" in item for item in report.hard_failures)


def test_symbol_map_funding_interval_must_match_the_contract(tmp_path: Path) -> None:
    paths = _fixture(tmp_path)
    symbol_map = pd.read_csv(paths["symbol_map"])
    symbol_map.loc[symbol_map["coin_id"] == "bitcoin", "fund_interval"] = 4
    symbol_map.to_csv(paths["symbol_map"], index=False)

    report = _audit(paths)

    assert report.passed is False
    assert any("fund_interval_matches" in item for item in report.hard_failures)


def test_absurd_funding_rate_is_rejected(tmp_path: Path) -> None:
    paths = _fixture(tmp_path)
    path = paths["raw"] / "funding" / "bitcoin.csv"
    frame = pd.read_csv(path)
    frame.loc[0, "funding_rate"] = 0.50
    frame.to_csv(path, index=False)

    report = _audit(paths, required_funding_assets={"bitcoin"})

    assert report.passed is False
    assert any("rate_sanity" in item for item in report.hard_failures)


def test_funding_timestamp_grid_must_match_the_declared_interval(tmp_path: Path) -> None:
    paths = _fixture(tmp_path)
    path = paths["raw"] / "funding" / "bitcoin.csv"
    frame = pd.read_csv(path)
    frame = pd.concat(
        [
            frame,
            pd.DataFrame(
                {
                    "symbol": ["BTCUSDT"],
                    "funding_time": ["2026-11-13T04:00:00+00:00"],
                    "funding_rate": [0.0001],
                }
            ),
        ],
        ignore_index=True,
    ).sort_values("funding_time")
    frame.to_csv(path, index=False)

    report = _audit(paths, require_all_funding_fresh=True)

    assert report.passed is False
    assert any("observed_gap_grid" in item for item in report.hard_failures)


def test_funding_interval_history_rejects_eight_hour_rows_for_declared_four(
    tmp_path: Path,
) -> None:
    paths = _fixture(tmp_path)
    symbol_map = pd.read_csv(paths["symbol_map"])
    symbol_map.loc[symbol_map["coin_id"] == "bitcoin", "fund_interval"] = 4
    symbol_map.to_csv(paths["symbol_map"], index=False)
    contracts_path = paths["raw"] / "contracts.json"
    contracts = json.loads(contracts_path.read_text(encoding="utf-8"))
    contracts[0]["fundInterval"] = "4"
    contracts_path.write_text(json.dumps(contracts), encoding="utf-8")

    report = _audit(paths)

    assert report.passed is False
    assert any("funding.bitcoin.interval_history" in item for item in report.hard_failures)


def test_funding_interval_history_rejects_four_hour_rows_for_declared_eight(
    tmp_path: Path,
) -> None:
    paths = _fixture(tmp_path)
    path = paths["raw"] / "funding" / "bitcoin.csv"
    frame = pd.read_csv(path)
    frame = pd.concat(
        [
            frame,
            pd.DataFrame(
                {
                    "symbol": ["BTCUSDT"],
                    "funding_time": ["2026-11-13T04:00:00+00:00"],
                    "funding_rate": [0.0001],
                }
            ),
        ],
        ignore_index=True,
    ).sort_values("funding_time")
    frame.to_csv(path, index=False)

    report = _audit(paths)

    assert report.passed is False
    assert any("funding.bitcoin.interval_history" in item for item in report.hard_failures)


def test_funding_interval_history_checks_older_than_the_recent_gap_window(
    tmp_path: Path,
) -> None:
    paths = _fixture(tmp_path)
    symbol_map = pd.read_csv(paths["symbol_map"])
    symbol_map.loc[symbol_map["coin_id"] == "bitcoin", "fund_interval"] = 4
    symbol_map.to_csv(paths["symbol_map"], index=False)
    contracts_path = paths["raw"] / "contracts.json"
    contracts = json.loads(contracts_path.read_text(encoding="utf-8"))
    contracts[0]["fundInterval"] = "4"
    contracts_path.write_text(json.dumps(contracts), encoding="utf-8")

    old_eight_hour = pd.date_range(
        "2026-09-01T00:00:00Z", "2026-09-30T20:00:00Z", freq="8h"
    )
    recent_four_hour = pd.date_range(
        "2026-10-01T00:00:00Z", "2026-11-13T16:00:00Z", freq="4h"
    )
    times = old_eight_hour.append(recent_four_hour)
    pd.DataFrame(
        {
            "symbol": "BTCUSDT",
            "funding_time": times,
            "funding_rate": 0.0001,
        }
    ).to_csv(paths["raw"] / "funding" / "bitcoin.csv", index=False)
    manifest_path = paths["raw"] / "funding_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["bitcoin"]["first"] = str(times[0])
    manifest["bitcoin"]["last"] = str(times[-1])
    manifest["bitcoin"]["rows"] = len(times)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    report = _audit(paths)

    assert report.passed is False
    assert any("funding.bitcoin.interval_history" in item for item in report.hard_failures)


def test_funding_audit_summary_records_the_observed_cadence(tmp_path: Path) -> None:
    paths = _fixture(tmp_path)

    report = _audit(paths)

    assert report.passed is True
    assert report.summary["funding"]["bitcoin"]["observed_interval_hours"] == 8.0
    assert report.summary["funding"]["bitcoin"]["interval_matches_contract"] is True



def test_required_funding_needs_matching_publication_evidence(tmp_path: Path) -> None:
    paths = _fixture(tmp_path)
    (paths["raw"] / "funding_publication.json").unlink()

    report = _audit(paths, required_funding_assets={"bitcoin"})

    assert report.passed is False
    assert any(
        "funding.bitcoin.publication_evidence" in item
        for item in report.hard_failures
    )


def test_publication_evidence_cannot_predate_latest_settlement(
    tmp_path: Path,
) -> None:
    paths = _fixture(tmp_path)
    publication_path = paths["raw"] / "funding_publication.json"
    publication = json.loads(publication_path.read_text(encoding="utf-8"))
    publication["assets"]["bitcoin"]["verified_at"] = "2026-11-13T15:00:00+00:00"
    publication["assets"]["bitcoin"]["publication_lag_seconds"] = -3600.0
    publication_path.write_text(json.dumps(publication), encoding="utf-8")

    report = _audit(paths, required_funding_assets={"bitcoin"})

    assert report.passed is False
    assert any(
        "funding.bitcoin.publication_time" in item
        for item in report.hard_failures
    )


def test_publication_evidence_rejects_a_current_rate_conflict(
    tmp_path: Path,
) -> None:
    paths = _fixture(tmp_path)
    publication_path = paths["raw"] / "funding_publication.json"
    publication = json.loads(publication_path.read_text(encoding="utf-8"))
    entry = publication["assets"]["bitcoin"]
    entry["rate_relation"] = "conflict"
    entry["current_funding_rate"] = 0.0009
    publication_path.write_text(json.dumps(publication), encoding="utf-8")

    report = _audit(paths, required_funding_assets={"bitcoin"})

    assert report.passed is False
    assert any(
        "funding.bitcoin.publication_rate" in item
        for item in report.hard_failures
    )


def test_current_publication_cannot_certify_an_absent_funding_rate(tmp_path: Path) -> None:
    paths = _fixture(tmp_path)
    path = paths["raw"] / "funding_publication.json"
    publication = json.loads(path.read_text())
    entry = publication["assets"]["bitcoin"]
    entry.update(latest_source="current_fund_rate", current_funding_rate=None, rate_relation="fallback")
    path.write_text(json.dumps(publication))
    report = _audit(paths, required_funding_assets={"bitcoin"})
    assert not report.passed
    assert any("funding.bitcoin.publication" in item for item in report.hard_failures)


def test_publication_evidence_must_match_the_funding_file_hash(tmp_path: Path) -> None:
    paths = _fixture(tmp_path)
    publication_path = paths["raw"] / "funding_publication.json"
    publication = json.loads(publication_path.read_text(encoding="utf-8"))
    publication["assets"]["bitcoin"]["funding_sha256"] = "0" * 64
    publication_path.write_text(json.dumps(publication), encoding="utf-8")

    report = _audit(paths, required_funding_assets={"bitcoin"})

    assert report.passed is False
    assert any(
        "funding.bitcoin.publication_hash" in item
        for item in report.hard_failures
    )


def test_required_empty_funding_file_fails_closed_without_crashing(
    tmp_path: Path,
) -> None:
    paths = _fixture(tmp_path)
    path = paths["raw"] / "funding" / "bitcoin.csv"
    pd.DataFrame(columns=["symbol", "funding_time", "funding_rate"]).to_csv(
        path, index=False
    )
    publication_path = paths["raw"] / "funding_publication.json"
    publication = json.loads(publication_path.read_text(encoding="utf-8"))
    publication["assets"]["bitcoin"]["funding_sha256"] = hashlib.sha256(
        path.read_bytes()
    ).hexdigest()
    publication_path.write_text(json.dumps(publication), encoding="utf-8")

    report = _audit(paths, required_funding_assets={"bitcoin"})

    assert report.passed is False
    assert any(
        "funding.bitcoin.publication_evidence" in item
        for item in report.hard_failures
    )


def test_publication_evidence_uses_observation_clock_not_market_evaluation_clock(
    tmp_path: Path,
) -> None:
    paths = _fixture(tmp_path)
    mark_path = paths["raw"] / "candles" / "BTCUSDT_mark.csv"
    marks = pd.read_csv(mark_path)
    mark_times = pd.to_datetime(marks["open_time"], utc=True)
    marks.loc[
        mark_times <= pd.Timestamp("2026-11-14T00:00:00Z")
    ].to_csv(mark_path, index=False)
    publication_path = paths["raw"] / "funding_publication.json"
    publication = json.loads(publication_path.read_text(encoding="utf-8"))
    entry = publication["assets"]["bitcoin"]
    entry["verified_at"] = "2026-11-14T01:00:00+00:00"
    entry["publication_lag_seconds"] = 32400.0
    publication_path.write_text(json.dumps(publication), encoding="utf-8")

    report = audit_derivatives_data(
        paths["raw"],
        paths["panel"],
        paths["symbol_map"],
        paths["manifest"],
        now=datetime(2026, 11, 14, 0, 30, tzinfo=timezone.utc),
        publication_now=datetime(2026, 11, 14, 2, 0, tzinfo=timezone.utc),
        min_panel_assets=1,
        required_funding_assets={"bitcoin"},
    )

    assert report.passed is True, report.hard_failures
    assert not any(
        "publication_time" in item for item in report.hard_failures
    )


def test_provenance_fingerprint_is_independent_of_audit_clock_and_manifest_bytes(
    tmp_path: Path,
) -> None:
    """A read-only re-audit must not change the data identity it reports."""

    from datetime import date, datetime, timezone
    from atlas20.derivatives.data_audit import audit_derivatives_data

    paths = _fixture(tmp_path)
    manifest_path = paths["manifest"]
    manifest_path.write_text(json.dumps({"data_fingerprint": "sha256:example"}), encoding="utf-8")
    first = audit_derivatives_data(
        paths["raw"],
        paths["panel"],
        paths["symbol_map"],
        manifest_path,
        now=datetime(2026, 11, 14, 1, 5, tzinfo=timezone.utc),
        expected_panel_day=date(2026, 11, 13),
        required_leverage=4.0,
    )
    first_fingerprint = first.provenance["fingerprint"]
    first_manifest_sha = first.provenance.get("manifest_sha256")

    # Reformatting the manifest changes its bytes but not the data inputs.
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest_path.write_text(
        json.dumps(payload, indent=4, sort_keys=False) + "\n",
        encoding="utf-8",
    )
    second = audit_derivatives_data(
        paths["raw"],
        paths["panel"],
        paths["symbol_map"],
        manifest_path,
        now=datetime(2026, 11, 14, 1, 5, tzinfo=timezone.utc),
        expected_panel_day=date(2026, 11, 13),
        required_leverage=4.0,
    )

    assert second.provenance["fingerprint"] == first_fingerprint
    audit_manifest_after = second.provenance.get("manifest_sha256")
    assert first_manifest_sha is not None
    assert audit_manifest_after is not None
    assert audit_manifest_after != first_manifest_sha


def test_provenance_fingerprint_is_independent_of_the_audit_time(tmp_path: Path) -> None:
    """Wall-clock fields in the audit payload are not data provenance."""

    from datetime import date, datetime, timezone
    from atlas20.derivatives.data_audit import audit_derivatives_data

    paths = _fixture(tmp_path)
    paths["manifest"].write_text(json.dumps({"data_fingerprint": "sha256:example"}), encoding="utf-8")
    first = audit_derivatives_data(
        paths["raw"],
        paths["panel"],
        paths["symbol_map"],
        paths["manifest"],
        now=datetime(2026, 11, 14, 1, 5, tzinfo=timezone.utc),
        expected_panel_day=date(2026, 11, 13),
        required_leverage=4.0,
    )
    second = audit_derivatives_data(
        paths["raw"],
        paths["panel"],
        paths["symbol_map"],
        paths["manifest"],
        now=datetime(2026, 11, 14, 3, 5, tzinfo=timezone.utc),
        expected_panel_day=date(2026, 11, 13),
        required_leverage=4.0,
    )

    assert second.provenance["fingerprint"] == first.provenance["fingerprint"]


def test_provenance_fingerprint_is_independent_of_raw_dir_path_spelling(
    tmp_path: Path,
) -> None:
    """The same snapshot must have one identity across finalize and execute."""

    from datetime import date, datetime, timezone
    from atlas20.derivatives.data_audit import audit_derivatives_data

    paths = _fixture(tmp_path)
    paths["manifest"].write_text(
        json.dumps({"data_fingerprint": "sha256:example"}),
        encoding="utf-8",
    )
    import os

    previous_cwd = Path.cwd()
    os.chdir(tmp_path)
    try:
        relative_raw = paths["raw"].relative_to(tmp_path)
        relative_panel = paths["panel"].relative_to(tmp_path)
        relative_symbol_map = paths["symbol_map"].relative_to(tmp_path)
        relative_manifest = paths["manifest"].relative_to(tmp_path)
        first = audit_derivatives_data(
            relative_raw,
            relative_panel,
            relative_symbol_map,
            relative_manifest,
            now=datetime(2026, 11, 14, 1, 5, tzinfo=timezone.utc),
            expected_panel_day=date(2026, 11, 13),
            required_leverage=4.0,
        )
        second = audit_derivatives_data(
            paths["raw"].resolve(),
            paths["panel"],
            paths["symbol_map"],
            paths["manifest"],
            now=datetime(2026, 11, 14, 1, 5, tzinfo=timezone.utc),
            expected_panel_day=date(2026, 11, 13),
            required_leverage=4.0,
        )
    finally:
        os.chdir(previous_cwd)

    assert first.provenance["files"] == second.provenance["files"]
    assert first.provenance["fingerprint"] == second.provenance["fingerprint"]


def _future_listing_fixture(tmp_path: Path, *, old_tail_missing: bool = False):
    paths = _fixture(tmp_path)
    symbol_map = pd.read_csv(paths["symbol_map"])
    new = symbol_map.iloc[[0]].copy()
    for column, value in {
        "coin_id": "new-coin", "panel_symbol": "NEW", "bitget_symbol": "NEWUSDT",
        "base_coin": "NEW", "fund_interval": 8,
    }.items():
        new[column] = value
    pd.concat([symbol_map, new], ignore_index=True).to_csv(paths["symbol_map"], index=False)
    contracts = json.loads((paths["raw"] / "contracts.json").read_text())
    contract = dict(contracts[0])
    contract.update({"symbol": "NEWUSDT", "baseCoin": "NEW"})
    (paths["raw"] / "contracts.json").write_text(json.dumps([*contracts, contract]))
    index = pd.date_range("2026-11-14T03:00:00Z", periods=3, freq="h")
    frame = pd.DataFrame({
        "open_time": index, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0,
        "volume": 10.0, "quote_volume": 1000.0,
    })
    frame.to_csv(paths["raw"] / "candles" / "NEWUSDT_mark.csv", index=False)
    funding = pd.read_csv(paths["raw"] / "funding" / "bitcoin.csv")
    funding["symbol"] = "NEWUSDT"
    funding.to_csv(paths["raw"] / "funding" / "new-coin.csv", index=False)
    if old_tail_missing:
        btc = pd.read_csv(paths["raw"] / "candles" / "BTCUSDT_mark.csv")
        btc.iloc[:-3].to_csv(paths["raw"] / "candles" / "BTCUSDT_mark.csv", index=False)
    return paths


def test_historical_audit_does_not_require_marks_before_observed_coverage(tmp_path) -> None:
    paths = _future_listing_fixture(tmp_path)
    report = _audit(paths, historical_panel_day=pd.Timestamp("2026-11-13").date())

    assert not any(item.startswith("marks.new-coin.") for item in report.hard_failures)
    assert not any(item.startswith("funding.new-coin.") for item in report.hard_failures)
    assert report.summary["historical_assets_without_mark_coverage"] == ["new-coin"]
    assert not any(item.startswith("marks.bitcoin.last_bar") for item in report.hard_failures)


def test_historical_audit_keeps_an_old_assets_missing_tail_as_a_failure(tmp_path) -> None:
    paths = _future_listing_fixture(tmp_path, old_tail_missing=True)
    report = _audit(paths, historical_panel_day=pd.Timestamp("2026-11-13").date())

    assert any(item.startswith("marks.bitcoin.last_bar") for item in report.hard_failures)


def test_historical_audit_includes_a_mark_starting_on_the_last_required_bar(tmp_path) -> None:
    paths = _future_listing_fixture(tmp_path)
    path = paths["raw"] / "candles" / "NEWUSDT_mark.csv"
    marks = pd.read_csv(path)
    marks["open_time"] = pd.date_range(
        "2026-11-13T23:00:00Z", periods=len(marks), freq="h"
    ).astype(str)
    marks.to_csv(path, index=False)

    report = _audit(paths, historical_panel_day=pd.Timestamp("2026-11-13").date())

    assert report.summary["historical_assets_without_mark_coverage"] == []
    assert not any(item.startswith("marks.new-coin.") for item in report.hard_failures)
    assert not any(item.startswith("marks.new-coin.required_bar") for item in report.hard_failures)


def test_live_audit_does_not_apply_the_historical_listing_boundary(tmp_path) -> None:
    paths = _future_listing_fixture(tmp_path)
    report = _audit(paths)

    assert report.summary["historical_assets_without_mark_coverage"] == []
    assert any(item.startswith("marks.new-coin.no_future") for item in report.hard_failures)


def test_prefill_execution_utc_requires_0000_funding_and_still_rejects_future_rows(
    tmp_path: Path,
) -> None:
    """08:22 pre-fill audit aligned to 01:05 UTC must demand the 00:00 UTC settlement."""

    from datetime import time
    from scripts.audit_derivatives_data import _required_through_for_execution

    paths = _fixture(tmp_path)
    prefill_now = pd.Timestamp("2026-11-14T00:22:00Z").to_pydatetime()
    required_through = _required_through_for_execution(prefill_now, time(1, 5))
    assert required_through == pd.Timestamp("2026-11-14T01:05:00Z").to_pydatetime()

    # Fixture funding stops at 2026-11-13 16:00Z -> must fail settlement_coverage for 00:00Z.
    report = audit_derivatives_data(
        paths["raw"],
        paths["panel"],
        paths["symbol_map"],
        paths["manifest"],
        now=prefill_now,
        required_through=required_through,
        min_panel_assets=1,
        required_funding_assets={"bitcoin"},
    )
    assert report.passed is False
    assert any(
        item.startswith("funding.bitcoin.settlement_coverage:")
        for item in report.hard_failures
    )

    # A bogus future funding timestamp (08:00Z) must still fail no_future when required_through >= now.
    path = paths["raw"] / "funding" / "bitcoin.csv"
    frame = pd.read_csv(path)
    extra = pd.DataFrame(
        {
            "symbol": ["BTCUSDT", "BTCUSDT"],
            "funding_time": [
                "2026-11-14T00:00:00+00:00",
                "2026-11-14T08:00:00+00:00",
            ],
            "funding_rate": [0.0001, 0.0002],
        }
    )
    pd.concat([frame, extra], ignore_index=True).to_csv(path, index=False)
    future_report = audit_derivatives_data(
        paths["raw"],
        paths["panel"],
        paths["symbol_map"],
        paths["manifest"],
        now=prefill_now,
        required_through=required_through,
        min_panel_assets=1,
        required_funding_assets={"bitcoin"},
    )
    assert any(
        item.startswith("funding.bitcoin.no_future:")
        for item in future_report.hard_failures
    )


def test_snapshot_proven_funding_cadence_change_4h_to_1h_passes(
    tmp_path: Path,
) -> None:
    """Reproduces 2026-12-12 BTWUSDT: Bitget switched 4h -> 1h during extreme funding."""
    paths = _fixture(tmp_path)
    snap_dir = paths["raw"] / "contract_snapshots"
    snap_dir.mkdir(parents=True, exist_ok=True)
    contracts = json.loads((paths["raw"] / "contracts.json").read_text(encoding="utf-8"))
    # Historical snapshot records 4h, current snapshot records 1h.
    old_contracts = [dict(row, fundInterval="4") for row in contracts]
    (snap_dir / "contracts_20261112T000000Z.json").write_text(
        json.dumps({"contracts": old_contracts}), encoding="utf-8"
    )
    new_contracts = [dict(row, fundInterval="1") for row in contracts]
    (paths["raw"] / "contracts.json").write_text(
        json.dumps(new_contracts), encoding="utf-8"
    )
    symbol_map = pd.read_csv(paths["symbol_map"])
    symbol_map.loc[symbol_map["coin_id"] == "bitcoin", "fund_interval"] = 1
    symbol_map.to_csv(paths["symbol_map"], index=False)

    old_4h = pd.date_range("2026-11-10T00:00:00Z", "2026-11-13T08:00:00Z", freq="4h")
    new_1h = pd.date_range("2026-11-13T09:00:00Z", "2026-11-13T16:00:00Z", freq="1h")
    times = old_4h.append(new_1h)
    funding_path = paths["raw"] / "funding" / "bitcoin.csv"
    pd.DataFrame(
        {"symbol": "BTCUSDT", "funding_time": times, "funding_rate": -0.001}
    ).to_csv(funding_path, index=False)
    manifest_path = paths["raw"] / "funding_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["bitcoin"]["first"] = str(times[0])
    manifest["bitcoin"]["last"] = str(times[-1])
    manifest["bitcoin"]["rows"] = len(times)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    report = _audit(paths)

    assert report.passed is True, report.hard_failures
    assert report.summary["funding"]["bitcoin"]["observed_interval_hours"] == 1.0
    assert report.summary["funding"]["bitcoin"]["interval_matches_contract"] is True


def test_snapshot_proven_cadence_change_still_rejects_missing_settlement(
    tmp_path: Path,
) -> None:
    """Having 4h and 1h snapshots must not hide a missed settlement inside the 1h regime."""
    paths = _fixture(tmp_path)
    snap_dir = paths["raw"] / "contract_snapshots"
    snap_dir.mkdir(parents=True, exist_ok=True)
    contracts = json.loads((paths["raw"] / "contracts.json").read_text(encoding="utf-8"))
    (snap_dir / "contracts_20261112T000000Z.json").write_text(
        json.dumps({"contracts": [dict(row, fundInterval="4") for row in contracts]}),
        encoding="utf-8",
    )
    (paths["raw"] / "contracts.json").write_text(
        json.dumps([dict(row, fundInterval="1") for row in contracts]), encoding="utf-8"
    )
    symbol_map = pd.read_csv(paths["symbol_map"])
    symbol_map.loc[symbol_map["coin_id"] == "bitcoin", "fund_interval"] = 1
    symbol_map.to_csv(paths["symbol_map"], index=False)

    old_4h = pd.date_range("2026-11-10T00:00:00Z", "2026-11-13T08:00:00Z", freq="4h")
    # Missing 11:00Z creates a 2h gap not in {1, 4}.
    new_1h = pd.DatetimeIndex(
        [
            "2026-11-13T09:00:00Z",
            "2026-11-13T10:00:00Z",
            "2026-11-13T12:00:00Z",
            "2026-11-13T13:00:00Z",
            "2026-11-13T14:00:00Z",
            "2026-11-13T15:00:00Z",
            "2026-11-13T16:00:00Z",
        ]
    )
    times = old_4h.append(new_1h)
    funding_path = paths["raw"] / "funding" / "bitcoin.csv"
    pd.DataFrame(
        {"symbol": "BTCUSDT", "funding_time": times, "funding_rate": -0.001}
    ).to_csv(funding_path, index=False)
    manifest_path = paths["raw"] / "funding_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["bitcoin"]["first"] = str(times[0])
    manifest["bitcoin"]["last"] = str(times[-1])
    manifest["bitcoin"]["rows"] = len(times)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    report = _audit(paths)

    assert report.passed is False
    assert any("funding.bitcoin.interval_history" in item for item in report.hard_failures)


def test_snapshot_proven_funding_cadence_return_1h_to_4h_passes(
    tmp_path: Path,
) -> None:
    """When Bitget returns a contract from 1h back to 4h, the 4h->1h->4h history passes."""
    paths = _fixture(tmp_path)
    snap_dir = paths["raw"] / "contract_snapshots"
    snap_dir.mkdir(parents=True, exist_ok=True)
    contracts = json.loads((paths["raw"] / "contracts.json").read_text(encoding="utf-8"))
    (snap_dir / "contracts_20261112T000000Z.json").write_text(
        json.dumps({"contracts": [dict(row, fundInterval="1") for row in contracts]}),
        encoding="utf-8",
    )
    (paths["raw"] / "contracts.json").write_text(
        json.dumps([dict(row, fundInterval="4") for row in contracts]), encoding="utf-8"
    )
    symbol_map = pd.read_csv(paths["symbol_map"])
    symbol_map.loc[symbol_map["coin_id"] == "bitcoin", "fund_interval"] = 4
    symbol_map.to_csv(paths["symbol_map"], index=False)

    seg1 = pd.date_range("2026-11-10T00:00:00Z", "2026-11-12T08:00:00Z", freq="4h")
    seg2 = pd.date_range("2026-11-12T09:00:00Z", "2026-11-12T16:00:00Z", freq="1h")
    seg3 = pd.date_range("2026-11-12T20:00:00Z", "2026-11-13T16:00:00Z", freq="4h")
    times = seg1.append(seg2).append(seg3)
    funding_path = paths["raw"] / "funding" / "bitcoin.csv"
    pd.DataFrame(
        {"symbol": "BTCUSDT", "funding_time": times, "funding_rate": -0.001}
    ).to_csv(funding_path, index=False)
    manifest_path = paths["raw"] / "funding_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["bitcoin"]["first"] = str(times[0])
    manifest["bitcoin"]["last"] = str(times[-1])
    manifest["bitcoin"]["rows"] = len(times)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    report = _audit(paths)

    assert report.passed is True, report.hard_failures
    assert report.summary["funding"]["bitcoin"]["observed_interval_hours"] == 4.0
    assert report.summary["funding"]["bitcoin"]["interval_matches_contract"] is True


def test_market_candle_audit_detects_corrupt_ohlc_and_records_market_fingerprint(
    tmp_path: Path,
) -> None:
    paths = _fixture(tmp_path)
    mark_path = paths["raw"] / "candles" / "BTCUSDT_mark.csv"
    market_path = paths["raw"] / "candles" / "BTCUSDT_market.csv"
    frame = pd.read_csv(mark_path)
    frame.to_csv(market_path, index=False)

    clean = _audit(paths)
    assert clean.passed is True, clean.hard_failures
    assert "candles/BTCUSDT_market.csv" in clean.provenance["market_files"]
    assert clean.provenance["market_fingerprint"].startswith("sha256:")

    # Corrupt OHLC on *_market.csv must fail closed.
    bad = frame.copy()
    bad.loc[0, "low"] = 200.0
    bad.to_csv(market_path, index=False)
    corrupt = _audit(paths)
    assert corrupt.passed is False
    assert any("marks.bitcoin.market.ohlc" in item for item in corrupt.hard_failures)


def test_audit_cli_target_assets_ignore_flat_close_rows(tmp_path: Path) -> None:
    from scripts.audit_derivatives_data import _required_short_assets, _target_assets

    targets = tmp_path / "oos_targets.csv"
    pd.DataFrame(
        [
            {"signal_date": "2026-12-09", "asset": "delisted-coin", "target_weight": -0.25},
            {"signal_date": "2026-12-10", "asset": "delisted-coin", "target_weight": 0.0},
            {"signal_date": "2026-12-10", "asset": "bitcoin", "target_weight": 0.25},
            {"signal_date": "2026-12-10", "asset": "ripple", "target_weight": -0.125},
        ]
    ).to_csv(targets, index=False)

    assert _target_assets(targets) == {"bitcoin", "ripple"}
    assert _required_short_assets(targets) == {"ripple"}


def test_provenance_uses_project_path_for_symlinked_data(tmp_path, monkeypatch):
    from atlas20.derivatives.data_audit import _provenance_name

    project = tmp_path / "project"
    project.mkdir()
    external = tmp_path / "storage"
    external.mkdir()
    (project / "data").symlink_to(external, target_is_directory=True)
    monkeypatch.chdir(project)
    assert _provenance_name(project / "data/processed/panel_daily.csv", project / "data/raw") == "data/processed/panel_daily.csv"
    assert _provenance_name(project / "data/raw/symbol_map.csv", external / "raw") == "symbol_map.csv"


@pytest.mark.parametrize("source", ["unreferenced", "ready", "target", "traded"])
def test_rwa_scope_includes_ready_and_previously_traded_assets(tmp_path, source):
    paths = _fixture(tmp_path)
    file = paths["raw"] / "contracts.json"
    file.write_text(json.dumps([dict(json.loads(file.read_text())[0], isRwa=" YES ")]))
    if source == "ready":
        paths["manifest"].write_text(json.dumps({"executable_universe": {"members": [{"coin_id": "bitcoin"}]}}))
    if source == "traded":
        (paths["raw"] / "oos_trades.csv").write_text("asset,quantity\nbitcoin,2\n")
        paths["manifest"].write_text("{}")
    report = _audit(paths, required_leverage_assets={"bitcoin"} if source == "target" else set())
    assert any("RWA" in item for item in report.hard_failures) == (source != "unreferenced")
    if source == "unreferenced":
        assert report.passed


@pytest.mark.parametrize(("price", "valid"), [(50, True), (200, True), (49.9, False), (200.1, False)])
def test_executable_market_price_ratio_uses_completed_day_and_inclusive_bounds(tmp_path, price, valid):
    paths = _fixture(tmp_path)
    panel = pd.read_csv(paths["panel"])
    panel.loc[panel.coin_id == "bitcoin", "price"] = price
    panel.to_csv(paths["panel"], index=False)
    report = _audit(paths, required_leverage_assets={"bitcoin"})
    assert any("price_ratio" in issue for issue in report.hard_failures) == (not valid)
    assert _audit(paths, required_leverage_assets={"bitcoin"}, price_ratio_bounds=(0.4, 2.5)).passed


def test_refresh_error_preserves_unrelated_coverage_but_gates_required_asset(tmp_path):
    paths = _fixture(tmp_path)
    manifest = paths["raw"] / "funding_manifest.json"
    entry = json.loads(manifest.read_text())
    entry["bitcoin"]["refresh_error"] = "funding history could not be restored"
    manifest.write_text(json.dumps(entry))
    (paths["raw"] / "funding" / "bitcoin.csv").unlink()
    assert _audit(paths).passed
    assert any("refresh" in issue for issue in _audit(paths, required_funding_assets={"bitcoin"}).hard_failures)


def test_funding_recovery_error_blocks_a_ready_member_even_when_target_is_cash(tmp_path):
    paths = _fixture(tmp_path)
    paths['manifest'].write_text(json.dumps({'executable_universe': {'members': [{'coin_id': 'bitcoin'}]}}))
    manifest = paths['raw'] / 'funding_manifest.json'
    entry = json.loads(manifest.read_text())
    entry['bitcoin']['refresh_error'] = 'funding history could not be restored'
    manifest.write_text(json.dumps(entry))
    assert any('refresh' in issue for issue in _audit(paths).hard_failures)


def test_ready_member_cannot_silently_switch_a_frozen_rwa_to_the_crypto_record(tmp_path):
    paths = _fixture(tmp_path)
    paths['manifest'].write_text(json.dumps({'executable_universe': {'members': [
        {'coin_id': 'bitcoin', 'bitget_symbol': 'STOCKUSDT'},
    ]}}))
    file = paths['raw'] / 'contracts.json'
    contracts = json.loads(file.read_text())
    contracts.append(dict(contracts[0], symbol='STOCKUSDT', isRwa='YES'))
    file.write_text(json.dumps(contracts))
    assert any('STOCKUSDT' in issue for issue in _audit(paths).hard_failures)
