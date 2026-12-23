"""Signal construction for the Bitget derivatives research track.

The long book is exactly the frozen H5 target scaled by leverage.  Optional
short overlays are added only under the pre-registered bear-regime and funding
filters.  These helpers do not select new long assets and do not broaden the
universe.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Set
import heapq

import numpy as np
import pandas as pd

from atlas20.strategies.phase_momentum import (
    L106_MINDOF_SPEC,
    L106_SMOOTH_SPEC,
    L106_UNI5_SIGNAL_SPECS,
    L106PureLongSpec,
    build_l106_purelong_targets,
)
from atlas20.universe.builder import MarketDataBundle


def _as_utc(value: object) -> pd.Timestamp:
    stamp = pd.Timestamp(value)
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
    return pd.DatetimeIndex([_as_utc(value) for value in index])


def _select_target_leader(
    target: pd.Series,
    price_frame: pd.DataFrame,
    date: pd.Timestamp,
    *,
    lookback_days: int,
) -> str:
    """Select the largest long leg, breaking exact weight ties by trailing return."""
    max_weight = float(target.max())
    tied = [
        str(asset)
        for asset, weight in target.items()
        if abs(float(weight) - max_weight) <= 1e-12
    ]
    if len(tied) == 1:
        return tied[0]
    base_cutoff = date - pd.Timedelta(days=lookback_days)
    pos = int(price_frame.index.searchsorted(base_cutoff, side="right")) - 1
    has_date = date in price_frame.index and pos >= 0
    base_date = pd.Timestamp(price_frame.index[pos]) if has_date else None

    def _tie_key(asset: str) -> tuple[int, float, str]:
        if has_date and base_date is not None and asset in price_frame.columns:
            base_price = float(
                pd.to_numeric(price_frame.at[base_date, asset], errors="coerce")
            )
            current_price = float(
                pd.to_numeric(price_frame.at[date, asset], errors="coerce")
            )
            if (
                np.isfinite(base_price)
                and np.isfinite(current_price)
                and base_price > 0.0
                and current_price > 0.0
            ):
                return (0, -(current_price / base_price - 1.0), asset)
        return (1, 0.0, asset)

    tied.sort(key=_tie_key)
    return tied[0]


def scale_long_targets(
    long_targets: Mapping[pd.Timestamp, pd.Series],
    *,
    leverage: float,
    max_gross: float,
) -> dict[pd.Timestamp, pd.Series]:
    """Scale the frozen long book and enforce a gross-exposure cap."""
    if leverage <= 0.0:
        raise ValueError("leverage must be positive")
    if max_gross <= 0.0:
        raise ValueError("max_gross must be positive")
    scaled: dict[pd.Timestamp, pd.Series] = {}
    for raw_date, raw_weights in long_targets.items():
        date = _as_utc(raw_date)
        weights = pd.Series(raw_weights, dtype=float).copy()
        weights.index = weights.index.astype(str)
        if weights.isna().any() or not np.isfinite(weights.to_numpy()).all():
            raise ValueError("long target weights must be finite")
        if (weights < 0.0).any():
            raise ValueError("long target weights must be non-negative")
        weights = weights * float(leverage)
        gross = float(weights.abs().sum())
        if gross > max_gross:
            weights = weights * (max_gross / gross)
        scaled[date] = weights
    return dict(sorted(scaled.items()))


def _has_completed_signal_day_mark(
    mark_candles: Mapping[str, pd.DataFrame],
    asset: str,
    date: pd.Timestamp,
) -> bool:
    """Return whether the signal day's completed 23:00 UTC mark bar exists."""
    frame = mark_candles.get(asset)
    if frame is None:
        return False
    signal_time = _as_utc(date).normalize() + pd.Timedelta(hours=23)
    return bool(signal_time in frame.index)


def restrict_long_targets_to_signal_marks(
    targets: Mapping[pd.Timestamp, pd.Series],
    *,
    available: Set[str],
    mark_candles: Mapping[str, pd.DataFrame],
) -> tuple[dict[pd.Timestamp, pd.Series], pd.DataFrame]:
    """Drop unavailable Bitget assets to cash without renormalizing the book."""
    restricted: dict[pd.Timestamp, pd.Series] = {}
    dropped_rows: list[dict[str, object]] = []
    for date, raw_weights in targets.items():
        weights = pd.to_numeric(pd.Series(raw_weights), errors="coerce").fillna(0.0)
        weights.index = weights.index.astype(str)
        keep_mask = weights.index.isin(available) & pd.Index(
            [
                _has_completed_signal_day_mark(
                    mark_candles,
                    str(asset),
                    pd.Timestamp(date),
                )
                for asset in weights.index
            ]
        )
        keep = weights[keep_mask]
        dropped = weights[~keep_mask]
        if not dropped.empty:
            dropped_rows.extend(
                {
                    "date": date,
                    "coin_id": str(coin_id),
                    "weight": float(weight),
                }
                for coin_id, weight in dropped.items()
                if abs(float(weight)) > 1e-15
            )
        restricted[pd.Timestamp(date)] = keep
    return restricted, pd.DataFrame(dropped_rows)


def build_l106_derivative_targets(
    market: MarketDataBundle,
    universe: pd.DataFrame,
    index: pd.DatetimeIndex,
    *,
    spec: L106PureLongSpec | None = None,
    available: Set[str] | None = None,
    mark_candles: Mapping[str, pd.DataFrame] | None = None,
) -> tuple[dict[pd.Timestamp, pd.Series], pd.DataFrame]:
    """Build 1.25x pure-long L106 derivative targets with optional signal-mark eligibility."""
    resolved = spec or L106_SMOOTH_SPEC
    built = build_l106_purelong_targets(market, universe, index, spec=resolved)
    raw_targets: dict[pd.Timestamp, pd.Series] = {}
    for date, weights in built.targets.items():
        timestamp = pd.Timestamp(date)
        if timestamp not in index:
            continue
        if built.exposures.get(timestamp) is None:
            continue
        raw_targets[timestamp] = pd.to_numeric(weights, errors="coerce").fillna(0.0)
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
        leverage=float(resolved.leverage),
        max_gross=float(resolved.max_gross),
    )
    return scaled, dropped



def inverse_volatility_reweight_long_targets(
    long_targets: Mapping[pd.Timestamp, pd.Series],
    *,
    prices: pd.DataFrame,
    lookback_days: int = 60,
    min_observations: int = 45,
) -> tuple[dict[pd.Timestamp, pd.Series], pd.DataFrame]:
    """Risk-balance each multi-asset long target while preserving its gross.

    Single-asset events are unchanged.  A multi-asset event is also unchanged
    when any held asset lacks enough finite daily log returns or a positive
    volatility estimate, which keeps the overlay fail-closed on incomplete
    history.  The function only reallocates existing event gross; it never
    changes the selected asset set or total target gross.
    """
    if lookback_days < 2:
        raise ValueError("lookback_days must be at least two days")
    if not 2 <= min_observations <= lookback_days:
        raise ValueError("min_observations must be between two and lookback_days")

    price_frame = prices.copy()
    price_frame.index = _as_utc_index(price_frame.index)
    price_frame = price_frame[~price_frame.index.duplicated(keep="last")].sort_index()

    adjusted: dict[pd.Timestamp, pd.Series] = {}
    audit_rows: list[dict[str, object]] = []
    for raw_date, raw_target in sorted(long_targets.items()):
        date = _as_utc(raw_date)
        target = pd.to_numeric(pd.Series(raw_target), errors="coerce")
        target.index = target.index.astype(str)
        if target.isna().any() or not np.isfinite(target.to_numpy(dtype=float)).all():
            raise ValueError("long target weights must be finite")
        if (target < 0.0).any():
            raise ValueError("long target weights must be non-negative")
        target = target.astype(float).sort_index()
        held = [str(asset) for asset in target.index[target > 1e-15]]
        gross_before = float(target.sum())
        missing_volatility = False

        if len(held) < 2 or gross_before <= 0.0:
            reweighted = target.copy()
        else:
            start = date - pd.Timedelta(days=lookback_days)
            if date not in price_frame.index:
                missing_volatility = True
                reweighted = target.copy()
            else:
                window = price_frame.loc[
                    (price_frame.index >= start) & (price_frame.index <= date)
                ]
                scores: dict[str, float] = {}
                for asset in held:
                    if asset not in window.columns:
                        missing_volatility = True
                        break
                    values = pd.to_numeric(window[asset], errors="coerce")
                    positive = values.where(values > 0.0)
                    returns = np.log(positive).diff()
                    observations = returns.replace([np.inf, -np.inf], np.nan).dropna()
                    if len(observations) < min_observations:
                        missing_volatility = True
                        break
                    volatility = float(observations.std(ddof=1))
                    if not np.isfinite(volatility) or volatility <= 0.0:
                        missing_volatility = True
                        break
                    scores[asset] = 1.0 / volatility
                if missing_volatility:
                    reweighted = target.copy()
                else:
                    score_total = float(sum(scores.values()))
                    reweighted = pd.Series(
                        {
                            asset: (
                                gross_before * scores[str(asset)] / score_total
                                if str(asset) in scores
                                else float(weight)
                            )
                            for asset, weight in target.items()
                        },
                        dtype=float,
                    ).sort_index()

        l1_change = float((reweighted - target).abs().sum())
        changed = l1_change > 1e-12
        adjusted[date] = reweighted
        audit_rows.append(
            {
                "date": date,
                "holdings": len(held),
                "gross_before": gross_before,
                "gross_after": float(reweighted.sum()),
                "l1_change": l1_change,
                "changed": changed,
                "missing_volatility": missing_volatility,
            }
        )
    return adjusted, pd.DataFrame(audit_rows)

def preserve_relative_weights_on_same_selection(
    long_targets: Mapping[pd.Timestamp, pd.Series],
) -> tuple[dict[pd.Timestamp, pd.Series], pd.DataFrame]:
    """Keep prior relative weights unless the selected asset set changes.

    The current target gross is always preserved. This keeps selection and
    common gross-risk changes exact while avoiding per-asset relative-weight
    churn on events where the H5 book holds the same assets.
    """
    adjusted: dict[pd.Timestamp, pd.Series] = {}
    audit_rows: list[dict[str, object]] = []
    previous = pd.Series(dtype=float)
    previous_set: set[str] = set()
    for raw_date, raw_target in sorted(long_targets.items()):
        date = _as_utc(raw_date)
        target = pd.to_numeric(pd.Series(raw_target), errors="coerce")
        target.index = target.index.astype(str)
        if target.isna().any() or not np.isfinite(target.to_numpy(dtype=float)).all():
            raise ValueError("long target weights must be finite")
        if (target < 0.0).any():
            raise ValueError("long target weights must be non-negative")
        target = target[target > 1e-15].astype(float).sort_index()
        current_set = set(target.index.astype(str))
        set_changed = current_set != previous_set
        previous_gross = float(previous.sum())
        target_gross = float(target.sum())
        if not set_changed and previous_gross > 0.0 and target_gross > 0.0:
            adjusted_target = previous * (target_gross / previous_gross)
            relative_l1 = float((target - adjusted_target).abs().sum())
        else:
            adjusted_target = target.copy()
            relative_l1 = 0.0
        adjusted_target = adjusted_target[adjusted_target > 1e-15].sort_index()
        adjusted[date] = adjusted_target
        audit_rows.append(
            {
                "date": date,
                "set_changed": set_changed,
                "holdings": len(current_set),
                "previous_gross": previous_gross,
                "target_gross": target_gross,
                "adjusted_gross": float(adjusted_target.sum()),
                "relative_tilt_skipped": bool(
                    not set_changed and previous_gross > 0.0 and target_gross > 0.0
                ),
                "relative_l1_skipped": relative_l1,
            }
        )
        previous = adjusted_target.copy()
        previous_set = current_set
    return adjusted, pd.DataFrame(audit_rows)


def trim_extreme_run_single_leader(
    long_targets: Mapping[pd.Timestamp, pd.Series],
    prices: pd.DataFrame,
    *,
    lookback_days: int,
    threshold: float,
    scale: float,
    skip_scale: float = 1.0,
    min_leader_weight: float = 0.0,
    skip_if_confirmation_negative_days: int | None = None,
    skip_negative_confirmation_regime: pd.Series | None = None,
    skip_negative_confirmation_above_ma_days: int | None = None,
    skip_negative_confirmation_min_daily_return: float | None = None,
) -> tuple[dict[pd.Timestamp, pd.Series], pd.DataFrame]:
    """Halve the largest long leg after an extreme trailing run.

    Only the single largest target-weight asset is eligible. The freed weight
    stays in cash; no asset is added and no weight is redistributed. A missing
    or stale price never triggers the trim.
    """
    if lookback_days < 1:
        raise ValueError("lookback_days must be positive")
    if not np.isfinite(threshold) or threshold <= 0.0:
        raise ValueError("threshold must be positive and finite")
    if not np.isfinite(scale) or not 0.0 < scale < 1.0:
        raise ValueError("scale must be finite and in (0, 1)")
    if not np.isfinite(skip_scale) or not 0.0 < skip_scale <= 1.0:
        raise ValueError("skip_scale must be finite and in (0, 1]")
    if not np.isfinite(min_leader_weight) or not 0.0 <= min_leader_weight < 1.0:
        raise ValueError("min_leader_weight must be finite and in [0, 1)")
    if (
        skip_if_confirmation_negative_days is not None
        and skip_if_confirmation_negative_days < 1
    ):
        raise ValueError(
            "skip_if_confirmation_negative_days must be positive when set"
        )
    if skip_negative_confirmation_regime is not None:
        regime = pd.Series(skip_negative_confirmation_regime, dtype=bool).copy()
        regime.index = _as_utc_index(regime.index)
        regime = regime[~regime.index.duplicated(keep="last")].sort_index()
    else:
        regime = None
    if (
        skip_negative_confirmation_above_ma_days is not None
        and skip_negative_confirmation_above_ma_days < 1
    ):
        raise ValueError(
            "skip_negative_confirmation_above_ma_days must be positive when set"
        )
    if (
        skip_negative_confirmation_min_daily_return is not None
        and not np.isfinite(skip_negative_confirmation_min_daily_return)
    ):
        raise ValueError(
            "skip_negative_confirmation_min_daily_return must be finite when set"
        )

    price_frame = prices.copy()
    price_frame.index = _as_utc_index(price_frame.index)
    price_frame = price_frame.sort_index()

    adjusted: dict[pd.Timestamp, pd.Series] = {}
    audit_rows: list[dict[str, object]] = []
    for raw_date, raw_target in sorted(long_targets.items()):
        date = _as_utc(raw_date)
        target = pd.to_numeric(pd.Series(raw_target), errors="coerce")
        target.index = target.index.astype(str)
        if target.isna().any() or not np.isfinite(target.to_numpy(dtype=float)).all():
            raise ValueError("long target weights must be finite")
        if (target < 0.0).any():
            raise ValueError("long target weights must be non-negative")
        target = target[target > 1e-15].astype(float).sort_index()

        leader = ""
        leader_weight_before = 0.0
        trailing_return = float("nan")
        confirmation_return = float("nan")
        confirmation_daily_return = float("nan")
        skipped_negative_confirmation = False
        skip_regime_active = regime is None
        if regime is not None and date in regime.index:
            skip_regime_active = bool(regime.loc[date])
        skip_above_ma_active = True
        trimmed = False
        output = target.copy()
        if not target.empty:
            leader = _select_target_leader(
                target,
                price_frame,
                date,
                lookback_days=lookback_days,
            )
            leader_weight_before = float(target.loc[leader])
            if skip_negative_confirmation_above_ma_days is not None:
                skip_above_ma_active = False
                if leader in price_frame.columns and date in price_frame.index:
                    leader_ma = price_frame[leader].rolling(
                        int(skip_negative_confirmation_above_ma_days),
                        min_periods=int(skip_negative_confirmation_above_ma_days),
                    ).mean()
                    current_leader_price = float(
                        pd.to_numeric(price_frame.at[date, leader], errors="coerce")
                    )
                    current_ma = float(
                        pd.to_numeric(leader_ma.loc[date], errors="coerce")
                    )
                    skip_above_ma_active = bool(
                        np.isfinite(current_leader_price)
                        and np.isfinite(current_ma)
                        and current_leader_price > current_ma
                    )
            base_cutoff = date - pd.Timedelta(days=lookback_days)
            candidates = price_frame.index[price_frame.index <= base_cutoff]
            if (
                leader in price_frame.columns
                and date in price_frame.index
                and not candidates.empty
            ):
                base_date = pd.Timestamp(candidates[-1])
                base_price = float(pd.to_numeric(price_frame.at[base_date, leader], errors="coerce"))
                current_price = float(pd.to_numeric(price_frame.at[date, leader], errors="coerce"))
                if (
                    np.isfinite(base_price)
                    and np.isfinite(current_price)
                    and base_price > 0.0
                    and current_price > 0.0
                ):
                    trailing_return = current_price / base_price - 1.0
                    if skip_if_confirmation_negative_days is not None:
                        confirmation_cutoff = date - pd.Timedelta(
                            days=int(skip_if_confirmation_negative_days)
                        )
                        confirmation_candidates = price_frame.index[
                            price_frame.index <= confirmation_cutoff
                        ]
                        if not confirmation_candidates.empty:
                            confirmation_base_date = pd.Timestamp(
                                confirmation_candidates[-1]
                            )
                            confirmation_base_price = float(
                                pd.to_numeric(
                                    price_frame.at[confirmation_base_date, leader],
                                    errors="coerce",
                                )
                            )
                            if confirmation_base_price > 0.0:
                                confirmation_return = (
                                    current_price / confirmation_base_price - 1.0
                                )
                    daily_confirmation_active = (
                        skip_negative_confirmation_min_daily_return is None
                    )
                    if skip_negative_confirmation_min_daily_return is not None:
                        previous_candidates = price_frame.index[price_frame.index < date]
                        if not previous_candidates.empty:
                            previous_date = pd.Timestamp(previous_candidates[-1])
                            previous_price = float(
                                pd.to_numeric(
                                    price_frame.at[previous_date, leader],
                                    errors="coerce",
                                )
                            )
                            if (
                                np.isfinite(previous_price)
                                and previous_price > 0.0
                            ):
                                confirmation_daily_return = (
                                    current_price / previous_price - 1.0
                                )
                                daily_confirmation_active = bool(
                                    confirmation_daily_return
                                    >= float(
                                        skip_negative_confirmation_min_daily_return
                                    )
                                )
                    skip_condition = (
                        leader_weight_before >= float(min_leader_weight) - 1e-12
                        and np.isfinite(confirmation_return)
                        and confirmation_return < 0.0
                        and skip_regime_active
                        and skip_above_ma_active
                        and daily_confirmation_active
                    )
                    if (
                        trailing_return >= threshold
                        and leader_weight_before >= float(min_leader_weight) - 1e-12
                        and not skip_condition
                    ):
                        output.loc[leader] = leader_weight_before * float(scale)
                        trimmed = True
                    elif (
                        trailing_return >= threshold
                        and skip_condition
                    ):
                        skipped_negative_confirmation = True
                        if float(skip_scale) < 1.0 - 1e-15:
                            output.loc[leader] = leader_weight_before * float(skip_scale)
                            trimmed = True

        adjusted[date] = output
        audit_rows.append(
            {
                "date": date,
                "leader": leader,
                "leader_weight_before": leader_weight_before,
                "leader_weight_after": float(output.get(leader, 0.0)) if leader else 0.0,
                "trailing_return": trailing_return,
                "confirmation_return": confirmation_return,
                "confirmation_daily_return": confirmation_daily_return,
                "skip_if_confirmation_negative_days": skip_if_confirmation_negative_days,
                "skipped_negative_confirmation": skipped_negative_confirmation,
                "skip_negative_confirmation_regime_active": skip_regime_active,
                "skip_negative_confirmation_above_ma_active": skip_above_ma_active,
                "skip_negative_confirmation_min_daily_return": (
                    skip_negative_confirmation_min_daily_return
                ),
                "lookback_days": int(lookback_days),
                "threshold": float(threshold),
                "scale": float(scale),
                "skip_scale": float(skip_scale),
                "min_leader_weight": float(min_leader_weight),
                "trimmed": trimmed,
                "gross_before": float(target.sum()),
                "gross_after": float(output.sum()),
            }
        )
    return adjusted, pd.DataFrame(audit_rows)



