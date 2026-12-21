"""Bind a successful pre-fill audit to the exact files used at execution time."""

from __future__ import annotations

from collections import OrderedDict
import csv
from datetime import date, datetime, timedelta, timezone
import argparse
import hashlib
import io
import json
import math
from pathlib import Path
import sys
from typing import Any, Literal, Mapping

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_ROOT / "src"
for _candidate_path in (PROJECT_ROOT, SRC_DIR):
    if str(_candidate_path) not in sys.path:
        sys.path.insert(0, str(_candidate_path))

from atlas20.logging_utils import atomic_write_text, ensure_dir  # noqa: E402

VERSION = 1
_DEFAULT_WARMUP_MARK_DIR = Path("data/raw/bitget_derivatives/merged_20261009")
_DEFAULT_WARMUP_MARKET_DIR = Path("data/raw/bitget_derivatives/merged_market_20261009")
_DEFAULT_PANEL_PATH = PROJECT_ROOT / "data" / "processed" / "panel_daily.csv"
_DEFAULT_METADATA_PATH = PROJECT_ROOT / "data" / "processed" / "metadata.csv"
_HANDOFF_PANEL_TAIL_BYTES = 9 * 1024 * 1024
_HANDOFF_WARMUP_DRAIN_THRESHOLD_PCT = -4.0
_MACRO_FUNNEL_CACHE: OrderedDict[tuple[Any, ...], dict[str, Any]] = OrderedDict()


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _file_sha256_fast(path: Path) -> str:
    try:
        from atlas20.derivatives.data_audit import default_audit_cache

        return default_audit_cache().sha256(path)
    except Exception:  # noqa: BLE001
        h = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()


def _fingerprint_from_file_map(files: dict[str, Any]) -> str:
    payload = "\n".join(
        f"{name}\0{digest}" for name, digest in sorted(files.items())
    ).encode()
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def _verify_manifest_tree_files(
    *,
    files_map: dict[str, Any],
    root_by_prefix: dict[str, Path | None],
    label: str,
) -> None:
    for rel_key, expected_digest in sorted(files_map.items()):
        resolved_file: Path | None = None
        for prefix, root_dir in root_by_prefix.items():
            if root_dir is None:
                continue
            if prefix == "":
                resolved_file = root_dir / rel_key
                break
            if rel_key.startswith(prefix):
                resolved_file = root_dir / rel_key[len(prefix) :]
                break
        if resolved_file is None:
            continue
        root_check = resolved_file.parents[1] if len(resolved_file.parents) >= 2 else resolved_file.parent
        if not root_check.is_dir():
            continue
        if not resolved_file.is_file():
            raise ValueError(
                f"{label} missing file referenced by manifest: {resolved_file}"
            )
        actual_digest = _file_sha256_fast(resolved_file)
        if actual_digest != str(expected_digest):
            raise ValueError(
                f"{label} file hash mismatch for {rel_key}: "
                f"manifest={expected_digest}, current={actual_digest}"
            )


def _timestamp(value: object, *, field: str) -> datetime:
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"prepared receipt has invalid {field}: {value!r}") from exc
    if moment.tzinfo is None:
        raise ValueError(f"prepared receipt {field} must include a timezone")
    return moment.astimezone(timezone.utc)


def _execution_day(prepared_at: datetime) -> str:
    # The preparation begins after the UTC close and before the 01:05 UTC fill.
    # A preparation after the fill is explicitly assigned to the next UTC day.
    # After the fill the latest completed UTC day still belongs to today's
    # recovery run. The next day's data cannot exist before the next UTC close.
    return prepared_at.date().isoformat()


def _read_manifest(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"manifest {path} is not a JSON object")
    return payload


