"""Strictly isolated prospective dual-OHLC shadow engine for ``L107-Shadow``.

Implements ``PR2026-12-L107-PURELONG-MINCORE-DUALOHLC-SHADOW``
(``Syn_MinCore_M23b_R4d``, ``0`` extra degrees of freedom over ``L106-Smooth``)
with zero mutation of and zero coupling to the frozen live production track
``PR2026-12-L106-PURELONG-SMOOTH-G125-M090``.

Architectural mechanisms (``0`` extra parameters):
1. ``M23b`` cross-sectional path-quality tilt over native ``{14, 21, 28}D`` fast
   windows: ``1 + 0.25 * mean(2 * CLV - 1) + 0.25 * mean(CMF)`` applied
   to positive ``Uni5`` momentum scores, with strict fail-closed ``NaN``
   propagation (zero ``NaN -> 0`` gifts) and neutral ``CLV = 0.5``
   (``2 * CLV - 1 = 0.0``, ``CMF = 0.0``) when ``High == Low > 0``.
2. ``R4d`` ``BTC``-leg self-gate decoupling: when ``bitcoin`` is selected into
   an active sleeve (or via ``Smooth-A6`` fallback when no altcoin clears the
   hurdle), ``bitcoin`` scales by ``G4p * max(B2_book * D1, self_fast_agree)`` (times
   ``vol_scale * self_fast_agree``), whereas altcoin legs continue scaling
   strictly by ``G4p * B2_book * D1`` (capped at ``1.25x`` portfolio gross).

Dual causal OHLCV arms (strictly prior to ``T+1 01:05 UTC`` execution):
- ``cmc_daily_ohlcv``: fetch-ordered causal ``data/raw/coinmarketcap/history/*.json``
  daily ``open, high, low, close, volume`` from one observation.
- ``bitget_1h_perp_ohlc``: venue-consistent causal ``00:00..23:00 UTC`` Bitget
  ``1h`` ``*_market.csv`` ``open, high, low, close`` (``>= 20`` hourly bars
  including both boundary hours) and native quote volume.
- ``l106_smooth_live``: read-only frozen ``L106-Smooth`` control targets via
  :func:`atlas20.derivatives.signals.build_l106_derivative_targets`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence, Set
from dataclasses import asdict, dataclass
from datetime import date, datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Literal
import warnings

import numpy as np
import pandas as pd

from atlas20.config import ResearchConfig, load_config
from atlas20.data.cmc_evidence import audit_cache_path, load_cmc_evidence
from atlas20.data.raw_windows import window_index
from atlas20.derivatives.data import (
    load_binance_funding,
    load_bitget_funding,
    load_mark_candles,
)
from atlas20.derivatives.engine import (
    DerivativeBacktestConfig,
    DerivativeBacktestResult,
    _validate_candles,
    run_derivative_backtest,
    targets_in_execution_window,
)
from atlas20.derivatives.execution import ContractSpec
from atlas20.derivatives.signals import (
    build_l106_derivative_targets,
    restrict_long_targets_to_signal_marks,
    scale_long_targets,
)
from atlas20.derivatives.top50_readiness import (
    bind_executable_top20_history,
    load_ready_top20_history,
)
from atlas20.logging_utils import atomic_write_text
from atlas20.signals.risk import realized_volatility
from atlas20.strategies.phase_momentum import (
    L106_SMOOTH_SPEC,
    btc_positive_vol_ramp,
    dispersion_exposure,
    dispersion_universe,
    top20_breadth,
    top20_dispersion,
)
from atlas20.universe.builder import (
    CARRY_LIMIT_DAYS,
    MarketDataBundle,
    build_rebalance_universe,
    prepare_market_data,
)

L107_SHADOW_SPEC_ID = "PR2026-12-L107-PURELONG-MINCORE-DUALOHLC-SHADOW"
L107_CANDIDATE_NAME = "Syn_MinCore_M23b_R4d"
L106_LIVE_CONTROL_SPEC_ID = "PR2026-12-L106-PURELONG-SMOOTH-G125-M090"
EXPECTED_FROZEN_LIVE_TRACK_PROFILE = "l106-purelong-g125-m090"

ARM_CMC_DAILY_OHLCV = "cmc_daily_ohlcv"
ARM_BITGET_1H_PERP_OHLC = "bitget_1h_perp_ohlc"
ARM_L106_SMOOTH_CONTROL = "l106_smooth_live"

GATE_STATUS_HOLD = "HOLD_IN_SHADOW"
GATE_STATUS_ELIGIBLE = "ELIGIBLE_FOR_OWNER_REVIEW"

PROSPECTIVE_START_DEFAULT = "2027-01-01"
MIN_PROSPECTIVE_DAYS_DEFAULT = 180

HISTORICAL_EVAL_START = pd.Timestamp("2022-01-01 00:00:00+00:00")
PHASE6_REFEREE_END = pd.Timestamp("2026-12-20 00:00:00+00:00")
LIVE_OOS_2026_START = pd.Timestamp("2026-09-22 00:00:00+00:00")
SHADOW_COST_GRID_BPS: tuple[float, ...] = (3.5, 20.0)


def _as_utc(value: object) -> pd.Timestamp:
    stamp = pd.Timestamp(str(value)) if not isinstance(value, pd.Timestamp) else value
    if stamp.tzinfo is None:
        return stamp.tz_localize("UTC")
    return stamp.tz_convert("UTC")


def _as_utc_index(index: pd.Index) -> pd.DatetimeIndex:
    if isinstance(index, pd.DatetimeIndex):
        if index.tz is None:
            return index.tz_localize("UTC")
        if str(index.tz) == "UTC":
            return index
        return index.tz_convert("UTC")
    return pd.DatetimeIndex([_as_utc(v) for v in index], tz="UTC")


def _as_naive_day_index(index: pd.Index) -> pd.DatetimeIndex:
    if isinstance(index, pd.DatetimeIndex):
        base = index.tz_convert("UTC").tz_localize(None) if index.tz is not None else index
        return base.normalize()
    return _as_utc_index(index).tz_convert(None).normalize()


@dataclass(frozen=True)
class L107ShadowSpec:
    """Frozen ``0``-extra-DOF specification for ``L107-Shadow`` (``Syn_MinCore_M23b_R4d``)."""

    name: str = L107_CANDIDATE_NAME
    spec_id: str = L107_SHADOW_SPEC_ID
    extra_dof: int = 0
    signal_windows: tuple[int, ...] = (10, 14, 21, 28, 42)
    fast_agree_windows: tuple[int, ...] = (14, 21, 28)
    require_positive_score: bool = True
    btc_relative_hurdles: tuple[float, ...] = (0.0, 0.01, 0.02, 0.03)
    btc_ramp_windows: tuple[int, ...] = (75, 100, 125)
    btc_ramp_vol_multipliers: tuple[float, ...] = (1.0, 2.0, 3.0)
    btc_ramp_vol_window: int = 60
    breadth_mode: str = "two_book_ramp"
    breadth_windows: tuple[int, ...] = (40, 50, 60)
    breadth_ramp_low: float = 0.40
    breadth_ramp_high: float = 0.60
    breadth_book_a_share: float = 0.50
    dispersion_mode: str = "smooth_grid"
    dispersion_windows: tuple[int, ...] = (14, 21, 28)
    dispersion_percentiles: tuple[float, ...] = (0.70, 0.75, 0.80)
    dispersion_lookback: int = 252
    rebalance_days: int = 1
    top3_mean_ratios: tuple[float, ...] = (0.80, 0.95, 1.10)
    vol_windows: tuple[int, ...] = (60,)
    target_volatility: float = 0.80
    weight_tolerance: float = 0.05
    leverage: float = 1.25
    max_gross: float = 1.25
    # M23b native fast-window quality tilt: 1 + 0.25*(2*CLV - 1) + 0.25*CMF
    clv_tilt_scale: float = 0.25
    cmf_tilt_scale: float = 0.25
    # R4d BTC-leg self-gate decoupling: G4p * max(B2_book * D1, self_fast_agree)
    btc_self_decouple: bool = True

    def __post_init__(self) -> None:
        if not self.name or not self.spec_id:
            raise ValueError("name and spec_id must be non-empty")
        if not self.signal_windows or any(int(w) != w or w < 2 for w in self.signal_windows):
            raise ValueError("signal_windows must be integers >= 2")
        if not self.fast_agree_windows or any(int(w) != w or w < 2 for w in self.fast_agree_windows):
            raise ValueError("fast_agree_windows must be integers >= 2")
        if not self.btc_relative_hurdles or any(
            not math.isfinite(float(h)) for h in self.btc_relative_hurdles
        ):
            raise ValueError("btc_relative_hurdles must be finite")
        if not self.btc_ramp_windows or any(int(w) != w or w < 2 for w in self.btc_ramp_windows):
            raise ValueError("btc_ramp_windows must be integers >= 2")
        if not self.btc_ramp_vol_multipliers or any(
            not math.isfinite(float(k)) or float(k) <= 0.0 for k in self.btc_ramp_vol_multipliers
        ):
            raise ValueError("btc_ramp_vol_multipliers must be positive and finite")
        if int(self.btc_ramp_vol_window) != self.btc_ramp_vol_window or self.btc_ramp_vol_window < 5:
            raise ValueError("btc_ramp_vol_window must be an integer >= 5")
        if self.breadth_mode not in {"two_book_ramp", "unified_ramp", "none"}:
            raise ValueError("breadth_mode must be 'two_book_ramp', 'unified_ramp', or 'none'")
        if self.breadth_mode != "none":
            if not self.breadth_windows or any(int(w) != w or w < 2 for w in self.breadth_windows):
                raise ValueError("breadth_windows must be integers >= 2")
            if not (0.0 <= float(self.breadth_ramp_low) < float(self.breadth_ramp_high) <= 1.0):
                raise ValueError("breadth_ramp bounds must satisfy 0 <= low < high <= 1")
            if not (0.0 <= float(self.breadth_book_a_share) <= 1.0):
                raise ValueError("breadth_book_a_share must be in [0, 1]")
        if self.dispersion_mode not in {"smooth_grid", "none"}:
            raise ValueError("dispersion_mode must be 'smooth_grid' or 'none'")
        if self.dispersion_mode == "smooth_grid":
            if not self.dispersion_windows or any(
                int(w) != w or w < 2 for w in self.dispersion_windows
            ):
                raise ValueError("dispersion_windows must be integers >= 2")
            if not self.dispersion_percentiles or any(
                not (0.0 < float(p) <= 1.0) for p in self.dispersion_percentiles
            ):
                raise ValueError("dispersion_percentiles must be in (0, 1]")
            if int(self.dispersion_lookback) != self.dispersion_lookback or self.dispersion_lookback < 20:
                raise ValueError("dispersion_lookback must be an integer >= 20")
        if int(self.rebalance_days) != self.rebalance_days or self.rebalance_days < 1:
            raise ValueError("rebalance_days must be >= 1")
        if not self.top3_mean_ratios or any(
            not math.isfinite(float(r)) or float(r) <= 0.0 for r in self.top3_mean_ratios
        ):
            raise ValueError("top3_mean_ratios must be positive and finite")
        if not self.vol_windows or any(int(w) != w or w < 5 for w in self.vol_windows):
            raise ValueError("vol_windows must be integers >= 5")
        if not math.isfinite(float(self.target_volatility)) or self.target_volatility <= 0.0:
            raise ValueError("target_volatility must be positive and finite")
        if not math.isfinite(float(self.weight_tolerance)) or self.weight_tolerance < 0.0:
            raise ValueError("weight_tolerance must be non-negative and finite")
        if not math.isfinite(float(self.leverage)) or self.leverage <= 0.0:
            raise ValueError("leverage must be positive and finite")
        if not math.isfinite(float(self.max_gross)) or self.max_gross <= 0.0:
            raise ValueError("max_gross must be positive and finite")
        if not (0.0 <= float(self.clv_tilt_scale) < 1.0):
            raise ValueError("clv_tilt_scale must be in [0, 1)")
        if not (0.0 <= float(self.cmf_tilt_scale) < 1.0):
            raise ValueError("cmf_tilt_scale must be in [0, 1)")


L107_MINCORE_SPEC = L107ShadowSpec()


@dataclass(frozen=True)
class CausalDailyOHLCV:
    """Aligned daily causal OHLCV matrices strictly prior to ``T+1 01:05 UTC``."""

    source: str
    open: pd.DataFrame
    high: pd.DataFrame
    low: pd.DataFrame
    close: pd.DataFrame
    volume: pd.DataFrame
    n_bars: pd.DataFrame | None = None

    def as_dict(self) -> dict[str, pd.DataFrame]:
        out: dict[str, pd.DataFrame] = {
            "open": self.open,
            "high": self.high,
            "low": self.low,
            "close": self.close,
            "volume": self.volume,
        }
        if self.n_bars is not None:
            out["n_bars"] = self.n_bars
        return out


@dataclass(frozen=True)
class QualityMultiplierDiagnostics:
    """Per-date ``M23b`` quality tilt diagnostics for forensic wick auditing."""

    combined_multiplier: pd.DataFrame
    clv_multiplier: pd.DataFrame
    cmf_multiplier: pd.DataFrame


@dataclass(frozen=True)
class PromotionGateResult:
    """Pre-declared ``2027`` prospective dual-OHLC promotion gate evaluation."""

    status: str
    prospective_start: str
    min_prospective_days: int
    observed_prospective_days: int
    sufficient_prospective_days: bool
    cmc_prospective_multiple: float
    bitget_1h_prospective_multiple: float
    control_prospective_multiple: float
    cmc_prospective_sharpe: float
    bitget_1h_prospective_sharpe: float
    control_prospective_sharpe: float
    both_arms_non_losing: bool
    both_arms_beat_or_match_control: bool
    venue_wick_sign_flip_detected: bool
    max_arm_multiple_gap: float
    arms_converged: bool
    blocking_reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["blocking_reasons"] = list(self.blocking_reasons)
        return payload


@dataclass(frozen=True)
class L107ShadowRunResult:
    """In-memory and optionally persisted output of a dual-OHLC shadow evaluation."""

    summary: dict[str, Any]
    latest_targets_comparison: pd.DataFrame
    wick_divergence_days: pd.DataFrame
    persisted_files: dict[str, str]


# ==============================================================================
# 1. CAUSAL DUAL-OHLCV BUILDERS (STRICTLY PRIOR TO T+1 01:05 UTC EXECUTION)
# ==============================================================================


def extract_strict_panel_volume(
    panel: pd.DataFrame,
    index: pd.DatetimeIndex,
    columns: Sequence[str],
    *,
    carry_limit_days: int = CARRY_LIMIT_DAYS,
) -> pd.DataFrame:
    """Extract strict raw ``panel_daily`` dollar volume without ``NaN -> 0`` imputation.

    Rows beyond ``max(index)`` are excluded prior to pivoting so future prints
    can never leak into historical ``ffill`` windows.  Non-positive or missing
    observations remain ``NaN`` (never ``0.0``) once ``carry_limit_days`` expires.
    """
    norm_idx = _as_naive_day_index(index)
    cols = [str(c) for c in columns]
    if panel.empty or norm_idx.empty or not cols:
        return pd.DataFrame(np.nan, index=norm_idx, columns=cols, dtype=float)

    cutoff = pd.Timestamp(norm_idx.max()).normalize()
    p_sub = panel[["date", "coin_id", "volume_usd"]].copy()
    p_sub["date"] = pd.to_datetime(p_sub["date"], utc=True).dt.tz_convert(None).dt.normalize()
    p_sub["coin_id"] = p_sub["coin_id"].astype(str)
    p_sub = p_sub.loc[p_sub["date"] <= cutoff]
    if p_sub.empty:
        return pd.DataFrame(np.nan, index=norm_idx, columns=cols, dtype=float)

    p_sub["volume_usd"] = pd.to_numeric(p_sub["volume_usd"], errors="coerce").astype(float)
    p_sub = p_sub.drop_duplicates(["date", "coin_id"], keep="last")
    raw_v = p_sub.pivot(index="date", columns="coin_id", values="volume_usd").reindex(
        index=norm_idx,
        columns=cols,
    )
    clean_v = raw_v.where(np.isfinite(raw_v) & (raw_v > 0.0))
    if carry_limit_days > 0:
        clean_v = clean_v.ffill(limit=int(carry_limit_days))
    return clean_v.astype(float)


def _resolve_cmc_ids_from_raw_dir(
    raw_dir: Path,
    symbol_aliases: Mapping[str, int] | None = None,
) -> dict[str, int]:
    """Resolve ``coin_id -> cmc_id`` from local cached candidate & CMC ID maps."""
    candidates_path = raw_dir / "coingecko" / "candidate_assets.json"
    if not candidates_path.is_file():
        raise FileNotFoundError(f"Candidate asset cache not found: {candidates_path}")
    raw_candidates = json.loads(candidates_path.read_text(encoding="utf-8"))
    if not isinstance(raw_candidates, list):
        raise ValueError(f"Invalid candidate_assets.json payload in {candidates_path}")

    id_map: dict[str, int] | None = None
    id_map_path = raw_dir / "coinmarketcap" / "id_map.json"
    if id_map_path.is_file():
        try:
            id_payload = json.loads(id_map_path.read_text(encoding="utf-8"))
            if isinstance(id_payload, dict):
                id_map = {}
                for sym, cid in id_payload.items():
                    try:
                        id_map[str(sym).upper()] = int(cid)
                    except (TypeError, ValueError):
                        continue
        except (OSError, json.JSONDecodeError):
            id_map = None

    aliases = {str(k).upper(): int(v) for k, v in (symbol_aliases or {}).items()}
    resolved: dict[str, int] = {}
    for row in raw_candidates:
        if not isinstance(row, dict):
            continue
        coin_id = str(row.get("id") or "").strip()
        symbol = str(row.get("symbol") or "").strip().upper()
        if not coin_id:
            continue
        stored = row.get("cmc_id")
        stored_id: int | None = None
        if stored is not None and str(stored).strip() != "":
            try:
                stored_id = int(stored)
            except (TypeError, ValueError):
                stored_id = None
        if id_map is None:
            if stored_id is not None:
                resolved[coin_id] = stored_id
            continue
        cid_val = aliases.get(symbol, id_map.get(symbol))
        if cid_val is not None:
            resolved[coin_id] = int(cid_val)
    return resolved


def build_cmc_daily_ohlcv(
    market: MarketDataBundle,
    panel: pd.DataFrame,
    *,
    raw_dir: Path,
    cmc_ids: Mapping[str, int] | None = None,
    symbol_aliases: Mapping[str, int] | None = None,
    index: pd.DatetimeIndex | None = None,
    cache_path: Path | None = None,
) -> CausalDailyOHLCV:
    """Build Arm A (``cmc_daily_ohlcv``) from fetch-ordered, native CMC daily OHLCV.

    Resolve each UTC day independently. Only panel keys through the requested
    cutoff enter the output matrices. Missing candles stay missing.
    """
    price_idx = _as_naive_day_index(market.price.index)
    target_idx = price_idx if index is None else _as_naive_day_index(index)
    cols = [str(c) for c in market.price.columns]
    if target_idx.empty or not cols:
        empty = pd.DataFrame(np.nan, index=target_idx, columns=cols, dtype=float)
        return CausalDailyOHLCV(
            source=ARM_CMC_DAILY_OHLCV,
            open=empty.copy(),
            high=empty.copy(),
            low=empty.copy(),
            close=empty.copy(),
            volume=empty.copy(),
        )

    cutoff = pd.Timestamp(target_idx.max()).normalize()
    resolved_ids = (
        {str(k): int(v) for k, v in cmc_ids.items()}
        if cmc_ids is not None
        else _resolve_cmc_ids_from_raw_dir(raw_dir, symbol_aliases=symbol_aliases)
    )
    cmc_dir = Path(raw_dir) / "coinmarketcap" / "history"
    windows = window_index(cmc_dir)
    val_cols = ["open", "high", "low", "close", "volume_usd"]
    p_key = panel[["date", "coin_id"]].copy()
    p_key["date"] = pd.to_datetime(p_key["date"], utc=True, format="mixed").dt.tz_convert(None).dt.normalize()
    p_key["coin_id"] = p_key["coin_id"].astype(str)
    joined = p_key.loc[(p_key["date"] <= cutoff) & p_key["coin_id"].isin(cols)].drop_duplicates(
        ["date", "coin_id"], keep="last",
    )
    # Project straight into the requested panel rows. No per-window frames,
    # wide historical join, carry, or borrowing a field from an older candle.
    days = joined["date"].to_numpy(dtype="datetime64[D]").astype(np.int64)
    values = np.full((len(joined), len(val_cols)), np.nan)
    missing = (np.nan,) * len(val_cols)
    for coin_id, positions in joined.groupby("coin_id", sort=False).indices.items():
        cid = resolved_ids.get(str(coin_id))
        if cid is None:
            continue
        candles = load_cmc_evidence(windows.paths(str(cid)), cache_path=cache_path).candles
        values[positions] = [candles.get(day, missing) for day in days[positions]]
    joined[val_cols] = values

    def _value(name: str) -> pd.DataFrame:
        return joined.pivot(index="date", columns="coin_id", values=name).reindex(
            index=target_idx, columns=cols
        ).astype(float)

    opening, high, low, close, volume = map(_value, ("open", "high", "low", "close", "volume_usd"))
    valid = (
        np.isfinite(high) & (low > 0) & (opening >= low) & (opening <= high)
        & (close >= low) & (close <= high) & np.isfinite(volume) & (volume > 0)
    )
    return CausalDailyOHLCV(
        source=ARM_CMC_DAILY_OHLCV,
        open=opening.where(valid),
        high=high.where(valid),
        low=low.where(valid),
        close=close.where(valid),
        volume=volume.where(valid),
    )


def aggregate_bitget_1h_daily_ohlc(
    market_candles: Mapping[str, pd.DataFrame],
    index: pd.DatetimeIndex,
    columns: Sequence[str],
    *,
    min_bars_per_day: int = 20,
) -> dict[str, pd.DataFrame]:
    """Aggregate ``00:00..23:00 UTC`` Bitget ``1h`` candles into causal daily OHLC.

    Day ``t`` spans ``t 00:00 UTC .. t 23:00 UTC`` (completing at ``t+1 00:00 UTC``,
    strictly ``65`` minutes prior to ``T+1 01:05 UTC`` execution).  Any day with
    fewer than ``min_bars_per_day`` valid hourly bars (or invalid ``low <= 0`` /
    ``high < low``) fails closed to ``NaN``.
    """
    if min_bars_per_day < 1 or min_bars_per_day > 24:
        raise ValueError("min_bars_per_day must be in [1, 24]")
    norm_idx = _as_naive_day_index(index)
    cols = [str(c) for c in columns]
    fields = ("open", "high", "low", "close", "volume")
    out = {k: pd.DataFrame(np.nan, index=norm_idx, columns=cols) for k in fields}
    out["n_bars"] = pd.DataFrame(0, index=norm_idx, columns=cols, dtype=np.int32)
    if norm_idx.empty or not cols:
        return out

    exclusive_end = norm_idx.max().tz_localize("UTC") + pd.Timedelta(days=1)
    for asset, frame in market_candles.items():
        if asset not in out["open"] or frame.empty:
            continue
        ts = _as_utc_index(frame.index)
        keep = ts < exclusive_end
        bars = frame.loc[keep].reindex(columns=["open", "high", "low", "close", "quote_volume"]).copy()
        bars.index = ts[keep]
        if bars.empty:
            continue
        if bars.index.has_duplicates or not bars.index.equals(bars.index.floor("h")):
            raise ValueError(f"{asset}: Bitget candles must have unique hourly timestamps")
        bars = bars.sort_index().apply(pd.to_numeric, errors="coerce")
        valid = (
            np.isfinite(bars.loc[:, ["open", "high", "low", "close"]]).all(axis=1)
            & (bars.low > 0) & (bars.high >= bars.open) & (bars.low <= bars.open)
            & (bars.high >= bars.close) & (bars.low <= bars.close)
        )
        # A partial day cannot substitute an earlier close or a later open. A
        # corrupt print must never disappear from the daily high, low or volume.
        bars["invalid"] = ~valid
        bars["bad_volume"] = ~np.isfinite(bars.quote_volume) | (bars.quote_volume < 0)
        bars["hour"] = bars.index.hour
        days = bars.groupby(bars.index.tz_localize(None).normalize()).agg(
            open=("open", "first"), high=("high", "max"), low=("low", "min"),
            close=("close", "last"), volume=("quote_volume", "sum"),
            start=("hour", "first"), end=("hour", "last"), n_bars=("hour", "size"),
            invalid=("invalid", "sum"), bad_volume=("bad_volume", "any"),
        )
        counts = days.n_bars - days.invalid
        out["n_bars"][asset] = counts.reindex(norm_idx, fill_value=0).astype(np.int32)
        valid_day = (
            (counts >= min_bars_per_day) & (days.invalid == 0)
            & (days.start == 0) & (days.end == 23)
        )
        days["volume"] = days.volume.where(~days.bad_volume & (days.volume > 0))
        for field in fields:
            out[field][asset] = days[field].where(valid_day).reindex(norm_idx)
    return out


def build_bitget_1h_perp_ohlcv(
    market: MarketDataBundle,
    market_candles: Mapping[str, pd.DataFrame],
    *,
    panel: pd.DataFrame | None = None,
    index: pd.DatetimeIndex | None = None,
    min_bars_per_day: int = 20,
    pre_listing_ohlc_fallback: CausalDailyOHLCV | None = None,
) -> CausalDailyOHLCV:
    """Build Arm B (``bitget_1h_perp_ohlc``) from causal ``00:00..23:00 UTC`` ``1h`` candles.

    Only native hourly OHLC and USDT quote volume enter this arm. The legacy
    panel and fallback arguments remain accepted for older callers, but cannot
    supply missing venue data, even before a perpetual contract is listed.
    """
    price_idx = _as_naive_day_index(market.price.index)
    target_idx = price_idx if index is None else _as_naive_day_index(index)
    cols = [str(c) for c in market.price.columns]

    agg = aggregate_bitget_1h_daily_ohlc(
        market_candles,
        target_idx,
        cols,
        min_bars_per_day=min_bars_per_day,
    )
    return CausalDailyOHLCV(
        source=ARM_BITGET_1H_PERP_OHLC,
        open=agg["open"],
        high=agg["high"],
        low=agg["low"],
        close=agg["close"],
        volume=agg["volume"],
        n_bars=agg["n_bars"],
    )


# ==============================================================================
# 2. CLEAN-ROOM L107-SHADOW (Syn_MinCore_M23b_R4d) SIGNAL & TARGET ENGINE
# ==============================================================================


def compute_m23b_quality_multiplier(
    ohlcv: CausalDailyOHLCV,
    index: pd.DatetimeIndex,
    columns: Sequence[str],
    *,
    windows: tuple[int, ...] = (14, 21, 28),
    clv_tilt_scale: float = 0.25,
    cmf_tilt_scale: float = 0.25,
) -> QualityMultiplierDiagnostics:
    """Compute fail-closed ``M23b`` quality tilt over native ``{14, 21, 28}D`` windows.

    Formula:
        ``M_M23b = 1 + clv_tilt_scale * mean_w(2 * CLV - 1) + cmf_tilt_scale * mean_w(CMF_w)``
    with ``clv_tilt_scale = 0.25`` and ``cmf_tilt_scale = 0.25``.

    Fail-closed & degeneracy invariants:
    - ``High == Low > 0``: neutral ``CLV = 0.5`` (``2 * CLV - 1 = 0.0``) and ``MFM = 0.0``.
    - Any ``NaN``, non-positive ``Low``/``Close``, ``High < Low``, or non-positive/``NaN``
      ``Volume`` inside any window ``w`` propagates ``NaN`` through ``min_periods=w``
      so missing data never receives a ``0.0`` tilt gift.
    """
    norm_idx = _as_naive_day_index(index)
    cols = [str(c) for c in columns]
    if norm_idx.empty or not cols:
        empty = pd.DataFrame(np.nan, index=norm_idx, columns=cols, dtype=float)
        return QualityMultiplierDiagnostics(empty.copy(), empty.copy(), empty.copy())

    cutoff = pd.Timestamp(norm_idx.max()).normalize()

    def _prep(df: pd.DataFrame) -> pd.DataFrame:
        work = df.copy()
        work.index = _as_naive_day_index(work.index)
        work = work.loc[work.index <= cutoff]
        return work.reindex(columns=cols).apply(pd.to_numeric, errors="coerce").astype(float)

    c_df = _prep(ohlcv.close)
    if not c_df.empty:
        c_df = c_df.reindex(pd.date_range(c_df.index.min(), cutoff, freq="D"))
    o_df = _prep(ohlcv.open).reindex(c_df.index)
    h_df = _prep(ohlcv.high).reindex(c_df.index)
    l_df = _prep(ohlcv.low).reindex(c_df.index)
    v_df = _prep(ohlcv.volume).reindex(c_df.index)

    hl_rng = h_df - l_df
    valid_ohlc = (
        c_df.notna()
        & h_df.notna()
        & l_df.notna()
        & np.isfinite(c_df)
        & np.isfinite(h_df)
        & np.isfinite(l_df)
        & (hl_rng >= 0.0)
        & (l_df > 0.0)
        & (c_df >= l_df) & (c_df <= h_df)
        & (o_df >= l_df) & (o_df <= h_df)
    )

    # 1. CLV component: 1 + clv_tilt_scale * mean(2 * CLV - 1)
    if clv_tilt_scale > 0.0:
        with np.errstate(divide="ignore", invalid="ignore"):
            clv_1d = np.where(
                valid_ohlc,
                np.where(hl_rng > 0.0, np.clip((c_df - l_df) / hl_rng, 0.0, 1.0), 0.50),
                np.nan,
            )
        clv_frame = pd.DataFrame(clv_1d, index=c_df.index, columns=cols)
        clv_parts = [
            clv_frame.rolling(max(2, int(cw)), min_periods=max(2, int(cw)))
            .mean()
            .reindex(norm_idx)
            .to_numpy(dtype=np.float64)
            for cw in windows
        ]
        clv_stack = np.stack(clv_parts, axis=0)
        clv_ok = np.all(np.isfinite(clv_stack), axis=0)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", category=RuntimeWarning)
            clv_mean = np.where(clv_ok, np.mean(clv_stack, axis=0), np.nan)
        # Note: 2 * clv_mean - 1 == 2 * (clv_mean - 0.50); 0.25 * (2*CLV - 1) == 0.50 * (CLV - 0.50).
        clv_mult_np = np.where(clv_ok, 1.0 + float(clv_tilt_scale) * (2.0 * clv_mean - 1.0), np.nan)
    else:
        clv_mult_np = np.ones((len(norm_idx), len(cols)), dtype=np.float64)

    # 2. CMF component: 1 + cmf_tilt_scale * mean(CMF)
    if cmf_tilt_scale > 0.0:
        valid_cmf = valid_ohlc & v_df.notna() & np.isfinite(v_df) & (v_df > 0.0)
        with np.errstate(divide="ignore", invalid="ignore"):
            mfm_1d = np.where(
                valid_cmf,
                np.where(
                    hl_rng > 0.0,
                    np.clip(((c_df - l_df) - (h_df - c_df)) / hl_rng, -1.0, 1.0),
                    0.0,
                ),
                np.nan,
            )
        mfv_frame = pd.DataFrame(mfm_1d, index=c_df.index, columns=cols) * v_df.where(valid_cmf)
        vol_clean = v_df.where(valid_cmf)
        cmf_parts: list[np.ndarray] = []
        for vw in windows:
            wv = max(2, int(vw))
            num = mfv_frame.rolling(wv, min_periods=wv).sum()
            den = vol_clean.rolling(wv, min_periods=wv).sum()
            with np.errstate(divide="ignore", invalid="ignore"):
                cmf_w = (num / den.where(den > 0.0)).clip(-1.0, 1.0)
            cmf_parts.append(cmf_w.reindex(norm_idx).to_numpy(dtype=np.float64))
        cmf_stack = np.stack(cmf_parts, axis=0)
        cmf_ok = np.all(np.isfinite(cmf_stack), axis=0)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", category=RuntimeWarning)
            cmf_mean = np.where(cmf_ok, np.mean(cmf_stack, axis=0), np.nan)
        cmf_mult_np = np.where(cmf_ok, 1.0 + float(cmf_tilt_scale) * cmf_mean, np.nan)
    else:
        cmf_mult_np = np.ones((len(norm_idx), len(cols)), dtype=np.float64)

    both_ok = np.isfinite(clv_mult_np) & np.isfinite(cmf_mult_np)
    comb_np = np.where(both_ok, clv_mult_np + cmf_mult_np - 1.0, np.nan)

    return QualityMultiplierDiagnostics(
        combined_multiplier=pd.DataFrame(comb_np, index=norm_idx, columns=cols),
        clv_multiplier=pd.DataFrame(clv_mult_np, index=norm_idx, columns=cols),
        cmf_multiplier=pd.DataFrame(cmf_mult_np, index=norm_idx, columns=cols),
    )


def _in_universe_mask(
    universe: pd.DataFrame,
    index: pd.DatetimeIndex,
    cols: Sequence[str],
) -> np.ndarray:
    n_d, n_c = len(index), len(cols)
    in_u = np.zeros((n_d, n_c), dtype=bool)
    if universe.empty or n_d == 0 or n_c == 0:
        return in_u
    date_map = {pd.Timestamp(d).normalize(): i for i, d in enumerate(index)}
    col_map = {str(c): j for j, c in enumerate(cols)}
    reb_dates = pd.to_datetime(universe["rebalance_date"], utc=True).dt.tz_convert(None).dt.normalize()
    for dt_v, c_v in zip(reb_dates, universe["coin_id"].astype(str), strict=False):
        i = date_map.get(pd.Timestamp(dt_v))
        j = col_map.get(str(c_v))
        if i is not None and j is not None:
            in_u[i, j] = True
    if "bitcoin" in col_map:
        active_days = np.any(in_u, axis=1)
        in_u[active_days, col_map["bitcoin"]] = True
    return in_u


def _dispersion_dates(
    prices: pd.DataFrame, index: pd.DatetimeIndex, spec: L107ShadowSpec,
) -> pd.DatetimeIndex:
    # The earliest percentile sample itself needs a full trailing return.
    days = spec.dispersion_lookback + max(spec.dispersion_windows)
    start = index[0] - pd.Timedelta(days=days)
    return prices.index[(prices.index >= start) & (prices.index <= index[-1])]


def build_l107_mincore_targets(
    market: MarketDataBundle,
    universe: pd.DataFrame,
    index: pd.DatetimeIndex,
    ohlcv: CausalDailyOHLCV,
    *,
    spec: L107ShadowSpec = L107_MINCORE_SPEC,
    config: ResearchConfig | None = None,
    available: Set[str] | None = None,
    mark_candles: Mapping[str, pd.DataFrame] | None = None,
) -> tuple[dict[pd.Timestamp, pd.Series], pd.DataFrame, QualityMultiplierDiagnostics]:
    """Build ``1.25x`` pure-long ``L107-Shadow`` (``Syn_MinCore_M23b_R4d``) derivative targets.

    Truncates all market and universe inputs strictly to ``<= max(index)`` before
    computing moving averages, rolling quantiles, or momentum scores. Supply
    historical READY membership where applicable. Missing pre-start snapshots
    are reconstructed with the supplied research config or config/base.yaml.
    """
    norm_idx = _as_naive_day_index(index)
    n_dates = len(norm_idx)
    if n_dates == 0:
        empty_diag = compute_m23b_quality_multiplier(ohlcv, norm_idx, ())
        return {}, pd.DataFrame(), empty_diag

    cutoff = pd.Timestamp(norm_idx.max()).normalize()
    # Strictly restrict market bundle frames to <= cutoff to prevent any future bleed.
    price_causal = market.price.copy()
    price_causal.index = _as_naive_day_index(price_causal.index)
    price_causal = price_causal.loc[price_causal.index <= cutoff]

    ret_causal = market.returns.copy()
    ret_causal.index = _as_naive_day_index(ret_causal.index)
    ret_causal = ret_causal.loc[ret_causal.index <= cutoff]

    mcap_causal = market.market_cap.copy()
    mcap_causal.index = _as_naive_day_index(mcap_causal.index)
    mcap_causal = mcap_causal.loc[mcap_causal.index <= cutoff]

    vol_causal = market.volume.copy()
    vol_causal.index = _as_naive_day_index(vol_causal.index)
    vol_causal = vol_causal.loc[vol_causal.index <= cutoff]

    hc_causal = market.history_count.copy()
    hc_causal.index = _as_naive_day_index(hc_causal.index)
    hc_causal = hc_causal.loc[hc_causal.index <= cutoff]

    raw_p_causal = market.raw_price.copy()
    raw_p_causal.index = _as_naive_day_index(raw_p_causal.index)
    raw_p_causal = raw_p_causal.loc[raw_p_causal.index <= cutoff]

    btc_raw = pd.to_numeric(raw_p_causal.reindex(index=norm_idx, columns=["bitcoin"])["bitcoin"], errors="coerce")
    btc_printed = np.isfinite(btc_raw) & btc_raw.gt(0)
    if not btc_printed.iloc[-1]:
        raise ValueError(f"L107 missing or invalid original BTC price on {cutoff.date()}")

    causal_market = MarketDataBundle(
        raw_price=raw_p_causal,
        price=price_causal,
        returns=ret_causal,
        market_cap=mcap_causal,
        volume=vol_causal,
        history_count=hc_causal,
        metadata=market.metadata,
        carried_cells=market.carried_cells,
    )

    u_causal = universe.copy()
    if not u_causal.empty:
        u_dates = pd.to_datetime(u_causal["rebalance_date"], utc=True).dt.tz_convert(None).dt.normalize()
        u_causal["rebalance_date"] = u_dates
        u_causal = u_causal.loc[u_dates <= cutoff].copy()

    day_nums = (norm_idx - pd.Timestamp(norm_idx[0]).normalize()).days.to_numpy()

    # 1. Realized symmetric volatility
    v_dfs = [
        realized_volatility(causal_market.price, window=max(5, int(w))).reindex(norm_idx)
        for w in spec.vol_windows
    ]
    vol_df = sum(v_dfs[1:], v_dfs[0].copy()) / float(len(v_dfs))
    cols = [str(c) for c in vol_df.columns]
    col_map = {c: j for j, c in enumerate(cols)}
    vol_np = vol_df.to_numpy(dtype=np.float64)
    btc_j = col_map.get("bitcoin", -1)

    # 2. BTC G4p positive-surplus vol-normalized ramp & B2 breadth ramp
    g_arr = btc_positive_vol_ramp(
        causal_market.price,
        norm_idx,
        ma_windows=spec.btc_ramp_windows,
        vol_multipliers=spec.btc_ramp_vol_multipliers,
        vol_window=spec.btc_ramp_vol_window,
    ).to_numpy(dtype=np.float64)

    if spec.breadth_mode == "none":
        br_ramp = np.ones(n_dates, dtype=np.float64)
    else:
        b_parts = [
            top20_breadth(causal_market, u_causal, norm_idx, ma_window=max(2, int(bw))).to_numpy(
                dtype=np.float64
            )
            for bw in spec.breadth_windows
        ]
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", category=RuntimeWarning)
            br_mean = np.nanmean(np.vstack(b_parts), axis=0)
        r_lo = float(spec.breadth_ramp_low)
        r_hi = max(r_lo + 1e-6, float(spec.breadth_ramp_high))
        br_ramp = np.where(
            np.isfinite(br_mean),
            np.clip((br_mean - r_lo) / (r_hi - r_lo), 0.0, 1.0),
            0.0,
        )

    # 3. Dispersion D1 smooth 3x3 grid
    if spec.dispersion_mode == "none":
        disp_arr = np.ones(n_dates, dtype=np.float64)
    else:
        disp_idx = _dispersion_dates(price_causal, norm_idx, spec)
        disp_universe = dispersion_universe(
            causal_market, u_causal, disp_idx[disp_idx < norm_idx[0]], config,
        )
        d_parts = []
        for dw in spec.dispersion_windows:
            dispersion = top20_dispersion(causal_market, disp_universe, disp_idx, window=int(dw))
            for pq in spec.dispersion_percentiles:
                d_parts.append(dispersion_exposure(
                    dispersion, percentile=min(0.99, max(0.05, float(pq))),
                    lookback=int(spec.dispersion_lookback),
                ))
        disp_arr = (sum(d_parts[1:], d_parts[0].copy()) / float(len(d_parts))).reindex(norm_idx).to_numpy(
            dtype=np.float64
        )
    disp_safe = np.where(np.isfinite(disp_arr), disp_arr, 1.0)

    a_sh = min(1.0, max(0.0, float(spec.breadth_book_a_share)))
    books_cfg: list[tuple[np.ndarray, np.ndarray, np.ndarray, float]] = []
    if spec.breadth_mode == "none":
        books_cfg.append((g_arr > 1e-12, g_arr * disp_safe, np.ones(n_dates, dtype=np.float64), 1.0))
    elif spec.breadth_mode == "two_book_ramp":
        if a_sh > 0.0:
            books_cfg.append(
                (g_arr > 1e-12, g_arr * disp_safe, np.ones(n_dates, dtype=np.float64), a_sh)
            )
        if 1.0 - a_sh > 0.0:
            books_cfg.append(
                ((g_arr * br_ramp) > 1e-12, g_arr * br_ramp * disp_safe, br_ramp, 1.0 - a_sh)
            )
    else:
        comb_br = a_sh + (1.0 - a_sh) * br_ramp
        books_cfg.append((g_arr > 1e-12, g_arr * comb_br * disp_safe, comb_br, 1.0))

    # 4. Fast-horizon trend agreement over native {14, 21, 28}D windows
    p_full_df = causal_market.price.reindex(columns=cols).apply(pd.to_numeric, errors="coerce")
    f_wins = tuple(max(2, int(w)) for w in spec.fast_agree_windows)
    cnt_m = np.zeros((n_dates, len(cols)), dtype=np.int32)
    fin_m = np.zeros((n_dates, len(cols)), dtype=np.int32)
    for fw in f_wins:
        r_m = (p_full_df / p_full_df.shift(fw) - 1.0).reindex(norm_idx).to_numpy(dtype=np.float64)
        fin = np.isfinite(r_m)
        fin_m += fin.astype(np.int32)
        cnt_m += (fin & (r_m > 0.0)).astype(np.int32)
    fast_np = np.where(fin_m == len(f_wins), cnt_m / float(len(f_wins)), 0.0)

    # 5. Base Uni5 momentum score + M23b CLV/CMF quality tilt (fail-closed NaN propagation)
    p_np_all = p_full_df.to_numpy(dtype=np.float64)
    sig_wins = tuple(max(2, int(w)) for w in spec.signal_windows)
    wt_each = 1.0 / float(len(sig_wins))

    score_all = np.zeros_like(p_np_all, dtype=np.float64)
    valid_all = np.ones_like(p_np_all, dtype=bool)
    with np.errstate(divide="ignore", invalid="ignore"):
        for w in sig_wins:
            tr = np.full_like(p_np_all, np.nan)
            if w < len(p_np_all):
                tr[w:] = p_np_all[w:] / p_np_all[:-w] - 1.0
            fin_tr = np.isfinite(tr)
            score_all += np.where(fin_tr, tr, 0.0) * wt_each
            valid_all &= fin_tr

    in_u_mask = _in_universe_mask(u_causal, norm_idx, cols)
    raw_s_df = pd.DataFrame(
        np.where(valid_all, score_all, np.nan),
        index=p_full_df.index,
        columns=cols,
    ).reindex(norm_idx)
    raw_score_mat = np.where(in_u_mask, raw_s_df.to_numpy(dtype=np.float64), np.nan)

    q_diag = compute_m23b_quality_multiplier(
        ohlcv,
        norm_idx,
        cols,
        windows=spec.fast_agree_windows,
        clv_tilt_scale=spec.clv_tilt_scale,
        cmf_tilt_scale=spec.cmf_tilt_scale,
    )
    quality = q_diag.combined_multiplier.to_numpy(dtype=np.float64)
    score_mat = np.where(
        np.isfinite(quality),
        np.where(raw_score_mat > 0.0, raw_score_mat * quality, raw_score_mat),
        np.nan,
    )

    if btc_j >= 0:
        score_mat[~btc_printed.to_numpy(), btc_j] = np.nan

    # 6. Rankings & Sleeve State Machine with R4d BTC-leg self-gate decoupling
    rks: list[list[int]] = []
    for i in range(n_dates):
        fin_idx = np.flatnonzero(np.isfinite(score_mat[i]))
        rks.append(sorted(fin_idx.tolist(), key=lambda j: (-float(score_mat[i, j]), cols[j])))

    with np.errstate(divide="ignore", invalid="ignore"):
        vol_scale = np.where(
            ~np.isfinite(vol_np),
            0.0,
            np.where(vol_np <= 0.0, 1.0, np.minimum(1.0, float(spec.target_volatility) / vol_np)),
        )

    hurdles = tuple(float(h) for h in spec.btc_relative_hurdles)
    ratios = tuple(float(r) for r in spec.top3_mean_ratios)
    reb_days = max(1, int(spec.rebalance_days))
    phases = tuple(range(reb_days))
    w_tol = float(spec.weight_tolerance)
    decouple_btc = bool(spec.btc_self_decouple)

    n_hur, n_ph = float(len(hurdles)), float(len(phases))
    w_rat = 1.0 / float(len(ratios))
    has_brk = np.array([len(rks[i]) > 0 for i in range(n_dates)], dtype=bool)

    sleeve_events: list[tuple[float, dict[int, tuple[int, float]]]] = []
    all_ev_idx: set[int] = set()

    for h_val in hurdles:
        s_bar_arr = np.zeros(n_dates, dtype=np.float64)
        top1_arr = np.full(n_dates, -1, dtype=np.int32)
        epos_i: list[dict[int, int]] = []
        btc_fb_ok = np.zeros(n_dates, dtype=bool)

        for i in range(n_dates):
            brk = rks[i]
            if not brk:
                epos_i.append({})
                continue
            sc_btc = float(score_mat[i, btc_j]) if btc_j >= 0 else float("nan")
            raw_btc = float(raw_score_mat[i, btc_j]) if btc_j >= 0 else float("nan")
            btc_fin = math.isfinite(sc_btc)
            if btc_fin and sc_btc > 0.0 and math.isfinite(raw_btc) and raw_btc > 0.0:
                btc_fb_ok[i] = True
            el: list[int] = []
            ep: dict[int, int] = {}
            for cj in brk:
                sc = float(score_mat[i, cj])
                if spec.require_positive_score and (sc <= 0.0 or float(raw_score_mat[i, cj]) <= 0.0):
                    continue
                if cj != btc_j and (not btc_fin or sc < sc_btc + h_val):
                    continue
                ep[cj] = len(el) + 1
                el.append(cj)
            if el:
                top1_arr[i] = el[0]
                top_m = el[: min(3, len(el))]
                s_bar_arr[i] = sum(float(score_mat[i, ck]) for ck in top_m) / float(len(top_m))
            epos_i.append(ep)

        for alt_risk_on_arr, alt_tot_sc_arr, book_br_mult_arr, bw in books_cfg:
            for off in phases:
                sched = (day_nums % reb_days) == off
                for rho in ratios:
                    sl_w = bw * w_rat / (n_hur * n_ph)
                    held = -1
                    prev_j, prev_w = -1, 0.0
                    events: dict[int, tuple[int, float]] = {}

                    for i in range(n_dates):
                        alt_ro = bool(alt_risk_on_arr[i])
                        btc_g = float(g_arr[i])
                        any_ro = alt_ro or (decouple_btc and btc_g > 1e-12)

                        if not bool(has_brk[i]) or not any_ro:
                            held = -1
                        else:
                            ep = epos_i[i]
                            t1 = int(top1_arr[i])
                            if not alt_ro:
                                # The fresh-entry rule must not re-admit an incumbent
                                # that failed its own Top-3 threshold on this bar.
                                if held == btc_j:
                                    if btc_j not in ep or score_mat[i, btc_j] < rho * s_bar_arr[i]:
                                        held = -1
                                else:
                                    held = btc_j if t1 == btc_j else -1
                            else:
                                if held != -1 and held not in ep:
                                    held = -1
                                if held != -1 and bool(sched[i]) and t1 != -1 and held != t1:
                                    sb = float(s_bar_arr[i])
                                    sc_h = float(score_mat[i, held])
                                    if not (sc_h >= rho * sb if sb > 0.0 else sc_h >= sb):
                                        held = t1
                                if held == -1 and t1 != -1:
                                    held = t1

                        des_j, des_w = -1, 0.0
                        alt_sc = float(alt_tot_sc_arr[i])
                        btc_sc = (
                            btc_g * max(
                                float(book_br_mult_arr[i]) * float(disp_safe[i]),
                                float(fast_np[i, btc_j]),
                            )
                            if decouple_btc and btc_j >= 0
                            else alt_sc
                        )

                        if held != -1:
                            eff_sc = btc_sc if held == btc_j else alt_sc
                            if eff_sc > 1e-15:
                                f_s = float(fast_np[i, held])
                                w_v = float(vol_scale[i, held]) * eff_sc * f_s
                                if w_v > 1e-15:
                                    des_j, des_w = held, w_v
                        elif (
                            bool(has_brk[i])
                            and btc_j >= 0
                            and bool(btc_fb_ok[i])
                            and (
                                (not decouple_btc and alt_ro and alt_sc > 1e-15)
                                or (decouple_btc and btc_g > 1e-12 and int(top1_arr[i]) == -1)
                            )
                        ):
                            if btc_sc > 1e-15:
                                f_sb = float(fast_np[i, btc_j])
                                w_b = float(vol_scale[i, btc_j]) * btc_sc * f_sb
                                if w_b > 1e-15:
                                    des_j, des_w = btc_j, w_b

                        is_ev = (des_j != prev_j) or (abs(des_w - prev_w) > w_tol)
                        if i == 0 and des_j == -1 and prev_j == -1:
                            is_ev = False
                        if is_ev:
                            events[i] = (des_j, des_w)
                            all_ev_idx.add(i)
                            prev_j, prev_w = des_j, des_w

                    sleeve_events.append((sl_w, events))

    sorted_ev = sorted(all_ev_idx)
    n_sl = len(sleeve_events)
    cur_a = np.full(n_sl, -1, dtype=np.int32)
    cur_w = np.zeros(n_sl, dtype=np.float64)
    sl_weights = np.array([sw for sw, _ in sleeve_events], dtype=np.float64)
    n_cols = len(cols)

    raw_targets: dict[pd.Timestamp, pd.Series] = {}
    for ev_i in sorted_ev:
        for s_idx in range(n_sl):
            ev_map = sleeve_events[s_idx][1]
            if ev_i in ev_map:
                cur_a[s_idx], cur_w[s_idx] = ev_map[ev_i]
        act = (cur_a >= 0) & (cur_w > 0.0)
        ts = pd.Timestamp(norm_idx[ev_i])
        if not bool(np.any(act)):
            raw_targets[ts] = pd.Series(dtype=float)
            continue
        coin_w = np.bincount(cur_a[act], weights=cur_w[act] * sl_weights[act], minlength=n_cols)
        nz = np.flatnonzero(coin_w > 1e-12)
        raw_targets[ts] = pd.Series(
            {cols[int(j)]: float(coin_w[int(j)]) for j in nz},
            dtype=float,
        ).sort_index()

    if available is not None and mark_candles is not None:
        restricted, dropped = restrict_long_targets_to_signal_marks(
            raw_targets,
            available=available,
            mark_candles=mark_candles,
        )
    else:
        restricted = raw_targets
        dropped = pd.DataFrame()

    scaled = scale_long_targets(
        restricted,
        leverage=float(spec.leverage),
        max_gross=float(spec.max_gross),
    )
    return scaled, dropped, q_diag


def build_l106_control_targets(
    market: MarketDataBundle,
    universe: pd.DataFrame,
    index: pd.DatetimeIndex,
    *,
    available: Set[str] | None = None,
    mark_candles: Mapping[str, pd.DataFrame] | None = None,
) -> tuple[dict[pd.Timestamp, pd.Series], pd.DataFrame]:
    """Build frozen ``L106-Smooth`` control targets via read-only import."""
    norm_idx = _as_naive_day_index(index)
    return build_l106_derivative_targets(
        market,
        universe,
        norm_idx,
        spec=L106_SMOOTH_SPEC,
        available=available,
        mark_candles=mark_candles,
    )


# ==============================================================================
# 3. PRE-DECLARED 2027 PROMOTION GATE EVALUATOR & FORENSIC HELPERS
# ==============================================================================


def compute_return_slice_metrics(
    returns: pd.Series,
    *,
    annualization_days: int = 365,
) -> dict[str, float]:
    """Compute exact multiple, CAGR, Sharpe, Sortino, MaxDD, and Calmar on a daily return slice."""
    clean = pd.to_numeric(returns, errors="coerce").replace([np.inf, -np.inf], np.nan).dropna()
    n = len(clean)
    if n == 0:
        return {
            "days": 0.0,
            "multiple": 1.0,
            "cagr": 0.0,
            "sharpe": 0.0,
            "sortino": 0.0,
            "max_drawdown": 0.0,
            "calmar": 0.0,
        }
    arr = clean.to_numpy(dtype=np.float64)
    eq = np.cumprod(1.0 + arr)
    multiple = float(eq[-1])
    cagr = multiple ** (float(annualization_days) / float(n)) - 1.0 if multiple > 0.0 else -1.0
    vol_pop = float(np.std(arr, ddof=0) * math.sqrt(float(annualization_days)))
    sharpe = float(np.mean(arr) * float(annualization_days) / vol_pop) if vol_pop > 0.0 else 0.0
    down = np.minimum(arr, 0.0)
    ddev = float(math.sqrt(float(np.mean(down * down))) * math.sqrt(float(annualization_days)))
    sortino = float(np.mean(arr) * float(annualization_days) / ddev) if ddev > 0.0 else 0.0
    wealth = np.concatenate(([1.0], eq))
    peaks = np.maximum.accumulate(wealth)
    mdd = float(np.min(wealth / peaks - 1.0))
    calmar = float(cagr / abs(mdd)) if mdd < -1e-9 else 0.0
    return {
        "days": float(n),
        "multiple": multiple,
        "cagr": cagr,
        "sharpe": sharpe,
        "sortino": sortino,
        "max_drawdown": mdd,
        "calmar": calmar,
    }


def evaluate_l107_promotion_gate(
    cmc_returns: pd.Series,
    bitget_1h_returns: pd.Series,
    control_returns: pd.Series,
    *,
    prospective_start: str = PROSPECTIVE_START_DEFAULT,
    min_prospective_days: int = MIN_PROSPECTIVE_DAYS_DEFAULT,
    expected_end: str | pd.Timestamp | None = None,
    max_arm_multiple_gap: float = 0.08,
    stressed_cmc_returns: pd.Series | None = None,
    stressed_bitget_1h_returns: pd.Series | None = None,
    stressed_control_returns: pd.Series | None = None,
) -> PromotionGateResult:
    """Evaluate the pre-declared ``2027`` ``L107-Shadow`` promotion gate.

    Status remains ``"HOLD_IN_SHADOW"`` unless ALL pre-declared conditions hold:
    1. ``observed_prospective_days >= min_prospective_days`` (default ``180`` days
       starting ``2027-01-01``);
    2. Both CMC and Bitget-1H prospective OOS multiples ``>= 1.00x`` with positive
       Sharpe (and under ``20 bps`` stressed costs when supplied);
    3. Zero venue wick sign-flip (neither absolute PnL sign flip across ``1.00x``
       nor active excess-return sign flip relative to ``L106-Smooth``) and
       relative multiple gap ``<= max_arm_multiple_gap``;
    4. Both CMC and Bitget-1H prospective multiples and Sharpes beat or match
       the frozen ``L106-Smooth`` control.
    """
    if min_prospective_days < 1:
        raise ValueError("min_prospective_days must be >= 1")
    start_utc = _as_utc(pd.Timestamp(prospective_start)).normalize()
    reasons: list[str] = []

    def _align_prospective(series: pd.Series) -> pd.Series:
        s = pd.to_numeric(series, errors="coerce").astype(float)
        s.index = _as_utc_index(s.index).normalize()
        if s.index.hasnans:
            reasons.append("invalid_prospective_timestamp")
        s = s.loc[s.index >= start_utc].sort_index()
        valid = np.isfinite(s) & (s >= -1.0) & ~s.index.duplicated(keep=False)
        if not valid.all():
            reasons.append("invalid_or_duplicate_prospective_day")
        return s.loc[valid]

    cmc_p = _align_prospective(cmc_returns)
    bg_p = _align_prospective(bitget_1h_returns)
    ctrl_p = _align_prospective(control_returns)
    common_idx = cmc_p.index.intersection(bg_p.index).intersection(ctrl_p.index)
    n_obs = len(common_idx)
    if n_obs and common_idx[0] > start_utc:
        reasons.append("missing_registered_prospective_start")
    missing_tail = False
    if expected_end is not None:
        end_utc = _as_utc(pd.Timestamp(expected_end)).normalize()
        missing_tail = common_idx[-1] < end_utc if n_obs else end_utc >= start_utc
    if missing_tail or any(len(s) != n_obs for s in (cmc_p, bg_p, ctrl_p)) or (
        n_obs and (common_idx[-1] - common_idx[0]).days + 1 != n_obs
    ):
        reasons.append("incomplete_prospective_daily_coverage")
    sufficient_days = n_obs >= int(min_prospective_days)
    if not sufficient_days:
        reasons.append(
            f"insufficient_prospective_days ({n_obs} < {min_prospective_days} since {prospective_start})"
        )

    if n_obs == 0:
        return PromotionGateResult(
            status=GATE_STATUS_HOLD,
            prospective_start=prospective_start,
            min_prospective_days=int(min_prospective_days),
            observed_prospective_days=0,
            sufficient_prospective_days=False,
            cmc_prospective_multiple=1.0,
            bitget_1h_prospective_multiple=1.0,
            control_prospective_multiple=1.0,
            cmc_prospective_sharpe=0.0,
            bitget_1h_prospective_sharpe=0.0,
            control_prospective_sharpe=0.0,
            both_arms_non_losing=False,
            both_arms_beat_or_match_control=False,
            venue_wick_sign_flip_detected=False,
            max_arm_multiple_gap=0.0,
            arms_converged=False,
            blocking_reasons=tuple(reasons),
        )

    m_cmc = compute_return_slice_metrics(cmc_p.loc[common_idx])
    m_bg = compute_return_slice_metrics(bg_p.loc[common_idx])
    m_ctrl = compute_return_slice_metrics(ctrl_p.loc[common_idx])

    cmc_mult = float(m_cmc["multiple"])
    bg_mult = float(m_bg["multiple"])
    ctrl_mult = float(m_ctrl["multiple"])
    cmc_sr = float(m_cmc["sharpe"])
    bg_sr = float(m_bg["sharpe"])
    ctrl_sr = float(m_ctrl["sharpe"])

    non_losing = (
        cmc_mult >= 1.0 - 1e-9
        and bg_mult >= 1.0 - 1e-9
        and cmc_sr > 0.0
        and bg_sr > 0.0
    )

    abs_sign_flip = (cmc_mult > 1.0 + 1e-6 and bg_mult < 1.0 - 1e-6) or (
        cmc_mult < 1.0 - 1e-6 and bg_mult > 1.0 + 1e-6
    )
    active_cmc = cmc_mult - ctrl_mult
    active_bg = bg_mult - ctrl_mult
    excess_sign_flip = (active_cmc > 1e-4 and active_bg < -1e-4) or (
        active_cmc < -1e-4 and active_bg > 1e-4
    )
    sign_flip = bool(abs_sign_flip or excess_sign_flip)

    beat_or_match = (
        cmc_mult >= ctrl_mult - 1e-9
        and bg_mult >= ctrl_mult - 1e-9
        and cmc_sr >= ctrl_sr - 1e-6
        and bg_sr >= ctrl_sr - 1e-6
    )

    rel_gap = abs(cmc_mult - bg_mult) / max(ctrl_mult, 1e-9)
    stress = (stressed_cmc_returns, stressed_bitget_1h_returns, stressed_control_returns)
    if any(s is not None for s in stress):
        aligned = [_align_prospective(s) for s in stress if s is not None]
        if len(aligned) != 3 or any(not s.index.equals(common_idx) for s in aligned):
            reasons.append("incomplete_stressed_daily_coverage")
        else:
            stressed = evaluate_l107_promotion_gate(
                aligned[0], aligned[1], aligned[2],
                prospective_start=prospective_start,
                min_prospective_days=min_prospective_days,
                max_arm_multiple_gap=max_arm_multiple_gap,
            )
            non_losing &= stressed.both_arms_non_losing
            sign_flip |= stressed.venue_wick_sign_flip_detected
            beat_or_match &= stressed.both_arms_beat_or_match_control
            rel_gap = max(rel_gap, stressed.max_arm_multiple_gap)
            reasons.extend(f"stressed_{reason}" for reason in stressed.blocking_reasons)

    converged = (not sign_flip) and (rel_gap <= float(max_arm_multiple_gap))

    if not non_losing:
        reasons.append(
            f"prospective_oos_below_1x_or_nonpositive_sharpe (cmc={cmc_mult:.4f}x, bitget_1h={bg_mult:.4f}x)"
        )
    if sign_flip:
        reasons.append(
            f"venue_wick_sign_flip_detected (cmc={cmc_mult:.4f}x vs bitget_1h={bg_mult:.4f}x, control={ctrl_mult:.4f}x)"
        )
    if not converged and not sign_flip:
        reasons.append(
            f"dual_ohlc_multiple_divergence_exceeds_bound (gap={rel_gap:.4f} > {max_arm_multiple_gap:.4f})"
        )
    if not beat_or_match:
        reasons.append(
            f"fails_to_beat_or_match_l106_smooth_control (cmc={cmc_mult:.4f}x, bitget_1h={bg_mult:.4f}x vs control={ctrl_mult:.4f}x)"
        )

    status = GATE_STATUS_ELIGIBLE if not reasons else GATE_STATUS_HOLD
    return PromotionGateResult(
        status=status,
        prospective_start=prospective_start,
        min_prospective_days=int(min_prospective_days),
        observed_prospective_days=n_obs,
        sufficient_prospective_days=sufficient_days,
        cmc_prospective_multiple=cmc_mult,
        bitget_1h_prospective_multiple=bg_mult,
        control_prospective_multiple=ctrl_mult,
        cmc_prospective_sharpe=cmc_sr,
        bitget_1h_prospective_sharpe=bg_sr,
        control_prospective_sharpe=ctrl_sr,
        both_arms_non_losing=non_losing,
        both_arms_beat_or_match_control=beat_or_match,
        venue_wick_sign_flip_detected=sign_flip,
        max_arm_multiple_gap=rel_gap,
        arms_converged=converged,
        blocking_reasons=tuple(reasons),
    )


def resolve_target_book_as_of(
    targets: Mapping[pd.Timestamp, pd.Series],
    signal_date: pd.Timestamp,
) -> pd.Series:
    """Resolve the active step-held target book at ``signal_date``."""
    target_ts = _as_utc(signal_date)
    norm = {_as_utc(k): v for k, v in sorted(targets.items())}
    elig = [d for d in sorted(norm) if d <= target_ts]
    if not elig:
        return pd.Series(dtype=float)
    s = pd.to_numeric(norm[elig[-1]], errors="coerce").fillna(0.0)
    return s[s.abs() > 1e-12].astype(float).sort_index()


def targets_to_daily_matrix(
    targets: Mapping[pd.Timestamp, pd.Series],
    index: pd.DatetimeIndex,
    columns: Sequence[str] | None = None,
) -> pd.DataFrame:
    """Expand sparse target events into a dense ``(date x asset)`` weight matrix."""
    norm_events = sorted((_as_utc(k), v) for k, v in targets.items())
    if columns is None:
        all_cols = sorted({str(c) for _, s in norm_events for c in s.index})
    else:
        all_cols = [str(c) for c in columns]
    col_map = {c: j for j, c in enumerate(all_cols)}
    mat = np.zeros((len(index), len(all_cols)), dtype=np.float64)
    ev_pos = 0
    cur_vec = np.zeros(len(all_cols), dtype=np.float64)
    for i, d_raw in enumerate(index):
        d_utc = _as_utc(pd.Timestamp(d_raw))
        while ev_pos < len(norm_events) and norm_events[ev_pos][0] <= d_utc:
            s_ev = norm_events[ev_pos][1]
            cur_vec.fill(0.0)
            for asset, w in s_ev.items():
                j = col_map.get(str(asset))
                if j is not None and math.isfinite(float(w)) and abs(float(w)) > 1e-15:
                    cur_vec[j] = float(w)
            ev_pos += 1
        mat[i] = cur_vec
    return pd.DataFrame(mat, index=index, columns=all_cols)


def _format_holdings_summary(row: pd.Series) -> str:
    nz = row[row.abs() > 1e-12].sort_values(ascending=False)
    if nz.empty:
        return "CASH"
    return "|".join(f"{asset}:{float(val):.4f}" for asset, val in nz.items())


def build_latest_targets_comparison_table(
    *,
    signal_date: pd.Timestamp,
    control_targets: Mapping[pd.Timestamp, pd.Series],
    cmc_targets: Mapping[pd.Timestamp, pd.Series],
    bitget_1h_targets: Mapping[pd.Timestamp, pd.Series],
    execution_hour: int = 1,
    execution_minute: int = 5,
) -> pd.DataFrame:
    """Build side-by-side latest target book table across Control, CMC, and Bitget-1H arms."""
    sig_utc = _as_utc(signal_date).normalize()
    exec_hint = sig_utc + pd.Timedelta(days=1, hours=int(execution_hour), minutes=int(execution_minute))

    arms: tuple[tuple[str, str, pd.Series], ...] = (
        (ARM_L106_SMOOTH_CONTROL, L106_LIVE_CONTROL_SPEC_ID, resolve_target_book_as_of(control_targets, sig_utc)),
        (ARM_CMC_DAILY_OHLCV, L107_SHADOW_SPEC_ID, resolve_target_book_as_of(cmc_targets, sig_utc)),
        (ARM_BITGET_1H_PERP_OHLC, L107_SHADOW_SPEC_ID, resolve_target_book_as_of(bitget_1h_targets, sig_utc)),
    )
    union_assets = sorted({str(a) for _, _, book in arms for a in book.index})
    rows: list[dict[str, object]] = []

    for arm_name, spec_id, book in arms:
        gross = float(book.abs().sum()) if not book.empty else 0.0
        is_cash = gross <= 1e-12
        if not union_assets or is_cash:
            rows.append(
                {
                    "arm": arm_name,
                    "spec_id": spec_id,
                    "signal_date": sig_utc.isoformat(),
                    "execution_hint": exec_hint.isoformat(),
                    "asset": "__cash__",
                    "side": "flat",
                    "target_weight": 0.0,
                    "target_notional_per_1k": 0.0,
                    "target_notional_per_500": 0.0,
                    "portfolio_gross": 0.0,
                    "is_100pct_cash": True,
                }
            )
            continue
        for asset in union_assets:
            w = float(book.get(asset, 0.0))
            rows.append(
                {
                    "arm": arm_name,
                    "spec_id": spec_id,
                    "signal_date": sig_utc.isoformat(),
                    "execution_hint": exec_hint.isoformat(),
                    "asset": asset,
                    "side": "long" if w > 1e-12 else "flat",
                    "target_weight": w,
                    "target_notional_per_1k": w * 1000.0,
                    "target_notional_per_500": w * 500.0,
                    "portfolio_gross": gross,
                    "is_100pct_cash": False,
                }
            )
    return pd.DataFrame(rows)


def build_wick_divergence_days_table(
    *,
    eval_index: pd.DatetimeIndex,
    columns: Sequence[str],
    control_targets: Mapping[pd.Timestamp, pd.Series],
    cmc_targets: Mapping[pd.Timestamp, pd.Series],
    bitget_1h_targets: Mapping[pd.Timestamp, pd.Series],
    cmc_diag: QualityMultiplierDiagnostics,
    bitget_1h_diag: QualityMultiplierDiagnostics,
    execution_hour: int = 1,
    execution_minute: int = 5,
    l1_threshold: float = 1e-6,
) -> pd.DataFrame:
    """Identify every signal date where CMC daily OHLCV vs Bitget-1H perp OHLC targets diverge."""
    norm_idx = _as_naive_day_index(eval_index)
    cols = [str(c) for c in columns]
    out_cols = [
        "signal_date",
        "execution_hint",
        "in_2026_oos_window",
        "l1_weight_diff",
        "cmc_gross",
        "bitget_1h_gross",
        "l106_control_gross",
        "cmc_holdings",
        "bitget_1h_holdings",
        "l106_control_holdings",
        "divergent_assets",
        "top_divergent_asset",
        "cmc_clv_mult",
        "bitget_1h_clv_mult",
        "cmc_cmf_mult",
        "bitget_1h_cmf_mult",
    ]
    if norm_idx.empty:
        return pd.DataFrame(columns=out_cols)

    w_ctrl = targets_to_daily_matrix(control_targets, norm_idx, cols)
    w_cmc = targets_to_daily_matrix(cmc_targets, norm_idx, cols)
    w_bg = targets_to_daily_matrix(bitget_1h_targets, norm_idx, cols)

    diff_df = (w_cmc - w_bg).abs()
    l1_series = diff_df.sum(axis=1)

    c_clv = cmc_diag.clv_multiplier.reindex(index=norm_idx, columns=cols)
    b_clv = bitget_1h_diag.clv_multiplier.reindex(index=norm_idx, columns=cols)
    c_cmf = cmc_diag.cmf_multiplier.reindex(index=norm_idx, columns=cols)
    b_cmf = bitget_1h_diag.cmf_multiplier.reindex(index=norm_idx, columns=cols)

    rows: list[dict[str, object]] = []
    for d_naive in norm_idx[l1_series > float(l1_threshold)]:
        sig_utc = pd.Timestamp(d_naive).tz_localize("UTC")
        exec_hint = sig_utc + pd.Timedelta(days=1, hours=int(execution_hour), minutes=int(execution_minute))
        row_diff = diff_df.loc[d_naive]
        div_assets = [str(a) for a, v in row_diff.items() if float(v) > float(l1_threshold)]
        top_asset = str(row_diff.idxmax()) if not row_diff.empty else ""

        def _val(df: pd.DataFrame, coin: str) -> float | None:
            if not coin or coin not in df.columns or d_naive not in df.index:
                return None
            v = float(df.at[d_naive, coin])
            return round(v, 6) if math.isfinite(v) else None

        rows.append(
            {
                "signal_date": sig_utc.isoformat(),
                "execution_hint": exec_hint.isoformat(),
                "in_2026_oos_window": bool(LIVE_OOS_2026_START <= exec_hint and exec_hint.year == 2026),
                "l1_weight_diff": round(float(l1_series.loc[d_naive]), 6),
                "cmc_gross": round(float(w_cmc.loc[d_naive].sum()), 6),
                "bitget_1h_gross": round(float(w_bg.loc[d_naive].sum()), 6),
                "l106_control_gross": round(float(w_ctrl.loc[d_naive].sum()), 6),
                "cmc_holdings": _format_holdings_summary(w_cmc.loc[d_naive]),
                "bitget_1h_holdings": _format_holdings_summary(w_bg.loc[d_naive]),
                "l106_control_holdings": _format_holdings_summary(w_ctrl.loc[d_naive]),
                "divergent_assets": "|".join(div_assets),
                "top_divergent_asset": top_asset,
                "cmc_clv_mult": _val(c_clv, top_asset),
                "bitget_1h_clv_mult": _val(b_clv, top_asset),
                "cmc_cmf_mult": _val(c_cmf, top_asset),
                "bitget_1h_cmf_mult": _val(b_cmf, top_asset),
            }
        )
    return pd.DataFrame(rows, columns=out_cols)


# ==============================================================================
# 4. END-TO-END ISOLATED SHADOW HARNESS & PYTEST WORKSPACE GUARD
# ==============================================================================


def verify_live_track_frozen(project_root: Path) -> str:
    """Verify ``config/track.env`` remains pinned to ``l106-purelong-g125-m090``."""
    track_env_path = Path(project_root) / "config" / "track.env"
    if not track_env_path.is_file():
        raise FileNotFoundError(f"Missing live track pin file: {track_env_path}")
    profile = ""
    for raw_line in track_env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        if key.strip() == "ATLAS20_TRACK_PROFILE":
            profile = val.strip().strip("\"'")
    if profile != EXPECTED_FROZEN_LIVE_TRACK_PROFILE:
        raise RuntimeError(
            f"Live freeze invariant violated: expected ATLAS20_TRACK_PROFILE="
            f"{EXPECTED_FROZEN_LIVE_TRACK_PROFILE!r}, found {profile!r}"
        )
    return profile


def _merge_candle_maps(
    warmup: Mapping[str, pd.DataFrame],
    execution: Mapping[str, pd.DataFrame],
) -> dict[str, pd.DataFrame]:
    merged: dict[str, pd.DataFrame] = {}
    for asset in sorted(set(warmup) | set(execution)):
        parts = [f for f in (warmup.get(asset), execution.get(asset)) if f is not None]
        if not parts:
            continue
        prepared: list[pd.DataFrame] = []
        for part in parts:
            cp = part.copy()
            cp.index = _as_utc_index(cp.index)
            prepared.append(cp)
        comb = pd.concat(prepared)
        comb = comb[~comb.index.duplicated(keep="last")].sort_index()
        merged[asset] = comb
    return merged


def _contract_specs_from_symbol_map(
    symbol_map: pd.DataFrame,
    raw_dir: Path | None = None,
) -> dict[str, ContractSpec]:
    contracts_by_symbol: dict[str, Mapping[str, Any]] = {}
    if raw_dir is not None:
        contracts_path = Path(raw_dir) / "contracts.json"
        if contracts_path.is_file():
            try:
                payload = json.loads(contracts_path.read_text(encoding="utf-8"))
                rows = (
                    payload.get("data", [])
                    if isinstance(payload, Mapping)
                    else payload
                    if isinstance(payload, list)
                    else []
                )
                for item in rows:
                    if isinstance(item, Mapping):
                        sym = str(item.get("symbol") or "").strip().upper()
                        if sym:
                            contracts_by_symbol[sym] = item
            except (OSError, json.JSONDecodeError):
                contracts_by_symbol = {}

    specs: dict[str, ContractSpec] = {}
    for record in symbol_map.to_dict("records"):
        asset = str(record.get("coin_id") or "").strip()
        symbol = str(record.get("bitget_symbol") or "").strip()
        if not asset or not symbol:
            continue
        status = str(record.get("contract_status") or "").strip().lower()
        if status and status != "normal":
            continue
        raw_step = record.get("size_multiplier")
        raw_min_usdt = record.get("min_trade_usdt")
        if raw_step is None or raw_min_usdt is None:
            continue
        try:
            step = float(raw_step)
            min_usdt = float(raw_min_usdt)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(step) or step <= 0.0 or not math.isfinite(min_usdt) or min_usdt <= 0.0:
            continue
        raw_contract = contracts_by_symbol.get(symbol.upper(), {})
        specs[asset] = ContractSpec.from_bitget_instrument({
            **raw_contract, "symbol": symbol, "quantityMultiplier": step, "minOrderAmount": min_usdt,
        })
    return specs


def _daily_returns_from_backtest(
    result: DerivativeBacktestResult,
    *,
    start: pd.Timestamp,
    end_date: pd.Timestamp,
    last_mark: pd.Timestamp,
) -> pd.Series:
    rets = result.daily_returns.loc[result.daily_returns.index >= start].copy()
    rets = rets.loc[rets.index <= end_date]
    if last_mark.normalize() == end_date and last_mark.hour < 23:
        rets = rets.loc[rets.index < end_date]
    return pd.to_numeric(rets, errors="coerce").astype(float)


def _evaluate_arm_backtests(
    targets: Mapping[pd.Timestamp, pd.Series],
    *,
    marks_full: Mapping[str, pd.DataFrame],
    fills_full: Mapping[str, pd.DataFrame],
    marks_oos: Mapping[str, pd.DataFrame],
    fills_oos: Mapping[str, pd.DataFrame],
    funding_spliced: pd.DataFrame,
    funding_bitget: pd.DataFrame,
    funding_intervals: Mapping[str, float],
    contract_specs: Mapping[str, ContractSpec],
    last_mark: pd.Timestamp,
    end_ts: pd.Timestamp,
    cost_tiers_bps: tuple[float, ...] = SHADOW_COST_GRID_BPS,
    gross_guard_schedule: Literal["execution_hour_only", "hourly"] = "execution_hour_only",
    initial_capital: float = 500.0,
    max_gross: float = 1.25,
) -> tuple[dict[str, Any], dict[float, pd.Series]]:
    # Only completed returns through T are measured. Orders for T+1 are
    # not part of this return window, even if the next bar is available.
    eng_end = _as_utc(end_ts).normalize() + pd.Timedelta(days=1)
    req_assets = {"bitcoin", "ethereum"} | {
        str(a) for s in targets.values() for a, w in s.items() if abs(float(w)) > 1e-15
    }
    mk_f = {a: marks_full[a] for a in req_assets if a in marks_full}
    fl_f = {a: fills_full[a] for a in req_assets if a in fills_full}
    fn_f = funding_spliced.loc[:, [c for c in funding_spliced.columns if str(c) in req_assets]]

    mk_o = {a: marks_oos[a] for a in req_assets if a in marks_oos}
    fl_o = {a: fills_oos[a] for a in req_assets if a in fills_oos}
    fn_o = funding_bitget.loc[:, [c for c in funding_bitget.columns if str(c) in req_assets]]

    metrics: dict[str, Any] = {"full_sample": {}, "referee_2026_12_20": {}, "oos_500_2026": {}}
    daily_rets_by_cost: dict[float, pd.Series] = {}

    for cbps in cost_tiers_bps:
        key = f"{cbps:g}bp"
        cfg_full = DerivativeBacktestConfig(
            initial_capital=float(initial_capital),
            taker_fee_bps=float(cbps),
            slippage_bps=0.0,
            liquidation_slippage_bps=5.0,
            long_buffer=0.50,
            short_buffer=0.50,
            short_stop_loss_pct=None,
            max_gross_exposure=float(max_gross),
            hard_gross_exposure=float(max_gross),
            gross_guard_schedule=gross_guard_schedule,
            max_margin_utilization=0.90,
            execution_hour=1,
            execution_minute=5,
            execution_price_snap="floor",
            contract_specs=contract_specs,
            min_rebalance_usdt=5.0,
            normalize_isolated_margin="daily",
            funding_missing_policy="skip",
            fill_missing_policy="downgrade_to_mark",
            missing_mark_policy="carry",
            missing_mark_max_carry_hours=3,
        )
        res_f = run_derivative_backtest(
            mk_f,
            targets_in_execution_window(targets, HISTORICAL_EVAL_START),
            market_candles=fl_f,
            funding_rates=fn_f,
            funding_intervals_hours=funding_intervals,
            config=cfg_full,
            start_time=HISTORICAL_EVAL_START,
            end_time=eng_end,
        )
        rets_f = _daily_returns_from_backtest(
            res_f,
            start=HISTORICAL_EVAL_START,
            end_date=end_ts,
            last_mark=last_mark,
        )
        full_sm = compute_return_slice_metrics(rets_f)
        full_sm["trades_count"] = float(len(res_f.trades))
        full_sm["liquidations"] = float(len(res_f.liquidations))
        metrics["full_sample"][key] = {
            k: round(v, 4) if isinstance(v, float) else v for k, v in full_sm.items()
        }

        ref_slice = rets_f.loc[rets_f.index <= PHASE6_REFEREE_END]
        ref_sm = compute_return_slice_metrics(ref_slice)
        metrics["referee_2026_12_20"][key] = {
            k: round(v, 4) if isinstance(v, float) else v for k, v in ref_sm.items()
        }

        cfg_oos = DerivativeBacktestConfig(
            initial_capital=float(initial_capital),
            taker_fee_bps=float(cbps),
            slippage_bps=0.0,
            liquidation_slippage_bps=5.0,
            long_buffer=0.50,
            short_buffer=0.50,
            short_stop_loss_pct=None,
            max_gross_exposure=float(max_gross),
            hard_gross_exposure=float(max_gross),
            gross_guard_schedule=gross_guard_schedule,
            max_margin_utilization=0.90,
            execution_hour=1,
            execution_minute=5,
            execution_price_snap="floor",
            contract_specs=contract_specs,
            min_rebalance_usdt=5.0,
            normalize_isolated_margin="daily",
            funding_missing_policy="error",
            fill_missing_policy="error",
            missing_mark_policy="error",
        )
        res_o = run_derivative_backtest(
            mk_o,
            targets_in_execution_window(targets, LIVE_OOS_2026_START),
            market_candles=fl_o,
            funding_rates=fn_o,
            funding_intervals_hours=funding_intervals,
            config=cfg_oos,
            start_time=LIVE_OOS_2026_START,
            end_time=eng_end,
        )
        rets_o = _daily_returns_from_backtest(
            res_o,
            start=LIVE_OOS_2026_START,
            end_date=end_ts,
            last_mark=last_mark,
        )
        daily_rets_by_cost[float(cbps)] = rets_o
        oos_sm = compute_return_slice_metrics(rets_o.loc[rets_o.index.year == 2026])
        oos_sm["terminal_equity_usdt"] = float(initial_capital) * float(oos_sm["multiple"])
        for name, times in (
            ("trades_count", res_o.trades["timestamp"]),
            ("liquidations", res_o.liquidations["trigger_timestamp"]),
        ):
            oos_sm[name] = float((pd.to_datetime(times, utc=True).dt.year == 2026).sum())
        # The historical wick sign check consumes this multiple. Rounding a
        # small gain or loss to 1.0000 would erase the direction of PnL.
        metrics["oos_500_2026"][key] = {
            k: round(v, 4) if k != "multiple" and isinstance(v, float) else v
            for k, v in oos_sm.items()
        }

    return metrics, daily_rets_by_cost


def _strategy_fingerprint(gross_guard_schedule: str, config: ResearchConfig | None = None) -> str:
    settings = {
        "candidate": asdict(L107_MINCORE_SPEC),
        "control": asdict(L106_SMOOTH_SPEC),
        "control_id": L106_LIVE_CONTROL_SPEC_ID,
        "costs_bps": SHADOW_COST_GRID_BPS,
        "gross_guard_schedule": gross_guard_schedule,
        "research": config.model_dump(mode="json", exclude={"paths", "end_date"}) if config else None,
    }
    encoded = json.dumps(settings, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _record_prospective_returns(
    returns: pd.DataFrame, *, directory: Path | None, now: pd.Timestamp,
    strategy_fingerprint: str | None = None,
    prospective_start: str = PROSPECTIVE_START_DEFAULT,
    gross_guard_schedule: Literal["execution_hour_only", "hourly"] = "execution_hour_only",
) -> pd.DataFrame:
    """Freeze yesterday and up to three missed days. Never replace first observations."""
    start = _as_utc(prospective_start).normalize()
    now = _as_utc(now)
    yesterday = now.normalize() - pd.Timedelta(days=1)
    # Intraday guards are a research sensitivity. They must not consume or
    # become first-observation evidence for the registered daily strategy.
    if gross_guard_schedule != "execution_hour_only" or directory is None or yesterday < start:
        return returns.iloc[:0].copy()
    returns = returns.copy()
    returns.index = _as_utc_index(returns.index)
    if not returns.index.is_unique or not returns.index.equals(returns.index.normalize()):
        raise ValueError("expected unique UTC daily L107 returns")
    if strategy_fingerprint is None:
        strategy_fingerprint = _strategy_fingerprint(gross_guard_schedule)
    if not strategy_fingerprint.strip():
        raise ValueError("empty strategy_fingerprint")
    directory.mkdir(parents=True, exist_ok=True)

    def read_record(path: Path, day: pd.Timestamp) -> dict[str, float]:
        entry = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(entry, dict) or not isinstance(entry.get("observed_at_utc"), str):
            raise ValueError(f"invalid prospective daily record {path.name}")
        if entry.get("strategy_fingerprint") != strategy_fingerprint:
            raise ValueError(f"incompatible strategy_fingerprint in {path.name}")
        observed_at = _as_utc(entry["observed_at_utc"])
        values = entry.get("returns")
        if (
            entry.get("spec_id") != L107_SHADOW_SPEC_ID
            or not 1 <= (observed_at.normalize() - day).days <= 4
            or entry.get("late_observed", False) is not bool((observed_at.normalize() - day).days > 1)
            or observed_at > now
            or not isinstance(values, dict)
            or set(values) != set(returns.columns)
            or any(type(v) not in (float, int) or not np.isfinite(v) or v < -1.0 for v in values.values())
        ):
            raise ValueError(f"invalid prospective daily record {path.name}")
        return values

    records: dict[pd.Timestamp, dict[str, float]] = {}
    for path in sorted(directory.glob("prospective_????-??-??.json")):
        day = _as_utc(path.stem.removeprefix("prospective_"))
        if not start <= day <= yesterday:
            continue
        records[day] = read_record(path, day)

    for day in pd.date_range(max(start, yesterday - pd.Timedelta(days=3)), yesterday):
        path = directory / f"prospective_{day.date()}.json"
        if day in records or day not in returns.index:
            continue
        row = returns.loc[day]
        if not np.isfinite(row).all() or (row < -1.0).any():
            raise ValueError(f"incomplete L107 prospective daily returns for {day.date()}")
        payload = {
            "spec_id": L107_SHADOW_SPEC_ID,
            "strategy_fingerprint": strategy_fingerprint,
            "observed_at_utc": now.isoformat(),
            "late_observed": bool(day < yesterday),
            "returns": row.to_dict(),
        }
        handle = NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False)
        temp_path = Path(handle.name)
        try:
            with handle:
                json.dump(payload, handle, sort_keys=True, allow_nan=False)
            try:
                os.link(temp_path, path)
            except FileExistsError:
                pass  # A concurrent first observation wins.
        finally:
            temp_path.unlink(missing_ok=True)
        records[day] = read_record(path, day)
    if not records:
        return returns.iloc[:0].copy()
    return pd.DataFrame.from_dict(records, orient="index", columns=returns.columns).sort_index().astype(float)


def _validate_output_dir_pytest_guard(
    output_dir: Path | None,
    *,
    project_root: Path,
) -> Path | None:
    """Keep shadow writes out of live tracks. Only the CLI supplies a default path."""
    in_pytest = "PYTEST_CURRENT_TEST" in os.environ
    if output_dir is None:
        return None

    resolved_out = Path(output_dir).expanduser().resolve()
    for root in {Path(project_root).expanduser().resolve(), Path(__file__).resolve().parents[3]}:
        workspace_reports = (root / "reports").resolve()
        if in_pytest and resolved_out.is_relative_to(workspace_reports):
            raise RuntimeError(
                f"Refusing to write shadow artifacts inside workspace reports/ ({resolved_out}) "
                "while PYTEST_CURRENT_TEST is active; pass a tmp_path output_dir or output_dir=None."
            )
        for parent, prefixes in (
            (workspace_reports, ("l106_live_g125", "ls45_live_g125", "ls45_live_g175")),
            ((root / "data").resolve(), ("l106_g125", "ls45_g125", "ls45_g175")),
        ):
            if resolved_out.is_relative_to(parent):
                parts = resolved_out.relative_to(parent).parts
                if parts and parts[0].lower().startswith(prefixes):
                    raise RuntimeError(f"Refusing to write shadow reports into a live track: {resolved_out}")
    return resolved_out


def run_l107_dual_ohlc_shadow(
    *,
    project_root: Path,
    config_path: Path,
    raw_dir: Path,
    warmup_raw_dir: Path,
    market_raw_dir: Path,
    warmup_market_raw_dir: Path,
    top50_readiness_path: Path,
    end_date: str | None = None,
    output_dir: Path | None = None,
    prospective_start: str = PROSPECTIVE_START_DEFAULT,
    min_prospective_days: int = MIN_PROSPECTIVE_DAYS_DEFAULT,
    gross_guard_schedule: Literal["execution_hour_only", "hourly"] = "execution_hour_only",
) -> L107ShadowRunResult:
    """Execute the strictly isolated ``L107-Shadow`` dual-OHLC monitor and persist reports."""
    if _as_utc(prospective_start) < _as_utc(PROSPECTIVE_START_DEFAULT) or (
        min_prospective_days < MIN_PROSPECTIVE_DAYS_DEFAULT
    ):
        raise ValueError("L107 requires at least 180 prospective days starting no earlier than 2027-01-01")
    now = pd.Timestamp.now(tz="UTC")
    root = Path(project_root).expanduser().resolve()
    live_profile = verify_live_track_frozen(root)
    resolved_out = _validate_output_dir_pytest_guard(output_dir, project_root=root)

    cfg = load_config(str(config_path)).model_copy(deep=True)
    cfg.start_date = "2021-01-01"
    cfg.universe.min_history_days = 90
    cfg.universe.min_daily_dollar_volume = 25_000_000.0
    processed_dir = cfg.resolve_path(cfg.paths.processed_dir)
    cmc_raw_dir = cfg.resolve_path(cfg.paths.raw_dir)

    panel_path = processed_dir / "panel_daily.csv"
    metadata_path = processed_dir / "metadata.csv"
    symbol_map_path = Path(raw_dir) / "symbol_map.csv"

    panel = pd.read_csv(panel_path)
    metadata = pd.read_csv(metadata_path).set_index("coin_id")
    symbol_map = pd.read_csv(symbol_map_path)
    contract_specs = _contract_specs_from_symbol_map(symbol_map, raw_dir=Path(raw_dir))

    marks_val = _validate_candles(
        _merge_candle_maps(
            load_mark_candles(Path(warmup_raw_dir), symbol_map),
            load_mark_candles(Path(raw_dir), symbol_map),
        )
    )
    fills_val = _merge_candle_maps(
        load_mark_candles(
            Path(warmup_market_raw_dir), symbol_map, candle_type="market", include_quote_volume=True
        ),
        load_mark_candles(
            Path(market_raw_dir), symbol_map, candle_type="market", include_quote_volume=True
        ),
    )
    last_mark = max(df.index.max() for df in marks_val.values())

    _, ready_history = load_ready_top20_history(
        Path(top50_readiness_path),
        expected_as_of=None,
        panel_path=panel_path,
        metadata_path=metadata_path,
        symbol_map_path=symbol_map_path,
        require_current_inputs=True,
    )

    panel_max_day = pd.to_datetime(panel["date"], utc=True).dt.tz_convert(None).dt.normalize().max()
    ready_max_day = pd.Timestamp(max(ready_history))
    mark_completed_day = (
        last_mark.tz_convert("UTC").tz_localize(None).normalize()
        if last_mark.hour == 23
        else (last_mark.tz_convert("UTC").tz_localize(None).normalize() - pd.Timedelta(days=1))
    )
    last_complete_day = now.tz_localize(None).normalize() - pd.Timedelta(days=1)
    auto_end = min(panel_max_day, ready_max_day, mark_completed_day, last_complete_day)
    eval_end_naive = _as_utc(end_date).tz_localize(None).normalize() if end_date else auto_end
    if eval_end_naive > auto_end:
        raise ValueError(f"end date exceeds completed panel, READY or mark coverage through {auto_end.date()}")
    eval_end_date: date = eval_end_naive.date()
    cfg.end_date = str(eval_end_date)

    ready_filtered = {d: v for d, v in ready_history.items() if d <= eval_end_date}
    cfg.universe.universe_size = max(
        60,
        max((m.original_rank for r in ready_filtered.values() for m in r.members), default=20),
    )

    panel_causal = panel.loc[
        pd.to_datetime(panel["date"], utc=True).dt.tz_convert(None).dt.normalize() <= eval_end_naive
    ].copy()
    market = prepare_market_data(panel_causal, metadata, cfg)
    index = market.price.index[
        (market.price.index >= pd.Timestamp("2021-01-01")) & (market.price.index <= eval_end_naive)
    ]
    # Bind READY membership across the warmup too, before slicing to decisions.
    history_index = _dispersion_dates(market.price, index, L107_MINCORE_SPEC)
    wide60_univ = build_rebalance_universe(market, list(history_index), cfg)
    top20_univ = bind_executable_top20_history(wide60_univ, ready_filtered)

    # Strictly truncate 1h candles to <= eval_end_naive 23:00 UTC for signal generation!
    sig_candle_cap = eval_end_naive.tz_localize("UTC") + pd.Timedelta(hours=23)
    marks_for_sig = {a: df.loc[df.index <= sig_candle_cap] for a, df in marks_val.items()}
    fills_for_sig = {a: df.loc[df.index <= sig_candle_cap] for a, df in fills_val.items()}
    available = set(marks_for_sig)

    aliases = {str(k).upper(): int(v) for k, v in cfg.universe.cmc_symbol_aliases.items()}
    cmc_ohlcv = build_cmc_daily_ohlcv(
        market,
        panel_causal,
        raw_dir=cmc_raw_dir,
        cache_path=audit_cache_path(),
        symbol_aliases=aliases,
        index=market.price.index,
    )
    bitget_1h_ohlcv = build_bitget_1h_perp_ohlcv(
        market,
        fills_for_sig,
        index=market.price.index,
        min_bars_per_day=20,
    )

    control_targets, _ = build_l106_control_targets(
        market,
        top20_univ,
        index,
        available=available,
        mark_candles=marks_for_sig,
    )
    cmc_targets, _, cmc_diag = build_l107_mincore_targets(
        market,
        top20_univ,
        index,
        cmc_ohlcv,
        spec=L107_MINCORE_SPEC,
        config=cfg,
        available=available,
        mark_candles=marks_for_sig,
    )
    bitget_1h_targets, _, bg_diag = build_l107_mincore_targets(
        market,
        top20_univ,
        index,
        bitget_1h_ohlcv,
        spec=L107_MINCORE_SPEC,
        config=cfg,
        available=available,
        mark_candles=marks_for_sig,
    )

    # Funding & candle slices for full + $500 2026-OOS backtest verification
    binance_funding_dir = cmc_raw_dir / "binance_funding"
    coins = set(panel_causal["coin_id"].astype(str).unique()) | set(symbol_map["coin_id"].astype(str))
    bf = load_binance_funding(binance_funding_dir, coins=coins)
    bg = load_bitget_funding(Path(raw_dir), symbol_map, coins=coins)
    bf.index = _as_utc_index(bf.index)
    bg.index = _as_utc_index(bg.index)
    bg_clean = bg[~bg.index.duplicated(keep="last")].sort_index()
    bg_clean = bg_clean.dropna(how="all").loc[:, bg_clean.notna().any(axis=0)]
    funding_spliced = pd.concat(
        [bf.loc[bf.index < LIVE_OOS_2026_START], bg_clean.loc[bg_clean.index >= LIVE_OOS_2026_START]]
    ).sort_index()
    funding_spliced = funding_spliced[~funding_spliced.index.duplicated(keep="last")]
    funding_spliced = funding_spliced.dropna(how="all").loc[:, funding_spliced.notna().any(axis=0)]

    funding_intervals: dict[str, float] = {}
    for rec in symbol_map.to_dict("records"):
        raw_fi = rec.get("fund_interval")
        if raw_fi is None:
            continue
        try:
            fi_val = float(raw_fi)
        except (TypeError, ValueError):
            continue
        if math.isfinite(fi_val) and fi_val > 0.0:
            funding_intervals[str(rec["coin_id"])] = fi_val

    cut_full = pd.Timestamp("2021-12-30 00:00:00+00:00")
    cut_oos = pd.Timestamp("2026-09-20 00:00:00+00:00")
    marks_full = {a: df.loc[df.index >= cut_full] for a, df in marks_val.items()}
    fills_full = {a: df.loc[df.index >= cut_full] for a, df in fills_val.items()}
    marks_oos = {a: df.loc[df.index >= cut_oos] for a, df in marks_val.items()}
    fills_oos = {a: df.loc[df.index >= cut_oos] for a, df in fills_val.items()}
    eval_end_utc = eval_end_naive.tz_localize("UTC")

    ctrl_metrics, ctrl_rets = _evaluate_arm_backtests(
        control_targets,
        marks_full=marks_full,
        fills_full=fills_full,
        marks_oos=marks_oos,
        fills_oos=fills_oos,
        funding_spliced=funding_spliced,
        funding_bitget=bg_clean,
        funding_intervals=funding_intervals,
        contract_specs=contract_specs,
        last_mark=last_mark,
        end_ts=eval_end_utc,
        gross_guard_schedule=gross_guard_schedule,
    )
    cmc_metrics, cmc_rets = _evaluate_arm_backtests(
        cmc_targets,
        marks_full=marks_full,
        fills_full=fills_full,
        marks_oos=marks_oos,
        fills_oos=fills_oos,
        funding_spliced=funding_spliced,
        funding_bitget=bg_clean,
        funding_intervals=funding_intervals,
        contract_specs=contract_specs,
        last_mark=last_mark,
        end_ts=eval_end_utc,
        gross_guard_schedule=gross_guard_schedule,
    )
    bg_metrics, bg_rets = _evaluate_arm_backtests(
        bitget_1h_targets,
        marks_full=marks_full,
        fills_full=fills_full,
        marks_oos=marks_oos,
        fills_oos=fills_oos,
        funding_spliced=funding_spliced,
        funding_bitget=bg_clean,
        funding_intervals=funding_intervals,
        contract_specs=contract_specs,
        last_mark=last_mark,
        end_ts=eval_end_utc,
        gross_guard_schedule=gross_guard_schedule,
    )

    # A flat result caused by missing benchmark evidence cannot count as
    # prospective performance. Omit it so the continuity gate stays closed.
    valid_btc = market.raw_price["bitcoin"].reindex(index)
    valid = np.isfinite(valid_btc) & valid_btc.gt(0)
    for diag in (cmc_diag, bg_diag):
        valid &= np.isfinite(diag.combined_multiplier["bitcoin"].reindex(index))
    invalid_days = _as_utc_index(index[~valid])
    observed = _record_prospective_returns(
        pd.DataFrame({
            f"{arm}_{cost:g}bp": series[cost]
            for arm, series in (("cmc", cmc_rets), ("bitget", bg_rets), ("control", ctrl_rets))
            for cost in SHADOW_COST_GRID_BPS
        }).drop(index=invalid_days, errors="ignore"),
        directory=resolved_out,
        strategy_fingerprint=_strategy_fingerprint(gross_guard_schedule, cfg),
        gross_guard_schedule=gross_guard_schedule,
        now=now,
        prospective_start=prospective_start,
    )
    observed = observed.loc[observed.index <= eval_end_utc]
    gate_result = evaluate_l107_promotion_gate(
        observed["cmc_3.5bp"], observed["bitget_3.5bp"], observed["control_3.5bp"],
        prospective_start=prospective_start,
        min_prospective_days=min_prospective_days,
        expected_end=eval_end_utc,
        stressed_cmc_returns=observed["cmc_20bp"],
        stressed_bitget_1h_returns=observed["bitget_20bp"],
        stressed_control_returns=observed["control_20bp"],
    )

    latest_sig_naive = pd.Timestamp(index[-1]).normalize()
    latest_table = build_latest_targets_comparison_table(
        signal_date=latest_sig_naive,
        control_targets=control_targets,
        cmc_targets=cmc_targets,
        bitget_1h_targets=bitget_1h_targets,
    )

    eval_hist_idx = index[index >= pd.Timestamp("2022-01-01")]
    wick_table = build_wick_divergence_days_table(
        eval_index=eval_hist_idx,
        columns=[str(c) for c in market.price.columns],
        control_targets=control_targets,
        cmc_targets=cmc_targets,
        bitget_1h_targets=bitget_1h_targets,
        cmc_diag=cmc_diag,
        bitget_1h_diag=bg_diag,
    )

    oos_cmc_3p5 = float(cmc_metrics["oos_500_2026"]["3.5bp"]["multiple"])
    oos_bg_3p5 = float(bg_metrics["oos_500_2026"]["3.5bp"]["multiple"])
    oos_cmc_20 = float(cmc_metrics["oos_500_2026"]["20bp"]["multiple"])
    oos_bg_20 = float(bg_metrics["oos_500_2026"]["20bp"]["multiple"])
    oos_2026_sign_flip = any(
        not math.isclose(cmc, 1.0, rel_tol=1e-12)
        and not math.isclose(bg, 1.0, rel_tol=1e-12)
        and (cmc < 1.0) != (bg < 1.0)
        for cmc, bg in ((oos_cmc_3p5, oos_bg_3p5), (oos_cmc_20, oos_bg_20))
    )

    ctrl_latest = resolve_target_book_as_of(control_targets, latest_sig_naive)
    cmc_latest = resolve_target_book_as_of(cmc_targets, latest_sig_naive)
    bg_latest = resolve_target_book_as_of(bitget_1h_targets, latest_sig_naive)

    summary: dict[str, Any] = {
        "schema_version": "1.0",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "shadow_spec_id": L107_SHADOW_SPEC_ID,
        "candidate_name": L107_CANDIDATE_NAME,
        "extra_dof": L107_MINCORE_SPEC.extra_dof,
        "live_freeze_guard": {
            "active_live_track_profile": live_profile,
            "frozen_live_control_spec_id": L106_LIVE_CONTROL_SPEC_ID,
            "live_mutation_allowed": False,
        },
        "window": {
            "gross_guard_schedule": gross_guard_schedule,
            "historical_start": "2022-01-01",
            "evaluated_signal_end": str(latest_sig_naive.date()),
            "latest_execution_hint_utc": (
                latest_sig_naive.tz_localize("UTC") + pd.Timedelta(days=1, hours=1, minutes=5)
            ).isoformat(),
            "last_mark_candle_utc": last_mark.isoformat(),
        },
        "latest_book_state": {
            "signal_date": str(latest_sig_naive.date()),
            "all_arms_100pct_cash": bool(
                ctrl_latest.empty and cmc_latest.empty and bg_latest.empty
            ),
            ARM_L106_SMOOTH_CONTROL: {
                "is_100pct_cash": bool(ctrl_latest.empty),
                "gross": round(float(ctrl_latest.abs().sum()), 6),
                "holdings": {str(k): round(float(v), 6) for k, v in ctrl_latest.items()},
            },
            ARM_CMC_DAILY_OHLCV: {
                "is_100pct_cash": bool(cmc_latest.empty),
                "gross": round(float(cmc_latest.abs().sum()), 6),
                "holdings": {str(k): round(float(v), 6) for k, v in cmc_latest.items()},
            },
            ARM_BITGET_1H_PERP_OHLC: {
                "is_100pct_cash": bool(bg_latest.empty),
                "gross": round(float(bg_latest.abs().sum()), 6),
                "holdings": {str(k): round(float(v), 6) for k, v in bg_latest.items()},
            },
        },
        "arms": {
            ARM_L106_SMOOTH_CONTROL: ctrl_metrics,
            ARM_CMC_DAILY_OHLCV: cmc_metrics,
            ARM_BITGET_1H_PERP_OHLC: bg_metrics,
        },
        "dual_ohlc_wick_forensics": {
            "total_divergence_days_2022_plus": int(len(wick_table)),
            "oos_2026_divergence_days": int(wick_table["in_2026_oos_window"].sum())
            if not wick_table.empty
            else 0,
            "historical_2026_oos_venue_wick_sign_flip_flagged": oos_2026_sign_flip,
            "historical_2026_oos_cmc_3p5bp_multiple": oos_cmc_3p5,
            "historical_2026_oos_bitget_1h_3p5bp_multiple": oos_bg_3p5,
            "historical_2026_oos_cmc_20bp_multiple": oos_cmc_20,
            "historical_2026_oos_bitget_1h_20bp_multiple": oos_bg_20,
        },
        "promotion_gate_2027": gate_result.to_dict(),
    }

    persisted: dict[str, str] = {}
    if resolved_out is not None:
        resolved_out.mkdir(parents=True, exist_ok=True)
        summary_path = resolved_out / "shadow_summary.json"
        latest_path = resolved_out / "latest_targets_comparison.csv"
        wick_path = resolved_out / "dual_ohlc_wick_divergence_days.csv"

        atomic_write_text(
            summary_path,
            json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        )
        atomic_write_text(latest_path, latest_table.to_csv(index=False))
        atomic_write_text(wick_path, wick_table.to_csv(index=False))
        persisted = {
            "shadow_summary_json": str(summary_path),
            "latest_targets_comparison_csv": str(latest_path),
            "dual_ohlc_wick_divergence_days_csv": str(wick_path),
        }

    return L107ShadowRunResult(
        summary=summary,
        latest_targets_comparison=latest_table,
        wick_divergence_days=wick_table,
        persisted_files=persisted,
    )