def trim_extreme_run_single_leader_redistribute(
    long_targets: Mapping[pd.Timestamp, pd.Series],
    prices: pd.DataFrame,
    *,
    lookback_days: int,
    threshold: float,
    scale: float,
    max_asset_weight: float,
    recipient_confirmation_days: int | None = None,
) -> tuple[dict[pd.Timestamp, pd.Series], pd.DataFrame]:
    """Trim an extreme leader and redistribute only to confirmed holdings.

    No new asset or side is introduced.  Freed weight is allocated pro-rata to
    the other positive holdings in the same event, with any amount blocked by
    the per-asset cap left in cash.  When ``recipient_confirmation_days`` is
    set, a recipient must also have a stronger trailing return than the leader
    over that window; otherwise the freed weight remains in cash.
    """
    if lookback_days < 1:
        raise ValueError("lookback_days must be positive")
    if not np.isfinite(threshold) or threshold <= 0.0:
        raise ValueError("threshold must be positive and finite")
    if not np.isfinite(scale) or not 0.0 < scale < 1.0:
        raise ValueError("scale must be finite and in (0, 1)")
    if not np.isfinite(max_asset_weight) or not 0.0 < max_asset_weight < 1.0:
        raise ValueError("max_asset_weight must be finite and in (0, 1)")
    if recipient_confirmation_days is not None and recipient_confirmation_days < 1:
        raise ValueError("recipient_confirmation_days must be positive when set")

    price_frame = prices.copy()
    price_frame.index = _as_utc_index(price_frame.index)
    price_frame = price_frame[~price_frame.index.duplicated(keep="last")].sort_index()

    adjusted: dict[pd.Timestamp, pd.Series] = {}
    audit_rows: list[dict[str, object]] = []
    for raw_date, raw_target in sorted(long_targets.items()):
        date = _as_utc(raw_date)
        target = pd.to_numeric(pd.Series(raw_target), errors="coerce")
        target.index = target.index.astype(str)
        if target.isna().any() or not np.isfinite(target.to_numpy(dtype=float)).all():
            raise ValueError("long target weights must be finite")
        if (target < 0.0).any():
            raise ValueError("long target weights must be non-negative")
        target = target[target > 1e-15].astype(float).sort_index()

        leader = (
            _select_target_leader(
                target,
                price_frame,
                date,
                lookback_days=lookback_days,
            )
            if not target.empty
            else ""
        )
        leader_weight_before = float(target.loc[leader]) if leader else 0.0
        trailing_return = float("nan")
        leader_confirmation_return = float("nan")
        eligible_recipient_count = 0
        trimmed = False
        redistributed = 0.0
        cash_weight = 0.0
        output = target.copy()
        if leader:
            base_cutoff = date - pd.Timedelta(days=lookback_days)
            candidates = price_frame.index[price_frame.index <= base_cutoff]
            if (
                leader in price_frame.columns
                and date in price_frame.index
                and not candidates.empty
            ):
                base_date = pd.Timestamp(candidates[-1])
                base_price = float(pd.to_numeric(price_frame.at[base_date, leader], errors="coerce"))
                current_price = float(pd.to_numeric(price_frame.at[date, leader], errors="coerce"))
                if (
                    np.isfinite(base_price)
                    and np.isfinite(current_price)
                    and base_price > 0.0
                    and current_price > 0.0
                ):
                    trailing_return = current_price / base_price - 1.0
                    if trailing_return >= threshold:
                        trimmed = True
                        freed = leader_weight_before * (1.0 - float(scale))
                        output.loc[leader] = leader_weight_before * float(scale)
                        recipients = output.drop(index=leader)
                        recipients = recipients[recipients > 1e-15]
                        eligible_recipient_count = int(len(recipients))
                        if recipient_confirmation_days is not None:
                            confirmation_cutoff = date - pd.Timedelta(
                                days=recipient_confirmation_days
                            )
                            confirmation_candidates = price_frame.index[
                                price_frame.index <= confirmation_cutoff
                            ]
                            if (
                                leader in price_frame.columns
                                and not confirmation_candidates.empty
                            ):
                                confirmation_base_date = pd.Timestamp(
                                    confirmation_candidates[-1]
                                )
                                confirmation_base_price = float(
                                    pd.to_numeric(
                                        price_frame.at[confirmation_base_date, leader],
                                        errors="coerce",
                                    )
                                )
                                if confirmation_base_price > 0.0:
                                    leader_confirmation_return = (
                                        current_price / confirmation_base_price - 1.0
                                    )
                            if np.isfinite(leader_confirmation_return):
                                confirmed: list[str] = []
                                for asset in recipients.index:
                                    if asset not in price_frame.columns:
                                        continue
                                    recipient_base_price = float(
                                        pd.to_numeric(
                                            price_frame.at[
                                                confirmation_base_date, asset
                                            ],
                                            errors="coerce",
                                        )
                                    )
                                    if recipient_base_price <= 0.0:
                                        continue
                                    recipient_current_price = float(
                                        pd.to_numeric(
                                            price_frame.at[date, asset],
                                            errors="coerce",
                                        )
                                    )
                                    recipient_return = (
                                        recipient_current_price / recipient_base_price - 1.0
                                    )
                                    if (
                                        np.isfinite(recipient_return)
                                        and recipient_return
                                        > leader_confirmation_return + 1e-12
                                    ):
                                        confirmed.append(str(asset))
                                recipients = recipients.loc[confirmed]
                            else:
                                recipients = recipients.iloc[0:0]
                        eligible_recipient_count = int(len(recipients))
                        remaining = freed
                        active = recipients.copy()
                        while remaining > 1e-15 and not active.empty:
                            share = active / float(active.sum())
                            proposed = output.loc[active.index] + remaining * share
                            over = proposed > float(max_asset_weight) + 1e-15
                            if not bool(over.any()):
                                output.loc[active.index] = proposed
                                redistributed += remaining
                                remaining = 0.0
                                break
                            capped_assets = list(proposed.index[over])
                            for asset in capped_assets:
                                room = max(
                                    0.0,
                                    float(max_asset_weight) - float(output.loc[asset]),
                                )
                                if room > 1e-15:
                                    output.loc[asset] += room
                                    redistributed += room
                                    remaining -= room
                            active = active.drop(capped_assets)
                        cash_weight = max(0.0, remaining)

        adjusted[date] = output
        audit_rows.append(
            {
                "date": date,
                "leader": leader,
                "leader_weight_before": leader_weight_before,
                "leader_weight_after": float(output.get(leader, 0.0)) if leader else 0.0,
                "trailing_return": trailing_return,
                "leader_confirmation_return": leader_confirmation_return,
                "recipient_confirmation_days": recipient_confirmation_days,
                "eligible_recipient_count": eligible_recipient_count,
                "lookback_days": int(lookback_days),
                "threshold": float(threshold),
                "scale": float(scale),
                "max_asset_weight": float(max_asset_weight),
                "trimmed": trimmed,
                "redistributed_weight": redistributed,
                "cash_weight": cash_weight,
                "gross_before": float(target.sum()),
                "gross_after": float(output.sum()),
            }
        )
    return adjusted, pd.DataFrame(audit_rows)


def trim_extreme_run_single_leader_skip_and_redistribute(
    long_targets: Mapping[pd.Timestamp, pd.Series],
    prices: pd.DataFrame,
    *,
    lookback_days: int,
    threshold: float,
    scale: float,
    skip_scale: float = 1.0,
    max_asset_weight: float,
    recipient_confirmation_days: int | None = None,
    skip_if_confirmation_negative_days: int | None = None,
    skip_negative_confirmation_above_ma_days: int | None = None,
    skip_negative_confirmation_min_daily_return: float | None = None,
    skip_negative_confirmation_regime: pd.Series | None = None,
) -> tuple[dict[pd.Timestamp, pd.Series], pd.DataFrame]:
    """Compose the LS51 skip state with the LS45 recipient redistribution.

    The skip branch keeps the original leader target and therefore does not
    redistribute anything.  Every non-skipped trim uses the frozen LS45
    recipient rule.  This keeps both mechanisms independently auditable.
    """
    skipped, skip_audit = trim_extreme_run_single_leader(
        long_targets,
        prices,
        lookback_days=lookback_days,
        threshold=threshold,
        scale=scale,
        skip_scale=skip_scale,
        skip_if_confirmation_negative_days=skip_if_confirmation_negative_days,
        skip_negative_confirmation_above_ma_days=skip_negative_confirmation_above_ma_days,
        skip_negative_confirmation_min_daily_return=(
            skip_negative_confirmation_min_daily_return
        ),
        skip_negative_confirmation_regime=skip_negative_confirmation_regime,
    )
    redistributed, redistribute_audit = trim_extreme_run_single_leader_redistribute(
        long_targets,
        prices,
        lookback_days=lookback_days,
        threshold=threshold,
        scale=scale,
        max_asset_weight=max_asset_weight,
        recipient_confirmation_days=recipient_confirmation_days,
    )
    skip_rows = skip_audit.set_index("date")
    combined = redistribute_audit.copy()
    combined["skipped_negative_confirmation"] = combined["date"].map(
        skip_rows["skipped_negative_confirmation"]
    ).fillna(False).astype(bool)
    combined["confirmation_return"] = combined["date"].map(
        skip_rows["confirmation_return"]
    )
    combined["confirmation_daily_return"] = combined["date"].map(
        skip_rows["confirmation_daily_return"]
    )
    combined["skip_scale"] = combined["date"].map(skip_rows["skip_scale"])
    combined["skip_negative_confirmation_regime_active"] = combined["date"].map(
        skip_rows["skip_negative_confirmation_regime_active"]
    ).fillna(False).astype(bool)
    combined["skip_negative_confirmation_above_ma_active"] = combined["date"].map(
        skip_rows["skip_negative_confirmation_above_ma_active"]
    ).fillna(False).astype(bool)
    combined["applied_rule"] = ""
    result: dict[pd.Timestamp, pd.Series] = {}
    for row_index, row in combined.iterrows():
        date = _as_utc(row["date"])
        skipped_confirmation = bool(row["skipped_negative_confirmation"])
        target = skipped[date] if skipped_confirmation else redistributed[date]
        result[date] = target

        # The combined row must describe the target that was actually used,
        # not the counterfactual redistribution branch that was discarded.
        leader = str(row["leader"]) if str(row["leader"]) else ""
        leader_weight_after = float(target.get(leader, 0.0)) if leader else 0.0
        combined.at[row_index, "leader_weight_after"] = leader_weight_after
        combined.at[row_index, "gross_after"] = float(target.sum())
        if skipped_confirmation:
            partial_skip = leader_weight_after < float(row["leader_weight_before"]) - 1e-15
            combined.at[row_index, "applied_rule"] = (
                "partial_skip_negative_confirmation"
                if partial_skip
                else "skip_negative_confirmation"
            )
            combined.at[row_index, "trimmed"] = partial_skip
            combined.at[row_index, "eligible_recipient_count"] = 0
            combined.at[row_index, "redistributed_weight"] = 0.0
            combined.at[row_index, "cash_weight"] = (
                max(0.0, float(row["gross_before"]) - float(target.sum()))
                if partial_skip
                else 0.0
            )
        elif bool(row["trimmed"]):
            combined.at[row_index, "applied_rule"] = "trim_redistribute"
        else:
            combined.at[row_index, "applied_rule"] = "no_trim"
    return result, combined


def trim_extreme_run_single_leader_breakdown_exit(
    long_targets: Mapping[pd.Timestamp, pd.Series],
    prices: pd.DataFrame,
    *,
    lookback_days: int,
    threshold: float,
    scale: float,
    confirmation_days: int,
) -> tuple[dict[pd.Timestamp, pd.Series], pd.DataFrame]:
    """Fully exit an extreme leader only when short-term momentum has broken.

    The frozen LS22 rule still triggers on the ``lookback_days`` extreme run.
    If the leader's shorter ``confirmation_days`` return is negative, the leg
    is closed rather than halved; otherwise the original scale is retained.
    Missing confirmation prices fail safe to the original half-trim rule.
    """
    if lookback_days < 1:
        raise ValueError("lookback_days must be positive")
    if not np.isfinite(threshold) or threshold <= 0.0:
        raise ValueError("threshold must be positive and finite")
    if not np.isfinite(scale) or not 0.0 < scale < 1.0:
        raise ValueError("scale must be finite and in (0, 1)")
    if confirmation_days < 1:
        raise ValueError("confirmation_days must be positive")

    price_frame = prices.copy()
    price_frame.index = _as_utc_index(price_frame.index)
    price_frame = price_frame[~price_frame.index.duplicated(keep="last")].sort_index()

    adjusted: dict[pd.Timestamp, pd.Series] = {}
    audit_rows: list[dict[str, object]] = []
    for raw_date, raw_target in sorted(long_targets.items()):
        date = _as_utc(raw_date)
        target = pd.to_numeric(pd.Series(raw_target), errors="coerce")
        target.index = target.index.astype(str)
        if target.isna().any() or not np.isfinite(target.to_numpy(dtype=float)).all():
            raise ValueError("long target weights must be finite")
        if (target < 0.0).any():
            raise ValueError("long target weights must be non-negative")
        target = target[target > 1e-15].astype(float).sort_index()

        leader = (
            _select_target_leader(
                target,
                price_frame,
                date,
                lookback_days=lookback_days,
            )
            if not target.empty
            else ""
        )
        leader_weight_before = float(target.loc[leader]) if leader else 0.0
        trailing_return = float("nan")
        confirmation_return = float("nan")
        applied_scale = 1.0
        trimmed = False
        full_exit = False
        freed_weight = 0.0
        output = target.copy()
        if leader:
            base_cutoff = date - pd.Timedelta(days=lookback_days)
            candidates = price_frame.index[price_frame.index <= base_cutoff]
            if (
                leader in price_frame.columns
                and date in price_frame.index
                and not candidates.empty
            ):
                base_date = pd.Timestamp(candidates[-1])
                base_price = float(pd.to_numeric(price_frame.at[base_date, leader], errors="coerce"))
                current_price = float(pd.to_numeric(price_frame.at[date, leader], errors="coerce"))
                if (
                    np.isfinite(base_price)
                    and np.isfinite(current_price)
                    and base_price > 0.0
                    and current_price > 0.0
                ):
                    trailing_return = current_price / base_price - 1.0
                    if trailing_return >= threshold:
                        trimmed = True
                        confirmation_cutoff = date - pd.Timedelta(days=confirmation_days)
                        confirmation_candidates = price_frame.index[
                            price_frame.index <= confirmation_cutoff
                        ]
                        if not confirmation_candidates.empty:
                            confirmation_base_date = pd.Timestamp(
                                confirmation_candidates[-1]
                            )
                            confirmation_base_price = float(
                                pd.to_numeric(
                                    price_frame.at[confirmation_base_date, leader],
                                    errors="coerce",
                                )
                            )
                            if confirmation_base_price > 0.0:
                                confirmation_return = (
                                    current_price / confirmation_base_price - 1.0
                                )
                        full_exit = bool(
                            np.isfinite(confirmation_return)
                            and confirmation_return < 0.0
                        )
                        applied_scale = 0.0 if full_exit else float(scale)
                        output.loc[leader] = leader_weight_before * applied_scale
                        freed_weight = leader_weight_before - float(output.loc[leader])

        adjusted[date] = output
        audit_rows.append(
            {
                "date": date,
                "leader": leader,
                "leader_weight_before": leader_weight_before,
                "leader_weight_after": float(output.get(leader, 0.0)) if leader else 0.0,
                "trailing_return": trailing_return,
                "confirmation_return": confirmation_return,
                "confirmation_days": int(confirmation_days),
                "lookback_days": int(lookback_days),
                "threshold": float(threshold),
                "scale": float(scale),
                "applied_scale": applied_scale,
                "trimmed": trimmed,
                "full_exit": full_exit,
                "freed_weight": freed_weight,
                "gross_before": float(target.sum()),
                "gross_after": float(output.sum()),
            }
        )
    return adjusted, pd.DataFrame(audit_rows)


