from __future__ import annotations

from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from scripts import recover_ready_snapshot


def test_funding_reverification_matches_only_history_available_at_cutoff(tmp_path: Path) -> None:
    cached = pd.DataFrame(
        {
            "symbol": ["BTCUSDT"] * 3,
            "funding_time": pd.to_datetime(
                ["2026-12-07T16:00Z", "2026-12-08T00:00Z", "2026-12-08T08:00Z"]
            ),
            "funding_rate": [0.001, 0.002, 0.003],
        }
    )
    path = tmp_path / "bitcoin.csv"
    cached.to_csv(path, index=False)

    class Client:
        last_request_time_ms = 1796786400000

        def fetch_funding_history(self, symbol: str) -> pd.DataFrame:
            assert symbol == "BTCUSDT"
            return cached.iloc[:2].copy()

        def fetch_funding_time(self, symbol: str) -> dict[str, str]:
            return {"ratePeriod": "8"}

    frame, publication, manifest = recover_ready_snapshot.reverify_funding(
        client=Client(),
        path=path,
        coin_id="bitcoin",
        symbol="BTCUSDT",
        cutoff=pd.Timestamp("2026-12-08T01:05:00Z"),
        observed_at=pd.Timestamp("2026-12-09T10:00:00Z"),
        declared_interval_hours=8.0,
    )

    assert len(frame) == 2
    assert publication["funding_last"] == "2026-12-08 00:00:00+00:00"
    assert publication["latest_source"] == "history_reverification"
    assert publication["observation_kind"] == "historical_reverification"
    assert manifest["last"] == publication["funding_last"]
    assert publication["api_interval_hours"] == 8.0
    assert publication["interval_matches_contract"] is True


def test_funding_reverification_rejects_a_changed_historical_settlement(tmp_path: Path) -> None:
    path = tmp_path / "bitcoin.csv"
    cached = pd.DataFrame(
        {
            "symbol": ["BTCUSDT"],
            "funding_time": ["2026-12-08T00:00:00+00:00"],
            "funding_rate": [0.001],
        }
    )
    cached.to_csv(path, index=False)

    class Client:
        last_request_time_ms = 1796786400000

        def fetch_funding_history(self, symbol: str) -> pd.DataFrame:
            changed = cached.copy()
            changed["funding_rate"] = -0.001
            return changed

    with pytest.raises(ValueError, match="conflicts with cached settlement"):
        recover_ready_snapshot.reverify_funding(
            client=Client(),
            path=path,
            coin_id="bitcoin",
            symbol="BTCUSDT",
            cutoff=pd.Timestamp("2026-12-08T01:05:00Z"),
            observed_at=pd.Timestamp("2026-12-09T10:00:00Z"),
            declared_interval_hours=8.0,
        )


def test_historical_cutoff_cannot_be_after_recovery_observation() -> None:
    with pytest.raises(ValueError, match="after the recovery observation"):
        recover_ready_snapshot.recover(
            as_of=date(2026, 12, 8),
            cutoff=pd.Timestamp("2026-12-09T01:05:00Z"),
            observed_at=pd.Timestamp("2026-12-08T01:05:00Z"),
            panel_path=Path("unused"),
            metadata_path=Path("unused"),
            raw_dir=Path("unused"),
            warmup_mark_dir=Path("unused"),
            warmup_market_dir=Path("unused"),
            output_dir=Path("unused"),
            previous_ready_dir=Path("unused"),
        )


def test_funding_reverification_allows_rows_older_than_the_provider_window(tmp_path: Path) -> None:
    path = tmp_path / "bitcoin.csv"
    cached = pd.DataFrame(
        {
            "symbol": ["BTCUSDT"] * 3,
            "funding_time": ["2026-08-01T00:00:00+00:00", "2026-12-07T16:00:00+00:00", "2026-12-08T00:00:00+00:00"],
            "funding_rate": [0.001, 0.002, 0.003],
        }
    )
    cached.to_csv(path, index=False)

    class Client:
        last_request_time_ms = 1796786400000

        def fetch_funding_history(self, symbol: str) -> pd.DataFrame:
            return cached.iloc[1:].copy()

        def fetch_funding_time(self, symbol: str) -> dict[str, str]:
            return {"ratePeriod": "8"}

    frame, publication, _ = recover_ready_snapshot.reverify_funding(
        client=Client(),
        path=path,
        coin_id="bitcoin",
        symbol="BTCUSDT",
        cutoff=pd.Timestamp("2026-12-08T01:05:00Z"),
        observed_at=pd.Timestamp("2026-12-09T10:00:00Z"),
        declared_interval_hours=8.0,
    )

    assert len(frame) == 3
    assert publication["reverified_overlap_rows"] == 2
    assert publication["reverified_first"] == "2026-12-07 16:00:00+00:00"


