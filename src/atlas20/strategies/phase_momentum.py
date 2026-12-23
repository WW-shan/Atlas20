"""Phase-invariant multi-horizon momentum leader rotation.

The strategy intentionally uses simple, transparent trailing-return signals
rather than one optimized factor score.  Each signal is run in several
calendar phases, and the sleeves are equal-weighted.  This removes the
single-start-date sensitivity that invalidated the earlier fixed-calendar
champion while keeping the portfolio inside the point-in-time Top20.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import math
from pathlib import Path

import numpy as np
import pandas as pd

from atlas20.config import ResearchConfig, load_config
from atlas20.signals.risk import MIN_REALIZED_VOLATILITY, btc_above_moving_average, realized_volatility
from atlas20.universe.builder import CARRY_LIMIT_DAYS, MarketDataBundle, build_rebalance_universe


@dataclass(frozen=True)
class MomentumSignalSpec:
    """A simple weighted trailing-return signal."""

    name: str
    window_weights: tuple[tuple[int, float], ...]

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("signal name must be non-empty")
        if not self.window_weights:
            raise ValueError("at least one return window is required")
        if any(window <= 0 for window, _ in self.window_weights):
            raise ValueError("return windows must be positive")
        if any(weight < 0.0 for _, weight in self.window_weights):
            raise ValueError("signal weights must be non-negative")
        if sum(weight for _, weight in self.window_weights) <= 0.0:
            raise ValueError("signal weights must sum to a positive value")


@dataclass(frozen=True)
class PhaseMomentumSpec:
    """Portfolio construction rules for one phase-invariant momentum ensemble."""

    rebalance_days: int = 3
    phase_offsets: tuple[int, ...] = (0, 1, 2)
    hold_rank: int = 2
    btc_ma_window: int = 100
    btc_confirm_days: int = 2
    target_volatility: float = 0.80
    vol_window: int = 60
    weight_tolerance: float = 0.05
    use_btc_gate: bool = True
    use_volatility_target: bool = True
    stop_loss_kind: str = "none"
    stop_loss_pct: float = 0.30
    use_asset_trend_filter: bool = False
    asset_ma_window: int = 100
    # Opt-in rules of the 2026-10 pre-registered hypotheses
    # (docs/research/literature_review_2026-09.md, section 4).  The defaults
    # reproduce the champion exactly.
    #
    # H2: equal-weight ensemble of BTC moving-average gates.  Each window keeps
    # the champion's confirmation and fail-closed-after-warm-up rule; the gate
    # exposure g(D) is the share of gates that are on and multiplies the sleeve
    # weight.  ``btc_ma_window`` is ignored when this is set.
    btc_ma_windows: tuple[int, ...] | None = None
    # H4: coins held per sleeve.  ``hold_rank`` is the hold band; each coin gets
    # 1/N of the sleeve's capital times its own volatility scaling.
    holdings_per_sleeve: int = 1
    # H3: extra risk-on condition, Top20 breadth(D) >= threshold, where breadth
    # is the share of the day's Top20 above its own ``breadth_ma_window``-day
    # moving average (see ``top20_breadth``).
    breadth_threshold: float | None = None
    breadth_ma_window: int = 50
    # H5: cross-sectional dispersion overlay.  When set, every sleeve's weight
    # is multiplied by min(1, rolling ``dispersion_target_percentile`` of the
    # Top20 trailing-return dispersion / the current dispersion).  The
    # mechanism (dispersion predicts momentum breakdowns) is Makgolo and Zhang
    # (2026, SSRN 6648082); the construction mirrors volatility targeting.
    dispersion_target_percentile: float | None = None
    dispersion_window: int = 21
    dispersion_lookback: int = 252

    def __post_init__(self) -> None:
        if self.rebalance_days < 1:
            raise ValueError("rebalance_days must be at least 1")
        if not self.phase_offsets:
            raise ValueError("at least one phase offset is required")
        if any(offset < 0 or offset >= self.rebalance_days for offset in self.phase_offsets):
            raise ValueError("phase offsets must be in [0, rebalance_days)")
        if self.hold_rank < 1:
            raise ValueError("hold_rank must be at least 1")
        if self.btc_ma_window < 2:
            raise ValueError("btc_ma_window must be at least 2")
        if self.btc_confirm_days < 1:
            raise ValueError("btc_confirm_days must be at least 1")
        if self.target_volatility <= 0.0:
            raise ValueError("target_volatility must be positive")
        if self.vol_window < 2:
            raise ValueError("vol_window must be at least 2")
        if self.weight_tolerance < 0.0:
            raise ValueError("weight_tolerance must be non-negative")
        if self.stop_loss_kind not in {"none", "fixed", "trailing"}:
            raise ValueError("stop_loss_kind must be 'none', 'fixed', or 'trailing'")
        if not 0.0 < self.stop_loss_pct < 1.0:
            raise ValueError("stop_loss_pct must be in (0, 1)")
        if self.asset_ma_window < 2:
            raise ValueError("asset_ma_window must be at least 2")
        if self.btc_ma_windows is not None:
            windows = tuple(self.btc_ma_windows)
            if not windows:
                raise ValueError("btc_ma_windows must list at least one window")
            if any(int(window) != window or window < 2 for window in windows):
                raise ValueError("btc_ma_windows must be integers of at least 2")
            if len(set(windows)) != len(windows):
                raise ValueError("btc_ma_windows must not repeat a window")
            if not self.use_btc_gate:
                raise ValueError("btc_ma_windows requires use_btc_gate")
        if self.holdings_per_sleeve < 1:
            raise ValueError("holdings_per_sleeve must be at least 1")
        if self.holdings_per_sleeve > 1:
            if self.hold_rank < self.holdings_per_sleeve:
                raise ValueError("hold_rank must be at least holdings_per_sleeve")
            if self.stop_loss_kind != "none" or self.use_asset_trend_filter:
                raise ValueError(
                    "multi-asset sleeves support neither stop-losses nor the asset trend filter"
                )
        if self.breadth_threshold is not None and not 0.0 < self.breadth_threshold <= 1.0:
            raise ValueError("breadth_threshold must be in (0, 1]")
        if self.breadth_ma_window < 2:
            raise ValueError("breadth_ma_window must be at least 2")
        if self.dispersion_target_percentile is not None and not (
            0.0 < self.dispersion_target_percentile <= 1.0
        ):
            raise ValueError("dispersion_target_percentile must be in (0, 1]")
        if self.dispersion_window < 2:
            raise ValueError("dispersion_window must be at least 2")
        if self.dispersion_lookback < 2:
            raise ValueError("dispersion_lookback must be at least 2")


CORE_PARAMETER_SPECS: tuple[PhaseMomentumSpec, ...] = (
    PhaseMomentumSpec(),
    PhaseMomentumSpec(rebalance_days=1, phase_offsets=(0,)),
    PhaseMomentumSpec(rebalance_days=2, phase_offsets=(0, 1)),
    PhaseMomentumSpec(rebalance_days=5, phase_offsets=(0, 1, 2, 3, 4)),
    PhaseMomentumSpec(hold_rank=1),
    PhaseMomentumSpec(hold_rank=3),
    PhaseMomentumSpec(target_volatility=0.60),
    PhaseMomentumSpec(target_volatility=0.70),
    PhaseMomentumSpec(target_volatility=0.90),
    PhaseMomentumSpec(target_volatility=1.00),
    PhaseMomentumSpec(btc_ma_window=50),
    PhaseMomentumSpec(btc_ma_window=150),
    PhaseMomentumSpec(btc_ma_window=200),
)


PRIMARY_SIGNAL_SPECS: tuple[MomentumSignalSpec, ...] = (
    MomentumSignalSpec(
        name="weighted_multi_horizon",
        window_weights=((7, 0.10), (14, 0.15), (21, 0.20), (28, 0.25), (42, 0.15), (60, 0.15)),
    ),
    MomentumSignalSpec(name="ret21", window_weights=((21, 1.0),)),
    MomentumSignalSpec(
        name="equal_7_14_28_60",
        window_weights=((7, 0.25), (14, 0.25), (28, 0.25), (60, 0.25)),
    ),
    MomentumSignalSpec(
        name="equal_14_21_28",
        window_weights=((14, 1.0 / 3.0), (21, 1.0 / 3.0), (28, 1.0 / 3.0)),
    ),
)


@dataclass(frozen=True)
class SleeveTargets:
    """Sparse target events for one signal/phase sleeve.

    A single-asset sleeve names its coin (or ``"__cash__"``) in ``assets`` and
    the coin's share of the sleeve's capital in ``weights``.  A multi-asset
    sleeve (``holdings_per_sleeve > 1``) marks its events with ``"__multi__"``
    (or ``"__cash__"``), puts its total exposure in ``weights`` and the coins
    in ``holdings``: one ``{coin: share of the sleeve's capital}`` mapping per
    event date.
    """

    signal_name: str
    phase_offset: int
    assets: pd.Series
    weights: pd.Series
    selection_history: pd.DataFrame
    holdings: pd.Series | None = None


@dataclass(frozen=True)
class PhaseMomentumBuildResult:
    """Aggregate target events and audit history for all sleeves."""

    targets: dict[pd.Timestamp, pd.Series]
    exposures: dict[pd.Timestamp, float]
    selection_history: pd.DataFrame
    sleeve_targets: tuple[SleeveTargets, ...]


def _trailing_return(
    price: pd.DataFrame,
    signal_date: pd.Timestamp,
    coin_ids: list[str],
    window: int,
) -> pd.Series:
    current = pd.to_numeric(price.loc[signal_date].reindex(coin_ids), errors="coerce")
    base = pd.to_numeric(price.shift(window).loc[signal_date].reindex(coin_ids), errors="coerce")
    return (current / base - 1.0).replace([np.inf, -np.inf], np.nan)


def build_signal_panel(
    market: MarketDataBundle,
    universe: pd.DataFrame,
    signal_spec: MomentumSignalSpec,
    *,
    include_btc: bool = True,
) -> pd.DataFrame:
    """Compute a signal for every point-in-time universe snapshot."""
    if universe.empty:
        return pd.DataFrame(dtype=float)

    u = universe[["rebalance_date", "coin_id"]].copy()
    u["rebalance_date"] = pd.to_datetime(u["rebalance_date"]).dt.normalize()
    u["coin_id"] = u["coin_id"].astype(str)
    if not include_btc:
        u = u[u["coin_id"] != "bitcoin"]
    if u.empty:
        return pd.DataFrame(dtype=float)

    u = u.sort_values("rebalance_date", kind="mergesort")
    u = u.drop_duplicates(["rebalance_date", "coin_id"], keep="first")

    all_dates = pd.DatetimeIndex(u["rebalance_date"].unique())
    seen_coins: list[str] = list(dict.fromkeys(u["coin_id"].tolist()))
    if not seen_coins:
        return pd.DataFrame(dtype=float)

    price_frame = market.price.reindex(columns=seen_coins)
    p_np = price_frame.apply(pd.to_numeric, errors="coerce").to_numpy(dtype=float)

    score_mat = np.zeros_like(p_np, dtype=float)
    valid_mat = np.ones_like(p_np, dtype=bool)
    with np.errstate(divide="ignore", invalid="ignore"):
        for window, weight in signal_spec.window_weights:
            w = int(window)
            tr = np.full_like(p_np, np.nan)
            if w < len(p_np):
                tr[w:] = p_np[w:] / p_np[:-w] - 1.0
            fin = np.isfinite(tr)
            score_mat += np.where(fin, tr, 0.0) * float(weight)
            # A new entrant must have every signal window available.  Using a
            # partial history would let a just-listed coin rank on a shorter
            # horizon alone and would violate the point-in-time completeness
            # requirement for newly admitted Top20 members.
            valid_mat &= fin

    score_mat = np.where(valid_mat, score_mat, np.nan)
    score_df = pd.DataFrame(score_mat, index=price_frame.index, columns=seen_coins).reindex(all_dates)

    date_map = {d: i for i, d in enumerate(all_dates)}
    coin_map = {c: j for j, c in enumerate(seen_coins)}
    in_univ = np.zeros((len(all_dates), len(seen_coins)), dtype=bool)
    di = np.fromiter((date_map[d] for d in u["rebalance_date"]), dtype=np.int64, count=len(u))
    cj = np.fromiter((coin_map[c] for c in u["coin_id"]), dtype=np.int64, count=len(u))
    in_univ[di, cj] = True

    masked = np.where(in_univ, score_df.to_numpy(dtype=float), np.nan)
    return pd.DataFrame(masked, index=all_dates, columns=seen_coins).sort_index()


def _volatility_exposure(vol: float, target: float) -> float:
    """An unmeasurable or flat window cannot justify a position."""
    if not math.isfinite(vol) or vol <= MIN_REALIZED_VOLATILITY:
        return 0.0
    return min(1.0, float(target) / vol)


def _desired_exposure(
    volatility: pd.DataFrame,
    signal_date: pd.Timestamp,
    asset: str | None,
    *,
    target_volatility: float,
) -> float:
    if asset is None:
        return 0.0
    if asset not in volatility.columns or signal_date not in volatility.index:
        return 0.0
    return _volatility_exposure(float(volatility.at[signal_date, asset]), target_volatility)


def top20_breadth(
    market: MarketDataBundle,
    universe: pd.DataFrame,
    index: pd.DatetimeIndex,
    *,
    ma_window: int = 50,
) -> pd.Series:
    """Share of each day's point-in-time Top20 above its own moving average.

    Copied verbatim from ``_breadth_signal`` in
    ``scripts/run_momentum_event_breadth_overlay.py`` (the RESEARCH.md
    section 0.8 study that H3 re-tests) so the strategy package does not import
    a research script; ``tests/test_phase_momentum_hypotheses.py`` checks that
    the two agree.  A coin without ``ma_window`` days of prices counts as not
    above its average.
    """
    if ma_window < 2:
        raise ValueError("ma_window must be at least 2")
    moving_average = market.price.rolling(ma_window, min_periods=ma_window).mean()
    above = (market.price > moving_average).reindex(index)
    cols = [str(c) for c in above.columns]
    col_pos = {c: j for j, c in enumerate(cols)}
    date_pos = {pd.Timestamp(d): i for i, d in enumerate(index)}
    above_np = above.to_numpy(dtype=float)

    out = np.full(len(index), np.nan, dtype=float)
    if not universe.empty:
        for date, snapshot in universe.groupby("rebalance_date"):
            di = date_pos.get(pd.Timestamp(date))
            if di is None or snapshot.empty:
                continue
            cjs = [col_pos[c] for c in snapshot["coin_id"].astype(str) if c in col_pos]
            if not cjs:
                continue
            vals = above_np[di, cjs]
            fin = vals[np.isfinite(vals)]
            if fin.size > 0:
                out[di] = float(np.mean(fin))
    return pd.Series(out, index=index, dtype=float).sort_index()


def dispersion_universe(
    market: MarketDataBundle,
    universe: pd.DataFrame,
    prior_dates: pd.DatetimeIndex,
    config: ResearchConfig | None,
) -> pd.DataFrame:
    """Restore truncated research history without replacing supplied READY snapshots."""
    if universe.empty:
        return universe
    missing = prior_dates.difference(universe["rebalance_date"])
    if missing.empty:
        return universe
    if config is None:
        config = load_config(Path(__file__).resolve().parents[3] / "config/base.yaml")
    try:
        history = build_rebalance_universe(market, list(missing), config)
    except ValueError as exc:
        # A panel may start too recently for any asset to meet the history floor.
        if str(exc) != "No rebalance universes could be built":
            raise
        return universe
    history = history.loc[history["universe_rank"] <= 20]
    return pd.concat([history, universe], ignore_index=True)


def top20_dispersion(
    market: MarketDataBundle,
    universe: pd.DataFrame,
    index: pd.DatetimeIndex,
    *,
    window: int = 21,
) -> pd.Series:
    """Cross-sectional std of the point-in-time Top20's trailing ``window``-day returns.

    The dispersion of crypto returns across coins predicts momentum
    breakdowns (Makgolo and Zhang, 2026, SSRN 6648082); this is the series the
    H5 overlay scales exposure by.  A day with fewer than five usable members
    has no dispersion reading.
    """
    if window < 2:
        raise ValueError("window must be at least 2")
    with np.errstate(divide="ignore", invalid="ignore"):
        trailing = (market.price / market.price.shift(window) - 1.0).replace(
            [np.inf, -np.inf], np.nan
        )
    trailing_aligned = trailing.reindex(index)
    cols = [str(c) for c in trailing_aligned.columns]
    col_pos = {c: j for j, c in enumerate(cols)}
    date_pos = {pd.Timestamp(d): i for i, d in enumerate(index)}
    tr_np = trailing_aligned.apply(pd.to_numeric, errors="coerce").to_numpy(dtype=float)

    out = np.full(len(index), np.nan, dtype=float)
    if not universe.empty:
        for date, snapshot in universe.groupby("rebalance_date"):
            di = date_pos.get(pd.Timestamp(date))
            if di is None or snapshot.empty:
                continue
            cjs = [col_pos[c] for c in snapshot["coin_id"].astype(str) if c in col_pos]
            if not cjs:
                continue
            vals = tr_np[di, cjs]
            fin = vals[np.isfinite(vals)]
            if fin.size >= 5:
                out[di] = float(np.std(fin, ddof=1))
    return pd.Series(out, index=index, dtype=float).sort_index()


def dispersion_exposure(
    dispersion: pd.Series,
    *,
    percentile: float = 0.75,
    lookback: int = 252,
    min_periods: int | None = None,
) -> pd.Series:
    """Exposure multiplier ``min(1, rolling Pxx(dispersion) / dispersion(D))``.

    Analogous to volatility targeting: scale the book down when dispersion is
    above its recent ``percentile`` and leave it at 1 otherwise (gross exposure
    is capped at 1, so the overlay can only de-risk).  A missing or non-positive
    reading leaves the multiplier at 1 (no overlay) rather than forcing cash.
    """
    if not 0.0 < percentile <= 1.0:
        raise ValueError("percentile must be in (0, 1]")
    if lookback < 2:
        raise ValueError("lookback must be at least 2")
    if min_periods is None:
        min_periods = max(2, lookback // 2)
    series = pd.to_numeric(dispersion, errors="coerce").replace([np.inf, -np.inf], np.nan)
    target = series.rolling(lookback, min_periods=min_periods).quantile(percentile)
    with np.errstate(divide="ignore", invalid="ignore"):
        multiplier = target / series.where(series > 0.0)
    return multiplier.clip(upper=1.0).fillna(1.0)


def exposure_multiplier(
    level: pd.Series,
    *,
    percentile: float = 0.80,
    lookback: int = 252,
    floor: float = 0.0,
    lag: int = 1,
) -> pd.Series:
    """De-risking overlay from an external crowding/positioning state.

    ``min(1, rolling Pxx(level) / level)`` scales the book down when ``level``
    is above its own recent ``percentile`` and leaves it at 1 otherwise.  It
    mirrors ``dispersion_exposure`` (the H5 construction) so the same
    mechanism - a point-in-time risk state above its recent quantile - can be
    applied to a derivatives-positioning series such as the point-in-time
    Top20 cross-sectional mean perpetual funding rate.  The series is lagged by
    ``lag`` days because the overlay can only act on information known at the
    signal close; a missing, zero or negative reading leaves the multiplier at
    1 (no overlay) rather than forcing cash.  ``floor`` optionally bounds the
    de-risking from below (0 = no floor).
    """
    if not 0.0 < percentile <= 1.0:
        raise ValueError("percentile must be in (0, 1]")
    if lookback < 2:
        raise ValueError("lookback must be at least 2")
    if not 0.0 <= floor < 1.0:
        raise ValueError("floor must be in [0, 1)")
    if lag < 0:
        raise ValueError("lag must be non-negative")
    series = pd.to_numeric(level, errors="coerce").replace([np.inf, -np.inf], np.nan)
    target = series.rolling(lookback, min_periods=max(2, lookback // 2)).quantile(percentile)
    with np.errstate(divide="ignore", invalid="ignore"):
        multiplier = target / series.where(series > 0.0)
    multiplier = multiplier.clip(lower=floor, upper=1.0)
    return multiplier.shift(lag).fillna(1.0)


def _risk_gate(
    market: MarketDataBundle,
    index: pd.DatetimeIndex,
    spec: PhaseMomentumSpec,
    breadth: pd.Series | None,
) -> tuple[pd.Series, pd.Series | None]:
    """Risk-on state per date and, for a gate ensemble (H2), the exposure g(D)."""
    gate_exposure: pd.Series | None = None
    if spec.use_btc_gate and spec.btc_ma_windows is not None:
        confirmed = [
            btc_above_moving_average(
                market.price,
                ma_window=int(window),
                confirm_days=spec.btc_confirm_days,
            )
            .reindex(index)
            .fillna(False)
            .astype(bool)
            for window in spec.btc_ma_windows
        ]
        on_count = sum((state.astype(float) for state in confirmed), pd.Series(0.0, index=index))
        gate_exposure = on_count / float(len(confirmed))
        gate = gate_exposure > 0.0
    elif spec.use_btc_gate:
        gate = btc_above_moving_average(
            market.price,
            ma_window=spec.btc_ma_window,
            confirm_days=spec.btc_confirm_days,
        ).reindex(index).fillna(False)
    else:
        gate = pd.Series(True, index=index, dtype=bool)
    if spec.breadth_threshold is not None:
        if breadth is None:
            raise ValueError("breadth_threshold needs the Top20 breadth series (see top20_breadth)")
        # A day without a breadth reading fails the condition (NaN >= x is False).
        condition = pd.to_numeric(breadth, errors="coerce").reindex(index) >= float(spec.breadth_threshold)
        gate = gate.astype(bool) & condition
        if gate_exposure is not None:
            gate_exposure = gate_exposure.where(condition, 0.0)
    return gate, gate_exposure


def _preextract_panel_rankings(
    signal_panel: pd.DataFrame,
    index: pd.DatetimeIndex,
) -> tuple[list[list[str]], list[dict[str, float]]]:
    """Pre-rank finite score columns per date in pure NumPy once per panel."""
    if signal_panel.empty or index.empty:
        return [[] for _ in range(len(index))], [{} for _ in range(len(index))]
    aligned = signal_panel.reindex(index)
    mat = aligned.apply(pd.to_numeric, errors="coerce").to_numpy(dtype=np.float64)
    cols = [str(c) for c in aligned.columns]
    ranked_list: list[list[str]] = []
    score_maps: list[dict[str, float]] = []
    for i in range(len(index)):
        row = mat[i]
        fin = np.flatnonzero(np.isfinite(row))
        if fin.size == 0:
            ranked_list.append([])
            score_maps.append({})
        else:
            order = np.argsort(-row[fin], kind="mergesort")
            rk = [cols[int(fin[k])] for k in order]
            smap = {cols[int(j)]: float(row[int(j)]) for j in fin}
            ranked_list.append(rk)
            score_maps.append(smap)
    return ranked_list, score_maps


def _build_multi_asset_sleeve_targets(
    signal_panel: pd.DataFrame,
    index: pd.DatetimeIndex,
    spec: PhaseMomentumSpec,
    *,
    signal_name: str,
    phase_offset: int,
    gate: pd.Series,
    gate_exposure: pd.Series | None,
    breadth: pd.Series | None,
    volatility: pd.DataFrame | None,
    dispersion_multiplier: pd.Series | None = None,
    exposure_multiplier: pd.Series | None = None,
    _precomputed_rankings: tuple[list[list[str]], list[dict[str, float]]] | None = None,
) -> SleeveTargets:
    """H4: hold the top ``holdings_per_sleeve`` coins of one signal and phase."""
    count = spec.holdings_per_sleeve
    start = pd.Timestamp(index[0]).normalize()
    days_mod = (((index - start).days.to_numpy() % spec.rebalance_days) == phase_offset)
    ranked_by_i, scores_by_i = (
        _precomputed_rankings
        if _precomputed_rankings is not None
        else _preextract_panel_rankings(signal_panel, index)
    )

    gate_arr = gate.reindex(index, fill_value=False).to_numpy(dtype=bool)
    gate_exp_arr = (
        gate_exposure.reindex(index, fill_value=0.0).to_numpy(dtype=np.float64)
        if gate_exposure is not None
        else None
    )
    breadth_arr = (
        pd.to_numeric(breadth, errors="coerce").reindex(index).to_numpy(dtype=np.float64)
        if breadth is not None and spec.breadth_threshold is not None
        else None
    )
    disp_arr = (
        dispersion_multiplier.reindex(index, fill_value=1.0).to_numpy(dtype=np.float64)
        if dispersion_multiplier is not None
        else None
    )
    exp_arr = (
        exposure_multiplier.reindex(index, fill_value=1.0).to_numpy(dtype=np.float64)
        if exposure_multiplier is not None
        else None
    )
    if spec.use_volatility_target and volatility is not None:
        vol_aligned = volatility.reindex(index)
        vol_np: np.ndarray | None = vol_aligned.to_numpy(dtype=np.float64)
        vol_col_pos = {str(c): j for j, c in enumerate(vol_aligned.columns)}
    else:
        vol_np = None
        vol_col_pos = {}

    n_dates = len(index)
    assets_list: list[object] = [pd.NA] * n_dates
    weights_arr = np.full(n_dates, np.nan, dtype=np.float64)
    event_holdings: dict[pd.Timestamp, dict[str, float]] = {}

    hist_selected_asset: list[str] = []
    hist_risk_on: list[bool] = []
    hist_target_weight: list[float] = []
    hist_event: list[bool] = []
    hist_selected_ranks: list[str] = []

    held: list[str] = []
    previous: dict[str, float] = {}

    for i in range(n_dates):
        signal_date = pd.Timestamp(index[i])
        ranked = ranked_by_i[i]
        smap = scores_by_i[i]
        risk_on = bool(gate_arr[i])
        scheduled = bool(days_mod[i])
        if not ranked or not risk_on:
            held = []
            active_ranked: list[str] = []
        else:
            active_ranked = ranked
            # Strict point-in-time membership: sold the day it leaves the Top20.
            held = [asset for asset in held if asset in smap]
            if scheduled:
                band = set(ranked[: spec.hold_rank])
                held = [asset for asset in held if asset in band]
            for asset in ranked:
                if len(held) >= count:
                    break
                if asset not in held:
                    held.append(asset)

        scale = 1.0 if gate_exp_arr is None else float(gate_exp_arr[i])
        if disp_arr is not None:
            factor = float(disp_arr[i])
            scale *= factor if math.isfinite(factor) else 1.0
        if exp_arr is not None:
            factor = float(exp_arr[i])
            scale *= factor if math.isfinite(factor) else 1.0

        desired: dict[str, float] = {}
        for asset in held:
            if not spec.use_volatility_target:
                exposure = 1.0
            elif vol_np is None or asset not in vol_col_pos:
                exposure = 0.0
            else:
                dv = float(vol_np[i, vol_col_pos[asset]])
                exposure = _volatility_exposure(dv, spec.target_volatility)
            desired[asset] = exposure * scale / count

        total_w = float(sum(desired.values()))
        event = set(desired) != set(previous) or any(
            (desired[asset] == 0.0 and previous[asset] > 0.0)
            or abs(desired[asset] - previous[asset]) > spec.weight_tolerance
            for asset in desired
        )
        if event:
            assets_list[i] = "__multi__" if desired else "__cash__"
            weights_arr[i] = total_w
            event_holdings[signal_date] = dict(desired)
            previous = dict(desired)

        rank_pos = {a: r_idx + 1 for r_idx, a in enumerate(active_ranked)} if active_ranked else {}
        hist_selected_asset.append("|".join(held))
        hist_risk_on.append(risk_on)
        hist_target_weight.append(total_w)
        hist_event.append(event)
        hist_selected_ranks.append("|".join(str(rank_pos[a]) for a in held if a in rank_pos))

    hist_cols: dict[str, object] = {
        "signal_date": [pd.Timestamp(d) for d in index],
        "signal_name": [signal_name] * n_dates,
        "phase_offset": [phase_offset] * n_dates,
        "selected_asset": hist_selected_asset,
        "selected_rank": [None] * n_dates,
        "selected_score": [None] * n_dates,
        "risk_on": hist_risk_on,
        "target_weight": hist_target_weight,
        "event": hist_event,
        "selected_ranks": hist_selected_ranks,
    }
    if gate_exp_arr is not None:
        hist_cols["gate_exposure"] = gate_exp_arr.tolist()
    if breadth_arr is not None:
        hist_cols["breadth"] = breadth_arr.tolist()
    if disp_arr is not None:
        hist_cols["dispersion_multiplier"] = disp_arr.tolist()
    if exp_arr is not None:
        hist_cols["exposure_multiplier"] = exp_arr.tolist()

    holdings = pd.Series(
        list(event_holdings.values()),
        index=pd.DatetimeIndex(list(event_holdings.keys())),
        dtype="object",
    )
    return SleeveTargets(
        signal_name=signal_name,
        phase_offset=phase_offset,
        assets=pd.Series(assets_list, index=index, dtype="object"),
        weights=pd.Series(weights_arr, index=index, dtype=float),
        selection_history=pd.DataFrame(hist_cols),
        holdings=holdings,
    )


def build_sleeve_targets(
    market: MarketDataBundle,
    signal_panel: pd.DataFrame,
    index: pd.DatetimeIndex,
    spec: PhaseMomentumSpec,
    *,
    signal_name: str,
    phase_offset: int,
    breadth: pd.Series | None = None,
    dispersion_multiplier: pd.Series | None = None,
    exposure_multiplier: pd.Series | None = None,
    _precomputed_volatility: pd.DataFrame | None = None,
    _precomputed_rankings: tuple[list[list[str]], list[dict[str, float]]] | None = None,
    _precomputed_gate: tuple[pd.Series, pd.Series | None] | None = None,
    _precomputed_trend: pd.DataFrame | None = None,
) -> SleeveTargets:
    """Build sparse target events for one signal and one phase offset."""
    if phase_offset not in spec.phase_offsets:
        raise ValueError("phase_offset must be present in spec.phase_offsets")
    if spec.breadth_threshold is not None and breadth is None:
        raise ValueError("breadth_threshold needs the Top20 breadth series (see top20_breadth)")
    if index.empty:
        empty = pd.Series(dtype=float)
        return SleeveTargets(signal_name, phase_offset, empty, empty, pd.DataFrame())

    start = pd.Timestamp(index[0]).normalize()
    gate, gate_exposure = (
        _precomputed_gate
        if _precomputed_gate is not None
        else _risk_gate(market, index, spec, breadth)
    )
    volatility = (
        _precomputed_volatility
        if _precomputed_volatility is not None
        else (
            realized_volatility(market.price, window=spec.vol_window).reindex(index)
            if spec.use_volatility_target
            else None
        )
    )
    if spec.holdings_per_sleeve > 1:
        return _build_multi_asset_sleeve_targets(
            signal_panel,
            index,
            spec,
            signal_name=signal_name,
            phase_offset=phase_offset,
            gate=gate,
            gate_exposure=gate_exposure,
            breadth=breadth,
            volatility=volatility,
            dispersion_multiplier=dispersion_multiplier,
            exposure_multiplier=exposure_multiplier,
            _precomputed_rankings=_precomputed_rankings,
        )

    if spec.use_asset_trend_filter:
        if _precomputed_trend is not None:
            asset_trend = _precomputed_trend
        else:
            asset_ma = market.price.rolling(
                spec.asset_ma_window,
                min_periods=spec.asset_ma_window,
            ).mean()
            asset_trend = (market.price > asset_ma).reindex(index, fill_value=False).astype(bool)
        trend_np: np.ndarray | None = asset_trend.to_numpy(dtype=bool)
        trend_col_pos = {str(c): j for j, c in enumerate(asset_trend.columns)}
    else:
        trend_np = None
        trend_col_pos = {}

    ranked_by_i, scores_by_i = (
        _precomputed_rankings
        if _precomputed_rankings is not None
        else _preextract_panel_rankings(signal_panel, index)
    )
    days_mod = (((index - start).days.to_numpy() % spec.rebalance_days) == phase_offset)
    gate_arr = gate.reindex(index, fill_value=False).to_numpy(dtype=bool)
    gate_exp_arr = (
        gate_exposure.reindex(index, fill_value=0.0).to_numpy(dtype=np.float64)
        if gate_exposure is not None
        else None
    )
    breadth_arr = (
        pd.to_numeric(breadth, errors="coerce").reindex(index).to_numpy(dtype=np.float64)
        if breadth is not None and spec.breadth_threshold is not None
        else None
    )
    disp_arr = (
        dispersion_multiplier.reindex(index, fill_value=1.0).to_numpy(dtype=np.float64)
        if dispersion_multiplier is not None
        else None
    )
    exp_arr = (
        exposure_multiplier.reindex(index, fill_value=1.0).to_numpy(dtype=np.float64)
        if exposure_multiplier is not None
        else None
    )

    if spec.use_volatility_target and volatility is not None:
        vol_aligned = volatility.reindex(index)
        vol_np: np.ndarray | None = vol_aligned.to_numpy(dtype=np.float64)
        vol_col_pos = {str(c): j for j, c in enumerate(vol_aligned.columns)}
    else:
        vol_np = None
        vol_col_pos = {}

    price_aligned = market.price.reindex(index)
    price_np = price_aligned.to_numpy(dtype=np.float64)
    price_col_pos = {str(c): j for j, c in enumerate(price_aligned.columns)}

    n_dates = len(index)
    assets_list: list[object] = [pd.NA] * n_dates
    weights_arr = np.full(n_dates, np.nan, dtype=np.float64)

    hist_selected_asset: list[str] = []
    hist_selected_rank: list[int | None] = []
    hist_selected_score: list[float | None] = []
    hist_risk_on: list[bool] = []
    hist_target_weight: list[float] = []
    hist_event: list[bool] = []

    selected: str | None = None
    previous_asset: str | None = None
    previous_weight = 0.0
    stop_active = False
    tracked_asset: str | None = None
    entry_price: float | None = None
    high_watermark: float | None = None

    def _price(i: int, asset: str) -> float | None:
        pj = price_col_pos.get(asset)
        if pj is None:
            return None
        value = float(price_np[i, pj])
        return value if math.isfinite(value) and value > 0.0 else None

    def _trend_ok(i: int, asset: str) -> bool:
        if trend_np is None:
            return True
        tj = trend_col_pos.get(asset)
        return bool(tj is not None and trend_np[i, tj])

    for i in range(n_dates):
        stopped_today = False
        base_ranked = ranked_by_i[i]
        smap = scores_by_i[i]
        risk_on = bool(gate_arr[i])
        ranked: list[str] = []
        selected_rank: int | None = None
        selected_score: float | None = None

        scheduled = bool(days_mod[i])
        if not base_ranked or not risk_on:
            selected = None
            stop_active = False
            tracked_asset = None
            entry_price = None
            high_watermark = None
        else:
            ranked = (
                [asset for asset in base_ranked if _trend_ok(i, asset)]
                if trend_np is not None
                else base_ranked
            )

            if selected is not None and spec.stop_loss_kind != "none":
                current_price = _price(i, selected)
                if current_price is not None:
                    if tracked_asset != selected:
                        tracked_asset = selected
                        entry_price = current_price
                        high_watermark = current_price
                    else:
                        if high_watermark is None or current_price > high_watermark:
                            high_watermark = current_price
                    reference = entry_price if spec.stop_loss_kind == "fixed" else high_watermark
                    if reference is not None and current_price <= reference * (1.0 - spec.stop_loss_pct):
                        selected = None
                        stop_active = True
                        stopped_today = True
                        tracked_asset = None
                        entry_price = None
                        high_watermark = None

            if selected is not None and (
                selected not in smap
                or (trend_np is not None and not _trend_ok(i, selected))
            ):
                selected = None
                tracked_asset = None
                entry_price = None
                high_watermark = None

            if not ranked:
                selected = None

            if selected is None:
                if not ranked:
                    pass
                elif stop_active:
                    if scheduled and not stopped_today:
                        stop_active = False
                        selected = str(ranked[0])
                else:
                    selected = str(ranked[0])
            elif scheduled and selected not in ranked[: spec.hold_rank]:
                selected = str(ranked[0])
                tracked_asset = None
                entry_price = None
                high_watermark = None

            if selected is not None and tracked_asset != selected:
                tracked_asset = selected
                entry_price = _price(i, selected)
                high_watermark = entry_price

        if selected is None:
            desired_weight = 0.0
        elif not spec.use_volatility_target:
            desired_weight = 1.0
        elif vol_np is None or selected not in vol_col_pos:
            desired_weight = 0.0
        else:
            dv = float(vol_np[i, vol_col_pos[selected]])
            desired_weight = _volatility_exposure(dv, spec.target_volatility)

        if gate_exp_arr is not None:
            desired_weight *= float(gate_exp_arr[i])
        if disp_arr is not None:
            factor = float(disp_arr[i])
            desired_weight *= factor if math.isfinite(factor) else 1.0
        if exp_arr is not None:
            factor = float(exp_arr[i])
            desired_weight *= factor if math.isfinite(factor) else 1.0

        event = (
            selected != previous_asset
            or (desired_weight == 0.0 and previous_weight > 0.0)
            or abs(desired_weight - previous_weight) > spec.weight_tolerance
        )
        if event:
            assets_list[i] = selected if selected is not None else "__cash__"
            weights_arr[i] = desired_weight
            previous_asset = selected
            previous_weight = desired_weight

        if selected is not None and selected in ranked:
            selected_rank = ranked.index(selected) + 1
            selected_score = smap[selected]

        hist_selected_asset.append(selected or "")
        hist_selected_rank.append(selected_rank)
        hist_selected_score.append(selected_score)
        hist_risk_on.append(risk_on)
        hist_target_weight.append(desired_weight)
        hist_event.append(event)

    hist_cols: dict[str, object] = {
        "signal_date": [pd.Timestamp(d) for d in index],
        "signal_name": [signal_name] * n_dates,
        "phase_offset": [phase_offset] * n_dates,
        "selected_asset": hist_selected_asset,
        "selected_rank": hist_selected_rank,
        "selected_score": hist_selected_score,
        "risk_on": hist_risk_on,
        "target_weight": hist_target_weight,
        "event": hist_event,
    }
    if gate_exp_arr is not None:
        hist_cols["gate_exposure"] = gate_exp_arr.tolist()
    if breadth_arr is not None:
        hist_cols["breadth"] = breadth_arr.tolist()
    if disp_arr is not None:
        hist_cols["dispersion_multiplier"] = disp_arr.tolist()
    if exp_arr is not None:
        hist_cols["exposure_multiplier"] = exp_arr.tolist()

    return SleeveTargets(
        signal_name=signal_name,
        phase_offset=phase_offset,
        assets=pd.Series(assets_list, index=index, dtype="object"),
        weights=pd.Series(weights_arr, index=index, dtype=float),
        selection_history=pd.DataFrame(hist_cols),
    )


def aggregate_sleeve_targets(
    sleeve_targets: tuple[SleeveTargets, ...],
    columns: pd.Index,
    sleeve_weights: tuple[float, ...] | None = None,
) -> tuple[dict[pd.Timestamp, pd.Series], dict[pd.Timestamp, float], pd.DataFrame]:
    """Combine sleeve targets into sparse portfolio target events.

    Sleeves are equal-weighted unless ``sleeve_weights`` gives one weight per
    sleeve (summing to at most 1.0, so gross exposure stays <= 1.0).
    """
    if not sleeve_targets:
        return {}, {}, pd.DataFrame()
    if sleeve_weights is None:
        sleeve_weights = tuple(1.0 / len(sleeve_targets) for _ in sleeve_targets)
    if len(sleeve_weights) != len(sleeve_targets):
        raise ValueError("sleeve_weights must have one weight per sleeve")
    if any(weight < 0.0 for weight in sleeve_weights) or sum(sleeve_weights) > 1.0 + 1e-12:
        raise ValueError("sleeve_weights must be non-negative and sum to at most 1.0")

    event_dates = sorted(
        {
            pd.Timestamp(date)
            for sleeve in sleeve_targets
            for date in sleeve.assets.dropna().index
        }
    )
    if not event_dates:
        return {}, {}, pd.concat([sleeve.selection_history for sleeve in sleeve_targets], ignore_index=True)

    targets: dict[pd.Timestamp, pd.Series] = {}
    exposures: dict[pd.Timestamp, float] = {}
    for signal_date in event_dates:
        total = pd.Series(0.0, index=columns, dtype=float)
        for sleeve, sleeve_weight in zip(sleeve_targets, sleeve_weights):
            history = sleeve.assets.loc[:signal_date].dropna()
            if history.empty:
                continue
            last_date = history.index[-1]
            if sleeve.holdings is not None:
                # Multi-asset sleeve: every coin of its latest event.
                for asset, weight in dict(sleeve.holdings.loc[last_date]).items():
                    if asset in total.index and float(weight) > 0.0:
                        total.loc[asset] += float(weight) * float(sleeve_weight)
                continue
            asset = str(history.iloc[-1])
            if asset in {"", "__cash__"}:
                continue
            weight = float(sleeve.weights.loc[last_date])
            if asset not in total.index or weight <= 0.0:
                continue
            total.loc[asset] += weight * float(sleeve_weight)
        positive = total[total > 0.0]
        targets[pd.Timestamp(signal_date)] = positive
        exposures[pd.Timestamp(signal_date)] = float(positive.sum())

    selection_history = pd.concat(
        [sleeve.selection_history for sleeve in sleeve_targets],
        ignore_index=True,
    )
    return targets, exposures, selection_history


def build_phase_momentum_targets(
    market: MarketDataBundle,
    universe: pd.DataFrame,
    index: pd.DatetimeIndex,
    *,
    signal_specs: tuple[MomentumSignalSpec, ...] = PRIMARY_SIGNAL_SPECS,
    spec: PhaseMomentumSpec | None = None,
    include_btc: bool = True,
    exposure_multiplier: pd.Series | None = None,
) -> PhaseMomentumBuildResult:
    """Build all signal/phase sleeves and aggregate them into one portfolio.

    ``exposure_multiplier`` is an optional point-in-time book-level de-risking
    factor (already lagged to the signal close) applied to every sleeve on top
    of the spec's own overlays; ``None`` reproduces the spec exactly.
    """
    spec = spec or PhaseMomentumSpec()
    breadth = (
        top20_breadth(market, universe, index, ma_window=spec.breadth_ma_window)
        if spec.breadth_threshold is not None
        else None
    )
    dispersion_multiplier = (
        dispersion_exposure(
            top20_dispersion(market, universe, index, window=spec.dispersion_window),
            percentile=spec.dispersion_target_percentile,
            lookback=spec.dispersion_lookback,
        )
        if spec.dispersion_target_percentile is not None
        else None
    )
    gate_pair = _risk_gate(market, index, spec, breadth)
    volatility = (
        realized_volatility(market.price, window=spec.vol_window).reindex(index)
        if spec.use_volatility_target
        else None
    )
    asset_trend = (
        (
            market.price
            > market.price.rolling(spec.asset_ma_window, min_periods=spec.asset_ma_window).mean()
        )
        .reindex(index, fill_value=False)
        .astype(bool)
        if spec.use_asset_trend_filter
        else None
    )
    sleeve_targets: list[SleeveTargets] = []
    for signal_spec in signal_specs:
        panel = build_signal_panel(market, universe, signal_spec, include_btc=include_btc)
        pre_rankings = _preextract_panel_rankings(panel, index)
        for offset in spec.phase_offsets:
            sleeve_targets.append(
                build_sleeve_targets(
                    market,
                    panel,
                    index,
                    spec,
                    signal_name=signal_spec.name,
                    phase_offset=offset,
                    breadth=breadth,
                    dispersion_multiplier=dispersion_multiplier,
                    exposure_multiplier=exposure_multiplier,
                    _precomputed_volatility=volatility,
                    _precomputed_rankings=pre_rankings,
                    _precomputed_gate=gate_pair,
                    _precomputed_trend=asset_trend,
                )
            )

    columns = market.returns.columns
    targets, exposures, history = aggregate_sleeve_targets(tuple(sleeve_targets), columns)
    return PhaseMomentumBuildResult(
        targets=targets,
        exposures=exposures,
        selection_history=history,
        sleeve_targets=tuple(sleeve_targets),
    )


def parameter_ensemble_sleeve_weights(
    parameter_specs: tuple[PhaseMomentumSpec, ...],
    *,
    signal_count: int,
) -> tuple[float, ...]:
    """Per-sleeve weights that give every parameter set the same share.

    Sleeves are built spec by spec, signal by signal, phase by phase.  A spec
    with five phase offsets must not carry five times the weight of a spec
    with one, so each sleeve gets 1 / (specs x signals x that spec's phases).
    """
    if not parameter_specs or signal_count < 1:
        raise ValueError("at least one parameter specification and one signal are required")
    weights: list[float] = []
    for spec in parameter_specs:
        per_sleeve = 1.0 / (len(parameter_specs) * signal_count * len(spec.phase_offsets))
        weights.extend([per_sleeve] * (signal_count * len(spec.phase_offsets)))
    return tuple(weights)


def build_parameter_ensemble_targets(
    market: MarketDataBundle,
    universe: pd.DataFrame,
    index: pd.DatetimeIndex,
    *,
    parameter_specs: tuple[PhaseMomentumSpec, ...] = CORE_PARAMETER_SPECS,
    signal_specs: tuple[MomentumSignalSpec, ...] = PRIMARY_SIGNAL_SPECS,
    include_btc: bool = True,
    exposure_multiplier: pd.Series | None = None,
) -> PhaseMomentumBuildResult:
    """Equal-weight a fixed parameter grid, each set run as its own ensemble.

    The grid is defined before looking at the walk-forward results.  Every
    parameter set gets the same share of the book however many phase sleeves
    it has.  Combining all sleeves at the target level is implementable as one
    portfolio and avoids selecting the single best full-sample parameter set.
    The same construction blends pre-registered books (H3: the champion and
    the champion with the breadth condition, 50/50): the production engine
    then rebalances toward the mix at every target event and charges it.
    """
    if not parameter_specs:
        raise ValueError("at least one parameter specification is required")
    signal_panels = {
        signal_spec.name: build_signal_panel(
            market,
            universe,
            signal_spec,
            include_btc=include_btc,
        )
        for signal_spec in signal_specs
    }
    pre_rankings_by_signal = {
        signal_spec.name: _preextract_panel_rankings(signal_panels[signal_spec.name], index)
        for signal_spec in signal_specs
    }
    breadth_by_window = {
        spec.breadth_ma_window: top20_breadth(market, universe, index, ma_window=spec.breadth_ma_window)
        for spec in parameter_specs
        if spec.breadth_threshold is not None
    }
    dispersion_series_cache: dict[int, pd.Series] = {}
    dispersion_cache: dict[tuple[int, float, int], pd.Series] = {}
    dispersion_by_spec: dict[int, pd.Series | None] = {}
    for position, spec in enumerate(parameter_specs):
        if spec.dispersion_target_percentile is None:
            dispersion_by_spec[position] = None
            continue
        if spec.dispersion_window not in dispersion_series_cache:
            dispersion_series_cache[spec.dispersion_window] = top20_dispersion(
                market, universe, index, window=spec.dispersion_window
            )
        key = (spec.dispersion_window, spec.dispersion_target_percentile, spec.dispersion_lookback)
        if key not in dispersion_cache:
            dispersion_cache[key] = dispersion_exposure(
                dispersion_series_cache[spec.dispersion_window],
                percentile=spec.dispersion_target_percentile,
                lookback=spec.dispersion_lookback,
            )
        dispersion_by_spec[position] = dispersion_cache[key]
    volatility_cache: dict[int, pd.DataFrame] = {}
    trend_cache: dict[int, pd.DataFrame] = {}
    sleeve_targets: list[SleeveTargets] = []
    for position, spec in enumerate(parameter_specs):
        breadth = (
            breadth_by_window.get(spec.breadth_ma_window)
            if spec.breadth_threshold is not None
            else None
        )
        gate_pair = _risk_gate(market, index, spec, breadth)
        if spec.use_volatility_target:
            if spec.vol_window not in volatility_cache:
                volatility_cache[spec.vol_window] = realized_volatility(
                    market.price, window=spec.vol_window
                ).reindex(index)
            vol_df: pd.DataFrame | None = volatility_cache[spec.vol_window]
        else:
            vol_df = None
        if spec.use_asset_trend_filter:
            if spec.asset_ma_window not in trend_cache:
                asset_ma = market.price.rolling(
                    spec.asset_ma_window, min_periods=spec.asset_ma_window
                ).mean()
                trend_cache[spec.asset_ma_window] = (
                    (market.price > asset_ma).reindex(index, fill_value=False).astype(bool)
                )
            trend_df: pd.DataFrame | None = trend_cache[spec.asset_ma_window]
        else:
            trend_df = None
        for signal_spec in signal_specs:
            panel = signal_panels[signal_spec.name]
            pre_rankings = pre_rankings_by_signal[signal_spec.name]
            for offset in spec.phase_offsets:
                sleeve_targets.append(
                    build_sleeve_targets(
                        market,
                        panel,
                        index,
                        spec,
                        signal_name=signal_spec.name,
                        phase_offset=offset,
                        breadth=breadth,
                        dispersion_multiplier=dispersion_by_spec[position],
                        exposure_multiplier=exposure_multiplier,
                        _precomputed_volatility=vol_df,
                        _precomputed_rankings=pre_rankings,
                        _precomputed_gate=gate_pair,
                        _precomputed_trend=trend_df,
                    )
                )

    columns = market.returns.columns
    targets, exposures, history = aggregate_sleeve_targets(
        tuple(sleeve_targets),
        columns,
        sleeve_weights=parameter_ensemble_sleeve_weights(
            parameter_specs,
            signal_count=len(signal_specs),
        ),
    )
    return PhaseMomentumBuildResult(
        targets=targets,
        exposures=exposures,
        selection_history=history,
        sleeve_targets=tuple(sleeve_targets),
    )


L106_UNI5_SIGNAL_SPECS: tuple[MomentumSignalSpec, ...] = (
    MomentumSignalSpec(
        name="eq_10_14_21_28_42",
        window_weights=(
            (10, 0.20),
            (14, 0.20),
            (21, 0.20),
            (28, 0.20),
            (42, 0.20),
        ),
    ),
)


@dataclass(frozen=True)
class L106PureLongSpec:
    """Frozen specification for the L106 de-overfitted pure-long trend engine.

    Defaults reproduce ``C10_FullSmooth_G4p_B2_D1_Uni5Cont_P0`` (``L106-Smooth``),
    while ``L106_MINDOF_SPEC`` reproduces ``C6_MinDOF_SingleBook_G4p_B3b_D2_Uni5Cont_P0``
    (``L106-MinDOF``).
    """

    name: str = "C10_FullSmooth_G4p_B2_D1_Uni5Cont_P0"
    signal_specs: tuple[MomentumSignalSpec, ...] = L106_UNI5_SIGNAL_SPECS
    fast_agree_windows: tuple[int, ...] | None = (14, 21, 28)
    fast_agree_mode: str = "fraction_scale"
    require_positive_score: bool = True
    btc_relative_hurdles: tuple[float, ...] | None = (0.0, 0.01, 0.02, 0.03)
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
    max_hold_rank_cap: int | None = None
    vol_windows: tuple[int, ...] = (60,)
    target_volatility: float = 0.80
    weight_tolerance: float = 0.05
    leverage: float = 1.25
    max_gross: float = 1.25

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("name must be non-empty")
        if not self.signal_specs:
            raise ValueError("at least one signal specification is required")
        if self.fast_agree_mode not in {"none", "fraction_scale"}:
            raise ValueError("fast_agree_mode must be 'none' or 'fraction_scale'")
        if self.fast_agree_windows is not None and (
            not self.fast_agree_windows
            or any(int(w) != w or w < 2 for w in self.fast_agree_windows)
        ):
            raise ValueError("fast_agree_windows must be integers >= 2")
        if self.btc_relative_hurdles is not None and (
            not self.btc_relative_hurdles
            or any(not math.isfinite(float(h)) for h in self.btc_relative_hurdles)
        ):
            raise ValueError("btc_relative_hurdles must be finite when set")
        if not self.btc_ramp_windows or any(
            int(w) != w or w < 2 for w in self.btc_ramp_windows
        ):
            raise ValueError("btc_ramp_windows must be integers >= 2")
        if not self.btc_ramp_vol_multipliers or any(
            not math.isfinite(float(k)) or float(k) <= 0.0
            for k in self.btc_ramp_vol_multipliers
        ):
            raise ValueError("btc_ramp_vol_multipliers must be positive and finite")
        if int(self.btc_ramp_vol_window) != self.btc_ramp_vol_window or self.btc_ramp_vol_window < 5:
            raise ValueError("btc_ramp_vol_window must be an integer >= 5")
        if self.breadth_mode not in {"two_book_ramp", "unified_ramp", "none"}:
            raise ValueError(
                "breadth_mode must be 'two_book_ramp', 'unified_ramp', or 'none'"
            )
        if self.breadth_mode != "none":
            if not self.breadth_windows or any(
                int(w) != w or w < 2 for w in self.breadth_windows
            ):
                raise ValueError("breadth_windows must be integers >= 2")
            if not (
                0.0 <= float(self.breadth_ramp_low) < float(self.breadth_ramp_high) <= 1.0
            ):
                raise ValueError("breadth_ramp bounds must satisfy 0 <= low < high <= 1")
            if not 0.0 <= float(self.breadth_book_a_share) <= 1.0:
                raise ValueError("breadth_book_a_share must be in [0, 1]")
        if self.dispersion_mode not in {"smooth_grid", "none"}:
            raise ValueError("dispersion_mode must be 'smooth_grid' or 'none'")
        if self.dispersion_mode == "smooth_grid":
            if not self.dispersion_windows or any(
                int(w) != w or w < 2 for w in self.dispersion_windows
            ):
                raise ValueError("dispersion_windows must be integers >= 2")
            if not self.dispersion_percentiles or any(
                not 0.0 < float(p) <= 1.0 for p in self.dispersion_percentiles
            ):
                raise ValueError("dispersion_percentiles must be in (0, 1]")
            if int(self.dispersion_lookback) != self.dispersion_lookback or self.dispersion_lookback < 20:
                raise ValueError("dispersion_lookback must be an integer >= 20")
        if int(self.rebalance_days) != self.rebalance_days or self.rebalance_days < 1:
            raise ValueError("rebalance_days must be an integer >= 1")
        if not self.top3_mean_ratios or any(
            not math.isfinite(float(r)) or float(r) <= 0.0
            for r in self.top3_mean_ratios
        ):
            raise ValueError("top3_mean_ratios must be positive and finite")
        if self.max_hold_rank_cap is not None and (
            int(self.max_hold_rank_cap) != self.max_hold_rank_cap
            or self.max_hold_rank_cap < 1
        ):
            raise ValueError("max_hold_rank_cap must be an integer >= 1 when set")
        if not self.vol_windows or any(
            int(w) != w or w < 5 for w in self.vol_windows
        ):
            raise ValueError("vol_windows must be integers >= 5")
        if not math.isfinite(float(self.target_volatility)) or self.target_volatility <= 0.0:
            raise ValueError("target_volatility must be positive and finite")
        if not math.isfinite(float(self.weight_tolerance)) or self.weight_tolerance < 0.0:
            raise ValueError("weight_tolerance must be non-negative and finite")
        if not math.isfinite(float(self.leverage)) or self.leverage <= 0.0:
            raise ValueError("leverage must be positive and finite")
        if not math.isfinite(float(self.max_gross)) or self.max_gross <= 0.0:
            raise ValueError("max_gross must be positive and finite")


L106_SMOOTH_SPEC = L106PureLongSpec()
L106_MINDOF_SPEC = L106PureLongSpec(
    name="C6_MinDOF_SingleBook_G4p_B3b_D2_Uni5Cont_P0",
    breadth_mode="unified_ramp",
    dispersion_mode="none",
)


def btc_positive_vol_ramp(
    price: pd.DataFrame,
    index: pd.DatetimeIndex,
    *,
    ma_windows: tuple[int, ...] = (75, 100, 125),
    vol_multipliers: tuple[float, ...] = (1.0, 2.0, 3.0),
    vol_window: int = 60,
) -> pd.Series:
    """Positive-surplus volatility-normalized BTC macro exposure ramp (``G4p``).

    Averages ``clip((BTC / SMA_w - 1) / (k * sigma_BTC_daily), 0, 1)`` across
    ``ma_windows x vol_multipliers``, preserving the pre-warmup open convention
    of :func:`btc_above_moving_average` and failing closed (``0.0``) on any
    post-warmup missing observation.
    """
    if index.empty:
        return pd.Series(dtype=float)
    if "bitcoin" not in price.columns:
        return pd.Series(0.0, index=index, dtype=float)
    btc = pd.to_numeric(price["bitcoin"], errors="coerce")
    btc = btc.where(np.isfinite(btc) & (btc > 0.0))
    vw = max(5, int(vol_window))
    d_vol = btc.pct_change(fill_method=None).rolling(vw, min_periods=vw).std()
    parts_r: list[np.ndarray] = []
    for w in ma_windows:
        wi = max(2, int(w))
        ma = btc.rolling(wi, min_periods=wi).mean()
        defined = btc.notna() & ma.notna() & d_vol.notna() & (ma > 0.0) & (d_vol > 0.0)
        # A zero volatility estimate or a gap cannot extend the initial
        # open convention indefinitely. A missing BTC day is always closed.
        warmup_open = (np.arange(len(btc)) < wi - 1) & btc.notna()
        rel_dist = btc / ma.where(ma > 0.0) - 1.0
        for kv in vol_multipliers:
            denom = max(float(kv), 1e-6) * d_vol.where(d_vol > 0.0)
            raw_r = (rel_dist / denom).clip(0.0, 1.0)
            clean_r = (
                raw_r.where(defined, warmup_open.astype(float))
                .reindex(index)
                .fillna(0.0)
            )
            parts_r.append(clean_r.to_numpy(dtype=np.float64))
    arr = np.clip(np.mean(np.vstack(parts_r), axis=0), 0.0, 1.0)
    return pd.Series(arr, index=index, dtype=float)


def l106_signal_market(market: MarketDataBundle) -> MarketDataBundle:
    """Keep alt lookbacks raw. Only BTC admits the panel's bounded historical carry."""
    raw = market.raw_price
    prices = raw.where(raw.gt(0.0) & np.isfinite(raw))
    if "bitcoin" in prices and "bitcoin" in market.price:
        expected = prices["bitcoin"].asfreq("D").ffill(limit=CARRY_LIMIT_DAYS)
        supplied = market.price["bitcoin"].reindex(prices.index)
        carry = raw["bitcoin"].isna() & supplied.eq(expected.reindex(prices.index))
        prices.loc[carry, "bitcoin"] = supplied.loc[carry]
    return replace(market, price=prices)


def build_l106_purelong_targets(
    market: MarketDataBundle,
    universe: pd.DataFrame,
    index: pd.DatetimeIndex,
    *,
    spec: L106PureLongSpec | None = None,
    config: ResearchConfig | None = None,
    enforce_fresh_decision_btc: bool = True,
) -> PhaseMomentumBuildResult:
    """Build unscaled 1.0x L106 pure-long sparse portfolio target events.

    Implements the frozen ``L106`` de-overfitted pure-long architecture:
    - ``Uni5`` equal-weight momentum ``(10, 14, 21, 28, 42)D`` + continuous
      fast-horizon trend agreement ``frac({14, 21, 28}D > 0)``;
    - ``1D`` daily evaluation + ``Top-3 Mean`` leader-frontier hysteresis
      ``rho in (0.80, 0.95, 1.10)``;
    - ``Smooth-A6`` (``score > 0`` TSMOM floor + smooth 4-hurdle BTC fallback
      ``{0.00, 0.01, 0.02, 0.03}``);
    - ``G4p`` positive-surplus vol-normalized BTC ramp;
    - ``B2`` two-book smooth breadth ramp (``L106-Smooth``) or ``B3b`` unified
      single-book breadth ramp (``L106-MinDOF``);
    - ``D1`` smooth ``3x3`` dispersion overlay (``L106-Smooth``) or ``D2=None``
      (``L106-MinDOF``).
    """
    resolved = spec or L106_SMOOTH_SPEC
    n_dates = len(index)
    if n_dates == 0:
        return PhaseMomentumBuildResult(
            targets={},
            exposures={},
            selection_history=pd.DataFrame(),
            sleeve_targets=(),
        )

    market = l106_signal_market(market)
    # BTC drives G4p and the relative hurdles even when it is outside the
    # executable Top20. An incomplete input cannot authorize a cash exit.
    if market.price.empty or "bitcoin" not in market.price:
        raise ValueError("L106 requires original BTC prices")
    if enforce_fresh_decision_btc:
        latest = market.raw_price["bitcoin"].reindex(index[-1:]).iloc[0]
        if pd.isna(latest) or not math.isfinite(latest) or latest <= 0:
            raise ValueError(f"L106 missing or invalid original BTC price on {index[-1].date()}")
    lookback = max(max(resolved.btc_ramp_windows) - 1, resolved.btc_ramp_vol_window)
    begin = max(market.price.index.min(), index.min() - pd.Timedelta(days=lookback))
    required = pd.date_range(begin, index.max(), freq="D").union(index)
    missing = market.price["bitcoin"].reindex(required).isna()
    if missing.any():
        raise ValueError(f"L106 missing or invalid original BTC price on {missing[missing].index[0].date()}")

    start_norm = pd.Timestamp(index[0]).normalize()
    day_nums = (index - start_norm).days.to_numpy()

    # 1. Realized volatility matrix
    v_wins = tuple(max(5, int(w)) for w in resolved.vol_windows)
    v_dfs = [realized_volatility(market.price, window=w).reindex(index) for w in v_wins]
    vol_df = sum(v_dfs[1:], v_dfs[0].copy()) / float(len(v_dfs))
    vol_cols = [str(c) for c in vol_df.columns]
    vol_col_map = {c: j for j, c in enumerate(vol_cols)}
    vol_np = vol_df.to_numpy(dtype=np.float64)
    btc_j = vol_col_map.get("bitcoin", -1)

    # 2. Positive-surplus vol-normalized BTC macro ramp (G4p) & Breadth books (B2 / B3b)
    g_arr = btc_positive_vol_ramp(
        market.price,
        index,
        ma_windows=resolved.btc_ramp_windows,
        vol_multipliers=resolved.btc_ramp_vol_multipliers,
        vol_window=resolved.btc_ramp_vol_window,
    ).to_numpy(dtype=np.float64)

    books_gate_exp: list[tuple[np.ndarray, np.ndarray, float]] = []
    if resolved.breadth_mode == "none":
        books_gate_exp.append((g_arr > 1e-12, g_arr, 1.0))
    else:
        b_wins = tuple(max(2, int(w)) for w in resolved.breadth_windows)
        b_parts = [
            top20_breadth(market, universe, index, ma_window=bw).to_numpy(dtype=np.float64)
            for bw in b_wins
        ]
        breadth = np.vstack(b_parts)
        with np.errstate(invalid="ignore"):
            br_mean_arr = np.nansum(breadth, axis=0) / np.isfinite(breadth).sum(axis=0)
        r_lo = float(resolved.breadth_ramp_low)
        r_hi = max(r_lo + 1e-6, float(resolved.breadth_ramp_high))
        br_ramp = np.where(
            np.isfinite(br_mean_arr),
            np.clip((br_mean_arr - r_lo) / (r_hi - r_lo), 0.0, 1.0),
            0.0,
        )
        a_sh = min(1.0, max(0.0, float(resolved.breadth_book_a_share)))
        if resolved.breadth_mode == "two_book_ramp":
            exp_b = g_arr * br_ramp
            books_gate_exp.append((g_arr > 1e-12, g_arr, a_sh))
            books_gate_exp.append((exp_b > 1e-12, exp_b, 1.0 - a_sh))
        else:
            comb_mult = a_sh + (1.0 - a_sh) * br_ramp
            exp_u = g_arr * comb_mult
            books_gate_exp.append((g_arr > 1e-12, exp_u, 1.0))

    # 3. Cross-sectional dispersion overlay (D1 smooth 3x3 grid or D2 none)
    if resolved.dispersion_mode == "none":
        disp_arr = np.ones(n_dates, dtype=np.float64)
    else:
        lb = max(20, int(resolved.dispersion_lookback))
        # Price shifts use the full panel. Roll the percentile over earlier
        # point-in-time snapshots as well, then slice to the requested dates.
        history = lb + max(resolved.dispersion_windows)
        prior = market.price.index[market.price.index < index[0]][-history:]
        disp_index = prior.append(index)
        disp_universe = dispersion_universe(market, universe, prior, config)
        parts_d: list[pd.Series] = []
        for w in resolved.dispersion_windows:
            d_ser = top20_dispersion(market, disp_universe, disp_index, window=max(2, int(w)))
            for p in resolved.dispersion_percentiles:
                pc = min(0.99, max(0.05, float(p)))
                parts_d.append(dispersion_exposure(d_ser, percentile=pc, lookback=lb))
        disp_ser = sum(parts_d[1:], parts_d[0].copy()) / float(len(parts_d))
        disp_arr = disp_ser.reindex(index).to_numpy(dtype=np.float64)

    # 4. Continuous fast-horizon trend agreement & signal rankings
    fast_scale_np: np.ndarray | None = None
    if resolved.fast_agree_mode == "fraction_scale" and resolved.fast_agree_windows:
        f_wins = tuple(max(2, int(w)) for w in resolved.fast_agree_windows)
        p_full = market.price.reindex(columns=vol_cols).apply(pd.to_numeric, errors="coerce")
        cnt_m = np.zeros((n_dates, len(vol_cols)), dtype=np.int32)
        fin_m = np.zeros((n_dates, len(vol_cols)), dtype=np.int32)
        for fw in f_wins:
            r_np = (p_full / p_full.shift(fw) - 1.0).reindex(index).to_numpy(dtype=np.float64)
            fin = np.isfinite(r_np)
            fin_m += fin.astype(np.int32)
            cnt_m += (fin & (r_np > 0.0)).astype(np.int32)
        with np.errstate(divide="ignore", invalid="ignore"):
            fast_scale_np = np.where(
                fin_m == len(f_wins),
                cnt_m / float(len(f_wins)),
                0.0,
            )

    # Section 00.172 ranks the daily universe plus BTC, but breadth and
    # dispersion above use only the actual point-in-time members.
    scoring_universe = universe
    if btc_j >= 0 and not universe.empty:
        snapshots = universe[["rebalance_date"]].drop_duplicates()
        scoring_universe = pd.concat(
            [universe[["rebalance_date", "coin_id"]], snapshots.assign(coin_id="bitcoin")],
            ignore_index=True,
        )
    rankings_by_sig: list[tuple[list[list[int]], np.ndarray]] = []
    for sig_spec in resolved.signal_specs:
        ww_map: dict[int, float] = {}
        for w, wt in sig_spec.window_weights:
            sw = max(2, int(w))
            ww_map[sw] = ww_map.get(sw, 0.0) + float(wt)
        canon_sig = MomentumSignalSpec(
            name=sig_spec.name,
            window_weights=tuple(sorted(ww_map.items())),
        )
        panel = build_signal_panel(market, scoring_universe, canon_sig, include_btc=True).reindex(index)
        p_cols = [str(c) for c in panel.columns if str(c) in vol_col_map]
        full_mat = np.full((n_dates, len(vol_cols)), np.nan, dtype=np.float64)
        if p_cols:
            p_j = np.array([vol_col_map[c] for c in p_cols], dtype=np.int64)
            full_mat[:, p_j] = panel[p_cols].to_numpy(dtype=np.float64)
        rks: list[list[int]] = []
        for i in range(n_dates):
            row = full_mat[i]
            fin = np.flatnonzero(np.isfinite(row))
            if fin.size == 0:
                rks.append([])
            else:
                order = np.argsort(-row[fin], kind="mergesort")
                rks.append([int(fin[k]) for k in order])
        rankings_by_sig.append((rks, full_mat))

    # 5. Fast vectorized single-pass sleeve engine across Books x Signals x Hurdles x Phases x Ratios
    hurdles: tuple[float | None, ...] = (
        (None,)
        if resolved.btc_relative_hurdles is None
        else tuple(float(h) for h in resolved.btc_relative_hurdles)
    )
    w_eq = 1.0 / float(len(resolved.top3_mean_ratios))
    hyst_variants = [(float(r), w_eq) for r in resolved.top3_mean_ratios]
    reb_days = max(1, int(resolved.rebalance_days))
    phase_offsets = tuple(range(reb_days))
    t_vol = float(resolved.target_volatility)
    w_tol = float(resolved.weight_tolerance)
    max_cap_rk = (
        None
        if resolved.max_hold_rank_cap is None
        else max(1, int(resolved.max_hold_rank_cap))
    )

    vol_exp_mat = np.zeros_like(vol_np)
    np.divide(t_vol, vol_np, out=vol_exp_mat, where=np.isfinite(vol_np) & (vol_np > MIN_REALIZED_VOLATILITY))
    np.minimum(vol_exp_mat, 1.0, out=vol_exp_mat)
    disp_safe = np.where(np.isfinite(disp_arr), disp_arr, 1.0)

    n_sigs = float(len(rankings_by_sig))
    n_hur = float(len(hurdles))
    n_off = float(len(phase_offsets))

    sleeve_events: list[tuple[float, dict[int, tuple[int, float]]]] = []
    all_ev_idx: set[int] = set()

    for ranked_js, score_mat in rankings_by_sig:
        for hurdle_val in hurdles:
            elig_by_i: list[list[int]] = []
            epos_by_i: list[dict[int, int]] = []

            for i in range(n_dates):
                brk = ranked_js[i]
                if not brk:
                    elig_by_i.append([])
                    epos_by_i.append({})
                    continue
                sc_row = score_mat[i]
                sc_btc = float(sc_row[btc_j]) if btc_j >= 0 else float("nan")
                btc_fin = math.isfinite(sc_btc)
                el: list[int] = []
                epos: dict[int, int] = {}
                for cj in brk:
                    sc = float(sc_row[cj])
                    if resolved.require_positive_score and sc <= 0.0:
                        continue
                    # A positive BTC score already competes in this ranking.
                    # No separate fallback can run when the eligible set is empty.
                    if hurdle_val is not None and cj != btc_j:
                        if not btc_fin or sc < sc_btc + hurdle_val:
                            continue
                    epos[cj] = len(el) + 1
                    el.append(cj)
                elig_by_i.append(el)
                epos_by_i.append(epos)

            for risk_on_arr, gate_exp_arr, book_w in books_gate_exp:
                for offset in phase_offsets:
                    sched_mask = (day_nums % reb_days) == offset
                    for hp, hw in hyst_variants:
                        sl_w = book_w * hw / (n_sigs * n_hur * n_off)
                        held_j = -1
                        prev_j = -1
                        prev_w = 0.0
                        events: dict[int, tuple[int, float]] = {}

                        for i in range(n_dates):
                            brk = ranked_js[i]
                            risk_on = bool(risk_on_arr[i])
                            if not brk or not risk_on:
                                held_j = -1
                            else:
                                el = elig_by_i[i]
                                epos = epos_by_i[i]
                                if held_j != -1 and held_j not in epos:
                                    held_j = -1
                                if held_j != -1 and bool(sched_mask[i]) and el:
                                    top1_j = el[0]
                                    if held_j != top1_j:
                                        rk_pos = epos[held_j]
                                        rk_ok = (
                                            True
                                            if max_cap_rk is None
                                            else (rk_pos <= max_cap_rk)
                                        )
                                        top_m = el[: min(3, len(el))]
                                        s_bar = sum(
                                            float(score_mat[i, ck]) for ck in top_m
                                        ) / float(len(top_m))
                                        sc_h = float(score_mat[i, held_j])
                                        keep = rk_ok and (
                                            sc_h >= hp * s_bar
                                            if s_bar > 0.0
                                            else sc_h >= s_bar
                                        )
                                        if not keep:
                                            held_j = top1_j
                                if held_j == -1 and el:
                                    held_j = el[0]

                            des_j = -1
                            des_w = 0.0
                            tot_scale = float(gate_exp_arr[i]) * float(disp_safe[i])
                            if held_j != -1 and tot_scale > 1e-15:
                                f_sc = (
                                    float(fast_scale_np[i, held_j])
                                    if fast_scale_np is not None
                                    else 1.0
                                )
                                w_val = float(vol_exp_mat[i, held_j]) * tot_scale * f_sc
                                if w_val > 1e-15:
                                    des_j = held_j
                                    des_w = w_val

                            is_ev = (des_j != prev_j) or (abs(des_w - prev_w) > w_tol)
                            if i == 0 and des_j == -1 and prev_j == -1:
                                is_ev = False
                            if is_ev:
                                events[i] = (des_j, des_w)
                                all_ev_idx.add(i)
                                prev_j = des_j
                                prev_w = des_w

                        sleeve_events.append((sl_w, events))

    sorted_ev = sorted(all_ev_idx)
    n_sl = len(sleeve_events)
    cur_a_arr = np.full(n_sl, -1, dtype=np.int32)
    cur_w_arr = np.zeros(n_sl, dtype=np.float64)
    sl_weights = np.array([sw for sw, _ in sleeve_events], dtype=np.float64)
    n_cols = len(vol_cols)

    raw_targets: dict[pd.Timestamp, pd.Series] = {}
    exposures: dict[pd.Timestamp, float] = {}
    for ev_i in sorted_ev:
        for s_idx in range(n_sl):
            ev_map = sleeve_events[s_idx][1]
            if ev_i in ev_map:
                ca, cw = ev_map[ev_i]
                cur_a_arr[s_idx] = ca
                cur_w_arr[s_idx] = cw
        act = (cur_a_arr >= 0) & (cur_w_arr > 0.0)
        ts = pd.Timestamp(index[ev_i])
        if not np.any(act):
            empty_series = pd.Series(dtype=float)
            raw_targets[ts] = empty_series
            exposures[ts] = 0.0
        else:
            coin_sums = np.bincount(
                cur_a_arr[act],
                weights=cur_w_arr[act] * sl_weights[act],
                minlength=n_cols,
            )
            nz = np.flatnonzero(coin_sums > 1e-12)
            positive = pd.Series(
                {vol_cols[int(j)]: float(coin_sums[int(j)]) for j in nz},
                dtype=float,
            ).sort_index()
            raw_targets[ts] = positive
            exposures[ts] = float(positive.sum())

    return PhaseMomentumBuildResult(
        targets=raw_targets,
        exposures=exposures,
        selection_history=pd.DataFrame(),
        sleeve_targets=(),
    )