def trim_extreme_run_single_leader_stateful(
    long_targets: Mapping[pd.Timestamp, pd.Series],
    prices: pd.DataFrame,
    *,
    lookback_days: int,
    threshold: float,
    scale: float,
    release_at_threshold: bool = False,
) -> tuple[dict[pd.Timestamp, pd.Series], pd.DataFrame]:
    """Keep one leader at half weight until its lock is released.

    The first time the largest long leg has an extreme trailing run, its
    current target is scaled by ``scale``.  While the same asset remains the
    largest target, the lock stays active and caps it at ``scale`` times each
    new H5 target; the trim is not applied again.  A leader change or an empty
    target starts a new spell.  With ``release_at_threshold``, a finite
    trailing return below the trigger releases the lock and permits a later
    re-trigger; missing prices cannot initiate or release a lock.
    """
    if lookback_days < 1:
        raise ValueError("lookback_days must be positive")
    if not np.isfinite(threshold) or threshold <= 0.0:
        raise ValueError("threshold must be positive and finite")
    if not np.isfinite(scale) or not 0.0 < scale < 1.0:
        raise ValueError("scale must be finite and in (0, 1)")

    price_frame = prices.copy()
    price_frame.index = _as_utc_index(price_frame.index)
    price_frame = price_frame.sort_index()

    adjusted: dict[pd.Timestamp, pd.Series] = {}
    audit_rows: list[dict[str, object]] = []
    locked_leader: str | None = None
    previous_leader: str | None = None
    for raw_date, raw_target in sorted(long_targets.items()):
        date = _as_utc(raw_date)
        target = pd.to_numeric(pd.Series(raw_target), errors="coerce")
        target.index = target.index.astype(str)
        if target.isna().any() or not np.isfinite(target.to_numpy(dtype=float)).all():
            raise ValueError("long target weights must be finite")
        if (target < 0.0).any():
            raise ValueError("long target weights must be non-negative")
        target = target[target > 1e-15].astype(float).sort_index()

        leader = (
            _select_target_leader(
                target,
                price_frame,
                date,
                lookback_days=lookback_days,
            )
            if not target.empty
            else ""
        )
        leader_changed = leader != previous_leader
        if leader_changed:
            locked_leader = None

        leader_weight_before = float(target.get(leader, 0.0)) if leader else 0.0
        trailing_return = float("nan")
        initiated = False
        released = False
        output = target.copy()
        if leader:
            base_cutoff = date - pd.Timedelta(days=lookback_days)
            candidates = price_frame.index[price_frame.index <= base_cutoff]
            if (
                leader in price_frame.columns
                and date in price_frame.index
                and not candidates.empty
            ):
                base_date = pd.Timestamp(candidates[-1])
                base_price = float(
                    pd.to_numeric(price_frame.at[base_date, leader], errors="coerce")
                )
                current_price = float(
                    pd.to_numeric(price_frame.at[date, leader], errors="coerce")
                )
                if (
                    np.isfinite(base_price)
                    and np.isfinite(current_price)
                    and base_price > 0.0
                    and current_price > 0.0
                ):
                    trailing_return = current_price / base_price - 1.0

            if locked_leader == leader:
                if (
                    release_at_threshold
                    and np.isfinite(trailing_return)
                    and trailing_return < threshold
                ):
                    locked_leader = None
                    released = True
                else:
                    output.loc[leader] = leader_weight_before * float(scale)
            elif np.isfinite(trailing_return) and trailing_return >= threshold:
                output.loc[leader] = leader_weight_before * float(scale)
                locked_leader = leader
                initiated = True

        locked = bool(leader and locked_leader == leader)
        audit_rows.append(
            {
                "date": date,
                "leader": leader,
                "leader_changed": leader_changed,
                "leader_weight_before": leader_weight_before,
                "leader_weight_after": float(output.get(leader, 0.0)) if leader else 0.0,
                "trailing_return": trailing_return,
                "lookback_days": int(lookback_days),
                "threshold": float(threshold),
                "scale": float(scale),
                "trimmed": initiated,
                "released": released,
                "locked": locked,
                "gross_before": float(target.sum()),
                "gross_after": float(output.sum()),
            }
        )
        adjusted[date] = output
        previous_leader = leader or None
    return adjusted, pd.DataFrame(audit_rows)


def bear_regime(
    btc_close: pd.Series,
    *,
    ma_window: int = 200,
    return_window: int = 30,
) -> pd.Series:
    """Return ``BTC below its MA and negative over the lookback`` per day."""
    if ma_window < 2:
        raise ValueError("ma_window must be at least 2")
    if return_window < 1:
        raise ValueError("return_window must be positive")
    close = pd.to_numeric(btc_close, errors="coerce").sort_index()
    close.index = _as_utc_index(close.index)
    moving_average = close.rolling(ma_window, min_periods=ma_window).mean()
    trailing = close / close.shift(return_window) - 1.0
    return ((close < moving_average) & (trailing < 0.0)).fillna(False)


class _PreparedUniverse:
    """Pre-indexed point-in-time universe snapshots for fast O(log N) lookup."""

    def __init__(self, universe: pd.DataFrame) -> None:
        self._universe = universe
        if universe.empty:
            self._dates_ns = np.empty(0, dtype=np.int64)
            self._members_by_pos: list[set[str]] = []
            self._slices_by_pos: list[pd.DataFrame] = []
            return
        reb_idx = _as_utc_index(pd.Index(universe["rebalance_date"]))
        reb_ns = reb_idx.as_unit("ns").asi8
        order = np.argsort(reb_ns, kind="mergesort")
        sorted_ns = reb_ns[order]
        unique_ns, starts = np.unique(sorted_ns, return_index=True)
        self._dates_ns = unique_ns
        coin_series = universe["coin_id"]
        has_rank = "universe_rank" in universe.columns
        members_by_pos: list[set[str]] = []
        slices_by_pos: list[pd.DataFrame] = []
        n_total = len(sorted_ns)
        for idx_pos in range(len(unique_ns)):
            lo = int(starts[idx_pos])
            hi = int(starts[idx_pos + 1]) if idx_pos + 1 < len(unique_ns) else n_total
            row_positions = order[lo:hi]
            sub_coins = coin_series.iloc[row_positions].dropna().astype(str)
            members_by_pos.append(set(sub_coins.tolist()))
            if has_rank:
                slices_by_pos.append(universe.iloc[row_positions])
        self._members_by_pos = members_by_pos
        self._slices_by_pos = slices_by_pos

    def members_at(self, date: pd.Timestamp) -> set[str]:
        if len(self._dates_ns) == 0:
            return set()
        pos = int(np.searchsorted(self._dates_ns, date.value, side="right")) - 1
        if pos < 0:
            return set()
        return set(self._members_by_pos[pos])

    def short_pool_members(
        self, date: pd.Timestamp, *, short_universe: str
    ) -> set[str]:
        if short_universe == "top20":
            return self.members_at(date)
        if "universe_rank" not in self._universe.columns:
            raise ValueError("a wider short universe requires universe_rank")
        if len(self._dates_ns) == 0:
            return set()
        pos = int(np.searchsorted(self._dates_ns, date.value, side="right")) - 1
        if pos < 0:
            return set()
        snapshot = self._slices_by_pos[pos]
        rank_column = (
            "original_rank"
            if short_universe == "21-50" and "original_rank" in snapshot.columns
            else "universe_rank"
        )
        ranks = pd.to_numeric(snapshot[rank_column], errors="coerce")
        if ranks.isna().any():
            raise ValueError(f"short universe contains an invalid {rank_column}")
        if short_universe == "top50":
            filtered = snapshot.loc[ranks <= 50, "coin_id"]
        else:
            filtered = snapshot.loc[(ranks >= 21) & (ranks <= 50), "coin_id"]
        return {str(value) for value in filtered.dropna().astype(str)}


class _PreparedPrices:
    """Pre-indexed daily price matrix for fast cross-sectional return ranking."""

    def __init__(self, prices: pd.DataFrame) -> None:
        idx = _as_utc_index(prices.index)
        if idx.has_duplicates:
            self._has_duplicates = True
            frame = prices.copy()
            frame.index = idx
            self._fallback_frame = frame.sort_index()
            self._idx_ns = np.empty(0, dtype=np.int64)
            self._mat = np.empty((0, 0), dtype=np.float64)
            self._col_map: dict[str, int] = {}
            return
        self._has_duplicates = False
        self._fallback_frame = prices
        if not idx.is_monotonic_increasing:
            order = np.argsort(idx.as_unit("ns").asi8, kind="mergesort")
            sub = prices.iloc[order]
            idx = idx[order]
        else:
            sub = prices
        self._idx_ns = idx.as_unit("ns").asi8
        if all(
            pd.api.types.is_numeric_dtype(dtype) and not pd.api.types.is_bool_dtype(dtype)
            for dtype in sub.dtypes
        ):
            self._mat = sub.to_numpy(dtype=np.float64, copy=False)
        else:
            self._mat = sub.apply(pd.to_numeric, errors="coerce").to_numpy(
                dtype=np.float64, copy=False
            )
        self._col_map = {
            str(col): col_pos for col_pos, col in enumerate(sub.columns)
        }

    def ranked_weakest(
        self,
        prepared_universe: _PreparedUniverse,
        date: pd.Timestamp,
        *,
        eligible: Set[str] | None = None,
        exclude: Set[str] | None = None,
        lookback: int = 30,
        short_universe: str = "top20",
    ) -> list[str]:
        if lookback < 1:
            raise ValueError("lookback must be positive")
        if short_universe not in {"top20", "top50", "21-50"}:
            raise ValueError(f"unsupported short_universe: {short_universe}")
        members = prepared_universe.short_pool_members(
            date, short_universe=short_universe
        )
        if eligible is not None:
            eligible_folded = {str(value).casefold() for value in eligible}
            members = {
                member for member in members if member.casefold() in eligible_folded
            }
        if exclude:
            excluded_folded = {str(value).casefold() for value in exclude}
            members = {
                member
                for member in members
                if member.casefold() not in excluded_folded
            }
        if not members:
            return []
        if self._has_duplicates:
            price_frame = self._fallback_frame
            if date not in price_frame.index:
                return []
            base_date = date - pd.Timedelta(days=lookback)
            if base_date not in price_frame.index:
                candidates = price_frame.index[price_frame.index <= base_date]
                if candidates.empty:
                    return []
                base_date = candidates[-1]
            sorted_members = sorted(members)
            current = pd.to_numeric(
                price_frame.loc[date].reindex(sorted_members), errors="coerce"
            )
            base = pd.to_numeric(
                price_frame.loc[base_date].reindex(sorted_members), errors="coerce"
            )
            trailing = (current / base - 1.0).replace([np.inf, -np.inf], np.nan).dropna()
            if trailing.empty:
                return []
            return [str(value) for value in trailing.sort_values(kind="stable").index]

        d_ns = date.value
        pos = int(np.searchsorted(self._idx_ns, d_ns))
        if pos >= len(self._idx_ns) or self._idx_ns[pos] != d_ns:
            return []
        base_target_ns = (date - pd.Timedelta(days=lookback)).value
        bpos = int(np.searchsorted(self._idx_ns, base_target_ns, side="right")) - 1
        if bpos < 0:
            return []
        sorted_members = sorted(members)
        valid_names: list[str] = []
        valid_rets: list[float] = []
        row_curr = self._mat[pos]
        row_base = self._mat[bpos]
        with np.errstate(divide="ignore", invalid="ignore"):
            for name in sorted_members:
                col_pos = self._col_map.get(name)
                if col_pos is None:
                    continue
                curr_v = float(row_curr[col_pos])
                base_v = float(row_base[col_pos])
                ret_v = curr_v / base_v - 1.0
                if np.isfinite(ret_v):
                    valid_names.append(name)
                    valid_rets.append(ret_v)
        if not valid_rets:
            return []
        order = np.argsort(np.asarray(valid_rets, dtype=np.float64), kind="mergesort")
        return [valid_names[int(idx_i)] for idx_i in order]


class _PreparedFunding:
    """Pre-indexed funding settlements per asset for O(log N) window queries."""

    def __init__(self, funding_rates: pd.DataFrame | None) -> None:
        self._empty = funding_rates is None or funding_rates.empty
        self._exact_cols: dict[str, tuple[np.ndarray, np.ndarray]] = {}
        self._folded_cols: dict[str, list[str]] = {}
        self._raw_cols_folded: dict[str, list[tuple[np.ndarray, np.ndarray]]] = {}
        if self._empty or funding_rates is None:
            return
        idx = _as_utc_index(funding_rates.index)
        raw_ns = idx.as_unit("ns").asi8
        dedup_needed = idx.has_duplicates or not idx.is_monotonic_increasing
        if dedup_needed:
            dedup_frame = funding_rates.copy()
            dedup_frame.index = idx
            dedup_frame = dedup_frame[~dedup_frame.index.duplicated(keep="last")].sort_index()
            dedup_ns = dedup_frame.index.as_unit("ns").asi8
        else:
            dedup_frame = funding_rates
            dedup_ns = raw_ns
        raw_order = (
            np.argsort(raw_ns, kind="mergesort")
            if not idx.is_monotonic_increasing
            else None
        )
        sorted_raw_ns = raw_ns[raw_order] if raw_order is not None else raw_ns

        for raw_col in dedup_frame.columns:
            col_name = str(raw_col)
            self._folded_cols.setdefault(col_name.casefold(), []).append(col_name)
            vals_s = pd.to_numeric(dedup_frame[raw_col], errors="coerce")
            arr = vals_s.to_numpy(dtype=np.float64, copy=False)
            mask = ~np.isnan(arr)
            self._exact_cols[col_name] = (
                dedup_ns[mask].copy(),
                arr[mask].copy(),
            )
            if idx.has_duplicates:
                raw_s = pd.to_numeric(funding_rates[raw_col], errors="coerce")
                raw_arr = raw_s.to_numpy(dtype=np.float64, copy=False)
                if raw_order is not None:
                    raw_arr = raw_arr[raw_order]
                rmask = ~np.isnan(raw_arr)
                raw_pair = (sorted_raw_ns[rmask].copy(), raw_arr[rmask].copy())
            else:
                raw_pair = self._exact_cols[col_name]
            self._raw_cols_folded.setdefault(col_name.casefold(), []).append(raw_pair)

    def resolve_dedup_pair(self, asset: str) -> tuple[np.ndarray, np.ndarray] | None:
        if self._empty:
            return None
        requested = str(asset)
        if requested in self._exact_cols:
            return self._exact_cols[requested]
        matches = self._folded_cols.get(requested.casefold(), [])
        if len(matches) != 1:
            return None
        return self._exact_cols[matches[0]]

    def resolve_window_pair(self, asset: str) -> tuple[np.ndarray, np.ndarray] | None:
        if self._empty:
            return None
        pairs = self._raw_cols_folded.get(str(asset).casefold(), [])
        if len(pairs) != 1:
            return None
        return pairs[0]

    def filter_ok(
        self,
        asset: str,
        *,
        as_of: pd.Timestamp,
        threshold: float = -0.0001,
        lookback: int = 3,
    ) -> bool:
        pair = self.resolve_dedup_pair(asset)
        if pair is None:
            return False
        ts_ns, vals = pair
        right = int(np.searchsorted(ts_ns, as_of.value, side="right"))
        if right < lookback:
            return False
        return bool(float(vals[right - lookback : right].mean()) > float(threshold))

    def mean_window(
        self,
        asset: str,
        *,
        as_of: pd.Timestamp,
        lookback_days: int = 7,
        min_settlements: int = 1,
    ) -> float | None:
        pair = self.resolve_window_pair(asset)
        if pair is None:
            return None
        ts_ns, vals = pair
        end_ns = as_of.value
        start_ns = (as_of - pd.Timedelta(days=lookback_days)).value
        lo = int(np.searchsorted(ts_ns, start_ns, side="left"))
        hi = int(np.searchsorted(ts_ns, end_ns, side="right"))
        if hi - lo < min_settlements:
            return None
        return float(vals[lo:hi].mean())

    def rank_percentile(
        self,
        prepared_universe: _PreparedUniverse,
        asset: str,
        *,
        as_of: pd.Timestamp,
        eligible: Set[str] | None,
        lookback_days: int = 7,
        min_assets: int = 5,
    ) -> float | None:
        if self._empty:
            return None
        members = prepared_universe.members_at(as_of)
        if eligible is not None:
            eligible_folded = {str(value).casefold() for value in eligible}
            members = {
                member for member in members if member.casefold() in eligible_folded
            }
        if not members:
            return None
        means: dict[str, float] = {}
        for member in members:
            mean_val = self.mean_window(member, as_of=as_of, lookback_days=lookback_days)
            if mean_val is not None:
                means[member] = mean_val
        requested = next(
            (member for member in means if member.casefold() == str(asset).casefold()),
            None,
        )
        if requested is None or len(means) < min_assets:
            return None
        return float(pd.Series(means, dtype=float).rank(pct=True)[requested])


def normalize_funding_rates_to_daily_carry(
    funding_rates: pd.DataFrame | None,
    declared_intervals_hours: Mapping[str, float] | None = None,
    *,
    default_interval_hours: float = 8.0,
) -> pd.DataFrame:
    """Scale each funding print to a 24h daily carry rate using historical cadence."""
    if not np.isfinite(default_interval_hours) or default_interval_hours <= 0.0:
        raise ValueError("default_interval_hours must be positive and finite")
    if funding_rates is None or funding_rates.empty:
        return pd.DataFrame() if funding_rates is None else funding_rates.copy()
    from atlas20.derivatives.funding_cadence import effective_historical_interval_hours

    frame = funding_rates.copy()
    frame.index = _as_utc_index(frame.index)
    frame = frame[~frame.index.duplicated(keep="last")].sort_index()
    intervals = {
        str(asset): float(hours)
        for asset, hours in (declared_intervals_hours or {}).items()
        if pd.notna(hours) and np.isfinite(float(hours)) and float(hours) > 0.0
    }
    scaled_cols: dict[str, pd.Series] = {}
    for raw_col in frame.columns:
        col = str(raw_col)
        series = pd.to_numeric(frame[raw_col], errors="coerce").dropna()
        if series.empty:
            continue
        declared = intervals.get(col)
        if declared is None:
            for cand, val in intervals.items():
                if cand.casefold() == col.casefold():
                    declared = val
                    break
        if declared is None:
            declared = float(default_interval_hours)
        times = pd.DatetimeIndex(series.index)
        active_intervals = np.array(
            [
                effective_historical_interval_hours(
                    times,
                    pos,
                    declared_interval_hours=declared,
                )
                for pos in range(len(times))
            ],
            dtype=np.float64,
        )
        daily_rate = series.to_numpy(dtype=np.float64) * (24.0 / active_intervals)
        scaled_cols[col] = pd.Series(daily_rate, index=times, dtype=np.float64)
    if not scaled_cols:
        return pd.DataFrame(index=frame.index)
    return pd.DataFrame(scaled_cols).sort_index()


