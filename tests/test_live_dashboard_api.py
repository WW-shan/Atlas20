"""Tests for /api/live/handoff, /api/live/dashboard, mtime_ns cache, peer arb probe, and SPA hosting."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import threading
import time

from fastapi.testclient import TestClient
import pytest

from atlas20.api.app import create_app
from atlas20.api.data_access.live_dashboard import clear_live_dashboard_cache
from atlas20.api.schemas import LiveDashboardPayload, LiveHandoffPayload
from atlas20.api.settings import get_settings


def _write_synthetic_panel(data_root: Path, *, btc_near_sma: bool = False) -> None:
    processed = data_root / "processed"
    processed.mkdir(parents=True, exist_ok=True)
    rows = ["date,coin_id,symbol,name,price,volume_usd,market_cap"]
    base_dates = (
        [f"2026-10-{d:02d}" for d in range(1, 32)]
        + [f"2026-11-{d:02d}" for d in range(1, 31)]
        + [f"2026-12-{d:02d}" for d in range(1, 21)]
    )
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


@pytest.fixture(autouse=True)
def _reset_caches() -> None:
    clear_live_dashboard_cache()
    get_settings.cache_clear()


def test_real_workspace_handoff_contract_and_cache_latency(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ATLAS20_REPORT_ROOT", raising=False)
    monkeypatch.delenv("ATLAS20_DATA_ROOT", raising=False)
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

    (l106_sig / "manifest.json").write_text(
        json.dumps({"end_date": "2026-12-20 00:00:00+00:00", "data_audit_passed": True}),
        encoding="utf-8",
    )
    (l106_sig / "oos_targets.csv").write_text(
        "signal_date,execution_hint,asset,side,target_weight,target_notional_per_1k,change_weight,change_notional_per_1k,action\n"
        "2026-11-10 00:00:00+00:00,2026-11-11 01:05:00+00:00,near,flat,0.0,0.0,-0.2,-200.0,CLOSE\n",
        encoding="utf-8",
    )
    (ls104_live / "latest.json").write_text(
        json.dumps(
            {
                "status": "ok",
                "spec": "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090",
                "execution_hint": "2026-12-21 01:05:00+00:00",
                "report": {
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

    # 1. Pre-cutover fallback: regime_state == IDLE_CASH_READY + cutover_pending == True + capital_handoff.json persisted
    d1 = LiveDashboardPayload.model_validate(client.get("/api/live/dashboard").json())
    assert d1.handoff.regime_state == "IDLE_CASH_READY"
    assert d1.handoff.cutover_pending is True
    assert d1.handoff.btc_distance_to_wakeup_pct is not None
    assert d1.handoff.btc_distance_to_wakeup_pct < -4.0
    assert d1.account.pre_cutover_fallback_notice == "待 09:05 自动平空切换至 100% 现金"
    assert (l106_live / "capital_handoff.json").is_file()
    persisted = LiveHandoffPayload.model_validate(
        json.loads((l106_live / "capital_handoff.json").read_text(encoding="utf-8"))
    )
    assert persisted.cutover_pending is True

    # 2. Write flat L106 latest.json -> cutover_pending == False, full idle_allocatable_usdt == 520.0
    (l106_live / "latest.json").write_text(
        json.dumps(
            {
                "status": "ok",
                "spec": "PR2026-12-L106-PURELONG-SMOOTH-G125-M090",
                "execution_hint": "2026-12-22 01:05:00+00:00",
                "report": {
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
    (l106_live / "prepared.json").write_text(
        json.dumps(
            {
                "status": "prepared",
                "execution_day": "2026-12-23",
                "signal_end_date": "2026-12-22",
                "prepared_at": "2026-12-23T00:18:10+00:00",
                "track": "l106-purelong-g125-m090",
                "spec": "PR2026-12-L106-PURELONG-SMOOTH-G125-M090",
            }
        ),
        encoding="utf-8",
    )
    h_reclaim = LiveHandoffPayload.model_validate(client.get("/api/live/handoff").json())
    assert h_reclaim.regime_state == "PRE_OPEN_RECLAIM_WARNING"
    assert h_reclaim.prepared_manifest_ok is True
    assert h_reclaim.target_gross_exposure == pytest.approx(0.60)
    assert h_reclaim.required_margin_fraction == pytest.approx(0.60 * 0.515)
    assert h_reclaim.safety_reserve_fraction == pytest.approx(0.10)
    assert h_reclaim.idle_allocatable_fraction == pytest.approx(1.0 - 0.60 * 0.515 - 0.10)

    # 5. 09:05 executes 2026-12-23 -> ACTIVE_TREND + Maker/Blended child_fills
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
                "execution_hint": "2026-12-23 01:05:00+00:00",
                "report": {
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
    d5 = LiveDashboardPayload.model_validate(client.get("/api/live/dashboard").json())
    assert d5.handoff.regime_state == "ACTIVE_TREND"
    by_oid = {f.order_id: f for f in d5.recent_fills}
    assert by_oid["parent_blended"].liquidity_role == "BLENDED"
    assert by_oid["parent_blended"].maker_share_pct == pytest.approx(60.0)
    assert by_oid["parent_pure_maker"].liquidity_role == "MAKER"
    assert by_oid["parent_pure_maker"].realized_fee_bps == pytest.approx(2.0)


def test_peer_arb_probe_integration_and_fail_soft(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class _PeerHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/api/handoff_status":
                body = json.dumps({"mode": "FULL_DEPLOY", "as_of_utc": "2026-12-22T05:30:00Z"})
            elif self.path == "/api/snapshot":
                body = json.dumps(
                    {
                        "portfolio": {
                            "deployed_usd": 485.5,
                            "eod_equity_usd": 1024.8,
                            "unrealized_pnl_usd": 4.2,
                            "positions": [{"pair": "BTC"}, {"pair": "ETH"}],
                        },
                        "burn_in": {"status": "PASS"},
                    }
                )
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body.encode("utf-8"))

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            del format, args

    server = HTTPServer(("127.0.0.1", 0), _PeerHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("ATLAS20_REPORT_ROOT", str(tmp_path / "reports"))
        monkeypatch.setenv("ATLAS20_DATA_ROOT", str(tmp_path / "data"))
        monkeypatch.setenv("ATLAS20_DB_URL", f"sqlite:///{(tmp_path / 'peer.sqlite').as_posix()}")
        monkeypatch.setenv("ATLAS20_PEER_ARB_URL", f"http://127.0.0.1:{port}")
        get_settings.cache_clear()

        client = TestClient(create_app())
        dash = LiveDashboardPayload.model_validate(client.get("/api/live/dashboard").json())
        assert dash.peer_arb is not None
        assert dash.peer_arb.reachable is True
        assert dash.peer_arb.mode == "FULL_DEPLOY"
        assert dash.peer_arb.deployed_usd == pytest.approx(485.5)
        assert dash.peer_arb.eod_equity_usd == pytest.approx(1024.8)
        assert dash.peer_arb.burn_in_status == "PASS"
        assert dash.peer_arb.active_pairs == 2
    finally:
        server.shutdown()
        server.server_close()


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
