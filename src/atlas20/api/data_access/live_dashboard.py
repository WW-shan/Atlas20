"""High-performance cached adapter for the L106 Live Command Center & Handoff API."""

from __future__ import annotations

from collections import OrderedDict
import copy
import csv
from datetime import datetime, timedelta, timezone
import io
import json
import math
import os
from pathlib import Path
import time
from typing import Any, Literal
import urllib.error
import urllib.request

import numpy as np
import pandas as pd

from atlas20.api.settings import Settings
from atlas20.config import ResearchConfig, load_config
from atlas20.derivatives.capital_handoff import (
    DEFAULT_ACTIVE_TRACK,
    PREPARE_UTC,
    PRIOR_TRACK,
    Generation,
    HandoffState,
    position_side,
    publication_generation,
    publication_inputs,
    publish_handoff_documents,
    read_handoff_state,
    resolve_profile,
)
from atlas20.derivatives.live_chain import LIVE_EXECUTION_UTC, LIVE_TRACK_PROFILES, LiveTrackProfile, utc_timestamp
from atlas20.signals.risk import realized_volatility
from atlas20.strategies.phase_momentum import (
    L106_SMOOTH_SPEC,
    btc_positive_vol_ramp,
    build_signal_panel,
    dispersion_exposure,
    l106_signal_market,
    top20_breadth,
    top20_dispersion,
)
from atlas20.universe.builder import build_rebalance_universe, prepare_market_data

FileSignature = tuple[str, int, int, int]

PREPARE_SCHEDULE_BJ = "08:18 北京 (00:18 UTC)"
EXECUTE_SCHEDULE_BJ = "09:05 北京 (01:05 UTC)"
MONITOR_SCHEDULE_BJ = "19:00 北京 (11:00 UTC)"
PRE_CUTOVER_BADGE_ZH = "显示 LS104 历史账户快照，等待 L106 切换核对"

# Cover the 380-day warmup and the subsequent daily evaluation history.
_PANEL_TAIL_BYTES = 14 * 1024 * 1024
_MIN_TAIL_CALENDAR_DAYS = 390
_CACHE_MAX_ENTRIES = 32


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


_JSON_CACHE: OrderedDict[Path, tuple[tuple[int, int, int], dict[str, Any] | None]] = OrderedDict()
_CSV_CACHE: OrderedDict[Path, tuple[tuple[int, int, int], list[dict[str, str]]]] = OrderedDict()
_CONFIG_CACHE: OrderedDict[Path, tuple[tuple[int, int, int], ResearchConfig]] = OrderedDict()
_FUNNEL_CACHE: OrderedDict[tuple[Any, ...], dict[str, Any]] = OrderedDict()
_DASHBOARD_CACHE: OrderedDict[tuple[Any, ...], dict[str, Any]] = OrderedDict()
_PEER_ARB_CACHE: dict[str, tuple[float, dict[str, Any] | None]] = {}


def clear_live_dashboard_cache() -> None:
    """Clear in-memory mtime_ns caches (primarily for deterministic testing)."""
    _JSON_CACHE.clear()
    _CSV_CACHE.clear()
    _CONFIG_CACHE.clear()
    _FUNNEL_CACHE.clear()
    _DASHBOARD_CACHE.clear()
    _PEER_ARB_CACHE.clear()


def _lru_put(cache: OrderedDict[Any, Any], key: Any, value: Any) -> None:
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > _CACHE_MAX_ENTRIES:
        cache.popitem(last=False)


def _file_sig(path: Path) -> FileSignature:
    try:
        st = path.stat()
    except OSError:
        return (str(path), -1, -1, -1)
    return (str(path), st.st_mtime_ns, st.st_size, st.st_ctime_ns)


def _read_json_cached(path: Path) -> dict[str, Any] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    stamp = (st.st_mtime_ns, st.st_size, st.st_ctime_ns)
    cached = _JSON_CACHE.get(path)
    if cached is not None and cached[0] == stamp:
        _JSON_CACHE.move_to_end(path)
        return cached[1]
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    result = parsed if isinstance(parsed, dict) else None
    _lru_put(_JSON_CACHE, path, (stamp, result))
    return result


def _read_csv_rows_cached(path: Path) -> list[dict[str, str]]:
    try:
        st = path.stat()
    except (OSError, UnicodeError, csv.Error):
        return []
    stamp = (st.st_mtime_ns, st.st_size, st.st_ctime_ns)
    cached = _CSV_CACHE.get(path)
    if cached is not None and cached[0] == stamp:
        _CSV_CACHE.move_to_end(path)
        return cached[1]
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            rows = [dict(row) for row in csv.DictReader(handle)]
    except (OSError, UnicodeError, csv.Error):
        return []
    _lru_put(_CSV_CACHE, path, (stamp, rows))
    return rows


def _persist_capital_handoff_if_writable(
    live_dir: Path, handoff_payload: dict[str, Any], generation: Generation,
) -> None:
    """Atomically write reports/<live_dir>/capital_handoff.json when directory exists and is writable."""
    if os.environ.get("ATLAS20_SKIP_HANDOFF_PERSIST") == "1":
        return
    if "PYTEST_CURRENT_TEST" in os.environ and "ATLAS20_REPORT_ROOT" not in os.environ:
        return
    if not live_dir.is_dir() or not os.access(live_dir, os.W_OK):
        return
    out_path = live_dir / "capital_handoff.json"
    try:
        if _read_json_cached(out_path) != handoff_payload:
            publish_handoff_documents(generation, out_path, handoff_payload)
    except OSError:
        # An intentionally read-only API can still serve the validated snapshot.
        return


def _fetch_peer_json(url: str, timeout: float = 0.5) -> dict[str, Any] | None:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            if resp.status != 200:
                return None
            raw = json.loads(resp.read().decode("utf-8"))
            return raw if isinstance(raw, dict) else None
    except (OSError, urllib.error.URLError, TimeoutError, ValueError):
        return None


def _probe_peer_arb_cached(settings: Settings) -> dict[str, Any] | None:
    """Optionally probe co-located Tokyo funding-arb dashboard (:8787) with 0.5s fail-soft timeout."""
    base_url = settings.peer_arb_url.strip().rstrip("/")
    if not base_url or not base_url.startswith(("http://", "https://")):
        return None
    if settings.env == "test" and "ATLAS20_PEER_ARB_URL" not in os.environ:
        return None

    now = time.monotonic()
    cached = _PEER_ARB_CACHE.get(base_url)
    if cached is not None and now < cached[0]:
        return cached[1]

    handoff_doc = _fetch_peer_json(f"{base_url}/api/handoff_status", timeout=0.5)
    snap_doc = _fetch_peer_json(f"{base_url}/api/snapshot", timeout=0.5)
    if handoff_doc is None and snap_doc is None:
        _PEER_ARB_CACHE[base_url] = (now + 10.0, None)
        return None

    h_map = handoff_doc or {}
    s_map = snap_doc or {}
    p_raw = s_map.get("portfolio")
    portfolio: dict[str, Any] = p_raw if isinstance(p_raw, dict) else s_map
    b_raw = s_map.get("burn_in")
    burn_in: dict[str, Any] = b_raw if isinstance(b_raw, dict) else {}

    mode_val = (
        h_map.get("mode")
        or h_map.get("handoff_mode")
        or h_map.get("action")
        or h_map.get("status")
        or portfolio.get("mode")
    )
    deployed = (
        _finite_float(portfolio.get("deployed_usd"))
        or _finite_float(portfolio.get("gross_notional_usd"))
        or _finite_float(portfolio.get("deployed_notional_usd"))
        or _finite_float(h_map.get("deployed_usd"))
    )
    eod_eq = (
        _finite_float(portfolio.get("eod_equity_usd"))
        or _finite_float(portfolio.get("equity_usd"))
        or _finite_float(portfolio.get("total_equity_usd"))
    )
    upnl = _finite_float(portfolio.get("unrealized_pnl_usd")) or _finite_float(portfolio.get("upnl_usd"))
    burn_status = burn_in.get("status") or burn_in.get("verdict") or burn_in.get("stage")
    raw_pos = portfolio.get("positions")
    active_pairs = (
        len(raw_pos)
        if isinstance(raw_pos, list)
        else int(_finite_float(portfolio.get("active_positions")) or 0)
        if portfolio.get("active_positions") is not None
        else None
    )
    as_of = s_map.get("as_of_utc") or s_map.get("timestamp") or h_map.get("as_of_utc")

    status_obj: dict[str, Any] = {
        "dashboard_url": base_url,
        "reachable": True,
        "mode": str(mode_val) if mode_val is not None else None,
        "deployed_usd": round(deployed, 2) if deployed is not None else None,
        "eod_equity_usd": round(eod_eq, 2) if eod_eq is not None else None,
        "unrealized_pnl_usd": round(upnl, 2) if upnl is not None else None,
        "burn_in_status": str(burn_status) if burn_status is not None else None,
        "active_pairs": active_pairs,
        "as_of_utc": str(as_of) if as_of is not None else None,
    }
    _PEER_ARB_CACHE[base_url] = (now + 5.0, status_obj)
    return status_obj