def build_short_episode_block_windows(
    bear_schedule: Mapping[pd.Timestamp, pd.Series],
    exit_schedule: Mapping[pd.Timestamp, pd.Series],
    *,
    execution_hour: int = 1,
    execution_minute: int = 0,
    bear_rebalance_days: int = 7,
    exit_holding_days: int = 21,
) -> tuple[tuple[str, pd.Timestamp, pd.Timestamp], ...]:
    """Build stop-reentry block windows for bear (7D) and H5-exit (21D) episodes."""
    if bear_rebalance_days < 1:
        raise ValueError("bear_rebalance_days must be positive")
    if exit_holding_days < 1:
        raise ValueError("exit_holding_days must be positive")
    if not 0 <= execution_hour <= 23:
        raise ValueError("execution_hour must be in [0, 23]")
    if not 0 <= execution_minute <= 59:
        raise ValueError("execution_minute must be in [0, 59]")

    exec_offset = pd.Timedelta(
        days=1,
        hours=int(execution_hour),
        minutes=int(execution_minute),
    )
    windows: list[tuple[str, pd.Timestamp, pd.Timestamp]] = []
    for raw_date, target in sorted(bear_schedule.items(), key=lambda item: _as_utc(item[0])):
        day = _as_utc(raw_date).normalize()
        start_ts = day + exec_offset
        end_ts = start_ts + pd.Timedelta(days=int(bear_rebalance_days))
        for asset, weight in target.items():
            if float(weight) > 1e-15:
                windows.append((str(asset), start_ts, end_ts))

    prev_exit_assets: set[str] = set()
    for raw_date, target in sorted(exit_schedule.items(), key=lambda item: _as_utc(item[0])):
        day = _as_utc(raw_date).normalize()
        current_exit_assets = {
            str(asset) for asset, weight in target.items() if float(weight) > 1e-15
        }
        for asset in sorted(current_exit_assets - prev_exit_assets):
            start_ts = day + exec_offset
            end_ts = start_ts + pd.Timedelta(days=int(exit_holding_days))
            windows.append((asset, start_ts, end_ts))
        prev_exit_assets = current_exit_assets

    return tuple(sorted(windows, key=lambda item: (item[0], item[1], item[2])))


def funding_filter(
    funding_rates: pd.DataFrame | None,
    asset: str,
    *,
    as_of: pd.Timestamp,
    threshold: float = -0.0001,
    lookback: int = 3,
) -> bool:
    """Mean of the last ``lookback`` settlements must clear ``threshold``.

    Missing history fails closed.  The filter is intentionally a pure
    point-in-time function: only settlements at or before ``as_of`` are used.
    """
    if lookback < 1:
        raise ValueError("lookback must be positive")
    if funding_rates is None or funding_rates.empty:
        return False
    requested = str(asset)
    column: object | None = requested if requested in funding_rates.columns else None
    if column is None:
        matches = [
            candidate
            for candidate in funding_rates.columns
            if str(candidate).casefold() == requested.casefold()
        ]
        if len(matches) != 1:
            return False
        column = matches[0]
    idx = _as_utc_index(funding_rates.index)
    cutoff = _as_utc(as_of)
    series = funding_rates[column]
    if isinstance(series, pd.DataFrame):
        return False
    if idx.is_monotonic_increasing and not idx.has_duplicates:
        hi = int(idx.searchsorted(cutoff, side="right"))
        if hi < lookback:
            return False
        vals = pd.to_numeric(series.iloc[:hi], errors="coerce").to_numpy(
            dtype=np.float64, copy=False
        )
        valid = vals[~np.isnan(vals)]
        if len(valid) < lookback:
            return False
        return bool(float(valid[-lookback:].mean()) > float(threshold))
    col_series = pd.to_numeric(series, errors="coerce").copy()
    col_series.index = idx
    col_series = col_series[~col_series.index.duplicated(keep="last")].sort_index()
    eligible = col_series.loc[col_series.index <= cutoff].dropna()
    if len(eligible) < lookback:
        return False
    return bool(float(eligible.iloc[-lookback:].mean()) > float(threshold))


def _members_at(universe: pd.DataFrame, as_of: pd.Timestamp) -> set[str]:
    if universe.empty:
        return set()
    reb_idx = _as_utc_index(pd.Index(universe["rebalance_date"]))
    date = _as_utc(as_of)
    coins = universe["coin_id"]
    if reb_idx.is_monotonic_increasing:
        hi = int(reb_idx.searchsorted(date, side="right"))
        if hi <= 0:
            return set()
        target_date = reb_idx[hi - 1]
        lo = int(reb_idx.searchsorted(target_date, side="left"))
        return {str(value) for value in coins.iloc[lo:hi].dropna().astype(str)}
    exact_mask = reb_idx == date
    if bool(exact_mask.any()):
        return {str(value) for value in coins.loc[exact_mask].dropna().astype(str)}
    prior_mask = reb_idx <= date
    if not bool(prior_mask.any()):
        return set()
    latest = reb_idx[prior_mask].max()
    return {str(value) for value in coins.loc[reb_idx == latest].dropna().astype(str)}


def funding_rank_percentile(
    funding_rates: pd.DataFrame | None,
    universe: pd.DataFrame,
    asset: str,
    *,
    as_of: pd.Timestamp,
    eligible: Set[str] | None,
    lookback_days: int = 7,
    min_assets: int = 5,
) -> float | None:
    """Return an asset's PIT Top20 funding percentile, or None if incomplete."""
    if funding_rates is None or funding_rates.empty:
        return None
    if lookback_days < 1:
        raise ValueError("lookback_days must be positive")
    if min_assets < 2:
        raise ValueError("min_assets must be at least two")

    date = _as_utc(as_of)
    members = _members_at(universe, date)
    if eligible is not None:
        eligible_folded = {str(value).casefold() for value in eligible}
        members = {
            member for member in members if member.casefold() in eligible_folded
        }
    if not members:
        return None

    idx = _as_utc_index(funding_rates.index)
    start_date = date - pd.Timedelta(days=lookback_days)
    if idx.is_monotonic_increasing:
        lo = int(idx.searchsorted(start_date, side="left"))
        hi = int(idx.searchsorted(date, side="right"))
        if hi <= lo:
            return None
        window = funding_rates.iloc[lo:hi]
    else:
        mask = (idx <= date) & (idx >= start_date)
        if not bool(mask.any()):
            return None
        window = funding_rates.loc[mask]

    columns_by_fold: dict[str, list[object]] = {}
    for column in window.columns:
        columns_by_fold.setdefault(str(column).casefold(), []).append(column)

    means: dict[str, float] = {}
    for member in members:
        columns = columns_by_fold.get(member.casefold(), [])
        if len(columns) != 1:
            continue
        values = pd.to_numeric(window[columns[0]], errors="coerce").dropna()
        if values.empty:
            continue
        means[member] = float(values.mean())

    requested = next(
        (member for member in means if member.casefold() == str(asset).casefold()),
        None,
    )
    if requested is None or len(means) < min_assets:
        return None
    return float(pd.Series(means, dtype=float).rank(pct=True)[requested])


def funding_mean(
    funding_rates: pd.DataFrame | None,
    asset: str,
    *,
    as_of: pd.Timestamp,
    lookback_days: int = 7,
) -> float | None:
    """Return an asset's mean funding over a point-in-time trailing window."""
    if funding_rates is None or funding_rates.empty:
        return None
    if lookback_days < 1:
        raise ValueError("lookback_days must be positive")

    date = _as_utc(as_of)
    columns = [
        column
        for column in funding_rates.columns
        if str(column).casefold() == str(asset).casefold()
    ]
    if len(columns) != 1:
        return None
    idx = _as_utc_index(funding_rates.index)
    start_date = date - pd.Timedelta(days=lookback_days)
    series = funding_rates[columns[0]]
    if idx.is_monotonic_increasing:
        lo = int(idx.searchsorted(start_date, side="left"))
        hi = int(idx.searchsorted(date, side="right"))
        if hi <= lo:
            return None
        window = series.iloc[lo:hi]
    else:
        mask = (idx <= date) & (idx >= start_date)
        if not bool(mask.any()):
            return None
        window = series.loc[mask]
    values = pd.to_numeric(window, errors="coerce").dropna()
    if values.empty:
        return None
    return float(values.mean())


def tilt_long_targets_away_from_crowded_funding(
    long_targets: Mapping[pd.Timestamp, pd.Series],
    *,
    funding_rates: pd.DataFrame | None,
    universe: pd.DataFrame,
    eligible: Set[str] | None,
    lookback_days: int = 7,
    rank_min: float = 2.0 / 3.0,
    min_assets: int = 5,
    crowded_weight_scale: float = 0.5,
    max_asset_weight: float = 0.60,
) -> tuple[dict[pd.Timestamp, pd.Series], pd.DataFrame]:
    """Halve crowded positive-funding long legs and redistribute within the book."""
    if lookback_days < 1:
        raise ValueError("lookback_days must be positive")
    if not 0.0 < rank_min <= 1.0:
        raise ValueError("rank_min must be in (0, 1]")
    if min_assets < 2:
        raise ValueError("min_assets must be at least two")
    if not 0.0 < crowded_weight_scale < 1.0:
        raise ValueError("crowded_weight_scale must be in (0, 1)")
    if not np.isfinite(max_asset_weight) or max_asset_weight <= 0.0:
        raise ValueError("max_asset_weight must be positive and finite")

    prepared_universe = _PreparedUniverse(universe)
    prepared_funding = _PreparedFunding(funding_rates)
    adjusted: dict[pd.Timestamp, pd.Series] = {}
    audit_rows: list[dict[str, object]] = []
    for raw_date, raw_target in sorted(long_targets.items()):
        date = _as_utc(raw_date)
        target = pd.to_numeric(pd.Series(raw_target), errors="coerce")
        target.index = target.index.astype(str)
        if target.isna().any() or not np.isfinite(target.to_numpy(dtype=float)).all():
            raise ValueError("long target weights must be finite")
        if (target < 0.0).any():
            raise ValueError("long target weights must be non-negative")
        original = target[target > 1e-15].astype(float).sort_index()
        before = float(original.sum())
        crowded: list[str] = []
        for asset in original.index:
            rank = prepared_funding.rank_percentile(
                prepared_universe,
                str(asset),
                as_of=date,
                eligible=eligible,
                lookback_days=lookback_days,
                min_assets=min_assets,
            )
            mean = prepared_funding.mean_window(
                str(asset),
                as_of=date,
                lookback_days=lookback_days,
            )
            if rank is not None and rank >= rank_min and mean is not None and mean > 0.0:
                crowded.append(str(asset))

        next_target = original.copy()
        freed = 0.0
        for asset in crowded:
            reduced = float(next_target.loc[asset]) * float(crowded_weight_scale)
            freed += float(next_target.loc[asset]) - reduced
            next_target.loc[asset] = reduced

        redistributed = 0.0
        recipients = [asset for asset in next_target.index if asset not in set(crowded)]
        if freed > 0.0 and recipients:
            active = pd.Series(
                {asset: float(next_target.loc[asset]) for asset in recipients},
                dtype=float,
            )
            remaining = freed
            while remaining > 1e-15 and not active.empty:
                share = active / float(active.sum())
                proposed = next_target.loc[active.index] + remaining * share
                over = proposed > float(max_asset_weight) + 1e-15
                if not bool(over.any()):
                    next_target.loc[active.index] = proposed
                    redistributed += remaining
                    remaining = 0.0
                    break
                capped_assets = list(proposed.index[over])
                for asset in capped_assets:
                    room = max(
                        0.0,
                        float(max_asset_weight) - float(next_target.loc[asset]),
                    )
                    if room > 1e-15:
                        next_target.loc[asset] += room
                        redistributed += room
                        remaining -= room
                active = active.drop(capped_assets)

        next_target = next_target[next_target > 1e-15].sort_index()
        adjusted[date] = next_target
        audit_rows.append(
            {
                "date": date,
                "holdings": int(len(original)),
                "crowded_legs": int(len(crowded)),
                "crowded_assets": "|".join(crowded),
                "target_gross_before": before,
                "target_gross_after": float(next_target.sum()),
                "freed_weight": float(freed),
                "redistributed_weight": float(redistributed),
                "cash_weight": float(freed - redistributed),
            }
        )
    return adjusted, pd.DataFrame(audit_rows)


def build_cross_sectional_reversal_pair_schedule(
    prices: pd.DataFrame,
    universe: pd.DataFrame,
    h5_targets: Mapping[pd.Timestamp, pd.Series],
    *,
    calendar: Iterable[pd.Timestamp],
    eligible: Set[str] | None,
    trade_available: Callable[[str, pd.Timestamp], bool] | None = None,
    lookback: int = 28,
    rebalance_days: int = 28,
    count: int = 4,
    per_asset_weight: float = 0.025,
    min_assets: int = 8,
    anchor: object | None = None,
) -> dict[pd.Timestamp, pd.Series]:
    """Build a monthly 28D loser-long / winner-short reversal sleeve."""
    if lookback < 1:
        raise ValueError("lookback must be positive")
    if rebalance_days < 1:
        raise ValueError("rebalance_days must be positive")
    if count < 1:
        raise ValueError("count must be positive")
    if min_assets < 2 * count:
        raise ValueError("min_assets must be at least two times count")
    if not np.isfinite(per_asset_weight) or per_asset_weight <= 0.0:
        raise ValueError("per_asset_weight must be positive and finite")

    evaluation_dates = sorted({_as_utc(value) for value in calendar})
    if not evaluation_dates:
        return {}
    rebalance_anchor = _as_utc(anchor) if anchor is not None else evaluation_dates[0]

    normalized_h5: dict[pd.Timestamp, pd.Series] = {}
    for raw_date, raw_target in h5_targets.items():
        date = _as_utc(raw_date)
        target = pd.to_numeric(pd.Series(raw_target), errors="coerce")
        target.index = target.index.astype(str)
        if target.isna().any() or not np.isfinite(target.to_numpy(dtype=float)).all():
            raise ValueError("h5 target weights must be finite")
        if (target < 0.0).any():
            raise ValueError("h5 target weights must be non-negative")
        normalized_h5[date] = target.astype(float)
    h5_dates = sorted(normalized_h5)

    prepared_prices = _PreparedPrices(prices)
    prepared_universe = _PreparedUniverse(universe)
    schedule: dict[pd.Timestamp, pd.Series] = {}
    long_weights = pd.Series(dtype=float)
    cursor = 0
    for date in evaluation_dates:
        while cursor < len(h5_dates) and h5_dates[cursor] <= date:
            long_weights = normalized_h5[h5_dates[cursor]]
            cursor += 1
        if date < rebalance_anchor:
            continue
        if (date.normalize() - rebalance_anchor.normalize()).days % rebalance_days:
            continue

        held = {
            str(asset).casefold()
            for asset in long_weights.loc[long_weights > 1e-15].index
        }
        ranked = prepared_prices.ranked_weakest(
            prepared_universe,
            date,
            eligible=eligible,
            exclude=held,
            lookback=lookback,
        )
        investable = [
            asset
            for asset in ranked
            if trade_available is None or trade_available(asset, date)
        ]
        if len(investable) < max(min_assets, 2 * count):
            schedule[date] = pd.Series(dtype=float)
            continue
        losers = investable[:count]
        winners = investable[-count:]
        weights = pd.Series(
            {
                **{asset: float(per_asset_weight) for asset in losers},
                **{asset: -float(per_asset_weight) for asset in winners},
            },
            dtype=float,
        ).sort_index()
        schedule[date] = weights
    return schedule



