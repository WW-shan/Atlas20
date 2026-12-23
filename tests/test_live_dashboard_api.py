"""Tests for /api/live/handoff, /api/live/dashboard, mtime_ns cache, peer arb probe, and SPA hosting."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from io import BytesIO
import json
from pathlib import Path
import shutil
import time
import urllib.error
import urllib.request

from fastapi.testclient import TestClient
import pandas as pd
import pytest

from atlas20.api.app import create_app
from atlas20.api.data_access.live_dashboard import clear_live_dashboard_cache
from atlas20.api.schemas import LiveDashboardPayload, LiveHandoffPayload
from atlas20.api.settings import get_settings
from tests.handoff_inputs import commit_execution, prepare


def _write_synthetic_panel(data_root: Path, *, btc_near_sma: bool = False) -> None:
    processed = data_root / "processed"
    processed.mkdir(parents=True, exist_ok=True)
    rows = ["date,coin_id,symbol,name,price,volume_usd,market_cap"]
    base_dates = [
        (date(2026, 12, 20) - timedelta(days=i)).isoformat() for i in range(145, -1, -1)
    ]
    coins = [
        ("bitcoin", "BTC", "Bitcoin", 50000.0, 900_000_000_000.0),
        ("ethereum", "ETH", "Ethereum", 2500.0, 300_000_000_000.0),
        ("solana", "SOL", "Solana", 80.0, 45_000_000_000.0),
        ("near", "NEAR", "NEAR", 3.0, 6_000_000_000.0),
        ("litecoin", "LTC", "Litecoin", 60.0, 5_000_000_000.0),
        ("zcash", "ZEC", "Zcash", 400.0, 4_500_000_000.0),
    ]
    for idx, dt in enumerate(base_dates):
        for c_i, (cid, sym, name, base_px, mcap) in enumerate(coins):
            if cid == "bitcoin":
                # btc_near_sma keeps BTC within ~1% below SMA75 -> WARMUP_DRAIN (>= -4.0%)
                drift = (1.0 - 0.0002 * idx) if btc_near_sma else (1.0 - 0.005 * idx)
            else:
                drift = 1.0 + (0.012 if c_i == 3 else -0.002) * idx
            px = round(base_px * max(0.2, drift), 4)
            rows.append(f"{dt},{cid},{sym},{name},{px},50000000.0,{mcap}")
    (processed / "panel_daily.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")


@pytest.mark.parametrize("history_days", [20, 49])
def test_dashboard_keeps_frozen_windows_on_short_history(tmp_path: Path, history_days: int) -> None:
    from atlas20.api.data_access.live_dashboard import _compute_l106_funnel_cached

    _write_synthetic_panel(tmp_path)
    panel_path = tmp_path / "processed" / "panel_daily.csv"
    frame = pd.read_csv(panel_path)
    dates = frame["date"].drop_duplicates().tail(history_days)
    sample = frame.loc[frame["date"].isin(dates)]
    sample.to_csv(panel_path, index=False)
    day = dates.iloc[-1]
    members = sample.loc[sample["date"] == day, ["coin_id", "symbol"]].to_dict("records")
    snapshot = {"as_of": day, "members": members}
    funnel = _compute_l106_funnel_cached(
        project_root=tmp_path, panel_path=panel_path, metadata_path=panel_path.with_name("metadata.csv"),
        manifest_path=tmp_path / "manifest.json", targets_path=tmp_path / "oos_targets.csv",
        manifest={"executable_universe_history": {"snapshots": [snapshot]}},
        target_book={}, signal_date_hint=day,
    )
    assert len(funnel["leaderboard"]) == len(members)
    assert all(leg["vol_60d"] is None for leg in funnel["leaderboard"])
    # The engine counts a constituent with no full moving average as below it.
    breadth = funnel["layer2_b2"]
    assert breadth["breadth_60d"] == breadth["breadth_50d"] == 0
    assert (breadth["breadth_40d"] > 0) == (history_days >= 40)
    dispersion = funnel["layer3_d1"]
    assert dispersion["dispersion_14d"] is not None
    for window in (21, 28):
        assert (dispersion[f"dispersion_{window}d"] is not None) == (history_days > window)


def test_dashboard_recomputes_for_as_of_and_uses_original_quotes(tmp_path: Path) -> None:
    from atlas20.api.data_access.live_dashboard import _compute_l106_funnel_cached

    _write_synthetic_panel(tmp_path)
    path = tmp_path / "processed" / "panel_daily.csv"
    frame = pd.read_csv(path)
    day = pd.Timestamp(frame.date.max())
    prior = str((day - pd.Timedelta(days=1)).date())
    latest = str(day.date())
    gap = str((day - pd.Timedelta(days=42)).date())
    frame.loc[~((frame.date == gap) & (frame.coin_id == "near"))].to_csv(path, index=False)
    snapshots = [{"as_of": dt, "members": [{"coin_id": "near", "symbol": "NEAR"}]} for dt in (prior, latest)]

    def snapshot(date_hint: str, weight: float) -> dict:
        return _compute_l106_funnel_cached(
            project_root=tmp_path, panel_path=path, metadata_path=path.with_name("metadata.csv"),
            manifest_path=tmp_path / "manifest.json", targets_path=tmp_path / "oos_targets.csv",
            manifest={"executable_universe_history": {"snapshots": snapshots}},
            target_book={"near": weight}, signal_date_hint=date_hint,
        )

    assert snapshot(prior, 0.6)["signal_date"] == prior
    today = snapshot(latest, 0.4)
    assert today["signal_date"] == latest
    assert today["leaderboard"][0]["uni5_score"] is None
    assert today["leaderboard"][0]["vol_60d"] is None
    assert snapshot(latest, 0.0)["leaderboard"][0]["target_weight"] == 0


@pytest.fixture(autouse=True)
def _reset_caches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATLAS20_PEER_ARB_URL", "")
    monkeypatch.delenv("ATLAS20_TRACK_PROFILE", raising=False)
    clear_live_dashboard_cache()
    get_settings.cache_clear()


def test_real_workspace_handoff_contract_and_cache_latency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Serve a frozen copy, without probing other services or writing live reports.
    root = Path(__file__).resolve().parents[1]
    for relative in (
        "data/processed/panel_daily.csv", "data/processed/metadata.csv", "config/base.yaml",
        "config/track.env", "reports/l106_live_g125/manifest.json", "reports/l106_live_g125/oos_targets.csv",
    ):
        if not (root / relative).is_file():
            pytest.skip(f"local panel integration fixture unavailable: {relative}")
        dest = tmp_path / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / relative, dest)
    monkeypatch.setenv("ATLAS20_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("ATLAS20_REPORT_ROOT", str(tmp_path / "reports"))
    monkeypatch.setenv("ATLAS20_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setenv("ATLAS20_DB_URL", f"sqlite:///{tmp_path / 'cache.sqlite'}")
    monkeypatch.delenv("ATLAS20_SERVE_WEB_DIST", raising=False)
    get_settings.cache_clear()

    client = TestClient(create_app())

    r1 = client.get("/api/live/dashboard")
    assert r1.status_code == 200
    first = LiveDashboardPayload.model_validate(r1.json())
    assert first.cache_meta.cached is False
    assert first.account.active_track == "l106-purelong-g125-m090"
    assert first.account.tracked_spec == "PR2026-12-L106-PURELONG-SMOOTH-G125-M090"
    assert len(first.funnel.leaderboard) == 20
    assert first.handoff.schema_version == "1.0"
    assert first.handoff.venue == "bitget_uta_v3"
    assert first.handoff.wakeup_sma_price is not None
    assert first.handoff.wakeup_sma_window in {75, 100, 125}
    assert first.handoff.btc_distance_to_wakeup_pct is not None
    assert first.handoff.warmup_drain_threshold_pct == pytest.approx(-4.0)
    assert first.handoff.next_prepare_utc == "00:18:00Z"
    assert first.handoff.next_execute_utc == "01:05:00Z"

    # Warm cached call must be < 5ms
    t0 = time.perf_counter()
    r2 = client.get("/api/live/dashboard")
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert r2.status_code == 200
    second = LiveDashboardPayload.model_validate(r2.json())
    assert second.cache_meta.cached is True
    assert second.cache_meta.compute_ms < 5.0
    assert elapsed_ms < 25.0

    # Exempt from low rate limits: 135 rapid requests without API key all return 200 OK
    statuses = [client.get("/api/live/handoff").status_code for _ in range(135)]
    assert statuses == [200] * 135


def test_handoff_all_four_regime_states_capital_handoff_file_and_maker_fills(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report_root = tmp_path / "reports"
    data_root = tmp_path / "data"
    project_root = tmp_path / "proj"
    (project_root / "config").mkdir(parents=True)
    (project_root / "config" / "track.env").write_text(
        "ATLAS20_TRACK_PROFILE=l106-purelong-g125-m090\n",
        encoding="utf-8",
    )
    _write_synthetic_panel(data_root, btc_near_sma=False)

    l106_sig = report_root / "l106_live_g125"
    l106_live = report_root / "l106_live_g125_live"
    ls104_live = report_root / "ls45_live_g175_live"
    l106_sig.mkdir(parents=True)
    l106_live.mkdir(parents=True)
    ls104_live.mkdir(parents=True)

    now = datetime(2026, 12, 21, 0, 18, tzinfo=timezone.utc)
    monkeypatch.setattr("atlas20.api.data_access.live_dashboard._utc_now", lambda: now)
    (l106_sig / "oos_targets.csv").write_text(
        "signal_date,execution_hint,asset,side,target_weight,target_notional_per_1k,change_weight,change_notional_per_1k,action\n"
        "2026-11-10 00:00:00+00:00,2026-11-11 01:05:00+00:00,near,flat,0.0,0.0,-0.2,-200.0,CLOSE\n",
        encoding="utf-8",
    )
    prepare(tmp_path)
    (ls104_live / "latest.json").write_text(
        json.dumps(
            {
                "status": "ok",
                "spec": "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090",
                "execution_hint": "2026-12-20 01:05:00+00:00",
                "report": {
                    "failures": [],
                    "equity_after": 512.0,
                    "available_after": 380.0,
                    "position_value": 240.0,
                    "margin_mode": "isolated",
                    "normalized_short_stops": {"NEARUSDT": 3.0},
                    "positions_after": [
                        {
                            "asset": "near",
                            "symbol": "NEARUSDT",
                            "posSide": "short",
                            "total": "100",
                            "avgPrice": "2.50",
                            "markPrice": "2.40",
                            "positionBalance": "125.0",
                            "leverage": "4",
                            "liquidationPrice": "3.65",
                            "marginMode": "isolated",
                            "unrealisedPnl": "7.0",
                        }
                    ],
                },
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("ATLAS20_ENV", "test")
    monkeypatch.setenv("ATLAS20_PROJECT_ROOT", str(project_root))
    monkeypatch.setenv("ATLAS20_REPORT_ROOT", str(report_root))
    monkeypatch.setenv("ATLAS20_DATA_ROOT", str(data_root))
    monkeypatch.setenv("ATLAS20_DB_URL", f"sqlite:///{(tmp_path / 'dash.sqlite').as_posix()}")
    get_settings.cache_clear()

    client = TestClient(create_app())

    # The previous account snapshot is display-only until cutover completes.
    d1 = LiveDashboardPayload.model_validate(client.get("/api/live/dashboard").json())
    assert d1.handoff.regime_state == "WARMUP_DRAIN"
    assert d1.handoff.idle_allocatable_fraction == d1.handoff.idle_allocatable_usdt == 0
    assert d1.handoff.cutover_pending is True
    assert d1.handoff.btc_distance_to_wakeup_pct is not None
    assert d1.handoff.btc_distance_to_wakeup_pct < -4.0
    assert "LS104" in (d1.account.pre_cutover_fallback_notice or "")
    assert (l106_live / "capital_handoff.json").is_file()
    persisted = LiveHandoffPayload.model_validate(
        json.loads((l106_live / "capital_handoff.json").read_text(encoding="utf-8"))
    )
    assert persisted.cutover_pending is True

    now = now.replace(hour=1, minute=6)
    # 2. Write flat L106 latest.json -> cutover_pending == False, full idle_allocatable_usdt == 520.0
    (l106_live / "latest.json").write_text(
        json.dumps(
            {
                "status": "ok",
                "spec": "PR2026-12-L106-PURELONG-SMOOTH-G125-M090",
                "mode": "execution",
                "signal_date": "2026-11-10",
                "execution_hint": "2026-12-21 01:05:00+00:00",
                "run_at_utc": "2026-12-21 01:05:01+00:00",
                "report": {
                    "signal_date": "2026-11-10",
                    "failures": [],
                    "equity_after": 520.0,
                    "available_after": 520.0,
                    "position_value": 0.0,
                    "margin_mode": "isolated",
                    "positions_after": [],
                    "fills": [],
                },
            }
        ),
        encoding="utf-8",
    )
    commit_execution(tmp_path, event="2026-11-10")
    d2 = LiveDashboardPayload.model_validate(client.get("/api/live/dashboard").json())
    assert d2.cache_meta.cached is False
    assert d2.handoff.regime_state == "IDLE_CASH_READY"
    assert d2.handoff.cutover_pending is False
    assert d2.handoff.idle_allocatable_fraction == pytest.approx(1.0)
    assert d2.handoff.idle_allocatable_usdt == pytest.approx(520.0)

    # 3. BTC within -4.0% of wakeup SMA while target_gross == 0 -> WARMUP_DRAIN
    _write_synthetic_panel(data_root, btc_near_sma=True)
    h_drain = LiveHandoffPayload.model_validate(client.get("/api/live/handoff").json())
    assert h_drain.btc_distance_to_wakeup_pct is not None
    assert h_drain.btc_distance_to_wakeup_pct >= -4.0
    assert h_drain.regime_state == "WARMUP_DRAIN"

    # 4. 08:18 prepared.json + target_gross_exposure > current_gross_exposure -> PRE_OPEN_RECLAIM_WARNING
    (l106_sig / "oos_targets.csv").write_text(
        "signal_date,execution_hint,asset,side,target_weight,target_notional_per_1k,change_weight,change_notional_per_1k,action\n"
        "2026-12-20 00:00:00+00:00,2026-12-21 01:05:00+00:00,near,long,0.60,600.0,0.60,600.0,OPEN\n",
        encoding="utf-8",
    )
    # Rewind the simulated day for the independent pre-open scenario. A real
    # publisher must never overwrite the already published 01:05 receipt.
    (l106_live / "capital_handoff.json").unlink()
    now = now.replace(hour=0, minute=18)
    latest = json.loads((l106_live / "latest.json").read_text())
    latest["execution_hint"] = "2026-12-20 01:05:00+00:00"
    latest["run_at_utc"] = "2026-12-20 01:05:01+00:00"
    (l106_live / "latest.json").write_text(json.dumps(latest))
    prepare(tmp_path)
    h_reclaim = LiveHandoffPayload.model_validate(client.get("/api/live/handoff").json())
    assert h_reclaim.regime_state == "PRE_OPEN_RECLAIM_WARNING"
    assert h_reclaim.prepared_manifest_ok is True
    assert h_reclaim.target_gross_exposure == pytest.approx(0.60)
    assert h_reclaim.required_margin_fraction == pytest.approx(0.60 * 0.515)
    assert h_reclaim.safety_reserve_fraction == pytest.approx(0.10)
    assert h_reclaim.incremental_reclaim_fraction == pytest.approx(0.60 * 0.515)
    assert h_reclaim.idle_allocatable_fraction == h_reclaim.idle_allocatable_usdt == 0
    assert h_reclaim.as_of_utc == now.isoformat()
    now = now.replace(hour=1, minute=5)
    after_clock = LiveHandoffPayload.model_validate(client.get("/api/live/handoff").json())
    assert after_clock.regime_state == "WARMUP_DRAIN"

    # 5. 09:05 executes 2026-12-21 -> ACTIVE_TREND + Maker/Blended child_fills
    trades = [
        {
            "order_id": "parent_blended",
            "symbol": "NEARUSDT",
            "side": "buy",
            "action": "OPEN",
            "position_side": "long",
            "qty": 100.0,
            "avg_price": 3.12,
            "notional": 312.0,
            "fee": 0.11232,
            "status": "filled",
            "execution_mode": "maker_first",
            "maker_filled_qty": 60.0,
            "taker_filled_qty": 40.0,
            "child_fills": [
                {
                    "order_id": "child_m1",
                    "leg_type": "post_only",
                    "qty": 60.0,
                    "avg_price": 3.119,
                    "notional": 187.14,
                    "fee": 0.037428,
                    "status": "cancelled",
                },
                {
                    "order_id": "child_c1",
                    "leg_type": "ioc_collar",
                    "qty": 40.0,
                    "avg_price": 3.1215,
                    "notional": 124.86,
                    "fee": 0.074916,
                    "status": "filled",
                },
            ],
        },
        {
            "order_id": "parent_pure_maker",
            "symbol": "XRPUSDT",
            "side": "buy",
            "action": "OPEN",
            "position_side": "long",
            "qty": 20.0,
            "avg_price": 0.75,
            "notional": 15.0,
            "fee": 0.003,
            "status": "filled",
            "execution_mode": "maker_first",
            "maker_filled_qty": 20.0,
            "taker_filled_qty": 0.0,
            "child_fills": [
                {
                    "order_id": "child_m2",
                    "leg_type": "post_only",
                    "qty": 20.0,
                    "avg_price": 0.75,
                    "notional": 15.0,
                    "fee": 0.003,
                    "status": "filled",
                }
            ],
        },
    ]
    (l106_live / "latest.json").write_text(
        json.dumps(
            {
                "status": "ok",
                "spec": "PR2026-12-L106-PURELONG-SMOOTH-G125-M090",
                "mode": "execution",
                "signal_date": "2026-12-20",
                "execution_hint": "2026-12-21 01:05:00+00:00",
                "run_at_utc": "2026-12-21 01:05:01+00:00",
                "report": {
                    "signal_date": "2026-12-20",
                    "failures": [],
                    "equity_after": 525.0,
                    "available_after": 356.5,
                    "position_value": 312.0,
                    "margin_mode": "isolated",
                    "positions_after": [
                        {
                            "asset": "near",
                            "symbol": "NEARUSDT",
                            "posSide": "long",
                            "total": "100",
                            "avgPrice": "3.12",
                            "markPrice": "3.12",
                            "positionBalance": "160.68",
                            "leverage": "4",
                            "liquidationPrice": "1.54",
                            "marginMode": "isolated",
                            "unrealisedPnl": "0.0",
                        }
                    ],
                    "fills": trades,
                },
            }
        ),
        encoding="utf-8",
    )
    now = now.replace(second=2)
    commit_execution(tmp_path, ran_at="2026-12-21T01:05:02Z", quantities={"NEARUSDT": 100.0})
    d5 = LiveDashboardPayload.model_validate(client.get("/api/live/dashboard").json())
    assert d5.handoff.regime_state == "ACTIVE_TREND"
    by_oid = {f.order_id: f for f in d5.recent_fills}
    assert by_oid["parent_blended"].liquidity_role == "BLENDED"
    assert by_oid["parent_blended"].maker_share_pct == pytest.approx(60.0)
    assert by_oid["parent_pure_maker"].liquidity_role == "MAKER"
    assert by_oid["parent_pure_maker"].realized_fee_bps == pytest.approx(2.0)
    now = now.replace(day=22, hour=0, minute=0)
    expired = LiveDashboardPayload.model_validate(client.get("/api/live/dashboard").json())
    assert expired.handoff.prepared_manifest_ok is False
    assert expired.handoff.idle_allocatable_usdt == 0
    assert all(g.state != "ok" for g in expired.gates if g.id in ("execute_0905", "prepare_0818", "data_audit"))


def test_peer_arb_probe_integration_and_fail_soft(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class Response(BytesIO):
        status = 200

    def probe(request: urllib.request.Request, timeout: float) -> Response:
        assert timeout == 0.5
        assert request.get_header("Accept") == "application/json"
        if request.full_url == "http://127.0.0.1:8787/api/handoff_status":
            return Response(b'{"mode":"FULL_DEPLOY","as_of_utc":"2026-12-22T05:30:00Z"}')
        assert request.full_url == "http://127.0.0.1:8787/api/snapshot"
        payload = {
            "portfolio": {
                "deployed_usd": 485.5, "eod_equity_usd": 1024.8, "unrealized_pnl_usd": 4.2,
                "positions": [{"pair": "BTC"}, {"pair": "ETH"}],
            },
            "burn_in": {"status": "PASS"},
        }
        return Response(json.dumps(payload).encode())

    def unavailable(*args: object, **kwargs: object) -> None:
        raise urllib.error.URLError("unavailable")

    monkeypatch.setattr(urllib.request, "urlopen", probe)
    monkeypatch.setenv("ATLAS20_REPORT_ROOT", str(tmp_path / "reports"))
    monkeypatch.setenv("ATLAS20_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setenv("ATLAS20_DB_URL", f"sqlite:///{(tmp_path / 'peer.sqlite').as_posix()}")
    monkeypatch.setenv("ATLAS20_PEER_ARB_URL", "http://127.0.0.1:8787")
    get_settings.cache_clear()
    clear_live_dashboard_cache()
    client = TestClient(create_app())
    dash = LiveDashboardPayload.model_validate(client.get("/api/live/dashboard").json())
    assert dash.peer_arb is not None
    assert dash.peer_arb.reachable is True
    assert dash.peer_arb.mode == "FULL_DEPLOY"
    assert dash.peer_arb.deployed_usd == pytest.approx(485.5)
    assert dash.peer_arb.eod_equity_usd == pytest.approx(1024.8)
    assert dash.peer_arb.burn_in_status == "PASS"
    assert dash.peer_arb.active_pairs == 2
    clear_live_dashboard_cache()
    monkeypatch.setattr(urllib.request, "urlopen", unavailable)
    assert client.get("/api/live/dashboard").json()["peer_arb"] is None


def test_live_endpoints_reject_unknown_query_params(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATLAS20_REPORT_ROOT", str(tmp_path / "reports"))
    monkeypatch.setenv("ATLAS20_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setenv("ATLAS20_DB_URL", f"sqlite:///{(tmp_path / 'q.sqlite').as_posix()}")
    get_settings.cache_clear()
    client = TestClient(create_app())

    assert client.get("/api/live/handoff?extra=1").status_code == 422
    assert client.get("/api/live/dashboard?extra=1").status_code == 422


def test_single_process_web_dist_hosting_and_gzip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dist = tmp_path / "web_dist"
    assets = dist / "assets"
    assets.mkdir(parents=True)
    (dist / "index.html").write_text(
        "<!doctype html><html><body><div id='root'>Atlas20 SPA</div></body></html>",
        encoding="utf-8",
    )
    (dist / "favicon.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>", encoding="utf-8")
    large_js = "console.log('atlas20-bundle');" * 80
    (assets / "index-hash123.js").write_text(large_js, encoding="utf-8")

    report_root = tmp_path / "reports"
    data_root = tmp_path / "data"
    report_root.mkdir()
    data_root.mkdir()

    monkeypatch.setenv("ATLAS20_REPORT_ROOT", str(report_root))
    monkeypatch.setenv("ATLAS20_DATA_ROOT", str(data_root))
    monkeypatch.setenv("ATLAS20_DB_URL", f"sqlite:///{(tmp_path / 'spa.sqlite').as_posix()}")
    monkeypatch.setenv("ATLAS20_SERVE_WEB_DIST", "1")
    monkeypatch.setenv("ATLAS20_WEB_DIST_DIR", str(dist))
    get_settings.cache_clear()

    with TestClient(create_app()) as client:
        root_res = client.get("/")
        assert root_res.status_code == 200
        assert "Atlas20 SPA" in root_res.text
        assert root_res.headers.get("cache-control") == "no-cache"

        deep_res = client.get("/live/command-center")
        assert deep_res.status_code == 200
        assert "Atlas20 SPA" in deep_res.text

        asset_res = client.get("/assets/index-hash123.js", headers={"Accept-Encoding": "gzip"})
        assert asset_res.status_code == 200
        assert asset_res.headers.get("cache-control") == "public, max-age=31536000, immutable"
        assert asset_res.headers.get("content-encoding") == "gzip"
        assert asset_res.text == large_js

        fav_res = client.get("/favicon.svg")
        assert fav_res.status_code == 200
        assert "<svg" in fav_res.text

        api_404 = client.get("/api/does-not-exist")
        assert api_404.status_code == 404
        assert "error" in api_404.json()

        assert client.get("/healthz").status_code == 200
        assert client.get("/healthz").json() == {"status": "ok"}
        assert client.get("/readyz").status_code == 200
        assert client.get("/metrics").status_code == 200
        assert "atlas20_backtests_total" in client.get("/metrics").text


def test_dashboard_drops_split_day_and_rejects_only_current_btc_gap(tmp_path, monkeypatch):
    from atlas20.api.data_access import live_dashboard as dashboard

    _write_synthetic_panel(tmp_path)
    path = tmp_path / "processed/panel_daily.csv"
    original = pd.read_csv(path)
    monkeypatch.setattr(dashboard, "_PANEL_TAIL_BYTES", path.stat().st_size - 150)
    monkeypatch.setattr(dashboard, "_MIN_TAIL_CALENDAR_DAYS", 100)
    sliced = dashboard._load_panel_slice(path)
    assert sliced.date.min() > original.date.min()
    assert sliced.groupby("date").size().min() == 6
    day = original.date.max()
    for dt in (original.date.unique()[-15], day):
        original.loc[~((original.date == dt) & (original.coin_id == "bitcoin"))].to_csv(path, index=False)
        funnel = dashboard._compute_l106_funnel_cached(
            project_root=tmp_path, panel_path=path, metadata_path=path.with_name("metadata.csv"),
            manifest_path=tmp_path / "manifest.json", targets_path=tmp_path / "oos_targets.csv",
            manifest={}, target_book={}, signal_date_hint=day,
        )
        assert (funnel["layer1_g4p"]["wakeup_sma_price"] is None) == (dt == day)