def _finite_float(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, float) and math.isnan(value):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _float_or_zero(value: Any) -> float:
    parsed = _finite_float(value)
    return parsed if parsed is not None else 0.0


def _iso_date_prefix(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if len(text) >= 10 and text[4] == "-" and text[7] == "-":
        return text[:10]
    return text or None


def resolve_active_track(settings: Settings) -> tuple[str, LiveTrackProfile, FileSignature]:
    track_env_path = settings.project_root / "config" / "track.env"
    sig = _file_sig(track_env_path)
    override = os.environ.get("ATLAS20_TRACK_PROFILE")
    if override is not None:
        profile = override.strip()
    elif track_env_path.exists() or track_env_path.is_symlink():
        try:
            lines = track_env_path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError) as exc:
            raise ValueError(f"cannot read track configuration: {track_env_path}") from exc
        names = [
            val.strip().strip('"').strip("'")
            for key, sep, val in (line.partition("=") for line in lines)
            if sep and key.strip() == "ATLAS20_TRACK_PROFILE"
        ]
        if len(names) != 1:
            raise ValueError(f"expected exactly one ATLAS20_TRACK_PROFILE in {track_env_path}")
        profile = names[0]
    else:
        profile = DEFAULT_ACTIVE_TRACK
    if not profile:
        raise ValueError("empty ATLAS20_TRACK_PROFILE")
    _, layout = resolve_profile(profile, None)
    return profile, layout, sig


def _load_panel_slice(panel_path: Path) -> pd.DataFrame:
    """Read tail chunk of sorted panel_daily.csv in ~18ms, falling back to full read if needed."""
    usecols = ["date", "coin_id", "symbol", "name", "price", "volume_usd", "market_cap"]
    size = panel_path.stat().st_size
    if size > _PANEL_TAIL_BYTES:
        with panel_path.open("rb") as handle:
            header = handle.readline()
            offset = max(len(header), size - _PANEL_TAIL_BYTES)
            handle.seek(offset)
            if offset > len(header):
                handle.readline()
            tail_bytes = header + handle.read()
        frame = pd.read_csv(io.BytesIO(tail_bytes), usecols=usecols)
        if not frame.empty:
            dates = pd.to_datetime(frame["date"], errors="coerce")
            if dates.notna().all() and dates.is_monotonic_increasing:
                span_days = int((dates.max() - dates.min()).days)
                if span_days >= _MIN_TAIL_CALENDAR_DAYS:
                    # A byte seek can land anywhere inside the first date.
                    return frame.loc[dates > dates.min()].copy()
    return pd.read_csv(panel_path, usecols=usecols)


def _empty_funnel(signal_date: str | None = None) -> dict[str, Any]:
    return {
        "signal_date": signal_date,
        "layer1_g4p": {
            "ramp_value": 0.0,
            "gate_open": False,
            "btc_price": None,
            "sma_75": None,
            "sma_100": None,
            "sma_125": None,
            "wakeup_sma_price": None,
            "wakeup_sma_window": None,
            "daily_vol_60d": None,
            "distance_to_wakeup_pct": None,
        },
        "layer2_b2": {
            "breadth_40d": None,
            "breadth_50d": None,
            "breadth_60d": None,
            "breadth_mean": None,
            "ramp_low": float(L106_SMOOTH_SPEC.breadth_ramp_low),
            "ramp_high": float(L106_SMOOTH_SPEC.breadth_ramp_high),
            "book_b_ramp": 0.0,
            "two_book_scalar": float(L106_SMOOTH_SPEC.breadth_book_a_share),
        },
        "layer3_d1": {
            "dispersion_14d": None,
            "dispersion_21d": None,
            "dispersion_28d": None,
            "scalar": 1.0,
        },
        "combined_macro_multiplier": 0.0,
        "top3_eligible_mean_score": None,
        "btc_uni5_score": None,
        "leaderboard": [],
    }


def _load_research_config_cached(project_root: Path) -> ResearchConfig:
    candidate = project_root / "config" / "base.yaml"
    if not candidate.is_file():
        candidate = Path(__file__).resolve().parents[4] / "config" / "base.yaml"
    st = candidate.stat()
    stamp = (st.st_mtime_ns, st.st_size, st.st_ctime_ns)
    cached = _CONFIG_CACHE.get(candidate)
    if cached is not None and cached[0] == stamp:
        _CONFIG_CACHE.move_to_end(candidate)
        return cached[1].model_copy(deep=True)
    cfg = load_config(candidate)
    _lru_put(_CONFIG_CACHE, candidate, (stamp, cfg))
    return cfg.model_copy(deep=True)


def handoff_funnel(
    state: HandoffState, *, project_root: Path, panel_path: Path, metadata_path: Path,
    manifest_path: Path, targets_path: Path,
) -> dict[str, Any]:
    """Use exactly the same point-in-time panel for disk publication and the API."""
    try:
        return _compute_l106_funnel_cached(
            project_root=project_root, panel_path=panel_path, metadata_path=metadata_path,
            manifest_path=manifest_path, targets_path=targets_path, manifest=state.manifest,
            target_book=state.target_book, signal_date_hint=state.signal_day,
        )
    except (KeyError, ValueError, TypeError, IndexError, OSError, OverflowError):
        return _empty_funnel(state.signal_day)