def build_cross_sectional_residual_momentum_schedule(
    prices: pd.DataFrame,
    universe: pd.DataFrame,
    h5_targets: Mapping[pd.Timestamp, pd.Series],
    *,
    calendar: Iterable[pd.Timestamp],
    eligible: Set[str] | None,
    trade_available: Callable[[str, pd.Timestamp], bool] | None = None,
    market_asset: str = "bitcoin",
    beta_lookback_days: int = 60,
    min_beta_observations: int = 45,
    momentum_lookback_days: int = 28,
    skip_days: int = 0,
    rebalance_days: int = 28,
    count: int = 4,
    per_asset_weight: float = 0.025,
    min_assets: int = 8,
    anchor: object | None = None,
    direction: int = 1,
) -> dict[pd.Timestamp, pd.Series]:
    """Build a monthly residual-momentum or residual-reversal sleeve.

    Residual returns are measured against the configured market asset with a
    point-in-time rolling beta. The signal sums residual daily log returns over
    the requested formation window and can skip the most recent observations,
    as in the classic 12-1 residual-momentum construction. It does not use
    returns after ``date``.
    """
    if beta_lookback_days < 2:
        raise ValueError("beta_lookback_days must be at least two")
    if not 2 <= min_beta_observations <= beta_lookback_days:
        raise ValueError("min_beta_observations must be between two and beta_lookback_days")
    if momentum_lookback_days < 1:
        raise ValueError("momentum_lookback_days must be positive")
    if skip_days < 0:
        raise ValueError("skip_days must be non-negative")
    if direction not in (-1, 1):
        raise ValueError("direction must be -1 or 1")
    if rebalance_days < 1:
        raise ValueError("rebalance_days must be positive")
    if count < 1:
        raise ValueError("count must be positive")
    if min_assets < 2 * count:
        raise ValueError("min_assets must be at least two times count")
    if not np.isfinite(per_asset_weight) or per_asset_weight <= 0.0:
        raise ValueError("per_asset_weight must be positive and finite")

    evaluation_dates = sorted({_as_utc(value) for value in calendar})
    if not evaluation_dates:
        return {}
    rebalance_anchor = _as_utc(anchor) if anchor is not None else evaluation_dates[0]

    normalized_h5: dict[pd.Timestamp, pd.Series] = {}
    for raw_date, raw_target in h5_targets.items():
        date = _as_utc(raw_date)
        target = pd.to_numeric(pd.Series(raw_target), errors="coerce")
        target.index = target.index.astype(str)
        if target.isna().any() or not np.isfinite(target.to_numpy(dtype=float)).all():
            raise ValueError("h5 target weights must be finite")
        if (target < 0.0).any():
            raise ValueError("h5 target weights must be non-negative")
        normalized_h5[date] = target.astype(float)
    h5_dates = sorted(normalized_h5)

    price_frame = prices.copy()
    price_frame.index = _as_utc_index(price_frame.index)
    price_frame = price_frame[~price_frame.index.duplicated(keep="last")].sort_index()
    market_columns = [
        column
        for column in price_frame.columns
        if str(column).casefold() == str(market_asset).casefold()
    ]
    market_column = market_columns[0] if len(market_columns) == 1 else None

    schedule: dict[pd.Timestamp, pd.Series] = {}
    long_weights = pd.Series(dtype=float)
    cursor = 0
    for date in evaluation_dates:
        while cursor < len(h5_dates) and h5_dates[cursor] <= date:
            long_weights = normalized_h5[h5_dates[cursor]]
            cursor += 1
        if date < rebalance_anchor:
            continue
        if (date.normalize() - rebalance_anchor.normalize()).days % rebalance_days:
            continue

        empty = pd.Series(dtype=float)
        if market_column is None or date not in price_frame.index:
            schedule[date] = empty
            continue
        # Beta is estimated only on the configured trailing beta window. The
        # formation window can be longer (for example 252 observations with a
        # 21-observation skip), so retain enough history to resolve that many
        # observations even when the panel has occasional provider gaps.
        formation_observations = momentum_lookback_days + skip_days
        history_days = max(
            beta_lookback_days,
            int(np.ceil(formation_observations * 1.6)) + 10,
        )
        window_start = date - pd.Timedelta(days=history_days)
        window = price_frame.loc[
            (price_frame.index >= window_start) & (price_frame.index <= date)
        ]
        if len(window) <= min_beta_observations:
            schedule[date] = empty
            continue
        log_returns = np.log(window.where(window > 0.0)).diff().replace(
            [np.inf, -np.inf], np.nan
        )
        beta_window_start = date - pd.Timedelta(days=beta_lookback_days)
        beta_log_returns = log_returns.loc[log_returns.index >= beta_window_start]
        market_returns = pd.to_numeric(
            beta_log_returns[market_column], errors="coerce"
        ).dropna()
        if len(market_returns) < min_beta_observations:
            schedule[date] = empty
            continue
        market_var = float(market_returns.var(ddof=1))
        if not np.isfinite(market_var) or market_var <= 0.0:
            schedule[date] = empty
            continue

        held = {
            str(asset).casefold()
            for asset in long_weights.loc[long_weights > 1e-15].index
        }
        members = _members_at(universe, date)
        if eligible is not None:
            eligible_folded = {str(value).casefold() for value in eligible}
            members = {
                member for member in members if member.casefold() in eligible_folded
            }
        members = {
            member
            for member in members
            if member.casefold() not in held
            and str(member) != str(market_column)
        }
        scores: dict[str, float] = {}
        for member in sorted(members, key=str.casefold):
            columns = [
                column
                for column in window.columns
                if str(column).casefold() == str(member).casefold()
            ]
            if len(columns) != 1:
                continue
            if trade_available is not None and not trade_available(member, date):
                continue
            asset_returns = pd.to_numeric(
                beta_log_returns[columns[0]], errors="coerce"
            )
            aligned = pd.concat(
                [asset_returns.rename("asset"), market_returns.rename("market")],
                axis=1,
                join="inner",
            ).dropna()
            if len(aligned) < min_beta_observations:
                continue
            beta = float(
                aligned["asset"].cov(aligned["market"]) / aligned["market"].var(ddof=1)
            )
            if not np.isfinite(beta):
                continue
            full_asset_returns = pd.to_numeric(
                log_returns[columns[0]], errors="coerce"
            )
            # ``market_returns`` above is beta-window-limited; use the full
            # market history for residual scoring while retaining the beta
            # estimated on its own window.
            full_market_returns = pd.to_numeric(
                log_returns[market_column], errors="coerce"
            )
            full_aligned = pd.concat(
                [
                    full_asset_returns.rename("asset"),
                    full_market_returns.rename("market"),
                ],
                axis=1,
                join="inner",
            ).dropna()
            full_residual = (
                full_aligned["asset"] - beta * full_aligned["market"]
            )
            if skip_days:
                recent = full_residual.iloc[
                    -(momentum_lookback_days + skip_days) : -skip_days
                ]
            else:
                recent = full_residual.tail(momentum_lookback_days)
            if len(recent) < momentum_lookback_days:
                continue
            scores[str(member)] = float(recent.sum())
        if len(scores) < max(min_assets, 2 * count):
            schedule[date] = empty
            continue
        ranked = sorted(scores.items(), key=lambda item: (-item[1], item[0].casefold()))
        winners = [asset for asset, _ in ranked[:count]]
        losers = [asset for asset, _ in ranked[-count:]]
        schedule[date] = pd.Series(
            {
                **{asset: float(direction * per_asset_weight) for asset in winners},
                **{asset: -float(direction * per_asset_weight) for asset in losers},
            },
            dtype=float,
        ).sort_index()
    return schedule


def build_cross_sectional_volatility_pair_schedule(
    prices: pd.DataFrame,
    universe: pd.DataFrame,
    h5_targets: Mapping[pd.Timestamp, pd.Series],
    *,
    calendar: Iterable[pd.Timestamp],
    eligible: Set[str] | None,
    trade_available: Callable[[str, pd.Timestamp], bool] | None = None,
    lookback_days: int = 60,
    min_observations: int = 45,
    rebalance_days: int = 28,
    count: int = 4,
    per_asset_weight: float = 0.025,
    min_assets: int = 8,
    anchor: object | None = None,
) -> dict[pd.Timestamp, pd.Series]:
    """Build a monthly low-volatility long / high-volatility short pair.

    The signal is the sample standard deviation of daily log returns over the
    trailing calendar window.  Assets with too few finite returns are skipped.
    Current H5 long holdings are excluded here so the sleeve does not simply
    duplicate the base book; the later residual-gross combiner removes any
    remaining base-book overlap before sizing.
    """
    if lookback_days < 2:
        raise ValueError("lookback_days must be at least two days")
    if not 2 <= min_observations <= lookback_days:
        raise ValueError("min_observations must be between two and lookback_days")
    if rebalance_days < 1:
        raise ValueError("rebalance_days must be positive")
    if count < 1:
        raise ValueError("count must be positive")
    if min_assets < 2 * count:
        raise ValueError("min_assets must be at least two times count")
    if not np.isfinite(per_asset_weight) or per_asset_weight <= 0.0:
        raise ValueError("per_asset_weight must be positive and finite")

    evaluation_dates = sorted({_as_utc(value) for value in calendar})
    if not evaluation_dates:
        return {}
    rebalance_anchor = _as_utc(anchor) if anchor is not None else evaluation_dates[0]

    normalized_h5: dict[pd.Timestamp, pd.Series] = {}
    for raw_date, raw_target in h5_targets.items():
        date = _as_utc(raw_date)
        target = pd.to_numeric(pd.Series(raw_target), errors="coerce")
        target.index = target.index.astype(str)
        if target.isna().any() or not np.isfinite(target.to_numpy(dtype=float)).all():
            raise ValueError("h5 target weights must be finite")
        if (target < 0.0).any():
            raise ValueError("h5 target weights must be non-negative")
        normalized_h5[date] = target.astype(float)
    h5_dates = sorted(normalized_h5)

    price_frame = prices.copy()
    price_frame.index = _as_utc_index(price_frame.index)
    price_frame = price_frame[~price_frame.index.duplicated(keep="last")].sort_index()

    eligible_folded = (
        {str(value).casefold() for value in eligible}
        if eligible is not None
        else None
    )
    schedule: dict[pd.Timestamp, pd.Series] = {}
    long_weights = pd.Series(dtype=float)
    cursor = 0
    for date in evaluation_dates:
        while cursor < len(h5_dates) and h5_dates[cursor] <= date:
            long_weights = normalized_h5[h5_dates[cursor]]
            cursor += 1
        if date < rebalance_anchor:
            continue
        if (date.normalize() - rebalance_anchor.normalize()).days % rebalance_days:
            continue

        held = {
            str(asset).casefold()
            for asset in long_weights.loc[long_weights > 1e-15].index
        }
        members = {
            asset
            for asset in _members_at(universe, date)
            if asset.casefold() not in held
            and (eligible_folded is None or asset.casefold() in eligible_folded)
            and (trade_available is None or trade_available(asset, date))
        }
        if len(members) < max(min_assets, 2 * count):
            schedule[date] = pd.Series(dtype=float)
            continue

        start = date - pd.Timedelta(days=lookback_days)
        window = price_frame.loc[(price_frame.index >= start) & (price_frame.index <= date)]
        ranked: list[tuple[float, str, str]] = []
        for asset in sorted(members):
            if asset not in window.columns:
                continue
            values = pd.to_numeric(window[asset], errors="coerce")
            positive = values.where(values > 0.0)
            returns = np.log(positive).diff()
            observations = returns.replace([np.inf, -np.inf], np.nan).dropna()
            if len(observations) < min_observations:
                continue
            volatility = float(observations.std(ddof=1))
            if np.isfinite(volatility) and volatility >= 0.0:
                ranked.append((volatility, asset.casefold(), asset))

        if len(ranked) < max(min_assets, 2 * count):
            schedule[date] = pd.Series(dtype=float)
            continue
        ranked.sort(key=lambda item: (item[0], item[1]))
        low_vol = [asset for _, _, asset in ranked[:count]]
        high_vol = [asset for _, _, asset in ranked[-count:]]
        weights = pd.Series(
            {
                **{asset: float(per_asset_weight) for asset in low_vol},
                **{asset: -float(per_asset_weight) for asset in high_vol},
            },
            dtype=float,
        ).sort_index()
        schedule[date] = weights
    return schedule

def build_cross_sectional_funding_short_schedule(
    universe: pd.DataFrame,
    h5_targets: Mapping[pd.Timestamp, pd.Series],
    *,
    calendar: Iterable[pd.Timestamp],
    funding_rates: pd.DataFrame | None,
    eligible: Set[str] | None,
    short_available: Callable[[str, pd.Timestamp], bool] | None = None,
    lookback_days: int = 7,
    rebalance_days: int = 7,
    short_count: int = 4,
    per_asset_weight: float = 0.0625,
    min_assets: int = 5,
    anchor: object | None = None,
) -> dict[pd.Timestamp, pd.Series]:
    """Build a weekly positive-funding short basket outside the H5 long book."""
    if lookback_days < 1:
        raise ValueError("lookback_days must be positive")
    if rebalance_days < 1:
        raise ValueError("rebalance_days must be positive")
    if short_count < 1:
        raise ValueError("short_count must be positive")
    if min_assets < 2:
        raise ValueError("min_assets must be at least two")
    if not np.isfinite(per_asset_weight) or per_asset_weight <= 0.0:
        raise ValueError("per_asset_weight must be positive and finite")

    evaluation_dates = sorted({_as_utc(value) for value in calendar})
    if not evaluation_dates:
        return {}
    rebalance_anchor = _as_utc(anchor) if anchor is not None else evaluation_dates[0]

    normalized_h5: dict[pd.Timestamp, pd.Series] = {}
    for raw_date, raw_target in h5_targets.items():
        date = _as_utc(raw_date)
        target = pd.to_numeric(pd.Series(raw_target), errors="coerce")
        target.index = target.index.astype(str)
        if target.isna().any() or not np.isfinite(target.to_numpy(dtype=float)).all():
            raise ValueError("h5 target weights must be finite")
        if (target < 0.0).any():
            raise ValueError("h5 target weights must be non-negative")
        normalized_h5[date] = target.astype(float)
    h5_dates = sorted(normalized_h5)

    eligible_folded = (
        {str(value).casefold() for value in eligible}
        if eligible is not None
        else None
    )
    prepared_universe = _PreparedUniverse(universe)
    prepared_funding = _PreparedFunding(funding_rates)
    schedule: dict[pd.Timestamp, pd.Series] = {}
    long_weights = pd.Series(dtype=float)
    cursor = 0
    for date in evaluation_dates:
        while cursor < len(h5_dates) and h5_dates[cursor] <= date:
            long_weights = normalized_h5[h5_dates[cursor]]
            cursor += 1
        if date < rebalance_anchor:
            continue
        if (date.normalize() - rebalance_anchor.normalize()).days % rebalance_days:
            continue

        held = {
            str(asset).casefold()
            for asset in long_weights.loc[long_weights > 1e-15].index
        }
        members = prepared_universe.members_at(date)
        funding_by_asset: dict[str, float] = {}
        valid_funding = 0
        for asset in sorted(members):
            folded = asset.casefold()
            if folded in held:
                continue
            if eligible_folded is not None and folded not in eligible_folded:
                continue
            if short_available is not None and not short_available(asset, date):
                continue
            mean = prepared_funding.mean_window(
                asset,
                as_of=date,
                lookback_days=lookback_days,
            )
            if mean is None:
                continue
            valid_funding += 1
            if mean > 0.0:
                funding_by_asset[asset] = mean

        selected: list[str] = []
        if valid_funding >= min_assets:
            selected = [
                asset
                for asset, _ in sorted(
                    funding_by_asset.items(),
                    key=lambda item: (-item[1], item[0].casefold()),
                )[:short_count]
            ]
        schedule[date] = pd.Series(
            float(per_asset_weight),
            index=selected,
            dtype=float,
        )
    return schedule


def _ranked_weakest_top20(
    prices: pd.DataFrame,
    universe: pd.DataFrame,
    as_of: pd.Timestamp,
    *,
    eligible: Set[str] | None = None,
    exclude: Set[str] | None = None,
    lookback: int = 30,
    short_universe: str = "top20",
) -> list[str]:
    """Rank eligible coins from the selected point-in-time short pool."""
    if lookback < 1:
        raise ValueError("lookback must be positive")
    if short_universe not in {"top20", "top50", "21-50"}:
        raise ValueError(f"unsupported short_universe: {short_universe}")
    date = _as_utc(as_of)
    if short_universe == "top20":
        members = _members_at(universe, date)
    else:
        if "universe_rank" not in universe.columns:
            raise ValueError("a wider short universe requires universe_rank")
        if universe.empty:
            return []
        reb_idx = _as_utc_index(pd.Index(universe["rebalance_date"]))
        prior_mask = reb_idx <= date
        if not bool(prior_mask.any()):
            return []
        latest = reb_idx[prior_mask].max()
        snapshot = universe.loc[reb_idx == latest]
        rank_column = (
            "original_rank"
            if short_universe == "21-50" and "original_rank" in snapshot.columns
            else "universe_rank"
        )
        ranks = pd.to_numeric(snapshot[rank_column], errors="coerce")
        if ranks.isna().any():
            raise ValueError(f"short universe contains an invalid {rank_column}")
        if short_universe == "top50":
            filtered_coins = snapshot.loc[ranks <= 50, "coin_id"]
        else:
            filtered_coins = snapshot.loc[(ranks >= 21) & (ranks <= 50), "coin_id"]
        members = {str(value) for value in filtered_coins.dropna().astype(str)}
    if eligible is not None:
        eligible_folded = {str(value).casefold() for value in eligible}
        members = {member for member in members if member.casefold() in eligible_folded}
    if exclude:
        excluded_folded = {str(value).casefold() for value in exclude}
        members = {member for member in members if member.casefold() not in excluded_folded}
    if not members:
        return []
    p_idx = _as_utc_index(prices.index)
    if p_idx.is_monotonic_increasing and not p_idx.has_duplicates:
        pos = int(p_idx.searchsorted(date))
        if pos >= len(p_idx) or p_idx[pos] != date:
            return []
        base_target = date - pd.Timedelta(days=lookback)
        bpos = int(p_idx.searchsorted(base_target, side="right")) - 1
        if bpos < 0:
            return []
        sorted_members = sorted(members)
        current = pd.to_numeric(
            prices.iloc[pos].reindex(sorted_members), errors="coerce"
        )
        base = pd.to_numeric(
            prices.iloc[bpos].reindex(sorted_members), errors="coerce"
        )
    else:
        price_frame = prices.copy()
        price_frame.index = p_idx
        price_frame = price_frame.sort_index()
        if date not in price_frame.index:
            return []
        base_date = date - pd.Timedelta(days=lookback)
        if base_date not in price_frame.index:
            candidates = price_frame.index[price_frame.index <= base_date]
            if candidates.empty:
                return []
            base_date = candidates[-1]
        sorted_members = sorted(members)
        current = pd.to_numeric(
            price_frame.loc[date].reindex(sorted_members), errors="coerce"
        )
        base = pd.to_numeric(
            price_frame.loc[base_date].reindex(sorted_members), errors="coerce"
        )
    trailing = (current / base - 1.0).replace([np.inf, -np.inf], np.nan).dropna()
    if trailing.empty:
        return []
    return [str(value) for value in trailing.sort_values(kind="stable").index]


def weakest_top20(
    prices: pd.DataFrame,
    universe: pd.DataFrame,
    as_of: pd.Timestamp,
    *,
    eligible: Set[str] | None = None,
    exclude: Set[str] | None = None,
    lookback: int = 30,
) -> str | None:
    """Return the weakest eligible point-in-time Top20 coin by trailing return."""
    ranked = _ranked_weakest_top20(
        prices,
        universe,
        as_of,
        eligible=eligible,
        exclude=exclude,
        lookback=lookback,
    )
    return ranked[0] if ranked else None


def _member_name(members: set[str], requested: str) -> str | None:
    """Return the exact universe spelling for a requested fixed asset."""
    if requested in members:
        return requested
    folded = requested.casefold()
    matches = [member for member in members if member.casefold() == folded]
    return matches[0] if len(matches) == 1 else None


def _target_equal(left: pd.Series, right: pd.Series) -> bool:
    """Compare sparse target vectors after aligning their coin ids."""
    index = left.index.union(right.index)
    return bool(
        np.allclose(
            left.reindex(index).fillna(0.0).to_numpy(dtype=float),
            right.reindex(index).fillna(0.0).to_numpy(dtype=float),
            rtol=1e-12,
            atol=1e-12,
        )
    )