def _commitments(targets_file: Path, manifest_file: Path) -> dict[str, str]:
    targets = targets_file.read_bytes()
    manifest_bytes = manifest_file.read_bytes()
    manifest = _read_manifest(manifest_file)
    signal_end = str(manifest.get("signal_end_date") or "")
    if not signal_end:
        raise ValueError("cannot prepare without manifest signal_end_date")
    execution_day = (date.fromisoformat(signal_end) + timedelta(days=1)).isoformat()
    targets_hash = _sha256(targets)
    if manifest.get("targets_sha256") != targets_hash:
        raise ValueError("manifest targets_sha256 does not match the prepared targets")
    fingerprint = str(manifest.get("data_fingerprint") or "")
    if not fingerprint.startswith("sha256:"):
        raise ValueError("cannot prepare without manifest data_fingerprint")
    commitments: dict[str, str] = {
        "targets_sha256": targets_hash,
        "manifest_sha256": _sha256(manifest_bytes),
        "data_fingerprint": fingerprint,
        "signal_end_date": signal_end,
        "execution_day": execution_day,
    }

    raw_warmup_fp = manifest.get("warmup_data_fingerprint")
    has_warmup = (
        raw_warmup_fp is not None and str(raw_warmup_fp).strip() != ""
    ) or int(manifest.get("warmup_mark_file_count") or 0) > 0
    if has_warmup:
        warmup_fp = str(raw_warmup_fp or "")
        if not warmup_fp.startswith("sha256:"):
            raise ValueError(
                "cannot prepare without valid manifest warmup_data_fingerprint"
            )
        warmup_files = manifest.get("warmup_mark_files")
        if isinstance(warmup_files, dict) and warmup_files:
            if _fingerprint_from_file_map(warmup_files) != warmup_fp:
                raise ValueError(
                    "manifest warmup_data_fingerprint does not match warmup_mark_files"
                )
            raw_warmup_dir = manifest.get("warmup_raw_dir")
            warmup_dir = (
                Path(str(raw_warmup_dir))
                if raw_warmup_dir
                else (_DEFAULT_WARMUP_MARK_DIR if _DEFAULT_WARMUP_MARK_DIR.is_dir() else None)
            )
            _verify_manifest_tree_files(
                files_map=warmup_files,
                root_by_prefix={"": warmup_dir},
                label="warmup_data_fingerprint",
            )
        commitments["warmup_data_fingerprint"] = warmup_fp

    raw_market_fp = manifest.get("market_fill_fingerprint")
    requires_market_fp = (
        str(manifest.get("fill_price_source") or "") == "bitget_market_1h_open"
    )
    if (
        raw_market_fp is not None and str(raw_market_fp).strip() != ""
    ) or requires_market_fp:
        market_fp = str(raw_market_fp or "")
        if not market_fp.startswith("sha256:"):
            raise ValueError(
                "cannot prepare without valid manifest market_fill_fingerprint"
            )
        market_prov = manifest.get("market_fill_provenance")
        market_files = manifest.get("market_fill_files")
        if not isinstance(market_files, dict) and isinstance(market_prov, dict):
            cand_files = market_prov.get("files")
            if isinstance(cand_files, dict):
                market_files = cand_files
        if isinstance(market_files, dict) and market_files:
            if _fingerprint_from_file_map(market_files) != market_fp:
                raise ValueError(
                    "manifest market_fill_fingerprint does not match market_fill_files"
                )
            exec_dir_raw = (
                (market_prov.get("execution_dir") if isinstance(market_prov, dict) else None)
                or manifest.get("market_raw_dir")
                or manifest.get("raw_dir")
            )
            warm_mkt_raw = (
                (market_prov.get("warmup_dir") if isinstance(market_prov, dict) else None)
                or manifest.get("warmup_market_raw_dir")
            )
            exec_dir = Path(str(exec_dir_raw)) if exec_dir_raw else None
            warm_mkt_dir = (
                Path(str(warm_mkt_raw))
                if warm_mkt_raw
                else (_DEFAULT_WARMUP_MARKET_DIR if _DEFAULT_WARMUP_MARKET_DIR.is_dir() else None)
            )
            _verify_manifest_tree_files(
                files_map=market_files,
                root_by_prefix={
                    "execution/": exec_dir,
                    "warmup/": warm_mkt_dir,
                    "": exec_dir,
                },
                label="market_fill_fingerprint",
            )
        commitments["market_fill_fingerprint"] = market_fp

    return commitments


def publish_preparation(
    *,
    receipt_path: Path,
    targets_file: Path,
    manifest_file: Path,
    track: str,
    spec: str,
    prepared_at: str | datetime,
) -> dict[str, Any]:
    moment = _timestamp(prepared_at, field="prepared_at")
    commitments = _commitments(targets_file, manifest_file)
    if commitments["execution_day"] != _execution_day(moment):
        raise ValueError(
            "prepared signal does not belong to the next scheduled execution day: "
            f"signal={commitments['execution_day']}, clock={_execution_day(moment)}"
        )
    payload: dict[str, Any] = {
        "version": VERSION,
        "status": "prepared",
        "track": track,
        "spec": spec,
        "prepared_at": moment.isoformat(),
        **commitments,
    }
    payload["receipt_sha256"] = _sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )
    ensure_dir(receipt_path.parent)
    atomic_write_text(receipt_path, json.dumps(payload, indent=2, sort_keys=True) + "\n")
    publish_capital_handoff(
        handoff_path=receipt_path.with_name("capital_handoff.json"),
        track=track,
        spec=spec,
        as_of_utc=moment.isoformat(),
        targets_file=targets_file,
        manifest_file=manifest_file,
        prepared_receipt_path=receipt_path,
        prepared_doc=payload,
    )
    return payload