def _compute_l106_funnel_cached(
    *,
    project_root: Path,
    panel_path: Path,
    metadata_path: Path,
    manifest_path: Path,
    targets_path: Path,
    manifest: dict[str, Any] | None,
    target_book: dict[str, float],
    signal_date_hint: str | None,
) -> dict[str, Any]:
    cache_key = (
        signal_date_hint,
        tuple(sorted(target_book.items())),
        _file_sig(project_root / "config/base.yaml"),
        _file_sig(panel_path),
        _file_sig(metadata_path),
        _file_sig(manifest_path),
        _file_sig(targets_path),
    )
    cached = _FUNNEL_CACHE.get(cache_key)
    if cached is not None:
        _FUNNEL_CACHE.move_to_end(cache_key)
        return cached

    if not panel_path.is_file():
        empty = _empty_funnel(signal_date_hint)
        _lru_put(_FUNNEL_CACHE, cache_key, empty)
        return empty

    try:
        panel = _load_panel_slice(panel_path)
        if panel.empty:
            empty = _empty_funnel(signal_date_hint)
            _lru_put(_FUNNEL_CACHE, cache_key, empty)
            return empty
        if metadata_path.is_file():
            metadata = pd.read_csv(metadata_path).set_index("coin_id", drop=False)
        else:
            meta_rows = (
                panel[["coin_id", "symbol", "name"]]
                .drop_duplicates("coin_id", keep="last")
                .set_index("coin_id", drop=False)
            )
            metadata = meta_rows
    except Exception:
        empty = _empty_funnel(signal_date_hint)
        _lru_put(_FUNNEL_CACHE, cache_key, empty)
        return empty

    if signal_date_hint is not None:
        hint = pd.Timestamp(signal_date_hint).normalize()
        dates = pd.to_datetime(panel["date"], errors="raise")
        if not dates.eq(hint).any():
            return _empty_funnel(signal_date_hint)
        panel = panel.loc[dates <= hint].copy()
    if panel.duplicated(["date", "coin_id"]).any():
        return _empty_funnel(signal_date_hint)

    # Build wide market bundle with standard Top-20 universe exclusions & 90D min history
    is_full_panel = len(panel["date"].unique()) > 120
    cfg = _load_research_config_cached(project_root)
    history = (manifest or {}).get("executable_universe_history")
    snapshots = history.get("snapshots", []) if isinstance(history, dict) else []
    ranks = [int(m.get("original_rank") or 0) for snap in snapshots if isinstance(snap, dict)
             for m in snap.get("members", []) if isinstance(m, dict)]
    cfg.universe.universe_size = max([60, *ranks])
    min_hist = cfg.universe.min_history_days
    market = l106_signal_market(prepare_market_data(panel, metadata, cfg))
    if market.price.empty:
        empty = _empty_funnel(signal_date_hint)
        _lru_put(_FUNNEL_CACHE, cache_key, empty)
        return empty

    latest_btc = _finite_float(market.raw_price["bitcoin"].iloc[-1]) if "bitcoin" in market.raw_price else None
    if latest_btc is None or latest_btc <= 0:
        return _empty_funnel(signal_date_hint)
    warmup_offset = min(max(380, min_hist + 5), max(0, len(market.price.index) - 1)) if is_full_panel else 0
    eval_idx = market.price.index[warmup_offset:]
    if signal_date_hint is not None:
        hint_ts = pd.Timestamp(signal_date_hint).normalize()
        clipped = eval_idx[eval_idx <= hint_ts]
        if clipped.empty or clipped[-1] != hint_ts:
            return _empty_funnel(signal_date_hint)
        eval_idx = clipped

    universe_idx = market.price.index[max(0, warmup_offset - L106_SMOOTH_SPEC.dispersion_lookback):]
    try:
        univ60 = build_rebalance_universe(market, list(universe_idx), cfg)
        univ20 = univ60[univ60["universe_rank"] <= 20][
            ["rebalance_date", "coin_id", "symbol", "universe_rank"]
        ].copy()
    except ValueError:
        # A missing eligible universe must not silently become raw market-cap ranks.
        univ20 = pd.DataFrame(columns=["rebalance_date", "coin_id", "symbol", "universe_rank"])

    bitget_symbol_map: dict[str, str] = {}
    if manifest is not None:
        exec_u = manifest.get("executable_universe")
        if isinstance(exec_u, dict):
            for item in exec_u.get("members", []):
                if isinstance(item, dict) and item.get("coin_id") and item.get("bitget_symbol"):
                    bitget_symbol_map[str(item["coin_id"])] = str(item["bitget_symbol"])
        snaps = manifest.get("executable_universe_history", {})
        snap_list = snaps.get("snapshots", []) if isinstance(snaps, dict) else []
        snap_rows: list[dict[str, Any]] = []
        snap_dates: set[pd.Timestamp] = set()
        for snap in snap_list:
            if not isinstance(snap, dict) or not snap.get("as_of"):
                continue
            dt = pd.to_datetime(str(snap["as_of"]), utc=True).tz_localize(None).normalize()
            if dt not in universe_idx:
                continue
            snap_dates.add(dt)
            for m in snap.get("members", []):
                if not isinstance(m, dict):
                    continue
                cid = str(m.get("coin_id") or "")
                sym = str(m.get("symbol") or cid.upper())
                if m.get("bitget_symbol"):
                    bitget_symbol_map[cid] = str(m["bitget_symbol"])
                snap_rows.append(
                    {
                        "rebalance_date": dt,
                        "coin_id": cid,
                        "symbol": sym,
                        "universe_rank": int(m.get("final_rank") or 20),
                    }
                )
        if snap_dates:
            keep = univ20[~univ20["rebalance_date"].isin(snap_dates)]
            univ20 = pd.concat([keep, pd.DataFrame(snap_rows)], ignore_index=True)

    last_ts = pd.Timestamp(eval_idx[-1])
    last_date_str = last_ts.date().isoformat()

    # Layer 1: G4p BTC Positive-Surplus Volatility-Normalized Ramp
    g4p_series = btc_positive_vol_ramp(
        market.price,
        eval_idx,
        ma_windows=L106_SMOOTH_SPEC.btc_ramp_windows,
        vol_multipliers=L106_SMOOTH_SPEC.btc_ramp_vol_multipliers,
        vol_window=L106_SMOOTH_SPEC.btc_ramp_vol_window,
    )
    g4p_val = float(g4p_series.loc[last_ts]) if last_ts in g4p_series.index else 0.0

    btc_close: float | None = None
    sma_75: float | None = None
    sma_100: float | None = None
    sma_125: float | None = None
    wakeup_sma_price: float | None = None
    wakeup_sma_window: int | None = None
    btc_dvol_60: float | None = None
    dist_wakeup_pct: float | None = None
    if "bitcoin" in market.price.columns:
        btc_series = pd.to_numeric(market.price["bitcoin"], errors="coerce")
        btc_series = btc_series.where(btc_series.gt(0) & np.isfinite(btc_series)).asfreq("D")
        btc_close = _finite_float(btc_series.loc[last_ts])
        s75 = btc_series.rolling(75).mean()
        s100 = btc_series.rolling(100).mean()
        s125 = btc_series.rolling(125).mean()
        dvol = btc_series.pct_change(fill_method=None).rolling(60).std()
        sma_75 = _finite_float(s75.loc[last_ts])
        sma_100 = _finite_float(s100.loc[last_ts])
        sma_125 = _finite_float(s125.loc[last_ts])
        btc_dvol_60 = _finite_float(dvol.loc[last_ts])
        sma_candidates = [
            (w, val)
            for w, val in ((75, sma_75), (100, sma_100), (125, sma_125))
            if val is not None and val > 0.0
        ]
        if len(sma_candidates) == 3:
            wakeup_sma_window, wakeup_sma_price = min(
                sma_candidates,
                key=lambda item: (item[1], item[0]),
            )
        if btc_close is not None and wakeup_sma_price is not None and wakeup_sma_price > 0.0:
            dist_wakeup_pct = round((btc_close / wakeup_sma_price - 1.0) * 100.0, 4)

    # Layer 2: B2 Two-Book Smooth Breadth Ramp {40, 50, 60}D
    b40: float | None = None
    b50: float | None = None
    b60: float | None = None
    b_mean: float | None = None
    book_b_ramp = 0.0
    if not univ20.empty and len(market.price.index) >= 5:
        # Keep the same warm-up semantics as the engine, including on a short panel.
        breadth = {
            w: _finite_float(top20_breadth(market, univ20, eval_idx, ma_window=w).loc[last_ts])
            for w in L106_SMOOTH_SPEC.breadth_windows
        }
        b40, b50, b60 = breadth[40], breadth[50], breadth[60]
        finite_b = [v for v in (b40, b50, b60) if v is not None]
        if finite_b:
            b_mean = float(sum(finite_b) / len(finite_b))
            lo = float(L106_SMOOTH_SPEC.breadth_ramp_low)
            hi = float(L106_SMOOTH_SPEC.breadth_ramp_high)
            book_b_ramp = float(np.clip((b_mean - lo) / max(hi - lo, 1e-6), 0.0, 1.0))
    a_share = float(L106_SMOOTH_SPEC.breadth_book_a_share)
    two_book_scalar = a_share + (1.0 - a_share) * book_b_ramp

    # Layer 3: D1 Smooth 3x3 Cross-Sectional Dispersion Overlay
    d14_raw: float | None = None
    d21_raw: float | None = None
    d28_raw: float | None = None
    d1_scalar = 1.0
    if not univ20.empty and len(market.price.index) >= 15:
        d_series_map: dict[int, pd.Series] = {}
        for w in L106_SMOOTH_SPEC.dispersion_windows:
            d_series_map[int(w)] = top20_dispersion(market, univ20, universe_idx, window=int(w))
        d14_raw = _finite_float(d_series_map[14].loc[last_ts])
        d21_raw = _finite_float(d_series_map[21].loc[last_ts])
        d28_raw = _finite_float(d_series_map[28].loc[last_ts])
        lb = int(L106_SMOOTH_SPEC.dispersion_lookback)
        d_parts = [
            dispersion_exposure(d_series_map[int(w)], percentile=float(p), lookback=lb)
            for w in L106_SMOOTH_SPEC.dispersion_windows
            for p in L106_SMOOTH_SPEC.dispersion_percentiles
        ]
        d_mean_ser = sum(d_parts[1:], d_parts[0].copy()) / float(len(d_parts))
        d1_scalar = _finite_float(d_mean_ser.loc[last_ts]) or 1.0

    # Layer 4 & 5: Uni5 Scores, Fast-Horizon {14,21,28}D Agreement, Smooth-A6 Hurdles & Top-20 Leaderboard
    leaderboard: list[dict[str, Any]] = []
    top3_mean_score: float | None = None
    btc_uni5: float | None = None

    if not univ20.empty:
        # Match the live U_t union BTC ranking without changing B2 or D1 membership.
        scoring_universe = pd.concat([
            univ20[["rebalance_date", "coin_id"]],
            univ20[["rebalance_date"]].drop_duplicates().assign(coin_id="bitcoin"),
        ], ignore_index=True)
        sig_panel = build_signal_panel(
            market,
            scoring_universe,
            L106_SMOOTH_SPEC.signal_specs[0],
            include_btc=True,
        ).reindex(eval_idx)
        vol_win = int(L106_SMOOTH_SPEC.vol_windows[0])
        vol_df = realized_volatility(market.price, window=vol_win).reindex(eval_idx)

        day_univ = univ20[univ20["rebalance_date"] == last_ts].sort_values("universe_rank")

        day_scores = sig_panel.loc[last_ts] if last_ts in sig_panel.index else pd.Series(dtype=float)
        btc_uni5 = _finite_float(day_scores.get("bitcoin"))

        # Fast-horizon {14, 21, 28}D agreement per coin on last_ts
        fast_wins = L106_SMOOTH_SPEC.fast_agree_windows or (14, 21, 28)
        fast_ratios: dict[str, float] = {}
        for cid in day_univ["coin_id"].astype(str):
            if cid not in market.price.columns:
                fast_ratios[cid] = 0.0
                continue
            col_s = pd.to_numeric(market.price[cid], errors="coerce")
            cur_p = _finite_float(col_s.loc[last_ts])
            if cur_p is None or cur_p <= 0.0:
                fast_ratios[cid] = 0.0
                continue
            pos_cnt = 0
            fin_cnt = 0
            for fw in fast_wins:
                shifted_val = _finite_float(col_s.shift(int(fw)).loc[last_ts])
                if shifted_val is not None and shifted_val > 0.0:
                    fin_cnt += 1
                    if cur_p / shifted_val - 1.0 > 0.0:
                        pos_cnt += 1
            fast_ratios[cid] = round(pos_cnt / float(len(fast_wins)), 2) if fin_cnt == len(fast_wins) else 0.0

        hurdles = L106_SMOOTH_SPEC.btc_relative_hurdles or (0.0, 0.01, 0.02, 0.03)

        # Determine base-hurdle (0.00) eligible ranking for Top-3 frontier reference
        eligible_scores: list[tuple[str, float]] = []
        for cid in day_scores.index:
            sc = _finite_float(day_scores.get(cid))
            if sc is None or sc <= 0.0:
                continue
            if cid != "bitcoin" and (btc_uni5 is None or sc < btc_uni5):
                continue
            eligible_scores.append((cid, sc))
        eligible_scores.sort(key=lambda item: (-item[1], item[0]))
        if eligible_scores:
            top_slice = eligible_scores[: min(3, len(eligible_scores))]
            top3_mean_score = sum(s for _, s in top_slice) / float(len(top_slice))

        elig_rank_map = {cid: idx + 1 for idx, (cid, _) in enumerate(eligible_scores)}
        sym_fallback = (
            panel.drop_duplicates("coin_id", keep="last").set_index("coin_id")["symbol"].to_dict()
        )

        for _, urow in day_univ.iterrows():
            cid = str(urow["coin_id"])
            sym = str(urow.get("symbol") or sym_fallback.get(cid) or cid.upper())
            rk = int(urow["universe_rank"])
            close_px = _finite_float(market.price.at[last_ts, cid]) if cid in market.price.columns else None
            sc = _finite_float(day_scores.get(cid))
            v60 = _finite_float(vol_df.at[last_ts, cid]) if cid in vol_df.columns else None
            excess = (
                0.0
                if cid == "bitcoin" and sc is not None
                else (sc - btc_uni5 if sc is not None and btc_uni5 is not None else None)
            )

            passed_cnt = 0
            if sc is not None and sc > 0.0:
                for h in hurdles:
                    if cid == "bitcoin" or (btc_uni5 is not None and sc >= btc_uni5 + float(h)):
                        passed_cnt += 1

            frontier_status: Literal[
                "TOP1_LEADER",
                "TOP3_FRONTIER",
                "HYSTERESIS_HOLD",
                "BELOW_FRONTIER",
                "FAIL_BTC_HURDLE",
                "NEGATIVE_MOMENTUM",
            ]
            if sc is None or sc <= 0.0:
                frontier_status = "NEGATIVE_MOMENTUM"
            elif passed_cnt == 0:
                frontier_status = "FAIL_BTC_HURDLE"
            else:
                e_rk = elig_rank_map.get(cid)
                hold_floor = (0.80 * top3_mean_score) if top3_mean_score is not None else 0.0
                if e_rk == 1:
                    frontier_status = "TOP1_LEADER"
                elif e_rk is not None and e_rk <= 3 and sc >= hold_floor:
                    frontier_status = "TOP3_FRONTIER"
                elif top3_mean_score is not None and sc >= hold_floor:
                    frontier_status = "HYSTERESIS_HOLD"
                else:
                    frontier_status = "BELOW_FRONTIER"

            tgt_w = float(target_book.get(cid, 0.0))
            leaderboard.append(
                {
                    "rank": rk,
                    "asset": cid,
                    "symbol": sym,
                    "bitget_symbol": bitget_symbol_map.get(cid, f"{sym}USDT"),
                    "close": round(close_px, 6) if close_px is not None else None,
                    "uni5_score": round(sc, 6) if sc is not None else None,
                    "fast_agree_ratio": fast_ratios.get(cid, 0.0),
                    "vs_btc_excess": round(excess, 6) if excess is not None else None,
                    "hurdles_passed": passed_cnt,
                    "top3_frontier_status": frontier_status,
                    "vol_60d": round(v60, 6) if v60 is not None else None,
                    "target_weight": round(tgt_w, 6),
                }
            )

    result = {
        "signal_date": last_date_str,
        "layer1_g4p": {
            "ramp_value": round(g4p_val, 6),
            "gate_open": bool(g4p_val > 1e-9),
            "btc_price": round(btc_close, 2) if btc_close is not None else None,
            "sma_75": round(sma_75, 2) if sma_75 is not None else None,
            "sma_100": round(sma_100, 2) if sma_100 is not None else None,
            "sma_125": round(sma_125, 2) if sma_125 is not None else None,
            "wakeup_sma_price": round(wakeup_sma_price, 2) if wakeup_sma_price is not None else None,
            "wakeup_sma_window": wakeup_sma_window,
            "daily_vol_60d": round(btc_dvol_60, 6) if btc_dvol_60 is not None else None,
            "distance_to_wakeup_pct": dist_wakeup_pct,
        },
        "layer2_b2": {
            "breadth_40d": round(b40, 4) if b40 is not None else None,
            "breadth_50d": round(b50, 4) if b50 is not None else None,
            "breadth_60d": round(b60, 4) if b60 is not None else None,
            "breadth_mean": round(b_mean, 4) if b_mean is not None else None,
            "ramp_low": float(L106_SMOOTH_SPEC.breadth_ramp_low),
            "ramp_high": float(L106_SMOOTH_SPEC.breadth_ramp_high),
            "book_b_ramp": round(book_b_ramp, 6),
            "two_book_scalar": round(two_book_scalar, 6),
        },
        "layer3_d1": {
            "dispersion_14d": round(d14_raw, 6) if d14_raw is not None else None,
            "dispersion_21d": round(d21_raw, 6) if d21_raw is not None else None,
            "dispersion_28d": round(d28_raw, 6) if d28_raw is not None else None,
            "scalar": round(d1_scalar, 6),
        },
        "combined_macro_multiplier": round(g4p_val * two_book_scalar * d1_scalar, 6),
        "top3_eligible_mean_score": round(top3_mean_score, 6) if top3_mean_score is not None else None,
        "btc_uni5_score": round(btc_uni5, 6) if btc_uni5 is not None else None,
        "leaderboard": leaderboard,
    }
    _lru_put(_FUNNEL_CACHE, cache_key, result)
    return result