def test_funding_reverification_requires_the_cached_tail_in_provider_history(tmp_path: Path) -> None:
    path = tmp_path / "bitcoin.csv"
    cached = pd.DataFrame(
        {
            "symbol": ["BTCUSDT", "BTCUSDT"],
            "funding_time": ["2026-12-07T16:00:00+00:00", "2026-12-08T00:00:00+00:00"],
            "funding_rate": [0.002, 0.003],
        }
    )
    cached.to_csv(path, index=False)

    class Client:
        last_request_time_ms = 1796786400000

        def fetch_funding_history(self, symbol: str) -> pd.DataFrame:
            return cached.iloc[:1].copy()

    with pytest.raises(ValueError, match="does not cover the cached tail"):
        recover_ready_snapshot.reverify_funding(
            client=Client(),
            path=path,
            coin_id="bitcoin",
            symbol="BTCUSDT",
            cutoff=pd.Timestamp("2026-12-08T01:05:00Z"),
            observed_at=pd.Timestamp("2026-12-09T10:00:00Z"),
            declared_interval_hours=8.0,
        )


def test_recovery_publishes_fingerprint_and_preserves_current_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    as_of = date(2026, 12, 7)
    panel = tmp_path / "panel.csv"
    metadata = tmp_path / "metadata.csv"
    raw = tmp_path / "raw"
    output = tmp_path / "recovery"
    production = tmp_path / "production"
    (raw / "candles").mkdir(parents=True)
    (raw / "funding").mkdir()
    (production / "ready").mkdir(parents=True)
    pd.DataFrame({"date": ["2026-12-07"]}).to_csv(panel, index=False)
    metadata.write_text("coin_id\nbitcoin\n")
    pd.DataFrame(
        {"coin_id": ["bitcoin"], "bitget_symbol": ["BTCUSDT"], "fund_interval": [8.0]}
    ).to_csv(raw / "symbol_map.csv", index=False)
    for name in ("contracts.json", "coverage.json"):
        (raw / name).write_text("{}\n")
    for kind in ("mark", "market"):
        pd.DataFrame(
            {"open_time": ["2026-12-08T01:00:00Z"], "close": [100.0]}
        ).to_csv(raw / "candles" / f"BTCUSDT_{kind}.csv", index=False)
    pd.DataFrame(
        {
            "symbol": ["BTCUSDT"],
            "funding_time": ["2026-12-08T00:00:00Z"],
            "funding_rate": [0.001],
        }
    ).to_csv(raw / "funding" / "bitcoin.csv", index=False)

    class Client:
        last_request_time_ms = 1796786400000

        def fetch_funding_history(self, symbol: str) -> pd.DataFrame:
            return pd.read_csv(raw / "funding" / "bitcoin.csv")

        def fetch_funding_time(self, symbol: str) -> dict[str, str]:
            return {"ratePeriod": "8"}

    class Member:
        coin_id = "bitcoin"

    class Selection:
        members = [Member()]
        as_of = date(2026, 12, 7)

    monkeypatch.setattr(recover_ready_snapshot, "rank_current_candidates", lambda **_: None)
    monkeypatch.setattr(recover_ready_snapshot, "select_executable_top50", lambda *_, **__: Selection())
    audit_detail = {"passed": True, "checks": 1}
    payload = {
        "ready": True,
        "as_of": as_of.isoformat(),
        "audit": {"passed": True, "summary": {"checks": 1}},
        "audit_detail": audit_detail,
    }

    def assess(**_: object) -> tuple[dict[str, object], set[str]]:
        return dict(payload), set()

    def publish(*, reports_dir: Path, payload: dict[str, object], audit_payload: dict[str, object]) -> dict[str, Path]:
        assert audit_payload == audit_detail
        (reports_dir / "ready").mkdir(parents=True)
        archived = reports_dir / "ready" / "2026-12-07.json"
        published = {**payload, "fingerprint": "sha256:published"}
        import json
        archived.write_text(json.dumps(published))
        (reports_dir / "latest_ready.json").write_text("{}")
        return {"ready_history": archived}

    monkeypatch.setattr(recover_ready_snapshot, "assess_selection", assess)
    monkeypatch.setattr(recover_ready_snapshot, "publish_readiness_payload", publish)
    (production / "latest_ready.json").write_text("{}")
    (production / "latest.json").write_text("{}")
    monkeypatch.setattr(
        recover_ready_snapshot,
        "load_ready_top20_history",
        lambda _: (type("Ready", (), {"as_of": date(2026, 12, 8)})(), {as_of: object()}),
    )

    result = recover_ready_snapshot.recover(
        as_of=as_of,
        cutoff=pd.Timestamp("2026-12-08T01:05:00Z"),
        observed_at=pd.Timestamp("2026-12-09T10:00:00Z"),
        panel_path=panel,
        metadata_path=metadata,
        raw_dir=raw,
        warmup_mark_dir=tmp_path,
        warmup_market_dir=tmp_path,
        output_dir=output,
        previous_ready_dir=production / "ready",
        client=Client(),
    )

    assert result["fingerprint"] == "sha256:published"
    assert (production / "ready" / "2026-12-07.json").is_file()
    assert (output / "reports" / "latest_ready.json").read_text() == "{}"