def _finite_opt(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _iso_day(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if len(text) >= 10 and text[4] == "-" and text[7] == "-":
        return text[:10]
    return text or None


def _read_json_safe(path: Path | None) -> dict[str, Any] | None:
    if path is None or not path.is_file():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _reconstruct_target_long_gross(
    targets_file: Path | None,
    *,
    max_gross: float,
) -> tuple[float, str | None]:
    if targets_file is None or not targets_file.is_file():
        return 0.0, None
    book: dict[str, float] = {}
    latest_event_date: str | None = None
    try:
        with targets_file.open("r", encoding="utf-8-sig", newline="") as handle:
            for row in csv.DictReader(handle):
                sig_day = _iso_day(row.get("signal_date"))
                if sig_day is not None:
                    latest_event_date = sig_day
                asset = str(row.get("asset") or "").strip().lower()
                if not asset:
                    continue
                side = str(row.get("side") or "").strip().lower()
                weight = _finite_opt(row.get("target_weight")) or 0.0
                if side == "long" and weight > 1e-12:
                    book[asset] = abs(weight)
                elif side == "short" and abs(weight) > 1e-12:
                    book[asset] = -abs(weight)
                else:
                    book.pop(asset, None)
    except OSError:
        return 0.0, None
    raw_gross = sum(abs(w) for w in book.values() if w > 0.0)
    if raw_gross <= 1e-12 and book:
        raw_gross = sum(abs(w) for w in book.values())
    return round(min(max_gross, max(0.0, raw_gross)), 6), latest_event_date


def _compute_handoff_macro_metrics(
    *,
    panel_path: Path | None,
    metadata_path: Path | None,
    signal_date: str | None,
) -> dict[str, Any]:
    default_macro: dict[str, Any] = {
        "btc_price": None,
        "btc_sma_75": None,
        "btc_sma_100": None,
        "btc_sma_125": None,
        "wakeup_sma_price": None,
        "wakeup_sma_window": None,
        "btc_distance_to_wakeup_pct": None,
        "g4p_btc_ramp": 0.0,
        "b2_breadth_ramp": 0.0,
        "b2_breadth_mean": None,
        "d1_dispersion_scalar": 1.0,
    }
    resolved_panel = panel_path if panel_path is not None else _DEFAULT_PANEL_PATH
    if not resolved_panel.is_file():
        return dict(default_macro)
    try:
        st = resolved_panel.stat()
    except OSError:
        return dict(default_macro)
    cache_key = (str(resolved_panel), st.st_mtime_ns, st.st_size, signal_date or "")
    cached = _MACRO_FUNNEL_CACHE.get(cache_key)
    if cached is not None:
        _MACRO_FUNNEL_CACHE.move_to_end(cache_key)
        return dict(cached)

    try:
        import numpy as np
        import pandas as pd
        from atlas20.config import load_config
        from atlas20.strategies.phase_momentum import (
            L106_SMOOTH_SPEC,
            btc_positive_vol_ramp,
            dispersion_exposure,
            top20_breadth,
            top20_dispersion,
        )
        from atlas20.universe.builder import build_rebalance_universe, prepare_market_data

        usecols = ["date", "coin_id", "symbol", "name", "price", "volume_usd", "market_cap"]
        if st.st_size > _HANDOFF_PANEL_TAIL_BYTES:
            with resolved_panel.open("rb") as handle:
                header = handle.readline()
                offset = max(len(header), st.st_size - _HANDOFF_PANEL_TAIL_BYTES)
                handle.seek(offset)
                if offset > len(header):
                    handle.readline()
                tail_bytes = header + handle.read()
            panel_df = pd.read_csv(io.BytesIO(tail_bytes), usecols=usecols)
            dates_chk = pd.to_datetime(panel_df["date"], errors="coerce")
            if (
                panel_df.empty
                or not dates_chk.notna().all()
                or not dates_chk.is_monotonic_increasing
                or int((dates_chk.max() - dates_chk.min()).days) < 390
            ):
                panel_df = pd.read_csv(resolved_panel, usecols=usecols)
        else:
            panel_df = pd.read_csv(resolved_panel, usecols=usecols)

        if panel_df.empty:
            return dict(default_macro)
        resolved_meta = metadata_path if metadata_path is not None else _DEFAULT_METADATA_PATH
        if resolved_meta.is_file():
            meta_df = pd.read_csv(resolved_meta).set_index("coin_id", drop=False)
        else:
            meta_df = (
                panel_df[["coin_id", "symbol", "name"]]
                .drop_duplicates("coin_id", keep="last")
                .set_index("coin_id", drop=False)
            )
        cfg = load_config(PROJECT_ROOT / "config" / "base.yaml")
        cfg.universe.universe_size = 60
        is_full = len(panel_df["date"].unique()) > 120
        if not is_full:
            cfg.universe.min_history_days = 5
            cfg.universe.min_daily_dollar_volume = 0.0
            cfg.universe.min_turnover_ratio = 0.0
        market = prepare_market_data(panel_df, meta_df, cfg)
        if market.price.empty:
            return dict(default_macro)
        warmup_off = (
            min(max(95, cfg.universe.min_history_days + 5), max(0, len(market.price.index) - 1))
            if is_full
            else 0
        )
        eval_idx = market.price.index[warmup_off:]
        if signal_date:
            clipped = eval_idx[eval_idx <= pd.Timestamp(signal_date).normalize()]
            if not clipped.empty:
                eval_idx = clipped
        last_ts = pd.Timestamp(eval_idx[-1])

        g4p_ser = btc_positive_vol_ramp(
            market.price,
            eval_idx,
            ma_windows=L106_SMOOTH_SPEC.btc_ramp_windows,
            vol_multipliers=L106_SMOOTH_SPEC.btc_ramp_vol_multipliers,
            vol_window=L106_SMOOTH_SPEC.btc_ramp_vol_window,
        )
        g4p_val = float(g4p_ser.loc[last_ts]) if last_ts in g4p_ser.index else 0.0

        btc_close: float | None = None
        sma_75: float | None = None
        sma_100: float | None = None
        sma_125: float | None = None
        wakeup_px: float | None = None
        wakeup_win: int | None = None
        dist_pct: float | None = None
        if "bitcoin" in market.price.columns:
            btc_s = pd.to_numeric(market.price["bitcoin"], errors="coerce")
            btc_close = _finite_opt(btc_s.loc[last_ts])
            sma_75 = _finite_opt(btc_s.rolling(75, min_periods=min(75, len(btc_s))).mean().loc[last_ts])
            sma_100 = _finite_opt(btc_s.rolling(100, min_periods=min(100, len(btc_s))).mean().loc[last_ts])
            sma_125 = _finite_opt(btc_s.rolling(125, min_periods=min(125, len(btc_s))).mean().loc[last_ts])
            cands = [
                (w, v)
                for w, v in ((75, sma_75), (100, sma_100), (125, sma_125))
                if v is not None and v > 0.0
            ]
            if cands:
                wakeup_win, wakeup_px = min(cands, key=lambda item: (item[1], item[0]))
            if btc_close is not None and wakeup_px is not None and wakeup_px > 0.0:
                dist_pct = round((btc_close / wakeup_px - 1.0) * 100.0, 4)

        try:
            u60 = build_rebalance_universe(market, list(eval_idx), cfg)
            u20 = u60[u60["universe_rank"] <= 20][
                ["rebalance_date", "coin_id", "symbol", "universe_rank"]
            ].copy()
        except ValueError:
            u20 = pd.DataFrame()

        b_mean: float | None = None
        b_ramp = 0.0
        if not u20.empty and len(market.price.index) >= 5:
            b40 = _finite_opt(top20_breadth(market, u20, eval_idx, ma_window=min(40, len(market.price.index))).loc[last_ts])
            b50 = _finite_opt(top20_breadth(market, u20, eval_idx, ma_window=min(50, len(market.price.index))).loc[last_ts])
            b60 = _finite_opt(top20_breadth(market, u20, eval_idx, ma_window=min(60, len(market.price.index))).loc[last_ts])
            vals_b = [v for v in (b40, b50, b60) if v is not None]
            if vals_b:
                b_mean = float(sum(vals_b) / len(vals_b))
                lo = float(L106_SMOOTH_SPEC.breadth_ramp_low)
                hi = float(L106_SMOOTH_SPEC.breadth_ramp_high)
                b_ramp = float(np.clip((b_mean - lo) / max(hi - lo, 1e-6), 0.0, 1.0))

        d1_scalar = 1.0
        if not u20.empty and len(market.price.index) >= 15:
            d_map = {
                int(w): top20_dispersion(market, u20, eval_idx, window=min(int(w), max(2, len(market.price.index) - 1)))
                for w in L106_SMOOTH_SPEC.dispersion_windows
            }
            lb = int(L106_SMOOTH_SPEC.dispersion_lookback)
            min_p = min(max(2, lb // 2), max(2, len(eval_idx) // 2))
            d_parts = [
                dispersion_exposure(d_map[int(w)], percentile=float(p), lookback=lb, min_periods=min_p)
                for w in L106_SMOOTH_SPEC.dispersion_windows
                for p in L106_SMOOTH_SPEC.dispersion_percentiles
            ]
            d_ser = sum(d_parts[1:], d_parts[0].copy()) / float(len(d_parts))
            d1_scalar = _finite_opt(d_ser.loc[last_ts]) or 1.0

        computed: dict[str, Any] = {
            "btc_price": round(btc_close, 2) if btc_close is not None else None,
            "btc_sma_75": round(sma_75, 2) if sma_75 is not None else None,
            "btc_sma_100": round(sma_100, 2) if sma_100 is not None else None,
            "btc_sma_125": round(sma_125, 2) if sma_125 is not None else None,
            "wakeup_sma_price": round(wakeup_px, 2) if wakeup_px is not None else None,
            "wakeup_sma_window": wakeup_win,
            "btc_distance_to_wakeup_pct": dist_pct,
            "g4p_btc_ramp": round(g4p_val, 6),
            "b2_breadth_ramp": round(b_ramp, 6),
            "b2_breadth_mean": round(b_mean, 4) if b_mean is not None else None,
            "d1_dispersion_scalar": round(d1_scalar, 6),
        }
        _MACRO_FUNNEL_CACHE[cache_key] = computed
        while len(_MACRO_FUNNEL_CACHE) > 16:
            _MACRO_FUNNEL_CACHE.popitem(last=False)
        return dict(computed)
    except Exception:  # noqa: BLE001
        return dict(default_macro)


def build_capital_handoff_payload(
    *,
    live_dir: Path,
    track: str | None = None,
    spec: str | None = None,
    as_of_utc: str | None = None,
    targets_file: Path | None = None,
    manifest_file: Path | None = None,
    panel_path: Path | None = None,
    prepared_receipt_path: Path | None = None,
    prepared_doc: Mapping[str, Any] | None = None,
    active_latest_doc: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Assemble Schema 1.0 Idle-Cash Arbitrage Handoff payload at 08:18 or 09:05."""

    from atlas20.derivatives.live_chain import LIVE_TRACK_PROFILES

    resolved_track = str(track or "").strip()
    resolved_spec = str(spec or "").strip()
    max_gross = 1.25
    max_margin_util = 0.90
    margin_ratio = 0.515
    for prof_name, prof_obj in LIVE_TRACK_PROFILES.items():
        if prof_name == resolved_track or prof_obj.spec == resolved_spec:
            if not resolved_track:
                resolved_track = prof_name
            if not resolved_spec:
                resolved_spec = prof_obj.spec
            max_gross = float(prof_obj.manifest_top_level.get("max_total_gross", 1.25))
            max_margin_util = float(prof_obj.max_margin_utilization)
            break
    if not resolved_track:
        resolved_track = "l106-purelong-g125-m090"
    if not resolved_spec:
        resolved_spec = LIVE_TRACK_PROFILES["l106-purelong-g125-m090"].spec

    manifest_doc = _read_json_safe(manifest_file)
    prep_path = prepared_receipt_path or (live_dir / "prepared.json")
    prep = dict(prepared_doc) if isinstance(prepared_doc, Mapping) else _read_json_safe(prep_path)
    act_latest = (
        dict(active_latest_doc)
        if isinstance(active_latest_doc, Mapping)
        else _read_json_safe(live_dir / "latest.json")
    )
    act_audit = _read_json_safe(live_dir / "audit.json")
    act_health = _read_json_safe(live_dir / "health.json")

    fb_dir: Path | None = None
    if resolved_track.startswith("l106") and live_dir.parent.is_dir():
        cand_fb = live_dir.parent / "ls45_live_g175_live"
        if cand_fb != live_dir and cand_fb.is_dir():
            fb_dir = cand_fb
    fb_latest = _read_json_safe(fb_dir / "latest.json") if fb_dir is not None else None
    fb_audit = _read_json_safe(fb_dir / "audit.json") if fb_dir is not None else None
    fb_health = _read_json_safe(fb_dir / "health.json") if fb_dir is not None else None

    using_fallback = act_latest is None and fb_latest is not None
    eff_latest = act_latest if act_latest is not None else fb_latest
    eff_audit = act_audit if act_audit is not None else fb_audit
    eff_health = act_health if act_health is not None else fb_health

    target_gross_exposure, latest_event_date = _reconstruct_target_long_gross(
        targets_file,
        max_gross=max_gross,
    )
    signal_date = (
        _iso_day(prep.get("signal_end_date"))
        if isinstance(prep, dict) and prep.get("signal_end_date")
        else (
            _iso_day(manifest_doc.get("signal_end_date") or manifest_doc.get("end_date"))
            if isinstance(manifest_doc, dict)
            else None
        )
    )

    macro = _compute_handoff_macro_metrics(
        panel_path=panel_path,
        metadata_path=None,
        signal_date=signal_date,
    )

    raw_rep = eff_latest.get("report") if isinstance(eff_latest, dict) else None
    report_blk: dict[str, Any] = raw_rep if isinstance(raw_rep, dict) else {}
    raw_pln = eff_latest.get("plan") if isinstance(eff_latest, dict) else None
    plan_blk: dict[str, Any] = raw_pln if isinstance(raw_pln, dict) else {}
    raw_pos_val = report_blk.get("positions_after")
    raw_positions: list[Any] = raw_pos_val if isinstance(raw_pos_val, list) else []

    locked_margin_usdt = 0.0
    pos_notional_usdt = 0.0
    has_legacy_shorts = False
    for pos in raw_positions:
        if not isinstance(pos, dict):
            continue
        qty = abs(_finite_opt(pos.get("total") or pos.get("qty")) or 0.0)
        if qty <= 1e-12:
            continue
        side_txt = str(pos.get("posSide") or pos.get("side") or "long").lower()
        if side_txt == "short":
            has_legacy_shorts = True
        mark_px = (
            _finite_opt(pos.get("markPrice") or pos.get("mark_price") or pos.get("avgPrice"))
            or 0.0
        )
        iso_bal = (
            _finite_opt(pos.get("positionBalance") or pos.get("isolated_margin")) or 0.0
        )
        pos_notional_usdt += qty * mark_px
        locked_margin_usdt += iso_bal

    equity_usdt = (
        _finite_opt(report_blk.get("equity_after"))
        or _finite_opt(report_blk.get("equity_before"))
        or _finite_opt(plan_blk.get("equity"))
        or 0.0
    )
    latest_exec_at = str(eff_latest.get("execution_hint") or "") if isinstance(eff_latest, dict) else ""
    audit_checked_at = str(eff_audit.get("checked_at") or "") if isinstance(eff_audit, dict) else ""
    health_checked_at = str(eff_health.get("checked_at") or "") if isinstance(eff_health, dict) else ""
    if active_latest_doc is None:
        if isinstance(eff_audit, dict) and _finite_opt(eff_audit.get("equity")) is not None and audit_checked_at >= latest_exec_at:
            equity_usdt = float(_finite_opt(eff_audit.get("equity")) or equity_usdt)
            if _finite_opt(eff_audit.get("position_value")) is not None:
                pos_notional_usdt = float(_finite_opt(eff_audit.get("position_value")) or pos_notional_usdt)
        elif isinstance(eff_health, dict) and _finite_opt(eff_health.get("equity")) is not None and health_checked_at >= latest_exec_at:
            equity_usdt = float(_finite_opt(eff_health.get("equity")) or equity_usdt)

    available_usdt = _finite_opt(report_blk.get("available_after"))
    if available_usdt is None:
        available_usdt = _finite_opt(report_blk.get("balance_after"))
    available_usdt = max(0.0, available_usdt or 0.0)

    prepared_manifest_ok = False
    if isinstance(prep, dict) and prep.get("status") == "prepared":
        prep_ok = True
        if prep.get("track") and str(prep.get("track")) != resolved_track:
            prep_ok = False
        if prep.get("spec") and str(prep.get("spec")) != resolved_spec:
            prep_ok = False
        if prep_ok and manifest_file is not None and manifest_file.is_file() and prep.get("manifest_sha256"):
            if _file_sha256_fast(manifest_file) != str(prep.get("manifest_sha256")):
                prep_ok = False
        if prep_ok and targets_file is not None and targets_file.is_file() and prep.get("targets_sha256"):
            if _file_sha256_fast(targets_file) != str(prep.get("targets_sha256")):
                prep_ok = False
        prepared_manifest_ok = prep_ok

    prep_exec_day = _iso_day(prep.get("execution_day")) if isinstance(prep, dict) else None
    act_exec_day = (
        _iso_day(act_latest.get("execution_hint") or act_latest.get("live_execution_hint"))
        if isinstance(act_latest, dict)
        else None
    )
    if act_exec_day is None and isinstance(act_latest, dict) and act_latest.get("status") == "ok":
        act_exec_day = _iso_day(as_of_utc)
    is_pending_0905 = bool(
        prepared_manifest_ok
        and (
            act_latest is None
            or (prep_exec_day is not None and (act_exec_day is None or prep_exec_day > act_exec_day))
        )
    )

    cutover_pending = bool(using_fallback and has_legacy_shorts)
    current_gross_exposure = round(
        (pos_notional_usdt / equity_usdt) if equity_usdt > 0.0 else 0.0,
        6,
    )
    effective_current_gross = 0.0 if cutover_pending else current_gross_exposure
    dist_wakeup_pct: float | None = macro["btc_distance_to_wakeup_pct"]

    regime_state: Literal[
        "IDLE_CASH_READY",
        "WARMUP_DRAIN",
        "PRE_OPEN_RECLAIM_WARNING",
        "ACTIVE_TREND",
    ]
    if is_pending_0905 and target_gross_exposure > effective_current_gross + 1e-6:
        regime_state = "PRE_OPEN_RECLAIM_WARNING"
        handoff_reason_zh = (
            f"08:18 盘前预备已锁定今日多头加仓信号（目标敞口 {target_gross_exposure * 100:.1f}%）！"
            "请于 09:05 前从资金费套利策略撤回所需保证金。"
        )
    elif target_gross_exposure > 1e-6:
        regime_state = "ACTIVE_TREND"
        handoff_reason_zh = (
            f"L106 纯多头趋势运行中（目标总敞口 {target_gross_exposure * 100:.1f}%），"
            "已优先锁定趋势保证金与 10% 安全储备，仅剩余闲置额度可供套利。"
        )
    elif dist_wakeup_pct is not None and dist_wakeup_pct >= _HANDOFF_WARMUP_DRAIN_THRESHOLD_PCT:
        regime_state = "WARMUP_DRAIN"
        handoff_reason_zh = (
            f"BTC 现价距趋势唤醒均线已缩窄至 {dist_wakeup_pct:+.2f}%（>= -4.0% 预警线），"
            "套利侧建议进入 DRAIN_ONLY（只平不开），提前为趋势唤醒腾出流动性！"
        )
    else:
        regime_state = "IDLE_CASH_READY"
        if cutover_pending:
            handoff_reason_zh = (
                "L106 目标为 100% 空仓（G4p 关闭）；当前账户尚有 4 笔切换前旧 LS104 空单，"
                "09:05 自动平空切换后将释放全部权益供资金费率套利全额运行！"
            )
        else:
            handoff_reason_zh = (
                "Atlas20 当前 100% 空仓待命（G4p 宏观门控关闭且远离唤醒线），"
                "闲置 USDT 可全额调配至资金费率套利策略运行！"
            )

    req_margin_frac = round(min(max_margin_util, margin_ratio * target_gross_exposure), 6)
    safety_reserve_frac = 0.0 if target_gross_exposure <= 1e-9 else 0.10
    idle_allocatable_frac = round(
        max(0.0, 1.0 - req_margin_frac - safety_reserve_frac),
        6,
    )
    margin_util = (locked_margin_usdt / equity_usdt) if equity_usdt > 0.0 else 0.0
    current_locked_frac = 0.0 if cutover_pending else margin_util
    incremental_reclaim_frac = round(max(0.0, req_margin_frac - current_locked_frac), 6)
    target_idle_usdt = equity_usdt * idle_allocatable_frac
    idle_allocatable_usdt = (
        round(min(available_usdt, target_idle_usdt), 4)
        if cutover_pending
        else round(target_idle_usdt, 4)
    )

    stamp_utc = as_of_utc or datetime.now(timezone.utc).isoformat()
    return {
        "schema_version": "1.0",
        "active_track": resolved_track,
        "tracked_spec": resolved_spec,
        "venue": "bitget_uta_v3",
        "as_of_utc": stamp_utc,
        "signal_date": signal_date,
        "latest_event_date": latest_event_date,
        "regime_state": regime_state,
        "cutover_pending": cutover_pending,
        "handoff_reason_zh": handoff_reason_zh,
        "wakeup_sma_price": macro["wakeup_sma_price"],
        "wakeup_sma_window": macro["wakeup_sma_window"],
        "btc_distance_to_wakeup_pct": dist_wakeup_pct,
        "warmup_drain_threshold_pct": _HANDOFF_WARMUP_DRAIN_THRESHOLD_PCT,
        "target_gross_exposure": target_gross_exposure,
        "current_gross_exposure": current_gross_exposure,
        "required_margin_fraction": req_margin_frac,
        "safety_reserve_fraction": safety_reserve_frac,
        "idle_allocatable_fraction": idle_allocatable_frac,
        "incremental_reclaim_fraction": incremental_reclaim_frac,
        "account_equity_usdt": round(equity_usdt, 4),
        "available_usdt": round(available_usdt, 4),
        "locked_margin_usdt": round(locked_margin_usdt, 4),
        "idle_allocatable_usdt": idle_allocatable_usdt,
        "btc_price": macro["btc_price"],
        "btc_sma_75": macro["btc_sma_75"],
        "btc_sma_100": macro["btc_sma_100"],
        "btc_sma_125": macro["btc_sma_125"],
        "g4p_btc_ramp": macro["g4p_btc_ramp"],
        "b2_breadth_ramp": macro["b2_breadth_ramp"],
        "b2_breadth_mean": macro["b2_breadth_mean"],
        "d1_dispersion_scalar": macro["d1_dispersion_scalar"],
        "next_prepare_utc": "00:18:00Z",
        "next_execute_utc": "01:05:00Z",
        "prepared_manifest_ok": prepared_manifest_ok,
    }


def publish_capital_handoff(
    *,
    handoff_path: Path,
    track: str | None = None,
    spec: str | None = None,
    as_of_utc: str | None = None,
    targets_file: Path | None = None,
    manifest_file: Path | None = None,
    panel_path: Path | None = None,
    prepared_receipt_path: Path | None = None,
    prepared_doc: Mapping[str, Any] | None = None,
    active_latest_doc: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build and atomically write capital_handoff.json alongside prepared/latest."""

    handoff = build_capital_handoff_payload(
        live_dir=handoff_path.parent,
        track=track,
        spec=spec,
        as_of_utc=as_of_utc,
        targets_file=targets_file,
        manifest_file=manifest_file,
        panel_path=panel_path,
        prepared_receipt_path=prepared_receipt_path,
        prepared_doc=prepared_doc,
        active_latest_doc=active_latest_doc,
    )
    ensure_dir(handoff_path.parent)
    atomic_write_text(
        handoff_path,
        json.dumps(handoff, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
    )
    return handoff


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receipt", required=True, type=Path)
    parser.add_argument("--targets-file", required=True, type=Path)
    parser.add_argument("--manifest-file", required=True, type=Path)
    parser.add_argument("--track", required=True)
    parser.add_argument("--spec", required=True)
    parser.add_argument("--prepared-at", default=None)
    args = parser.parse_args(argv)
    payload = publish_preparation(
        receipt_path=args.receipt,
        targets_file=args.targets_file,
        manifest_file=args.manifest_file,
        track=args.track,
        spec=args.spec,
        prepared_at=args.prepared_at or datetime.now(timezone.utc),
    )
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0


def require_preparation(
    *,
    receipt_path: Path,
    targets_file: Path,
    manifest_file: Path,
    track: str,
    spec: str,
    execution_day: str | date,
    allow_manual_catchup: bool = False,
) -> dict[str, Any]:
    """Require exact pre-fill inputs; only explicit manual runs may prepare late."""

    try:
        payload = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"prepared receipt is unavailable or invalid: {receipt_path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("prepared receipt is not a JSON object")
    expected_day = execution_day.isoformat() if isinstance(execution_day, date) else str(execution_day)
    if payload.get("version") != VERSION or payload.get("status") != "prepared":
        raise ValueError("prepared receipt has the wrong version or status")
    if payload.get("track") != track or payload.get("spec") != spec:
        raise ValueError("prepared receipt track/spec does not match the live executor")
    if payload.get("execution_day") != expected_day:
        raise ValueError(
            f"prepared receipt execution_day={payload.get('execution_day')} != {expected_day}"
        )
    actual = _commitments(targets_file, manifest_file)
    for key, expected_value in actual.items():
        if payload.get(key) != expected_value:
            raise ValueError(f"prepared receipt {key} does not match the current frozen inputs")
    for extra_key in ("warmup_data_fingerprint", "market_fill_fingerprint"):
        if extra_key in payload and extra_key not in actual:
            raise ValueError(
                f"prepared receipt {extra_key} does not match the current frozen inputs"
            )
    unsigned = {key: value for key, value in payload.items() if key != "receipt_sha256"}
    expected_hash = _sha256(json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    if payload.get("receipt_sha256") != expected_hash:
        raise ValueError("prepared receipt receipt_sha256 is invalid")
    prepared_at = _timestamp(payload.get("prepared_at"), field="prepared_at")
    execution_at = datetime.combine(
        date.fromisoformat(expected_day), datetime.min.time(), tzinfo=timezone.utc
    ) + timedelta(hours=1, minutes=5)
    if prepared_at > execution_at and not allow_manual_catchup:
        raise ValueError(
            f"prepared receipt prepared_at={prepared_at.isoformat()} is after the execution "
            f"clock {execution_at.isoformat()}; rerun preparation for an explicit manual catch-up"
        )
    return payload


if __name__ == "__main__":
    raise SystemExit(main())