def _parse_positions(latest_doc: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(latest_doc, dict):
        return []
    report = latest_doc.get("report")
    if not isinstance(report, dict):
        return []
    raw_positions = report.get("positions_after")
    if not isinstance(raw_positions, list):
        return []
    raw_stops = report.get("normalized_short_stops")
    stops_map = raw_stops if isinstance(raw_stops, dict) else {}

    out: list[dict[str, Any]] = []
    for item in raw_positions:
        if not isinstance(item, dict):
            continue
        total = _float_or_zero(item.get("total", item.get("qty")))
        qty = abs(total)
        if qty <= 1e-12:
            continue
        symbol = str(item.get("symbol") or "").upper()
        asset = str(item.get("asset") or symbol.removesuffix("USDT").lower())
        raw_side = position_side(item, total)
        if raw_side not in ("long", "short"):
            continue
        side: Literal["long", "short"] = "short" if raw_side == "short" else "long"
        entry_px = _float_or_zero(item.get("avgPrice") or item.get("avg_price"))
        mark_px = _float_or_zero(item.get("markPrice", item.get("mark_price")))
        notional = qty * mark_px
        iso_margin = _float_or_zero(item.get("positionBalance", item.get("isolated_margin")))
        margin_ratio_pct = (iso_margin / notional * 100.0) if notional > 0.0 else 0.0
        lev = _float_or_zero(item.get("leverage")) or 4.0
        upnl = _finite_float(item.get("unrealisedPnl", item.get("unrealised_pnl")))
        if upnl is None:
            upnl = (mark_px - entry_px) * qty * (1 if side == "long" else -1) if min(mark_px, entry_px) > 0 else 0.0
        liq_px = _finite_float(item.get("liquidationPrice"))
        if liq_px is not None and liq_px <= 0.0:
            liq_px = None
        dist_liq_pct: float | None = None
        if liq_px is not None and mark_px > 0.0:
            if side == "long":
                dist_liq_pct = round((mark_px - liq_px) / mark_px * 100.0, 2)
            else:
                dist_liq_pct = round((liq_px - mark_px) / mark_px * 100.0, 2)
        stop_px = _finite_float(stops_map.get(symbol) if side == "short" else None)
        margin_mode = str(item.get("marginMode") or report.get("margin_mode") or "").lower()
        buffer_ok = bool(
            margin_mode == "isolated"
            and dist_liq_pct is not None and dist_liq_pct >= 40.0 and entry_px > 0 and iso_margin > 0
        )
        out.append(
            {
                "symbol": symbol,
                "asset": asset,
                "side": side,
                "qty": qty,
                "entry_price": round(entry_px, 6),
                "mark_price": round(mark_px, 6),
                "notional_usdt": round(notional, 4),
                "isolated_margin_usdt": round(iso_margin, 4),
                "margin_ratio_pct": round(margin_ratio_pct, 2),
                "leverage": lev,
                "unrealised_pnl_usdt": round(upnl, 4),
                "liquidation_price": round(liq_px, 6) if liq_px is not None else None,
                "distance_to_liq_pct": dist_liq_pct,
                "stop_loss_price": round(stop_px, 6) if stop_px is not None else None,
                "buffer_healthy": buffer_ok,
            }
        )
    out.sort(key=lambda row: (-float(row["notional_usdt"]), str(row["symbol"])))
    return out


def _normalize_fill_record(raw: dict[str, Any], default_date: str) -> dict[str, Any] | None:
    symbol = str(raw.get("symbol") or "").upper()
    qty = abs(_float_or_zero(raw.get("qty") or raw.get("filled_size")))
    if not symbol or qty <= 1e-12:
        return None
    avg_price = _float_or_zero(raw.get("avg_price") or raw.get("avgPrice"))
    notional = _float_or_zero(raw.get("notional")) or (qty * avg_price)
    fee = abs(_float_or_zero(raw.get("fee")))
    fee_bps = (fee / notional * 10_000.0) if notional > 0.0 else 0.0

    raw_children = raw.get("child_fills")
    child_rows: list[dict[str, Any]] = []
    maker_qty_from_children = 0.0
    taker_qty_from_children = 0.0
    if isinstance(raw_children, list):
        for c in raw_children:
            if not isinstance(c, dict):
                continue
            c_qty = abs(_float_or_zero(c.get("qty")))
            if c_qty <= 1e-12:
                continue
            c_px = _float_or_zero(c.get("avg_price"))
            c_notional = _float_or_zero(c.get("notional")) or (c_qty * c_px)
            c_fee = abs(_float_or_zero(c.get("fee")))
            c_bps = (c_fee / c_notional * 10_000.0) if c_notional > 0.0 else 0.0
            leg_type = str(c.get("leg_type") or "ioc_collar")
            if leg_type == "post_only":
                maker_qty_from_children += c_qty
            else:
                taker_qty_from_children += c_qty
            child_rows.append(
                {
                    "order_id": str(c.get("order_id") or ""),
                    "leg_type": leg_type,
                    "qty": c_qty,
                    "avg_price": round(c_px, 6),
                    "notional_usdt": round(c_notional, 4),
                    "fee_usdt": round(c_fee, 6),
                    "fee_bps": round(c_bps, 2),
                    "status": str(c.get("status") or "filled"),
                }
            )

    explicit_maker = _finite_float(raw.get("maker_filled_qty"))
    explicit_taker = _finite_float(raw.get("taker_filled_qty"))
    role: Literal["MAKER", "TAKER", "BLENDED"]
    maker_share_pct: float
    if explicit_maker is not None or explicit_taker is not None:
        m_q = max(0.0, explicit_maker or 0.0)
        t_q = max(0.0, explicit_taker or 0.0)
        tot_q = m_q + t_q
        maker_share_pct = (m_q / tot_q * 100.0) if tot_q > 0.0 else 0.0
        role = "MAKER" if (m_q > 0.0 and t_q <= 1e-12) else ("BLENDED" if m_q > 0.0 else "TAKER")
    elif child_rows:
        tot_q = maker_qty_from_children + taker_qty_from_children
        maker_share_pct = (maker_qty_from_children / tot_q * 100.0) if tot_q > 0.0 else 0.0
        role = (
            "MAKER"
            if (maker_qty_from_children > 0.0 and taker_qty_from_children <= 1e-12)
            else ("BLENDED" if maker_qty_from_children > 0.0 else "TAKER")
        )
    else:
        exec_mode = str(raw.get("execution_mode") or "").lower()
        if exec_mode == "post_only" or (0.0 < fee_bps <= 3.0):
            role = "MAKER"
            maker_share_pct = 100.0
        else:
            role = "TAKER"
            maker_share_pct = 0.0

    side = str(raw.get("side") or "").lower()
    action = str(raw.get("action") or "TRADE").upper()
    pos_side = str(raw.get("position_side") or "").lower()
    if pos_side not in {"long", "short"}:
        if side == "buy" and action in {"OPEN", "INCREASE"}:
            pos_side = "long"
        elif side == "sell" and action in {"REDUCE", "DECREASE", "CLOSE"}:
            pos_side = "long"
        else:
            pos_side = "short"

    reason_raw = str(raw.get("reason") or "").strip()
    trig_raw = str(raw.get("triggered_at") or "").strip()
    return {
        "date": default_date,
        "triggered_at": trig_raw or None,
        "order_id": str(raw.get("order_id") or raw.get("client_oid") or ""),
        "symbol": symbol,
        "action": action,
        "side": side,
        "position_side": pos_side,
        "qty": qty,
        "avg_price": round(avg_price, 6),
        "notional_usdt": round(notional, 4),
        "fee_usdt": round(fee, 6),
        "realized_fee_bps": round(fee_bps, 2),
        "liquidity_role": role,
        "maker_share_pct": round(maker_share_pct, 1),
        "child_leg_count": len(child_rows) if child_rows else 1,
        "child_fills": child_rows,
        "reason": reason_raw or None,
    }


def _extract_recent_fills(
    journal_rows: list[dict[str, str]],
    latest_doc: dict[str, Any] | None,
    limit: int = 25,
) -> list[dict[str, Any]]:
    seen_ids: set[str] = set()
    fills: list[dict[str, Any]] = []

    if isinstance(latest_doc, dict):
        report = latest_doc.get("report")
        raw_fills = report.get("fills") if isinstance(report, dict) else None
        exec_date = _iso_date_prefix(latest_doc.get("execution_hint")) or ""
        if isinstance(raw_fills, list):
            for rf in reversed(raw_fills):
                if not isinstance(rf, dict):
                    continue
                norm = _normalize_fill_record(rf, exec_date)
                if norm is None:
                    continue
                oid = str(norm["order_id"])
                if oid and oid in seen_ids:
                    continue
                if oid:
                    seen_ids.add(oid)
                fills.append(norm)

    for jrow in reversed(journal_rows):
        row_date = str(jrow.get("date") or "").strip()
        raw_trades_str = jrow.get("trades") or "[]"
        try:
            parsed_trades = json.loads(raw_trades_str)
        except json.JSONDecodeError:
            continue
        if not isinstance(parsed_trades, list):
            continue
        for trade in reversed(parsed_trades):
            if not isinstance(trade, dict):
                continue
            norm = _normalize_fill_record(trade, row_date)
            if norm is None:
                continue
            oid = str(norm["order_id"])
            if oid and oid in seen_ids:
                continue
            if oid:
                seen_ids.add(oid)
            fills.append(norm)
            if len(fills) >= limit:
                return fills
    return fills[:limit]


def _build_equity_curve(
    journal_rows: list[dict[str, str]],
    live_equity_override: tuple[str, float] | None = None,
) -> tuple[list[dict[str, Any]], float | None, float | None]:
    """Build daily equity & drawdown curve from journal rows, returning (points, cum_return_pct, max_dd_pct)."""
    if not journal_rows:
        return [], None, None

    points: list[dict[str, Any]] = []
    nav = 1.0
    peak_nav = 1.0
    max_dd_pct = 0.0
    prev_eq: float | None = None

    for idx, row in enumerate(journal_rows):
        dt = str(row.get("date") or "").strip()
        eq = _finite_float(row.get("equity"))
        if not dt or eq is None or eq <= 0.0:
            continue
        cash = _float_or_zero(row.get("cash"))
        pos_val = _float_or_zero(row.get("position_value"))
        cap_flow = _float_or_zero(row.get("capital_flow"))
        explicit_ret = _finite_float(row.get("day_return"))

        if idx == 0 or prev_eq is None or prev_eq <= 0.0:
            day_ret = 0.0
        elif explicit_ret is not None:
            day_ret = explicit_ret
        else:
            day_ret = (eq - cap_flow - prev_eq) / prev_eq

        nav *= 1.0 + day_ret
        peak_nav = max(peak_nav, nav)
        dd_pct = (nav / peak_nav - 1.0) * 100.0
        max_dd_pct = min(max_dd_pct, dd_pct)
        prev_eq = eq

        points.append(
            {
                "date": dt,
                "equity_usdt": round(eq, 4),
                "cash_usdt": round(cash, 4),
                "position_value_usdt": round(pos_val, 4),
                "day_return_pct": round(day_ret * 100.0, 4),
                "cumulative_return_pct": round((nav - 1.0) * 100.0, 4),
                "drawdown_pct": round(dd_pct, 4),
            }
        )

    if live_equity_override is not None and points:
        live_dt, live_eq = live_equity_override
        last_pt = points[-1]
        if live_eq > 0.0 and live_dt >= str(last_pt["date"]) and abs(live_eq - float(last_pt["equity_usdt"])) > 0.01:
            base_eq = float(last_pt["equity_usdt"])
            intraday_ret = (live_eq - base_eq) / base_eq if base_eq > 0.0 else 0.0
            nav_live = nav * (1.0 + intraday_ret)
            peak_live = max(peak_nav, nav_live)
            dd_live = (nav_live / peak_live - 1.0) * 100.0
            max_dd_pct = min(max_dd_pct, dd_live)
            if live_dt == str(last_pt["date"]):
                combined_day_ret = ((1.0 + float(last_pt["day_return_pct"]) / 100.0) * (1.0 + intraday_ret) - 1.0) * 100.0
                points[-1] = {
                    **last_pt,
                    "equity_usdt": round(live_eq, 4),
                    "day_return_pct": round(combined_day_ret, 4),
                    "cumulative_return_pct": round((nav_live - 1.0) * 100.0, 4),
                    "drawdown_pct": round(dd_live, 4),
                }
            else:
                points.append(
                    {
                        "date": live_dt,
                        "equity_usdt": round(live_eq, 4),
                        "cash_usdt": float(last_pt["cash_usdt"]),
                        "position_value_usdt": float(last_pt["position_value_usdt"]),
                        "day_return_pct": round(intraday_ret * 100.0, 4),
                        "cumulative_return_pct": round((nav_live - 1.0) * 100.0, 4),
                        "drawdown_pct": round(dd_live, 4),
                    }
                )
            nav = nav_live

    if not points:
        return [], None, None
    return points, round((nav - 1.0) * 100.0, 4), round(max_dd_pct, 4)


def _build_gates(
    *,
    state: HandoffState,
    data_audit_doc: dict[str, Any] | None,
    equiv_doc: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    def today(doc: dict[str, Any] | None) -> dict[str, Any] | None:
        checked = utc_timestamp((doc or {}).get("checked_at"))
        if checked and checked.date() == state.now.date() and checked <= state.now:
            return doc
        return None

    manifest_doc = state.manifest
    health_doc = today(state.health)
    audit_doc = today(state.audit)
    prepared = state.prepared or {}
    today_prep = prepared.get("execution_day") == state.now.date().isoformat()
    today_execution = state.execution_at and state.execution_at.date() == state.now.date()
    gates: list[dict[str, Any]] = [
        {
            "id": "prepare_0818",
            "label": "08:18 盘前预备 (Prepare)",
            "schedule": PREPARE_SCHEDULE_BJ,
            "state": "ok" if state.prepared_ok else "error" if today_prep else "pending",
            "detail": (
                f"预备回执已核验 · 执行日 {prepared['execution_day']}" if state.prepared_ok
                else "当日预备回执校验失败" if today_prep else "等待今日 08:18 预备回执"
            ),
            "checked_at": str(prepared.get("prepared_at") or "") or None,
        },
        {
            "id": "execute_0905",
            "label": "09:05 统一执行 (Execute)",
            "schedule": EXECUTE_SCHEDULE_BJ,
            "state": "ok" if state.execution_ok else "error" if today_execution and not state.cutover else "pending",
            "detail": (
                f"执行正常 · {state.now.date()}" if state.execution_ok else PRE_CUTOVER_BADGE_ZH
                if state.cutover else "当日执行记录异常" if today_execution else "等待当日成功执行记录"
            ),
            "checked_at": state.execution_at.isoformat() if state.execution_at and not state.cutover else None,
        },
    ]

    # 3. 19:00 Monitor
    if health_doc is not None:
        exit_code = _finite_float(health_doc.get("audit_exit"))
        ok_mon = bool(audit_doc and state.account_ok and health_doc.get("issues") == [] and exit_code == 0)
        gates.append(
            {
                "id": "monitor_1900",
                "label": "19:00 独立巡检 (Monitor)",
                "schedule": MONITOR_SCHEDULE_BJ,
                "state": "ok" if ok_mon else "error",
                "detail": "只读健康巡检通过 · 0 告警" if ok_mon else f"巡检发现异常 (exit={exit_code})",
                "checked_at": str(health_doc.get("checked_at") or "") or None,
            }
        )
    else:
        gates.append(
            {
                "id": "monitor_1900",
                "label": "19:00 独立巡检 (Monitor)",
                "schedule": MONITOR_SCHEDULE_BJ,
                "state": "pending",
                "detail": "等待 19:00 巡检报告",
                "checked_at": None,
            }
        )

    # 4. Data Audit
    expected_day = (state.now.date() - timedelta(days=1)).isoformat()
    if manifest_doc is not None and "data_audit_passed" in manifest_doc and state.signal_day == expected_day:
        passed = (
            manifest_doc.get("data_audit_passed") is True
            and manifest_doc.get("tracked_spec") == state.profile.spec
            and manifest_doc.get("index_end_date") == expected_day
        )
        checks_cnt = (
            len(data_audit_doc.get("checks", []))
            if isinstance(data_audit_doc, dict) and isinstance(data_audit_doc.get("checks"), list)
            else 0
        )
        gates.append(
            {
                "id": "data_audit",
                "label": "数据完整性审计 (Data Audit)",
                "schedule": "每次信号刷新强制门禁",
                "state": "ok" if passed else "error",
                "detail": (
                    f"通过 ({checks_cnt} 项检查 · 0 硬错误)"
                    if passed and checks_cnt
                    else ("数据指纹与完备性通过" if passed else "数据审计未通过")
                ),
                "checked_at": state.signal_day,
            }
        )
    else:
        gates.append(
            {
                "id": "data_audit",
                "label": "数据完整性审计 (Data Audit)",
                "schedule": "每次信号刷新强制门禁",
                "state": "pending",
                "detail": "等待当日数据审计报告",
                "checked_at": None,
            }
        )

    # 5. Signal Equivalence
    equiv_doc = today(equiv_doc)
    if equiv_doc is not None:
        ov_rows = equiv_doc.get("overlapping_rows")
        diff_rows = equiv_doc.get("differing_rows")
        passed_eq = (
            equiv_doc.get("passed") is True
            and equiv_doc.get("spec") == equiv_doc.get("expected_spec") == state.profile.spec
            and equiv_doc.get("end_date") == state.signal_day == expected_day
            and type(ov_rows) is int and ov_rows >= 0
            and type(diff_rows) is int and diff_rows == 0
        )
        gates.append(
            {
                "id": "signal_equivalence",
                "label": "回测-实盘信号等价 (Signal Equivalence)",
                "schedule": "每次发单前强制校验",
                "state": "ok" if passed_eq else "error",
                "detail": f"核对 {ov_rows} 条事件 · 0 差异" if passed_eq else "当日规格或信号等价性核对未通过",
                "checked_at": str(equiv_doc.get("checked_at") or "") or None,
            }
        )
    else:
        gates.append(
            {
                "id": "signal_equivalence",
                "label": "回测-实盘信号等价 (Signal Equivalence)",
                "schedule": "每次发单前强制校验",
                "state": "pending",
                "detail": "等待当日信号等价性报告",
                "checked_at": None,
            }
        )

    # 6. Live Audit
    if audit_doc is not None:
        hard_fails = audit_doc.get("hard_failures")
        checks = audit_doc.get("checks", [])
        total_c = len(checks) if isinstance(checks, list) else 0
        ok_c = sum(1 for c in checks if isinstance(c, dict) and c.get("ok")) if isinstance(checks, list) else 0
        gates.append(
            {
                "id": "live_audit",
                "label": "实盘账本对账 (Live Audit)",
                "schedule": "仓位 / 逐仓保证金 / 订单全量核对",
                "state": "ok" if type(hard_fails) is int and hard_fails == 0 else "error",
                "detail": f"{ok_c}/{total_c} 项核对通过 · {hard_fails} 硬失败",
                "checked_at": str(audit_doc.get("checked_at") or "") or None,
            }
        )
    else:
        gates.append(
            {
                "id": "live_audit",
                "label": "实盘账本对账 (Live Audit)",
                "schedule": "仓位 / 逐仓保证金 / 订单全量核对",
                "state": "pending",
                "detail": "未找到实盘对账报告",
                "checked_at": None,
            }
        )

    return gates


def load_live_dashboard(settings: Settings) -> dict[str, Any]:
    """Read one consistent snapshot, retrying a concurrent refresh once."""
    for _ in range(2):
        payload = _load_live_dashboard_once(settings)
        if payload is not None:
            return copy.deepcopy(payload)
        _FUNNEL_CACHE.clear()
    raise RuntimeError("live dashboard sources changed during both snapshot attempts")


def _load_live_dashboard_once(settings: Settings) -> dict[str, Any] | None:
    t_start = time.perf_counter()
    peer_arb = _probe_peer_arb_cached(settings)
    active_track, layout, track_sig = resolve_active_track(settings)

    report_root = Path(settings.report_root)
    data_root = Path(settings.data_root)

    sig_dir = report_root / layout.signal_dir.name
    live_dir = report_root / layout.live_dir.name
    prior_dir = report_root / LIVE_TRACK_PROFILES[PRIOR_TRACK].live_dir.name
    manifest_path = sig_dir / "manifest.json"
    targets_path = sig_dir / "oos_targets.csv"
    data_audit_path = sig_dir / "data_audit.json"
    state_file = data_root / layout.state_path("execution_state.json").name
    panel_path = data_root / "processed" / "panel_daily.csv"
    metadata_path = data_root / "processed" / "metadata.csv"
    watched_paths = publication_inputs(active_track, live_dir, settings.project_root, data_root)
    generation = publication_generation(*watched_paths, live_dir / "capital_handoff.json")

    def snapshot_key(track: str, signature: FileSignature, stamp: datetime) -> tuple[Any, ...]:
        return (
            track, signature, stamp.date(), stamp.time() >= PREPARE_UTC, stamp.time() >= LIVE_EXECUTION_UTC,
            *(_file_sig(path) for path in watched_paths),
        )

    now = _utc_now()
    full_cache_key = snapshot_key(active_track, track_sig, now)
    cached_payload = _DASHBOARD_CACHE.get(full_cache_key)
    if cached_payload is not None:
        _DASHBOARD_CACHE.move_to_end(full_cache_key)
        elapsed_ms = round((time.perf_counter() - t_start) * 1000.0, 3)
        return {
            **cached_payload,
            "peer_arb_url": settings.peer_arb_url.strip() or "http://127.0.0.1:8787",
            "peer_arb": peer_arb,
            "cache_meta": {"cached": True, "compute_ms": elapsed_ms},
        }

    state = read_handoff_state(
        now=now, track=active_track, live_dir=live_dir, manifest_path=manifest_path, targets_path=targets_path,
        state_file=state_file,
    )
    funnel = handoff_funnel(
        state, project_root=settings.project_root, panel_path=panel_path, metadata_path=metadata_path,
        manifest_path=manifest_path, targets_path=targets_path,
    )
    handoff_payload = state.payload(funnel)
    effective_latest = state.latest
    journal_dir = prior_dir if state.cutover else live_dir
    effective_journal = _read_csv_rows_cached(journal_dir / "journal.csv")
    positions = _parse_positions(effective_latest)
    recent_fills = _extract_recent_fills(effective_journal, effective_latest)
    equity_usdt, available_usdt = state.equity, state.available
    locked_margin_usdt = state.positions.locked
    gross_notional_usdt = state.positions.notional
    gross_mult = gross_notional_usdt / equity_usdt if equity_usdt > 0.0 else 0.0
    margin_util = locked_margin_usdt / equity_usdt if equity_usdt > 0.0 else 0.0
    unrealised_pnl_usdt = sum(float(p["unrealised_pnl_usdt"]) for p in positions)
    as_of_utc = state.account_at.isoformat() if state.account_at else handoff_payload["as_of_utc"]
    live_eq_override = (
        (state.account_at.date().isoformat(), equity_usdt) if equity_usdt > 0 and state.account_at else None
    )
    equity_curve, cum_ret_pct, max_dd_pct = _build_equity_curve(effective_journal, live_eq_override)

    day_pnl_usdt: float | None = None
    day_return_pct: float | None = None
    if len(equity_curve) >= 2:
        prev_pt = equity_curve[-2]
        curr_pt = equity_curve[-1]
        day_pnl_usdt = round(float(curr_pt["equity_usdt"]) - float(prev_pt["equity_usdt"]), 4)
        day_return_pct = float(curr_pt["day_return_pct"])
    elif effective_journal:
        day_pnl_usdt = _finite_float(effective_journal[-1].get("day_pnl"))
        raw_dr = _finite_float(effective_journal[-1].get("day_return"))
        day_return_pct = round(raw_dr * 100.0, 4) if raw_dr is not None else None

    snapshot_spec = str(effective_latest.get("spec") or "") if isinstance(effective_latest, dict) else None

    account_summary: dict[str, Any] = {
        "equity_usdt": round(equity_usdt, 4),
        "cash_usdt": round(available_usdt, 4),
        "locked_margin_usdt": round(locked_margin_usdt, 4),
        "gross_position_notional_usdt": round(gross_notional_usdt, 4),
        "gross_exposure_multiple": round(gross_mult, 4),
        "margin_utilization": round(margin_util, 4),
        "unrealised_pnl_usdt": round(unrealised_pnl_usdt, 4),
        "day_pnl_usdt": day_pnl_usdt,
        "day_return_pct": day_return_pct,
        "cumulative_return_pct": cum_ret_pct,
        "max_drawdown_pct": max_dd_pct,
        "active_track": active_track,
        "tracked_spec": layout.spec,
        "snapshot_spec": snapshot_spec or None,
        "as_of_utc": as_of_utc,
        "pre_cutover_fallback_notice": PRE_CUTOVER_BADGE_ZH if state.cutover else None,
    }

    gates = _build_gates(
        state=state, data_audit_doc=_read_json_cached(data_audit_path),
        equiv_doc=_read_json_cached(live_dir / "signal_equivalence.json"),
    )

    # A new report or clock boundary can arrive during the cold panel read.
    # Discard this version before it can overwrite a newer balance on disk.
    current_track, _, current_sig = resolve_active_track(settings)
    if snapshot_key(current_track, current_sig, _utc_now()) != full_cache_key:
        return None
    try:
        _persist_capital_handoff_if_writable(live_dir, handoff_payload, generation)
    except RuntimeError:
        return None
    elapsed_ms = round((time.perf_counter() - t_start) * 1000.0, 3)
    base_payload: dict[str, Any] = {
        "account": account_summary,
        "handoff": handoff_payload,
        "funnel": funnel,
        "positions": positions,
        "recent_fills": recent_fills,
        "equity_curve": equity_curve,
        "gates": gates,
        "cache_meta": {"cached": False, "compute_ms": elapsed_ms},
    }
    _lru_put(_DASHBOARD_CACHE, full_cache_key, base_payload)
    return {
        **base_payload,
        "peer_arb_url": settings.peer_arb_url.strip() or "http://127.0.0.1:8787",
        "peer_arb": peer_arb,
    }


def load_live_handoff(settings: Settings) -> dict[str, Any]:
    """Return the machine-readable Idle-Cash Arbitrage Handoff contract."""
    dashboard = load_live_dashboard(settings)
    handoff: dict[str, Any] = dashboard["handoff"]
    return copy.deepcopy(handoff)