def _combine_sleeve_targets(
    sleeves: Mapping[str, tuple[Mapping[pd.Timestamp, pd.Series], float]],
    *,
    max_gross: float,
    cap_total_gross: bool,
) -> tuple[dict[pd.Timestamp, pd.Series], pd.DataFrame]:
    """Forward-fill signed sleeves and apply the selected gross-cap definition."""
    if not np.isfinite(max_gross) or max_gross <= 0.0:
        raise ValueError("max_gross must be positive and finite")
    if not sleeves:
        return {}, pd.DataFrame()

    schedules: dict[str, dict[pd.Timestamp, pd.Series]] = {}
    multipliers: dict[str, float] = {}
    event_dates: set[pd.Timestamp] = set()
    for name, (raw_schedule, multiplier) in sleeves.items():
        if not np.isfinite(multiplier):
            raise ValueError(f"{name}: multiplier must be finite")
        schedule: dict[pd.Timestamp, pd.Series] = {}
        for raw_date, raw_target in raw_schedule.items():
            date = _as_utc(raw_date)
            target = pd.to_numeric(pd.Series(raw_target), errors="coerce")
            target.index = target.index.astype(str)
            if target.isna().any() or not np.isfinite(target.to_numpy(dtype=float)).all():
                raise ValueError(f"{name}: target weights must be finite")
            schedule[date] = target.astype(float)
            event_dates.add(date)
        schedules[name] = dict(sorted(schedule.items()))
        multipliers[name] = float(multiplier)

    dates = sorted(event_dates)
    if not dates:
        return {}, pd.DataFrame()
    states: dict[str, pd.Series] = {
        name: pd.Series(dtype=float) for name in schedules
    }
    cursors = {name: 0 for name in schedules}
    combined_targets: dict[pd.Timestamp, pd.Series] = {}
    audit_rows: list[dict[str, object]] = []
    for date in dates:
        union_index = pd.Index([], dtype=object)
        for name, schedule in schedules.items():
            schedule_dates = list(schedule)
            cursor = cursors[name]
            while cursor < len(schedule_dates) and schedule_dates[cursor] <= date:
                states[name] = schedule[schedule_dates[cursor]].copy()
                cursor += 1
            cursors[name] = cursor
            union_index = union_index.union(states[name].index)
        combined = pd.Series(0.0, index=union_index, dtype=float)
        long_gross = 0.0
        short_gross = 0.0
        for name in schedules:
            if states[name].empty:
                continue
            contribution = states[name].reindex(union_index).fillna(0.0) * multipliers[name]
            combined = combined.add(contribution, fill_value=0.0)
            if cap_total_gross:
                long_gross += float(contribution.clip(lower=0.0).sum())
                short_gross += float(-contribution.clip(upper=0.0).sum())
        combined = combined[combined.abs() > 1e-15]
        net_gross = float(combined.abs().sum())
        total_gross = long_gross + short_gross
        gross = total_gross if cap_total_gross else net_gross
        scale = min(1.0, max_gross / gross) if gross > 0.0 else 0.0
        combined *= scale
        combined_targets[date] = combined
        audit_rows.append(
            {
                "date": date,
                "long_gross": long_gross,
                "short_gross": short_gross,
                "total_gross": total_gross,
                "net_gross": net_gross,
                "scale": scale,
                "scaled_total_gross": total_gross * scale,
                "scaled_net_gross": net_gross * scale,
            }
        )
    audit = pd.DataFrame(audit_rows).set_index("date")
    return combined_targets, audit


def combine_sleeve_targets(
    sleeves: Mapping[str, tuple[Mapping[pd.Timestamp, pd.Series], float]],
    *,
    max_gross: float,
) -> dict[pd.Timestamp, pd.Series]:
    """Forward-fill signed sleeve targets and cap net absolute exposure."""
    targets, _ = _combine_sleeve_targets(
        sleeves,
        max_gross=max_gross,
        cap_total_gross=False,
    )
    return targets


def combine_sleeve_targets_by_total_gross(
    sleeves: Mapping[str, tuple[Mapping[pd.Timestamp, pd.Series], float]],
    *,
    max_gross: float,
) -> dict[pd.Timestamp, pd.Series]:
    """Cap long plus short exposure before the broker nets same-asset legs."""
    targets, _ = _combine_sleeve_targets(
        sleeves,
        max_gross=max_gross,
        cap_total_gross=True,
    )
    return targets


def combine_sleeve_targets_by_total_gross_with_audit(
    sleeves: Mapping[str, tuple[Mapping[pd.Timestamp, pd.Series], float]],
    *,
    max_gross: float,
) -> tuple[dict[pd.Timestamp, pd.Series], pd.DataFrame]:
    """Return capped targets plus sleeve gross before same-asset netting."""
    return _combine_sleeve_targets(
        sleeves,
        max_gross=max_gross,
        cap_total_gross=True,
    )


CASH_SLEEVE_H4_WEIGHT = 0.20
CASH_SLEEVE_SECTOR_SHORT_WEIGHT = 0.20
CASH_SLEEVE_MAX_GROSS = 0.95


def build_cash_sleeve_targets(
    h5_targets: Mapping[pd.Timestamp, pd.Series],
    h4_targets: Mapping[pd.Timestamp, pd.Series],
    sector_targets: Mapping[pd.Timestamp, pd.Series],
) -> dict[pd.Timestamp, pd.Series]:
    """Build the pre-registered H5+H4-minus-sector candidate target."""
    return combine_sleeve_targets(
        {
            "h5": (h5_targets, 1.0),
            "h4": (h4_targets, CASH_SLEEVE_H4_WEIGHT),
            "sector_short": (sector_targets, -CASH_SLEEVE_SECTOR_SHORT_WEIGHT),
        },
        max_gross=CASH_SLEEVE_MAX_GROSS,
    )


EXIT_SHORT_HOLDING_DAYS = 21


def build_exit_short_schedule(
    h5_targets: Mapping[pd.Timestamp, pd.Series],
    *,
    holding_days: int = EXIT_SHORT_HOLDING_DAYS,
    eligible_by_date: Mapping[pd.Timestamp, Set[str]],
    per_asset_weight: float | None = None,
    entry_allowed: Callable[[str, pd.Timestamp], bool] | None = None,
) -> dict[pd.Timestamp, pd.Series]:
    """Short H5 exits for a fixed hold, closing early when an asset re-enters."""
    if holding_days < 1:
        raise ValueError("holding_days must be positive")
    if per_asset_weight is not None and (
        not np.isfinite(per_asset_weight) or per_asset_weight <= 0.0
    ):
        raise ValueError("per_asset_weight must be positive and finite")

    normalized_h5: dict[pd.Timestamp, pd.Series] = {}
    for raw_date, raw_target in h5_targets.items():
        date = _as_utc(raw_date)
        target = pd.to_numeric(pd.Series(raw_target), errors="coerce")
        target.index = target.index.astype(str)
        if target.isna().any() or not np.isfinite(target.to_numpy(dtype=float)).all():
            raise ValueError("h5 target weights must be finite")
        normalized_h5[date] = target.astype(float)
    normalized_eligible = {
        _as_utc(date): {str(asset) for asset in assets}
        for date, assets in eligible_by_date.items()
    }

    pending = list(normalized_h5)
    heapq.heapify(pending)
    processed: set[pd.Timestamp] = set()
    active: dict[str, pd.Timestamp] = {}
    previous_holdings: set[str] | None = None
    schedule: dict[pd.Timestamp, pd.Series] = {}
    while pending:
        date = pd.Timestamp(heapq.heappop(pending))
        if date in processed:
            continue
        processed.add(date)

        for asset, expiry in list(active.items()):
            if expiry <= date:
                active.pop(asset, None)

        if date in normalized_h5:
            target = normalized_h5[date]
            holdings = {
                str(asset)
                for asset, weight in target.items()
                if float(weight) > 1e-15
            }
            for asset in holdings:
                active.pop(asset, None)
            if previous_holdings is not None:
                eligible = normalized_eligible.get(date, set())
                for asset in sorted(previous_holdings - holdings):
                    if asset not in eligible or asset in active:
                        continue
                    if entry_allowed is not None and not entry_allowed(asset, date):
                        continue
                    expiry = date + pd.Timedelta(days=holding_days)
                    active[asset] = expiry
                    if expiry not in processed:
                        heapq.heappush(pending, expiry)
            previous_holdings = holdings

        if active:
            weight = (
                float(per_asset_weight)
                if per_asset_weight is not None
                else 1.0 / float(len(active))
            )
            weights = pd.Series(weight, index=sorted(active), dtype=float)
        else:
            weights = pd.Series(dtype=float)
        schedule[date] = weights
    return dict(sorted(schedule.items()))


def build_cross_sectional_weak_short_schedule(
    prices: pd.DataFrame,
    universe: pd.DataFrame,
    h5_targets: Mapping[pd.Timestamp, pd.Series],
    *,
    calendar: Iterable[pd.Timestamp],
    funding_rates: pd.DataFrame | None,
    eligible: Set[str] | None,
    short_available: Callable[[str, pd.Timestamp], bool] | None = None,
    lookback: int = 14,
    rebalance_days: int = 7,
    short_count: int = 4,
    per_asset_weight: float = 0.025,
    funding_threshold: float = -0.0002,
    funding_lookback: int = 3,
    funding_lookback_days: int | None = None,
    require_nonneg_funding_days: int | None = None,
    anchor: object | None = None,
    short_universe: str = "top20",
) -> dict[pd.Timestamp, pd.Series]:
    """Build the weekly weak-four schedule from an explicit short pool."""
    if lookback < 1:
        raise ValueError("lookback must be positive")
    if rebalance_days < 1:
        raise ValueError("rebalance_days must be positive")
    if short_count < 1:
        raise ValueError("short_count must be positive")
    if not np.isfinite(per_asset_weight) or per_asset_weight <= 0.0:
        raise ValueError("per_asset_weight must be positive and finite")
    if funding_lookback < 1:
        raise ValueError("funding_lookback must be positive")
    if funding_lookback_days is not None and funding_lookback_days < 1:
        raise ValueError("funding_lookback_days must be positive when set")
    if require_nonneg_funding_days is not None and require_nonneg_funding_days < 1:
        raise ValueError("require_nonneg_funding_days must be positive when set")
    if short_universe not in {"top20", "top50", "21-50"}:
        raise ValueError(f"unsupported short_universe: {short_universe}")

    evaluation_dates = sorted({_as_utc(value) for value in calendar})
    if not evaluation_dates:
        return {}
    rebalance_anchor = (
        _as_utc(anchor) if anchor is not None else evaluation_dates[0]
    )

    normalized_h5: dict[pd.Timestamp, pd.Series] = {}
    for raw_date, raw_target in h5_targets.items():
        date = _as_utc(raw_date)
        target = pd.to_numeric(pd.Series(raw_target), errors="coerce")
        target.index = target.index.astype(str)
        if target.isna().any() or not np.isfinite(target.to_numpy(dtype=float)).all():
            raise ValueError("h5 target weights must be finite")
        if (target < 0.0).any():
            raise ValueError("h5 target weights must be non-negative")
        normalized_h5[date] = target.astype(float)
    h5_dates = sorted(normalized_h5)

    prepared_prices = _PreparedPrices(prices)
    prepared_universe = _PreparedUniverse(universe)
    prepared_funding = _PreparedFunding(funding_rates)
    schedule: dict[pd.Timestamp, pd.Series] = {}
    long_weights = pd.Series(dtype=float)
    cursor = 0
    for date in evaluation_dates:
        while cursor < len(h5_dates) and h5_dates[cursor] <= date:
            long_weights = normalized_h5[h5_dates[cursor]]
            cursor += 1
        if date < rebalance_anchor:
            continue
        if (date.normalize() - rebalance_anchor.normalize()).days % rebalance_days:
            continue

        holdings = set(long_weights.loc[long_weights > 1e-15].index.astype(str))
        ranked = prepared_prices.ranked_weakest(
            prepared_universe,
            date,
            eligible=eligible,
            exclude=holdings,
            lookback=lookback,
            short_universe=short_universe,
        )
        selected: list[str] = []
        for asset in ranked:
            if short_available is not None and not short_available(asset, date):
                continue
            if require_nonneg_funding_days is not None:
                mean_val = prepared_funding.mean_window(
                    asset,
                    as_of=date,
                    lookback_days=int(require_nonneg_funding_days),
                )
                if mean_val is None or mean_val < 0.0:
                    continue
            elif funding_lookback_days is not None:
                mean_val = prepared_funding.mean_window(
                    asset,
                    as_of=date,
                    lookback_days=int(funding_lookback_days),
                )
                if mean_val is None or not (mean_val > float(funding_threshold)):
                    continue
            elif not prepared_funding.filter_ok(
                asset,
                as_of=date,
                threshold=funding_threshold,
                lookback=funding_lookback,
            ):
                continue
            selected.append(asset)
            if len(selected) >= short_count:
                break
        schedule[date] = pd.Series(
            float(per_asset_weight), index=selected, dtype=float
        )
    return schedule


def build_cross_sectional_funding_carry_schedule(
    universe: pd.DataFrame,
    h5_targets: Mapping[pd.Timestamp, pd.Series],
    *,
    calendar: Iterable[pd.Timestamp],
    funding_rates: pd.DataFrame | None,
    eligible: Set[str] | None,
    market_available: Callable[[str, pd.Timestamp], bool] | None = None,
    lookback_days: int = 7,
    rebalance_days: int = 7,
    count: int = 2,
    per_asset_weight: float = 0.0625,
    min_assets: int = 8,
    min_settlements: int = 3,
    long_enabled: bool = True,
    short_enabled: bool = True,
    hold_count: int | None = None,
    hold_long: bool = True,
    hold_short: bool = True,
    carry_sign_only: bool = False,
    anchor: object | None = None,
) -> dict[pd.Timestamp, pd.Series]:
    """Build a market-neutral low-funding long / high-funding short sleeve.

    ``hold_count`` applies a rank hysteresis band: an existing leg remains in
    the book while its funding score stays inside the bottom/top hold band.
    New legs are always selected from the lowest/highest ``count`` names.
    """
    if lookback_days < 1:
        raise ValueError("lookback_days must be positive")
    if rebalance_days < 1:
        raise ValueError("rebalance_days must be positive")
    if count < 1:
        raise ValueError("count must be positive")
    enabled_sides = int(long_enabled) + int(short_enabled)
    if enabled_sides == 0:
        raise ValueError("at least one carry side must be enabled")
    if hold_count is not None and hold_count < count:
        raise ValueError("hold_count must be at least count")
    if min_assets < enabled_sides * count:
        raise ValueError("min_assets must cover every enabled carry side")
    if hold_count is not None and min_assets < enabled_sides * hold_count:
        raise ValueError("min_assets must cover every enabled hold band")
    if not np.isfinite(per_asset_weight) or per_asset_weight <= 0.0:
        raise ValueError("per_asset_weight must be positive and finite")
    if min_settlements < 1:
        raise ValueError("min_settlements must be positive")
    if funding_rates is None or funding_rates.empty:
        return {}

    evaluation_dates = sorted({_as_utc(value) for value in calendar})
    if not evaluation_dates:
        return {}
    rebalance_anchor = _as_utc(anchor) if anchor is not None else evaluation_dates[0]

    normalized_h5: dict[pd.Timestamp, pd.Series] = {}
    for raw_date, raw_target in h5_targets.items():
        date = _as_utc(raw_date)
        target = pd.to_numeric(pd.Series(raw_target), errors="coerce")
        target.index = target.index.astype(str)
        if target.isna().any() or not np.isfinite(target.to_numpy(dtype=float)).all():
            raise ValueError("h5 target weights must be finite")
        if (target < 0.0).any():
            raise ValueError("h5 target weights must be non-negative")
        normalized_h5[date] = target.astype(float).sort_index()
    h5_dates = sorted(normalized_h5)

    prepared_universe = _PreparedUniverse(universe)
    funding = funding_rates.copy()
    funding.index = _as_utc_index(funding.index)
    funding = funding[~funding.index.duplicated(keep="last")].sort_index()
    funding_columns = {str(column).casefold(): str(column) for column in funding.columns}
    eligible_folded = (
        {str(value).casefold() for value in eligible}
        if eligible is not None
        else None
    )

    schedule: dict[pd.Timestamp, pd.Series] = {}
    long_weights = pd.Series(dtype=float)
    current_long: list[str] = []
    current_short: list[str] = []
    cursor = 0
    for date in evaluation_dates:
        while cursor < len(h5_dates) and h5_dates[cursor] <= date:
            long_weights = normalized_h5[h5_dates[cursor]]
            cursor += 1
        if date < rebalance_anchor:
            continue
        if (date.normalize() - rebalance_anchor.normalize()).days % rebalance_days:
            continue

        holdings = {
            str(asset)
            for asset, weight in long_weights.items()
            if float(weight) > 1e-15
        }
        members = prepared_universe.members_at(date) - holdings
        scores: dict[str, float] = {}
        window_start = date - pd.Timedelta(days=lookback_days)
        for asset in members:
            if eligible_folded is not None and asset.casefold() not in eligible_folded:
                continue
            if market_available is not None and not market_available(asset, date):
                continue
            column = funding_columns.get(asset.casefold())
            if column is None:
                continue
            history = pd.to_numeric(
                funding.loc[
                    (funding.index >= window_start) & (funding.index <= date),
                    column,
                ],
                errors="coerce",
            ).dropna()
            if len(history) < min_settlements:
                continue
            scores[asset] = float(history.mean())
        if len(scores) < min_assets:
            schedule[date] = pd.Series(dtype=float)
            current_long = []
            current_short = []
            continue
        ranked = sorted(scores, key=lambda asset: (scores[asset], asset))
        long_ranked = (
            []
            if not long_enabled
            else [asset for asset in ranked if scores[asset] < 0.0]
            if carry_sign_only
            else ranked
        )
        short_ranked = (
            []
            if not short_enabled
            else [asset for asset in reversed(ranked) if scores[asset] > 0.0]
            if carry_sign_only
            else list(reversed(ranked))
        )
        if hold_count is None:
            long_assets = long_ranked[:count]
            short_assets = short_ranked[:count]
        else:
            long_band = set(long_ranked[:hold_count])
            short_band = set(short_ranked[:hold_count])
            retained_long = (
                [asset for asset in current_long if asset in long_band]
                if hold_long
                else []
            )
            retained_short = (
                [asset for asset in current_short if asset in short_band]
                if hold_short
                else []
            )
            long_assets = retained_long[:count]
            short_assets = retained_short[:count]
            selected = set(long_assets) | set(short_assets)
            for asset in long_ranked:
                if len(long_assets) >= count:
                    break
                if asset not in selected:
                    long_assets.append(asset)
                    selected.add(asset)
            for asset in short_ranked:
                if len(short_assets) >= count:
                    break
                if asset not in selected:
                    short_assets.append(asset)
                    selected.add(asset)
            if set(long_assets) & set(short_assets):
                raise ValueError("funding carry hold bands overlap")
        current_long = list(long_assets)
        current_short = list(short_assets)
        target = pd.Series(dtype=float)
        for asset in long_assets:
            target.loc[asset] = float(per_asset_weight)
        for asset in short_assets:
            target.loc[asset] = -float(per_asset_weight)
        schedule[date] = target.sort_index()
    return schedule


def route_signed_sleeve_with_long_exclusions(
    schedule: Mapping[pd.Timestamp, pd.Series],
    *,
    long_targets: Mapping[pd.Timestamp, pd.Series],
    universe: pd.DataFrame,
    calendar: Iterable[pd.Timestamp],
) -> dict[pd.Timestamp, pd.Series]:
    """Forward-fill a signed sleeve and remove H5/Top20 overlaps."""
    normalized: dict[pd.Timestamp, pd.Series] = {}
    for raw_date, raw_target in schedule.items():
        date = _as_utc(raw_date)
        target = pd.to_numeric(pd.Series(raw_target), errors="coerce")
        target.index = target.index.astype(str)
        if target.isna().any() or not np.isfinite(target.to_numpy(dtype=float)).all():
            raise ValueError("signed sleeve targets must be finite")
        normalized[date] = target.astype(float).sort_index()

    long_normalized: dict[pd.Timestamp, pd.Series] = {}
    for raw_date, raw_target in long_targets.items():
        date = _as_utc(raw_date)
        target = pd.to_numeric(pd.Series(raw_target), errors="coerce")
        target.index = target.index.astype(str)
        if target.isna().any() or not np.isfinite(target.to_numpy(dtype=float)).all():
            raise ValueError("long targets must be finite")
        long_normalized[date] = target.astype(float).sort_index()

    dates = sorted({_as_utc(value) for value in calendar})
    if not dates:
        return {}
    sleeve_dates = sorted(normalized)
    long_dates = sorted(long_normalized)
    sleeve_state = pd.Series(dtype=float)
    long_state = pd.Series(dtype=float)
    sleeve_cursor = 0
    long_cursor = 0
    previous: pd.Series | None = None
    routed: dict[pd.Timestamp, pd.Series] = {}
    has_universe = not universe.empty
    prepared_universe = _PreparedUniverse(universe) if has_universe else None
    for date in dates:
        while sleeve_cursor < len(sleeve_dates) and sleeve_dates[sleeve_cursor] <= date:
            sleeve_state = normalized[sleeve_dates[sleeve_cursor]].copy()
            sleeve_cursor += 1
        while long_cursor < len(long_dates) and long_dates[long_cursor] <= date:
            long_state = long_normalized[long_dates[long_cursor]].copy()
            long_cursor += 1
        holdings = {
            str(asset)
            for asset, weight in long_state.items()
            if float(weight) > 1e-15
        }
        members = (
            prepared_universe.members_at(date)
            if prepared_universe is not None
            else None
        )
        keep = sleeve_state.index.difference(pd.Index(sorted(holdings)))
        if members is not None:
            eligible_folded = {str(value).casefold() for value in members}
            keep = pd.Index(
                [
                    str(asset)
                    for asset in keep
                    if str(asset).casefold() in eligible_folded
                ],
                dtype=object,
            )
        filtered = sleeve_state.reindex(keep).fillna(0.0).astype(float).sort_index()
        sleeve_state = filtered.copy()
        if previous is None or not _target_equal(previous, filtered):
            routed[date] = filtered
            previous = filtered.copy()
    return routed


def route_short_schedule_with_long_exclusions(
    schedule: Mapping[pd.Timestamp, pd.Series],
    *,
    long_targets: Mapping[pd.Timestamp, pd.Series],
    universe: pd.DataFrame,
    calendar: Iterable[pd.Timestamp],
) -> dict[pd.Timestamp, pd.Series]:
    """Forward-fill a short schedule and drop overlaps at every calendar date.

    A weekly short selection can become invalid before the next rebalance when
    the asset enters the long book or leaves the point-in-time Top20.  The
    frozen R6 signal exits those legs immediately; this helper applies the
    same invariant to an already-built short schedule.
    """
    normalized: dict[pd.Timestamp, pd.Series] = {}
    for raw_date, raw_target in schedule.items():
        date = _as_utc(raw_date)
        target = pd.to_numeric(pd.Series(raw_target), errors="coerce")
        target.index = target.index.astype(str)
        if target.isna().any() or not np.isfinite(target.to_numpy(dtype=float)).all():
            raise ValueError("short schedule targets must be finite")
        if (target < 0.0).any():
            raise ValueError("short schedule targets must be non-negative")
        normalized[date] = target.astype(float).sort_index()

    long_normalized: dict[pd.Timestamp, pd.Series] = {}
    for raw_date, raw_target in long_targets.items():
        date = _as_utc(raw_date)
        target = pd.to_numeric(pd.Series(raw_target), errors="coerce")
        target.index = target.index.astype(str)
        if target.isna().any() or not np.isfinite(target.to_numpy(dtype=float)).all():
            raise ValueError("long targets must be finite")
        long_normalized[date] = target.astype(float).sort_index()

    dates = sorted({_as_utc(value) for value in calendar})
    if not dates:
        return {}
    short_dates = sorted(normalized)
    long_dates = sorted(long_normalized)
    short_state = pd.Series(dtype=float)
    long_state = pd.Series(dtype=float)
    short_cursor = 0
    long_cursor = 0
    previous: pd.Series | None = None
    routed: dict[pd.Timestamp, pd.Series] = {}
    has_universe = not universe.empty
    prepared_universe = _PreparedUniverse(universe) if has_universe else None

    for date in dates:
        while short_cursor < len(short_dates) and short_dates[short_cursor] <= date:
            short_state = normalized[short_dates[short_cursor]].copy()
            short_cursor += 1
        while long_cursor < len(long_dates) and long_dates[long_cursor] <= date:
            long_state = long_normalized[long_dates[long_cursor]].copy()
            long_cursor += 1

        holdings = {
            str(asset)
            for asset, weight in long_state.items()
            if float(weight) > 1e-15
        }
        members = (
            prepared_universe.members_at(date)
            if prepared_universe is not None
            else None
        )
        keep = short_state.index.difference(pd.Index(sorted(holdings)))
        if members is not None:
            eligible_folded = {str(value).casefold() for value in members}
            keep = pd.Index(
                [
                    str(asset)
                    for asset in keep
                    if str(asset).casefold() in eligible_folded
                ],
                dtype=object,
            )
        filtered = short_state.reindex(keep).fillna(0.0).astype(float).sort_index()
        # Mutate the active sleeve so an early exclusion cannot silently
        # reappear until the next scheduled rebalance.  This mirrors R6.
        short_state = filtered.copy()
        if previous is None or not _target_equal(previous, filtered):
            routed[date] = filtered
            previous = filtered.copy()
    return routed


def combine_fixed_risk_short_schedules(
    schedules: Mapping[str, Mapping[pd.Timestamp, pd.Series]],
    *,
    per_asset_weight: float,
) -> dict[pd.Timestamp, pd.Series]:
    """Union fixed-risk short sleeves without double sizing an asset."""
    if not np.isfinite(per_asset_weight) or per_asset_weight <= 0.0:
        raise ValueError("per_asset_weight must be positive and finite")

    normalized: dict[str, dict[pd.Timestamp, pd.Series]] = {}
    event_dates: set[pd.Timestamp] = set()
    for name, raw_schedule in schedules.items():
        sleeve: dict[pd.Timestamp, pd.Series] = {}
        for raw_date, raw_target in raw_schedule.items():
            date = _as_utc(raw_date)
            target = pd.to_numeric(pd.Series(raw_target), errors="coerce")
            target.index = target.index.astype(str)
            if target.isna().any() or not np.isfinite(target.to_numpy(dtype=float)).all():
                raise ValueError(f"{name}: target weights must be finite")
            if (target < 0.0).any():
                raise ValueError(f"{name}: short target weights must be non-negative")
            if (target > per_asset_weight + 1e-12).any():
                raise ValueError(
                    f"{name}: short target weight exceeds per-asset cap"
                )
            sleeve[date] = target.astype(float)
            event_dates.add(date)
        normalized[str(name)] = dict(sorted(sleeve.items()))

    if not event_dates:
        return {}
    states: dict[str, pd.Series] = {
        name: pd.Series(dtype=float) for name in normalized
    }
    cursors = {name: 0 for name in normalized}
    combined_targets: dict[pd.Timestamp, pd.Series] = {}
    previous: pd.Series | None = None
    for date in sorted(event_dates):
        for name, sleeve in normalized.items():
            dates = list(sleeve)
            cursor = cursors[name]
            while cursor < len(dates) and dates[cursor] <= date:
                states[name] = sleeve[dates[cursor]].copy()
                cursor += 1
            cursors[name] = cursor

        assets = pd.Index([], dtype=object)
        for state in states.values():
            assets = assets.union(state.index)
        weights: dict[str, float] = {}
        for asset in assets:
            weight = max(
                (float(state.get(asset, 0.0)) for state in states.values()),
                default=0.0,
            )
            if weight > 1e-15:
                weights[str(asset)] = float(weight)
        combined = pd.Series(weights, dtype=float).sort_index()
        if previous is None or not _target_equal(previous, combined):
            combined_targets[date] = combined
            previous = combined.copy()
    return combined_targets


def combine_long_with_signed_sleeve(
    long_targets: Mapping[pd.Timestamp, pd.Series],
    sleeve_targets: Mapping[pd.Timestamp, pd.Series],
    *,
    max_total_gross: float,
) -> tuple[dict[pd.Timestamp, pd.Series], pd.DataFrame]:
    """Keep the long book and scale a signed neutral sleeve into unused gross."""
    if not np.isfinite(max_total_gross) or max_total_gross <= 0.0:
        raise ValueError("max_total_gross must be positive and finite")

    schedules: dict[str, dict[pd.Timestamp, pd.Series]] = {"long": {}, "sleeve": {}}
    for name, raw_schedule in (("long", long_targets), ("sleeve", sleeve_targets)):
        for raw_date, raw_target in raw_schedule.items():
            date = _as_utc(raw_date)
            target = pd.to_numeric(pd.Series(raw_target), errors="coerce")
            target.index = target.index.astype(str)
            if target.isna().any() or not np.isfinite(target.to_numpy(dtype=float)).all():
                raise ValueError(f"{name}: target weights must be finite")
            if name == "long" and (target < 0.0).any():
                raise ValueError("long target weights must be non-negative")
            schedules[name][date] = target.astype(float).sort_index()

    dates = sorted(set(schedules["long"]) | set(schedules["sleeve"]))
    states = {name: pd.Series(dtype=float) for name in schedules}
    cursors = {name: 0 for name in schedules}
    targets: dict[pd.Timestamp, pd.Series] = {}
    audit_rows: list[dict[str, object]] = []
    for date in dates:
        union_index = pd.Index([], dtype=object)
        for name, schedule in schedules.items():
            schedule_dates = list(schedule)
            cursor = cursors[name]
            while cursor < len(schedule_dates) and schedule_dates[cursor] <= date:
                states[name] = schedule[schedule_dates[cursor]].copy()
                cursor += 1
            cursors[name] = cursor
            union_index = union_index.union(states[name].index)
        long = states["long"].reindex(union_index).fillna(0.0)
        sleeve = states["sleeve"].reindex(union_index).fillna(0.0)
        long_gross = float(long.sum())
        sleeve_gross = float(sleeve.abs().sum())
        long_scale = (
            min(1.0, max_total_gross / long_gross)
            if long_gross > max_total_gross + 1e-12
            else 1.0
        )
        long = long * long_scale
        scaled_long_gross = long_gross * long_scale
        available = max(0.0, max_total_gross - scaled_long_gross)
        sleeve_scale = (
            min(1.0, available / sleeve_gross)
            if sleeve_gross > 0.0
            else 0.0
        )
        funded_sleeve = sleeve * sleeve_scale
        combined = long + funded_sleeve
        combined = combined[combined.abs() > 1e-15]
        targets[date] = combined
        audit_rows.append(
            {
                "date": date,
                "long_gross": long_gross,
                "long_scale": long_scale,
                "scaled_long_gross": scaled_long_gross,
                "requested_sleeve_gross": sleeve_gross,
                "sleeve_scale": sleeve_scale,
                "funded_sleeve_gross": sleeve_gross * sleeve_scale,
                "requested_short_gross": float((-sleeve.clip(upper=0.0)).sum()),
                "funded_short_gross": float((-funded_sleeve.clip(upper=0.0)).sum()),
                "total_gross": scaled_long_gross + sleeve_gross * sleeve_scale,
                "net_gross": float(combined.abs().sum()),
            }
        )
    audit = pd.DataFrame(audit_rows).set_index("date")
    return targets, audit


def combine_signed_book_with_residual_sleeve(
    base_targets: Mapping[pd.Timestamp, pd.Series],
    sleeve_targets: Mapping[pd.Timestamp, pd.Series],
    *,
    max_total_gross: float,
) -> tuple[dict[pd.Timestamp, pd.Series], pd.DataFrame]:
    """Add a signed sleeve only when the base book leaves gross headroom.

    The base book has priority and is never scaled down.  A sleeve asset that
    overlaps any base-book asset on the same date is removed before sizing, so
    the sleeve cannot create an economic long and short in the same name.
    """
    if not np.isfinite(max_total_gross) or max_total_gross <= 0.0:
        raise ValueError("max_total_gross must be positive and finite")

    schedules: dict[str, dict[pd.Timestamp, pd.Series]] = {
        "base": {},
        "sleeve": {},
    }
    for name, raw_schedule in (("base", base_targets), ("sleeve", sleeve_targets)):
        for raw_date, raw_target in raw_schedule.items():
            date = _as_utc(raw_date)
            target = pd.to_numeric(pd.Series(raw_target), errors="coerce")
            target.index = target.index.astype(str)
            if target.isna().any() or not np.isfinite(target.to_numpy(dtype=float)).all():
                raise ValueError(f"{name}: target weights must be finite")
            schedules[name][date] = target.astype(float).sort_index()

    dates = sorted(set(schedules["base"]) | set(schedules["sleeve"]))
    states = {name: pd.Series(dtype=float) for name in schedules}
    cursors = {name: 0 for name in schedules}
    targets: dict[pd.Timestamp, pd.Series] = {}
    audit_rows: list[dict[str, object]] = []
    for date in dates:
        union_index = pd.Index([], dtype=object)
        for name, schedule in schedules.items():
            schedule_dates = list(schedule)
            cursor = cursors[name]
            while cursor < len(schedule_dates) and schedule_dates[cursor] <= date:
                states[name] = schedule[schedule_dates[cursor]].copy()
                cursor += 1
            cursors[name] = cursor
            union_index = union_index.union(states[name].index)

        base = states["base"].reindex(union_index).fillna(0.0)
        sleeve = states["sleeve"].reindex(union_index).fillna(0.0)
        base_assets = set(base.index[base.abs() > 1e-15])
        if base_assets:
            sleeve = sleeve.loc[~sleeve.index.isin(base_assets)]
        sleeve = sleeve[sleeve.abs() > 1e-15]

        base_gross = float(base.abs().sum())
        if base_gross > max_total_gross + 1e-12:
            raise ValueError("base target gross exceeds max_total_gross")
        requested_sleeve_gross = float(sleeve.abs().sum())
        available = max(0.0, max_total_gross - base_gross)
        sleeve_scale = (
            min(1.0, available / requested_sleeve_gross)
            if requested_sleeve_gross > 0.0
            else 0.0
        )
        funded_sleeve = sleeve * sleeve_scale
        combined = base.add(funded_sleeve, fill_value=0.0)
        combined = combined[combined.abs() > 1e-15]
        funded_sleeve_gross = requested_sleeve_gross * sleeve_scale
        base_short_gross = float((-base.clip(upper=0.0)).sum())
        requested_sleeve_short_gross = float((-sleeve.clip(upper=0.0)).sum())
        funded_sleeve_short_gross = float((-funded_sleeve.clip(upper=0.0)).sum())
        targets[date] = combined
        audit_rows.append(
            {
                "date": date,
                "base_gross": base_gross,
                "base_short_gross": base_short_gross,
                "requested_sleeve_gross": requested_sleeve_gross,
                "requested_sleeve_short_gross": requested_sleeve_short_gross,
                "sleeve_scale": sleeve_scale,
                "funded_sleeve_gross": funded_sleeve_gross,
                "funded_sleeve_short_gross": funded_sleeve_short_gross,
                "requested_short_gross": base_short_gross + requested_sleeve_short_gross,
                "funded_short_gross": base_short_gross + funded_sleeve_short_gross,
                "total_gross": base_gross + funded_sleeve_gross,
                "net_gross": float(combined.abs().sum()),
            }
        )
    audit = pd.DataFrame(audit_rows).set_index("date")
    return targets, audit


def combine_long_with_priority_short_sleeves(
    long_targets: Mapping[pd.Timestamp, pd.Series],
    priority_short_targets: Mapping[pd.Timestamp, pd.Series],
    extra_short_targets: Mapping[pd.Timestamp, pd.Series],
    *,
    max_total_gross: float,
    per_asset_short_cap: float = 0.25,
) -> tuple[dict[pd.Timestamp, pd.Series], pd.DataFrame]:
    """Fund a priority short first and give only residual gross to extras.

    The long book is never scaled down.  The priority short is scaled only
    when the total gross budget cannot fund it.  The extra short receives
    ``max_total_gross - long_gross - funded_priority`` and no more.  Same-asset
    short weights are capped before the signed book is formed.
    """
    if not np.isfinite(max_total_gross) or max_total_gross <= 0.0:
        raise ValueError("max_total_gross must be positive and finite")
    if not np.isfinite(per_asset_short_cap) or per_asset_short_cap <= 0.0:
        raise ValueError("per_asset_short_cap must be positive and finite")

    schedules: dict[str, dict[pd.Timestamp, pd.Series]] = {
        "long": {},
        "priority": {},
        "extra": {},
    }
    for name, raw_schedule in (
        ("long", long_targets),
        ("priority", priority_short_targets),
        ("extra", extra_short_targets),
    ):
        for raw_date, raw_target in raw_schedule.items():
            date = _as_utc(raw_date)
            target = pd.to_numeric(pd.Series(raw_target), errors="coerce")
            target.index = target.index.astype(str)
            if target.isna().any() or not np.isfinite(target.to_numpy(dtype=float)).all():
                raise ValueError(f"{name}: target weights must be finite")
            if (target < 0.0).any():
                raise ValueError(f"{name}: target weights must be non-negative")
            schedules[name][date] = target.astype(float).sort_index()

    dates = sorted(set().union(*(set(schedule) for schedule in schedules.values())))
    states = {name: pd.Series(dtype=float) for name in schedules}
    cursors = {name: 0 for name in schedules}
    targets: dict[pd.Timestamp, pd.Series] = {}
    audit_rows: list[dict[str, object]] = []

    for date in dates:
        union_index = pd.Index([], dtype=object)
        for name, schedule in schedules.items():
            schedule_dates = list(schedule)
            cursor = cursors[name]
            while cursor < len(schedule_dates) and schedule_dates[cursor] <= date:
                states[name] = schedule[schedule_dates[cursor]].copy()
                cursor += 1
            cursors[name] = cursor
            union_index = union_index.union(states[name].index)

        long = states["long"].reindex(union_index).fillna(0.0)
        priority = states["priority"].reindex(union_index).fillna(0.0)
        extra = states["extra"].reindex(union_index).fillna(0.0)
        long_gross = float(long.sum())
        priority_requested = float(priority.sum())
        extra_requested = float(extra.sum())
        long_scale = (
            min(1.0, max_total_gross / long_gross)
            if long_gross > max_total_gross + 1e-12
            else 1.0
        )
        long = long * long_scale
        scaled_long_gross = long_gross * long_scale
        available = max(0.0, max_total_gross - scaled_long_gross)
        priority_scale = (
            min(1.0, available / priority_requested)
            if priority_requested > 0.0
            else 0.0
        )
        funded_priority = priority * priority_scale
        residual = max(
            0.0,
            available - float(funded_priority.sum()),
        )
        extra_scale = (
            min(1.0, residual / extra_requested)
            if extra_requested > 0.0
            else 0.0
        )
        funded_extra = extra * extra_scale
        short = funded_priority.add(funded_extra, fill_value=0.0)
        if not short.empty and float(short.max()) > per_asset_short_cap + 1e-12:
            short = short * (per_asset_short_cap / float(short.max()))
        combined = long - short
        combined = combined[combined.abs() > 1e-15]
        targets[date] = combined
        audit_rows.append(
            {
                "date": date,
                "long_gross": long_gross,
                "long_scale": long_scale,
                "scaled_long_gross": scaled_long_gross,
                "requested_short_gross": priority_requested + extra_requested,
                "priority_requested": priority_requested,
                "priority_scale": priority_scale,
                "funded_priority_gross": float(funded_priority.sum()),
                "extra_requested": extra_requested,
                "extra_scale": extra_scale,
                "funded_extra_gross": float(funded_extra.sum()),
                "funded_short_gross": float(short.sum()),
                "total_gross": scaled_long_gross + float(short.sum()),
                "net_gross": float(combined.abs().sum()),
            }
        )
    audit = pd.DataFrame(audit_rows).set_index("date")
    return targets, audit


def combine_long_with_cash_budgeted_short(
    long_targets: Mapping[pd.Timestamp, pd.Series],
    short_targets: Mapping[pd.Timestamp, pd.Series],
    *,
    max_total_gross: float,
) -> tuple[dict[pd.Timestamp, pd.Series], pd.DataFrame]:
    """Use only unused long gross for shorts; never scale down the long book."""
    if not np.isfinite(max_total_gross) or max_total_gross <= 0.0:
        raise ValueError("max_total_gross must be positive and finite")

    schedules: dict[str, dict[pd.Timestamp, pd.Series]] = {"long": {}, "short": {}}
    for name, raw_schedule in (("long", long_targets), ("short", short_targets)):
        for raw_date, raw_target in raw_schedule.items():
            date = _as_utc(raw_date)
            target = pd.to_numeric(pd.Series(raw_target), errors="coerce")
            target.index = target.index.astype(str)
            if target.isna().any() or not np.isfinite(target.to_numpy(dtype=float)).all():
                raise ValueError(f"{name}: target weights must be finite")
            if (target < 0.0).any():
                raise ValueError(f"{name}: target weights must be non-negative")
            if date in schedules[name] or target.index.has_duplicates:
                raise ValueError(f"{name}: duplicate target timestamp or asset")
            schedules[name][date] = target.astype(float)

    dates = sorted(set(schedules["long"]) | set(schedules["short"]))
    states: dict[str, pd.Series] = {
        "long": pd.Series(dtype=float),
        "short": pd.Series(dtype=float),
    }
    targets: dict[pd.Timestamp, pd.Series] = {}
    audit_rows: list[dict[str, object]] = []
    for date in dates:
        union_index = pd.Index([], dtype=object)
        for name in ("long", "short"):
            if date in schedules[name]:
                states[name] = schedules[name][date]
            union_index = union_index.union(states[name].index)

        long = states["long"].reindex(union_index).fillna(0.0)
        short = states["short"].reindex(union_index).fillna(0.0)
        long_gross = float(long.sum())
        requested_short_gross = float(short.sum())
        long_scale = (
            min(1.0, max_total_gross / long_gross)
            if long_gross > max_total_gross + 1e-12
            else 1.0
        )
        long = long * long_scale
        scaled_long_gross = long_gross * long_scale
        available = max(0.0, max_total_gross - scaled_long_gross)
        short_scale = (
            min(1.0, available / requested_short_gross)
            if requested_short_gross > 0.0
            else 0.0
        )
        funded_short = short * short_scale
        combined = long - funded_short
        combined = combined[combined.abs() > 1e-15]
        targets[date] = combined
        audit_rows.append(
            {
                "date": date,
                "long_gross": long_gross,
                "long_scale": long_scale,
                "scaled_long_gross": scaled_long_gross,
                "requested_short_gross": requested_short_gross,
                "short_scale": short_scale,
                "funded_short_gross": requested_short_gross * short_scale,
                "total_gross": scaled_long_gross + requested_short_gross * short_scale,
                "net_gross": float(combined.abs().sum()),
            }
        )
    audit = pd.DataFrame(audit_rows, columns=[
        "date", "long_gross", "long_scale", "scaled_long_gross", "requested_short_gross",
        "short_scale", "funded_short_gross", "total_gross", "net_gross",
    ]).set_index("date")
    if audit.empty:
        audit.index = pd.DatetimeIndex([], tz="UTC", name="date")
    return targets, audit


MONTHLY_SECTOR_SHORT_WEIGHT = 1.0
MONTHLY_SECTOR_SHORT_MAX_GROSS = 0.95


def build_monthly_sector_short_targets(
    h5_targets: Mapping[pd.Timestamp, pd.Series],
    sector_targets: Mapping[pd.Timestamp, pd.Series],
) -> dict[pd.Timestamp, pd.Series]:
    """Build the pre-registered H5-minus-monthly-sector short candidate."""
    return combine_sleeve_targets_by_total_gross(
        {
            "h5": (h5_targets, 1.0),
            "sector_short": (sector_targets, -MONTHLY_SECTOR_SHORT_WEIGHT),
        },
        max_gross=MONTHLY_SECTOR_SHORT_MAX_GROSS,
    )


def build_derivative_targets(
    long_targets: Mapping[pd.Timestamp, pd.Series],
    *,
    btc_close: pd.Series,
    universe: pd.DataFrame,
    prices: pd.DataFrame,
    funding_rates: pd.DataFrame | None,
    leverage: float,
    max_gross: float,
    short_asset: str | None = None,
    short_weight: float = 0.0,
    eligible: Set[str] | None = None,
    btc_asset: str = "BTC",
    btc_funding_threshold: float = -0.0001,
    short_funding_threshold: float = -0.0002,
    short_mode: str = "additive",
    calendar: Iterable[pd.Timestamp] | None = None,
    bear_ma_window: int = 200,
    bear_return_window: int = 30,
    short_available: Callable[[str, pd.Timestamp], bool] | None = None,
    cross_sectional_lookback: int = 14,
    cross_sectional_rebalance_days: int = 7,
    cross_sectional_short_count: int = 1,
    cross_sectional_hold_rank: int | None = None,
    cross_sectional_anchor: object | None = None,
    cross_sectional_entry_allowed: Callable[[pd.Timestamp], bool] | None = None,
) -> dict[pd.Timestamp, pd.Series]:
    """Combine the scaled H5 long book with a pre-registered short overlay.

    ``short_mode`` is deliberately explicit:

    * ``additive`` keeps the long book and adds the short leg (the original
      overlay already rejected by the drawdown gate);
    * ``flat-only`` opens the short only when the H5 long book is entirely in
      cash;
    * ``replace`` flips the whole target to cash plus the small short when the
      bear and funding gates are active.
    * ``cross-sectional`` keeps the long book and shorts the weakest eligible
      point-in-time Top20 coin on a fixed weekly grid, excluding coins already
      held long.
    """
    if short_weight < 0.0:
        raise ValueError("short_weight must be non-negative")
    if short_mode not in {"additive", "flat-only", "replace", "cross-sectional"}:
        raise ValueError(
            "short_mode must be one of 'additive', 'flat-only', 'replace', or "
            "'cross-sectional'"
        )
    if short_mode == "cross-sectional" and short_asset not in {None, "weakest"}:
        raise ValueError("cross-sectional mode requires short_asset='weakest'")
    scaled = scale_long_targets(long_targets, leverage=leverage, max_gross=max_gross)
    regime = bear_regime(
        btc_close,
        ma_window=bear_ma_window,
        return_window=bear_return_window,
    )
    scaled_dates = sorted(scaled)
    if calendar is None:
        # Preserve the sparse event schedule when the caller does not request a
        # daily signal calendar. The research runner supplies the full index.
        evaluation_dates = scaled_dates
    else:
        evaluation_dates = sorted({_as_utc(value) for value in calendar})
    if not evaluation_dates:
        return {}
    if cross_sectional_lookback < 1:
        raise ValueError("cross_sectional_lookback must be positive")
    if cross_sectional_rebalance_days < 1:
        raise ValueError("cross_sectional_rebalance_days must be positive")
    if cross_sectional_short_count < 1:
        raise ValueError("cross_sectional_short_count must be positive")
    if cross_sectional_hold_rank is not None:
        if cross_sectional_hold_rank < cross_sectional_short_count:
            raise ValueError(
                "cross_sectional_hold_rank must be at least "
                "cross_sectional_short_count"
            )
    rebalance_anchor = (
        _as_utc(cross_sectional_anchor)
        if cross_sectional_anchor is not None
        else evaluation_dates[0]
    )

    prepared_universe = _PreparedUniverse(universe)
    prepared_prices = _PreparedPrices(prices)
    prepared_funding = _PreparedFunding(funding_rates)

    # H5 targets are event-driven. Forward-fill them across the daily calendar
    # before evaluating the short regime, otherwise a short entry or exit is
    # delayed until the next unrelated H5 rebalance event.
    long_weights = pd.Series(dtype=float)
    long_cursor = 0
    targets: dict[pd.Timestamp, pd.Series] = {}
    previous_target: pd.Series | None = None
    active_cross_sectional_shorts: list[str] = []
    for date in evaluation_dates:
        while long_cursor < len(scaled_dates) and scaled_dates[long_cursor] <= date:
            long_weights = scaled[scaled_dates[long_cursor]].copy()
            long_cursor += 1
        combined = long_weights.copy()
        if short_mode == "cross-sectional":
            # The relative-value short is held through the week. It exits early
            # only when the coin leaves the PIT Top20 or becomes a long holding,
            # so the long and short books cannot silently net against each other.
            rebalance_due = (
                (date - rebalance_anchor).days % cross_sectional_rebalance_days == 0
            )
            long_members = {
                str(asset)
                for asset, weight in long_weights.items()
                if abs(float(weight)) > 1e-12
            }
            members = prepared_universe.members_at(date)
            if long_cursor == 0:
                active_cross_sectional_shorts = []
            else:
                active_cross_sectional_shorts = [
                    asset
                    for asset in active_cross_sectional_shorts
                    if _member_name(members, asset) is not None
                    and asset not in long_members
                ]
            if long_cursor > 0 and rebalance_due and short_weight > 0.0:
                if (
                    cross_sectional_entry_allowed is not None
                    and not cross_sectional_entry_allowed(date)
                ):
                    active_cross_sectional_shorts = []
                else:
                    eligible_folded = (
                        {str(value).casefold() for value in eligible}
                        if eligible is not None
                        else None
                    )
                    ranked = prepared_prices.ranked_weakest(
                        prepared_universe,
                        date,
                        eligible=eligible,
                        exclude=set(long_members),
                        lookback=cross_sectional_lookback,
                    )
                    investable: list[str] = []
                    for chosen in ranked:
                        if eligible_folded is not None and chosen.casefold() not in eligible_folded:
                            continue
                        if short_available is not None and not short_available(chosen, date):
                            continue
                        if not prepared_funding.filter_ok(
                            chosen,
                            as_of=date,
                            threshold=short_funding_threshold,
                        ):
                            continue
                        investable.append(chosen)

                    if cross_sectional_hold_rank is None:
                        selected = investable[:cross_sectional_short_count]
                    else:
                        hold_set = set(investable[:cross_sectional_hold_rank])
                        selected = [
                            asset
                            for asset in active_cross_sectional_shorts
                            if asset in hold_set
                        ]
                        selected.extend(
                            asset
                            for asset in investable
                            if asset not in selected
                        )
                        selected = selected[:cross_sectional_short_count]
                    # A failed weekly selection exits the old basket rather than
                    # retaining coins that no longer clear the screen.
                    active_cross_sectional_shorts = selected
            leg_weight = float(short_weight) / float(cross_sectional_short_count)
            for asset in active_cross_sectional_shorts:
                combined.loc[asset] = -leg_weight
            gross = float(combined.abs().sum())
            if gross > max_gross:
                combined = combined * (max_gross / gross)
            if previous_target is None or not _target_equal(previous_target, combined):
                targets[date] = combined
                previous_target = combined.copy()
            continue
        # Do not open a short before the H5 book has emitted its first target:
        # that period is model warm-up, not a deliberate all-cash risk state.
        if (
            long_cursor > 0
            and short_asset is not None
            and short_weight > 0.0
            and bool(regime.get(date, False))
        ):
            long_gross = float(long_weights.abs().sum())
            selected_short: str | None = None
            if short_mode == "flat-only" and long_gross > 1e-12:
                selected_short = None
            elif short_asset == "weakest":
                ranked_w = prepared_prices.ranked_weakest(
                    prepared_universe,
                    date,
                    eligible=eligible,
                    lookback=30,
                )
                selected_short = ranked_w[0] if ranked_w else None
            else:
                selected_short = _member_name(
                    prepared_universe.members_at(date), str(short_asset)
                )
            if selected_short is not None:
                if eligible is not None:
                    eligible_folded = {str(value).casefold() for value in eligible}
                    if selected_short.casefold() not in eligible_folded:
                        selected_short = None
            if (
                selected_short is not None
                and short_available is not None
                and not short_available(selected_short, date)
            ):
                selected_short = None
            if selected_short is not None:
                btc_ok = prepared_funding.filter_ok(
                    btc_asset,
                    as_of=date,
                    threshold=btc_funding_threshold,
                )
                weak_ok = prepared_funding.filter_ok(
                    selected_short,
                    as_of=date,
                    threshold=short_funding_threshold,
                )
                if btc_ok and weak_ok:
                    if short_mode == "replace":
                        combined = pd.Series(dtype=float)
                    combined.loc[selected_short] = (
                        float(combined.get(selected_short, 0.0)) - float(short_weight)
                    )
        gross = float(combined.abs().sum())
        if gross > max_gross:
            combined = combined * (max_gross / gross)
        if previous_target is None or not _target_equal(previous_target, combined):
            targets[date] = combined
            previous_target = combined.copy()
    return targets


__all__ = [
    "build_cash_sleeve_targets",
    "build_cross_sectional_funding_carry_schedule",
    "build_cross_sectional_residual_momentum_schedule",
    "build_cross_sectional_weak_short_schedule",
    "build_short_episode_block_windows",
    "route_short_schedule_with_long_exclusions",
    "route_signed_sleeve_with_long_exclusions",
    "build_exit_short_schedule",
    "combine_fixed_risk_short_schedules",
    "combine_long_with_cash_budgeted_short",
    "combine_long_with_priority_short_sleeves",
    "combine_long_with_signed_sleeve",
    "combine_signed_book_with_residual_sleeve",
    "EXIT_SHORT_HOLDING_DAYS",
    "build_monthly_sector_short_targets",
    "CASH_SLEEVE_H4_WEIGHT",
    "CASH_SLEEVE_MAX_GROSS",
    "CASH_SLEEVE_SECTOR_SHORT_WEIGHT",
    "combine_sleeve_targets",
    "combine_sleeve_targets_by_total_gross",
    "combine_sleeve_targets_by_total_gross_with_audit",
    "MONTHLY_SECTOR_SHORT_MAX_GROSS",
    "MONTHLY_SECTOR_SHORT_WEIGHT",
    "bear_regime",
    "build_derivative_targets",
    "funding_filter",
    "funding_mean",
    "funding_rank_percentile",
    "normalize_funding_rates_to_daily_carry",
    "L106PureLongSpec",
    "L106_MINDOF_SPEC",
    "L106_SMOOTH_SPEC",
    "L106_UNI5_SIGNAL_SPECS",
    "build_l106_derivative_targets",
    "build_l106_purelong_targets",
    "restrict_long_targets_to_signal_marks",
    "scale_long_targets",
    "trim_extreme_run_single_leader_stateful",
    "weakest_top20",
]
