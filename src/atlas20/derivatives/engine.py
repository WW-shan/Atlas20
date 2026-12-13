"""Event-driven isolated-margin backtest for the Bitget derivatives track.

The engine is intentionally narrower than the spot engine: it consumes hourly
mark candles, signed target weights, and explicit funding settlements.  It
does not fill missing marks or funding with stale/zero values.  A held
position with no mark or funding print is a hard error, which is the research
track's fail-closed data policy.

The execution convention matches the project design: a signal dated ``D`` is
filled at ``D + execution_lag_days`` at ``execution_hour:execution_minute``
UTC.  Funding is
charged to the position's isolated margin before the hourly liquidation check,
and liquidation is checked against the hourly high/low mark path, never the
daily close.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Mapping

import numpy as np
import pandas as pd

from atlas20.derivatives.execution import ContractSpec
from atlas20.derivatives.funding_cadence import effective_historical_interval_hours
from atlas20.derivatives.margin import initial_margin_ratio, liquidation_price


@dataclass(frozen=True)
class DerivativeBacktestConfig:
    """Costs and isolated-margin assumptions for one derivatives run."""

    initial_capital: float = 1.0
    taker_fee_bps: float = 6.0
    slippage_bps: float = 1.0
    liquidation_slippage_bps: float = 5.0
    maintenance_margin_rate: float = 0.01
    fee_buffer: float = 0.005
    long_buffer: float = 0.30
    short_buffer: float = 0.50
    short_stop_loss_pct: float | None = None
    long_stop_loss_pct: float | None = None
    short_stop_reentry_block_windows: tuple[
        tuple[str, pd.Timestamp, pd.Timestamp], ...
    ] = ()
    short_stop_reentry_rearm_ma_days: int | None = None
    short_stop_reentry_rearm_below_stop: bool = False
    max_gross_exposure: float = 1.25
    hard_gross_exposure: float | None = None
    max_margin_utilization: float = 0.85
    rebalance_no_trade_band: float = 0.0
    execution_hour: int = 3
    execution_minute: int = 0
    execution_price_snap: str = "exact"
    execution_price_max_lag_minutes: float = 60.0
    execution_lag_days: int = 1
    contract_specs: Mapping[str, ContractSpec] | None = None
    min_rebalance_usdt: float = 0.0
    normalize_isolated_margin: str = "none"
    min_margin_delta_usdt: float = 0.0
    funding_missing_policy: str = "error"
    funding_stress: str = "none"
    funding_multiplier: float = 1.0
    funding_carry_max_hours: float = 24.0
    fill_missing_policy: str = "error"
    missing_mark_policy: str = "error"
    missing_mark_max_carry_hours: int = 1

    def __post_init__(self) -> None:
        if self.initial_capital <= 0.0:
            raise ValueError("initial_capital must be positive")
        if self.taker_fee_bps < 0.0:
            raise ValueError("taker_fee_bps must be non-negative")
        if self.slippage_bps < 0.0:
            raise ValueError("slippage_bps must be non-negative")
        if self.liquidation_slippage_bps < 0.0:
            raise ValueError("liquidation_slippage_bps must be non-negative")
        if not 0.0 <= self.maintenance_margin_rate < 1.0:
            raise ValueError("maintenance_margin_rate must be in [0, 1)")
        if self.fee_buffer < 0.0:
            raise ValueError("fee_buffer must be non-negative")
        if not 0.0 < self.long_buffer < 1.0:
            raise ValueError("long_buffer must be in (0, 1)")
        if not 0.0 < self.short_buffer < 1.0:
            raise ValueError("short_buffer must be in (0, 1)")
        if self.short_stop_loss_pct is not None and not 0.0 < self.short_stop_loss_pct < 1.0:
            raise ValueError("short_stop_loss_pct must be in (0, 1) when set")
        if self.long_stop_loss_pct is not None and not 0.0 < self.long_stop_loss_pct < 1.0:
            raise ValueError("long_stop_loss_pct must be in (0, 1) when set")
        if (
            not np.isfinite(float(self.execution_price_max_lag_minutes))
            or float(self.execution_price_max_lag_minutes) <= 0.0
        ):
            raise ValueError("execution_price_max_lag_minutes must be positive")
        for window in self.short_stop_reentry_block_windows:
            if len(window) != 3:
                raise ValueError(
                    "short_stop_reentry_block_windows entries must be "
                    "(asset, start, end)"
                )
            asset, start, end = window
            if not str(asset):
                raise ValueError("short_stop_reentry_block_windows asset is empty")
            try:
                start_ts = _as_utc(start)
                end_ts = _as_utc(end)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    "short_stop_reentry_block_windows must contain valid timestamps"
                ) from exc
            if start_ts >= end_ts:
                raise ValueError(
                    "short_stop_reentry_block_windows start must precede end"
                )
        if self.short_stop_reentry_rearm_ma_days is not None:
            if int(self.short_stop_reentry_rearm_ma_days) < 1:
                raise ValueError("short_stop_reentry_rearm_ma_days must be positive")
        if not isinstance(self.short_stop_reentry_rearm_below_stop, bool):
            raise ValueError("short_stop_reentry_rearm_below_stop must be boolean")
        if self.max_gross_exposure <= 0.0:
            raise ValueError("max_gross_exposure must be positive")
        if self.hard_gross_exposure is not None:
            if (
                not np.isfinite(self.hard_gross_exposure)
                or self.hard_gross_exposure < self.max_gross_exposure
            ):
                raise ValueError(
                    "hard_gross_exposure must be finite and at least max_gross_exposure"
                )
        if not np.isfinite(float(self.max_gross_exposure)) or self.max_gross_exposure < 0.0:
            raise ValueError("max_gross_exposure must be finite and non-negative")
        if not 0.0 < self.max_margin_utilization <= 1.0:
            raise ValueError("max_margin_utilization must be in (0, 1]")
        if not 0.0 <= self.rebalance_no_trade_band < 1.0:
            raise ValueError("rebalance_no_trade_band must be in [0, 1)")
        if not 0 <= self.execution_hour <= 23:
            raise ValueError("execution_hour must be in [0, 23]")
        if not 0 <= self.execution_minute <= 59:
            raise ValueError("execution_minute must be in [0, 59]")
        if self.execution_price_snap not in {"exact", "floor", "ceil"}:
            raise ValueError("execution_price_snap must be 'exact', 'floor', or 'ceil'")
        if self.execution_lag_days < 0:
            raise ValueError("execution_lag_days must be non-negative")
        if self.min_rebalance_usdt < 0.0 or not np.isfinite(self.min_rebalance_usdt):
            raise ValueError("min_rebalance_usdt must be finite and non-negative")
        if self.normalize_isolated_margin not in {"none", "rebalance", "daily"}:
            raise ValueError(
                "normalize_isolated_margin must be 'none', 'rebalance', or 'daily'"
            )
        if self.min_margin_delta_usdt < 0.0 or not np.isfinite(self.min_margin_delta_usdt):
            raise ValueError("min_margin_delta_usdt must be finite and non-negative")
        if self.contract_specs is not None:
            for asset, spec in self.contract_specs.items():
                if not str(asset):
                    raise ValueError("contract_specs keys must be non-empty asset names")
                if not isinstance(spec, ContractSpec):
                    raise ValueError("contract_specs values must be ContractSpec instances")
        if self.funding_missing_policy not in {"error", "skip", "carry_last", "stress_median"}:
            raise ValueError(
                "funding_missing_policy must be 'error', 'skip', 'carry_last', "
                "or 'stress_median'"
            )
        if self.funding_stress not in {
            "none",
            "long-adverse",
            "short-adverse",
            "two-sided-adverse",
        }:
            raise ValueError(
                "funding_stress must be 'none', 'long-adverse', 'short-adverse', "
                "or 'two-sided-adverse'"
            )
        if not np.isfinite(self.funding_multiplier) or self.funding_multiplier < 0.0:
            raise ValueError("funding_multiplier must be finite and non-negative")
        if self.funding_carry_max_hours < 0.0 or not np.isfinite(self.funding_carry_max_hours):
            raise ValueError("funding_carry_max_hours must be finite and non-negative")
        if self.fill_missing_policy not in {"error", "downgrade_to_mark"}:
            raise ValueError("fill_missing_policy must be 'error' or 'downgrade_to_mark'")
        if self.missing_mark_policy not in {"error", "exit_last", "carry"}:
            raise ValueError("missing_mark_policy must be 'error', 'exit_last', or 'carry'")
        if self.missing_mark_max_carry_hours < 0:
            raise ValueError("missing_mark_max_carry_hours must be non-negative")


@dataclass
class _Position:
    asset: str
    side: int
    quantity: float
    entry_price: float
    entry_time: pd.Timestamp
    margin: float
    margin_ratio: float
    maintenance_margin_rate: float


@dataclass
class DerivativeBacktestResult:
    """Hourly and daily outputs plus auditable event ledgers."""

    equity_curve: pd.Series
    cash_curve: pd.Series
    gross_exposure: pd.Series
    daily_equity: pd.Series
    daily_returns: pd.Series
    drawdown: pd.Series
    trades: pd.DataFrame
    funding: pd.DataFrame
    liquidations: pd.DataFrame
    positions: pd.DataFrame
    margin_events: pd.DataFrame
    order_quantizations: pd.DataFrame
    order_skips: pd.DataFrame
    mark_carries: pd.DataFrame
    fill_downgrades: pd.DataFrame
    stop_events: pd.DataFrame


_TRADE_COLUMNS = [
    "timestamp",
    "asset",
    "side",
    "action",
    "quantity",
    "price",
    "notional",
    "fee",
    "margin",
    "reason",
]
_FUNDING_COLUMNS = ["timestamp", "asset", "side", "rate", "notional", "amount", "carried"]
_LIQUIDATION_COLUMNS = [
    "trigger_timestamp",
    "asset",
    "side",
    "entry_price",
    "liquidation_price",
    "execution_price",
    "quantity",
    "margin_before",
    "bad_debt",
    "fill_source",
]
_MARK_CARRY_COLUMNS = ["timestamp", "asset", "last_mark_time", "hours", "price"]
_FILL_DOWNGRADE_COLUMNS = ["timestamp", "asset", "mark_price", "context"]
_STOP_EVENT_COLUMNS = [
    "timestamp",
    "asset",
    "side",
    "trigger_price",
    "execution_price",
    "fill_source",
    "mark_open",
    "mark_high",
    "market_open",
]
_MARGIN_EVENT_COLUMNS = [
    "timestamp",
    "asset",
    "side",
    "operation",
    "amount",
    "margin_before",
    "margin_after",
    "target_margin",
    "cash_before",
    "cash_after",
    "equity_before",
    "equity_after",
    "reason",
]
_ORDER_QUANTIZATION_COLUMNS = [
    "timestamp",
    "asset",
    "action",
    "requested_quantity",
    "quantized_quantity",
    "quantity_error",
    "requested_notional",
    "quantized_notional",
    "price",
    "reason",
]
_ORDER_SKIP_COLUMNS = [
    "timestamp",
    "asset",
    "action",
    "requested_quantity",
    "quantized_quantity",
    "requested_notional",
    "quantized_notional",
    "price",
    "reason",
]
_POSITION_COLUMNS = [
    "timestamp",
    "asset",
    "side",
    "quantity",
    "entry_price",
    "notional",
    "margin",
    "margin_ratio",
    "liquidation_price",
]


def _as_utc(timestamp: object) -> pd.Timestamp:
    value = pd.Timestamp(timestamp)
    if value.tzinfo is None:
        return value.tz_localize("UTC")
    return value.tz_convert("UTC")


def _normalise_funding_index(values: Iterable[object]) -> pd.DatetimeIndex:
    """Map exchange timestamp jitter (milliseconds) to the settlement hour."""
    stamps: list[pd.Timestamp] = []
    for value in values:
        stamp = _as_utc(value)
        rounded = stamp.round("h")
        if abs(stamp - rounded) > pd.Timedelta(minutes=5):
            raise ValueError(f"funding timestamp is not close to an hourly settlement: {stamp}")
        stamps.append(pd.Timestamp(rounded))
    return pd.DatetimeIndex(stamps)


def _validate_candles(mark_candles: Mapping[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
    if not mark_candles:
        raise ValueError("mark_candles must contain at least one asset")
    cleaned: dict[str, pd.DataFrame] = {}
    required = {"open", "high", "low", "close"}
    for asset, frame in mark_candles.items():
        if not isinstance(asset, str) or not asset:
            raise ValueError("mark_candles keys must be non-empty asset names")
        missing = required.difference(frame.columns)
        if missing:
            raise ValueError(f"{asset}: mark candles are missing columns {sorted(missing)}")
        copy = frame.loc[:, ["open", "high", "low", "close"]].copy()
        copy.index = pd.DatetimeIndex([_as_utc(value) for value in copy.index])
        copy = copy[~copy.index.duplicated(keep="last")].sort_index()
        numeric = copy.apply(pd.to_numeric, errors="coerce")
        if numeric.isna().any().any():
            raise ValueError(f"{asset}: mark candles contain non-numeric or missing OHLC values")
        if (numeric <= 0.0).any().any():
            raise ValueError(f"{asset}: mark candles must be strictly positive")
        if (numeric["high"] < numeric[["open", "close", "low"]].max(axis=1)).any():
            raise ValueError(f"{asset}: high is below another OHLC value")
        if (numeric["low"] > numeric[["open", "close", "high"]].min(axis=1)).any():
            raise ValueError(f"{asset}: low is above another OHLC value")
        cleaned[asset] = numeric
    return cleaned


def _execution_time(signal_time: pd.Timestamp, config: DerivativeBacktestConfig) -> pd.Timestamp:
    signal_time = _as_utc(signal_time)
    day = signal_time.normalize()
    return day + pd.Timedelta(
        days=config.execution_lag_days,
        hours=config.execution_hour,
        minutes=config.execution_minute,
    )


def _resolve_time(
    target: pd.Timestamp,
    index: pd.DatetimeIndex,
    *,
    snap: str,
    max_lag_minutes: float = 60.0,
) -> pd.Timestamp:
    target = _as_utc(target)
    if target in index:
        return target
    if snap == "exact":
        raise ValueError(f"no exact mark candle at execution time {target}")
    max_lag = pd.Timedelta(minutes=float(max_lag_minutes))
    if snap == "floor":
        earlier = index[index <= target]
        if earlier.empty or target - earlier[-1] > max_lag:
            raise ValueError(
                f"no mark candle at or within one hour "
                f"({float(max_lag_minutes):.0f} minutes) before execution time {target}"
            )
        return pd.Timestamp(earlier[-1])
    later = index[index >= target]
    if later.empty or later[0] - target > max_lag:
        raise ValueError(
            f"no mark candle at or within one hour "
            f"({float(max_lag_minutes):.0f} minutes) after execution time {target}"
        )
    return pd.Timestamp(later[0])


def _normalise_targets(
    targets: Mapping[pd.Timestamp, pd.Series],
    config: DerivativeBacktestConfig,
) -> dict[pd.Timestamp, pd.Series]:
    normalised: dict[pd.Timestamp, pd.Series] = {}
    for signal_time, raw in targets.items():
        execution_time = _execution_time(_as_utc(signal_time), config)
        series = pd.Series(raw, dtype=float).copy()
        if series.index.has_duplicates:
            raise ValueError("target weights contain duplicate assets")
        series.index = series.index.astype(str)
        if series.isna().any() or not np.isfinite(series.to_numpy()).all():
            raise ValueError("target weights must be finite numbers")
        gross = float(series.abs().sum())
        if gross > config.max_gross_exposure + 1e-12:
            series = series * (config.max_gross_exposure / gross)
        if execution_time in normalised:
            raise ValueError(f"multiple signals map to execution time {execution_time}")
        normalised[execution_time] = series
    return dict(sorted(normalised.items()))


def _margin_ratio(config: DerivativeBacktestConfig, side: int) -> float:
    return initial_margin_ratio(
        "long" if side > 0 else "short",
        maintenance_margin_rate=config.maintenance_margin_rate,
        fee_buffer=config.fee_buffer,
        long_buffer=config.long_buffer,
        short_buffer=config.short_buffer,
    )


def _target_equal(left: pd.Series | None, right: pd.Series) -> bool:
    if left is None:
        return False
    index = left.index.union(right.index)
    return bool(
        np.allclose(
            left.reindex(index).fillna(0.0).to_numpy(dtype=float),
            right.reindex(index).fillna(0.0).to_numpy(dtype=float),
            rtol=1e-12,
            atol=1e-12,
        )
    )


def run_derivative_backtest(
    mark_candles: Mapping[str, pd.DataFrame],
    targets: Mapping[pd.Timestamp, pd.Series],
    *,
    funding_rates: pd.DataFrame | None = None,
    funding_intervals_hours: Mapping[str, float] | None = None,
    market_candles: Mapping[str, pd.DataFrame] | None = None,
    config: DerivativeBacktestConfig | None = None,
    start_time: object | None = None,
    end_time: object | None = None,
) -> DerivativeBacktestResult:
    """Run one isolated-margin derivatives path.

    ``mark_candles`` maps asset names to hourly OHLC frames.  ``targets`` maps
    signal timestamps to signed fractions of account equity.  Positive values
    are long, negative values are short, and gross exposure is capped by
    ``config.max_gross_exposure``.  ``funding_rates`` is a wide frame indexed by
    settlement timestamps; a NaN rate for a held asset is a hard error by
    default.  ``funding_intervals_hours`` optionally declares each asset's
    expected settlement interval; when supplied with fail-closed funding, a
    held position whose last known settlement is older than that interval
    raises instead of silently paying zero.  ``start_time`` and ``end_time``
    optionally bound the evaluation path; the interval is left-closed and
    right-open, and targets whose execution would fall outside it are ignored.
    """
    cfg = config or DerivativeBacktestConfig()
    contract_specs = (
        {str(asset): spec for asset, spec in cfg.contract_specs.items()}
        if cfg.contract_specs is not None
        else None
    )
    candles = _validate_candles(mark_candles)
    fills = _validate_candles(market_candles) if market_candles else {}
    target_schedule = _normalise_targets(targets, cfg)
    reentry_windows: dict[str, list[tuple[pd.Timestamp, pd.Timestamp]]] = {}
    for asset, start, end in cfg.short_stop_reentry_block_windows:
        start_ts = _as_utc(start)
        end_ts = _as_utc(end)
        reentry_windows.setdefault(str(asset), []).append((start_ts, end_ts))
    for windows in reentry_windows.values():
        windows.sort()
    if funding_rates is None:
        funding = pd.DataFrame()
    else:
        funding = funding_rates.copy()
        funding.index = _normalise_funding_index(funding.index)
        funding = funding[~funding.index.duplicated(keep="last")].sort_index()
        funding.columns = funding.columns.astype(str)
        funding = funding.apply(pd.to_numeric, errors="coerce")
    funding_intervals: dict[str, float] = {}
    if funding_intervals_hours is not None:
        for asset, hours in funding_intervals_hours.items():
            interval = float(hours)
            if interval <= 0.0 or not np.isfinite(interval):
                raise ValueError("funding intervals must be positive finite hours")
            funding_intervals[str(asset)] = interval
    funding_times: dict[str, pd.DatetimeIndex] = {}
    if not funding.empty:
        for asset in funding.columns:
            values = funding[asset].dropna()
            if not values.empty:
                funding_times[str(asset)] = pd.DatetimeIndex(values.index)

    adverse_median: pd.Series | None = None
    if cfg.funding_missing_policy == "stress_median":
        if funding.empty:
            raise ValueError("stress_median funding policy requires funding rates")
        adverse_rates = funding.where(funding > 0.0)
        if cfg.funding_stress == "short-adverse":
            adverse_rates = funding.where(funding < 0.0)
        elif cfg.funding_stress == "two-sided-adverse":
            adverse_rates = funding.abs()
        adverse_median = adverse_rates.median(axis=1, skipna=True).ffill()

    index = pd.DatetimeIndex(
        sorted(set().union(*(frame.index for frame in candles.values())) | set(funding.index))
    )
    if index.empty:
        raise ValueError("no hourly mark candles")
    window_start = _as_utc(start_time) if start_time is not None else None
    window_end = _as_utc(end_time) if end_time is not None else None
    if window_start is not None and window_end is not None and window_start >= window_end:
        raise ValueError("start_time must be earlier than end_time")
    if window_start is not None:
        index = index[index >= window_start]
        target_schedule = {
            time: target for time, target in target_schedule.items() if time >= window_start
        }
    if window_end is not None:
        index = index[index < window_end]
        target_schedule = {
            time: target for time, target in target_schedule.items() if time < window_end
        }
    if index.empty:
        raise ValueError("no hourly mark candles in the requested evaluation window")
    execution_times: dict[pd.Timestamp, pd.Series] = {}
    for time, target in target_schedule.items():
        resolved = _resolve_time(
            time,
            index,
            snap=cfg.execution_price_snap,
            max_lag_minutes=float(cfg.execution_price_max_lag_minutes),
        )
        if resolved in execution_times:
            # Two signals sliding onto the same hourly bar would silently drop
            # one rebalance, so this is a hard error rather than last-wins.
            raise ValueError(
                f"two signals resolve to the same execution time {resolved}; "
                "the mark index has an hour-long hole at a fill time"
            )
        execution_times[resolved] = target

    cash = float(cfg.initial_capital)
    positions: dict[str, _Position] = {}
    last_target: pd.Series | None = None
    blocked_short_reentry: dict[str, tuple[pd.Timestamp, pd.Timestamp]] = {}
    blocked_short_stop_price: dict[str, float] = {}
    blocked_short_stop_time: dict[str, pd.Timestamp] = {}
    trades: list[dict[str, object]] = []
    funding_events: list[dict[str, object]] = []
    liquidation_events: list[dict[str, object]] = []
    stop_events: list[dict[str, object]] = []
    mark_carries: list[dict[str, object]] = []
    downgrade_events: list[dict[str, object]] = []
    position_entries: list[dict[str, object]] = []
    margin_events: list[dict[str, object]] = []
    order_quantizations: list[dict[str, object]] = []
    order_skips: list[dict[str, object]] = []
    equity_values: list[float] = []
    cash_values: list[float] = []
    gross_values: list[float] = []
    fee_rate = (cfg.taker_fee_bps + cfg.slippage_bps) / 10_000.0
    # ``liquidation_slippage_bps`` is applied to the execution price below.
    # Charging it again in the fee rate would double-count the same adverse
    # fill cost.  The commission is the taker fee only; the price move carries
    # the liquidation slippage.
    liquidation_fee_rate = cfg.taker_fee_bps / 10_000.0

    def _last_mark(asset: str, timestamp: pd.Timestamp) -> tuple[pd.Timestamp, float] | None:
        frame = candles.get(asset)
        if frame is None:
            return None
        prior = frame.index[frame.index <= timestamp]
        if prior.empty:
            return None
        last_time = pd.Timestamp(prior[-1])
        return last_time, float(frame.at[last_time, "close"])

    def bar(asset: str, timestamp: pd.Timestamp) -> pd.Series:
        frame = candles.get(asset)
        if frame is not None and timestamp in frame.index:
            return frame.loc[timestamp]
        if cfg.missing_mark_policy == "carry":
            carried = _last_mark(asset, timestamp)
            if carried is not None:
                last_time, price = carried
                hours = (timestamp - last_time).total_seconds() / 3600.0
                if hours <= cfg.missing_mark_max_carry_hours:
                    return pd.Series(
                        {"open": price, "high": price, "low": price, "close": price}
                    )
        raise ValueError(f"missing mark candle for held asset {asset} at {timestamp}")

    def mark(asset: str, timestamp: pd.Timestamp, column: str = "close") -> float:
        return float(bar(asset, timestamp)[column])

    daily_close_cache: dict[str, pd.Series] = {}
    daily_ma_cache: dict[str, tuple[pd.Series, pd.Series]] = {}

    def last_completed_daily_close(
        asset: str, timestamp: pd.Timestamp
    ) -> float | None:
        frame = candles.get(asset)
        if frame is None or frame.empty:
            return None
        if asset not in daily_close_cache:
            daily_close_cache[asset] = frame["close"].resample("1D").last().dropna()
        daily_close = daily_close_cache[asset]
        completed = daily_close.index[daily_close.index < timestamp.normalize()]
        if completed.empty:
            return None
        value = float(daily_close.loc[pd.Timestamp(completed[-1])])
        return value if np.isfinite(value) else None

    def short_reentry_ma_confirmed(asset: str, timestamp: pd.Timestamp) -> bool:
        """Return whether the last completed daily close is below its MA."""
        ma_days = cfg.short_stop_reentry_rearm_ma_days
        if ma_days is None:
            return True
        if asset not in daily_ma_cache:
            frame = candles.get(asset)
            if frame is None or frame.empty:
                return False
            daily_close = frame["close"].resample("1D").last().dropna()
            daily_ma = daily_close.rolling(
                int(ma_days), min_periods=int(ma_days)
            ).mean()
            daily_ma_cache[asset] = (daily_close, daily_ma)
        daily_close, daily_ma = daily_ma_cache[asset]
        completed = daily_ma.index[daily_ma.index < timestamp.normalize()]
        if completed.empty:
            return False
        last_date = pd.Timestamp(completed[-1])
        close_value = float(daily_close.loc[last_date])
        ma_value = float(daily_ma.loc[last_date])
        return bool(np.isfinite(close_value) and close_value < ma_value)

    def clear_blocked_short_reentry(asset: str) -> None:
        blocked_short_reentry.pop(asset, None)
        blocked_short_stop_price.pop(asset, None)
        blocked_short_stop_time.pop(asset, None)

    def fill_price(asset: str, timestamp: pd.Timestamp) -> float:
        """Execution price: Bitget market (last) candle when supplied, else mark."""

        if not fills:
            return mark(asset, timestamp, "open")
        frame = fills.get(asset)
        resolved = None
        if frame is not None:
            if timestamp in frame.index:
                resolved = timestamp
            elif cfg.execution_price_snap == "floor":
                earlier = frame.index[frame.index <= timestamp]
                if (
                    not earlier.empty
                    and timestamp - earlier[-1]
                    <= pd.Timedelta(minutes=float(cfg.execution_price_max_lag_minutes))
                ):
                    resolved = earlier[-1]
            elif cfg.execution_price_snap == "ceil":
                later = frame.index[frame.index >= timestamp]
                if (
                    not later.empty
                    and later[0] - timestamp
                    <= pd.Timedelta(minutes=float(cfg.execution_price_max_lag_minutes))
                ):
                    resolved = later[0]
        if resolved is None:
            if cfg.fill_missing_policy == "error":
                raise ValueError(f"missing market candle for fill of {asset} at {timestamp}")
            downgrade_events.append(
                {
                    "timestamp": timestamp,
                    "asset": asset,
                    "mark_price": mark(asset, timestamp, "open"),
                    "context": "scheduled_rebalance",
                }
            )
            return mark(asset, timestamp, "open")
        return float(frame.at[resolved, "open"])

    def immediate_market_open(asset: str, timestamp: pd.Timestamp) -> float | None:
        """Exact-hour last-price open, if the venue tree has that bar."""

        frame = fills.get(asset)
        if frame is None or timestamp not in frame.index:
            return None
        return float(frame.at[timestamp, "open"])

    def venue_spec(asset: str) -> ContractSpec | None:
        if contract_specs is None:
            return None
        spec = contract_specs.get(asset)
        if spec is None:
            raise ValueError(f"missing Bitget contract spec for required asset {asset}")
        return spec

    def quantize_order(
        asset: str,
        timestamp: pd.Timestamp,
        action: str,
        requested_quantity: float,
        price: float,
    ) -> float:
        """Floor a risk-increasing or partial-reducing order to venue rules."""

        if requested_quantity <= 0.0:
            return 0.0
        spec = venue_spec(asset)
        if spec is None:
            return float(requested_quantity)
        quantized = spec.round_down_qty(float(requested_quantity))
        requested_notional = float(requested_quantity) * price
        quantized_notional = quantized * price
        if quantized <= 0.0:
            order_skips.append(
                {
                    "timestamp": timestamp,
                    "asset": asset,
                    "action": action,
                    "requested_quantity": float(requested_quantity),
                    "quantized_quantity": quantized,
                    "requested_notional": requested_notional,
                    "quantized_notional": quantized_notional,
                    "price": price,
                    "reason": "quantized_to_zero",
                }
            )
            return 0.0
        if not spec.is_tradeable(
            quantized,
            price,
            floor_usdt=cfg.min_rebalance_usdt,
        ):
            order_skips.append(
                {
                    "timestamp": timestamp,
                    "asset": asset,
                    "action": action,
                    "requested_quantity": float(requested_quantity),
                    "quantized_quantity": quantized,
                    "requested_notional": requested_notional,
                    "quantized_notional": quantized_notional,
                    "price": price,
                    "reason": "below_venue_minimum",
                }
            )
            return 0.0
        error = float(requested_quantity) - quantized
        if abs(error) > 1e-15:
            order_quantizations.append(
                {
                    "timestamp": timestamp,
                    "asset": asset,
                    "action": action,
                    "requested_quantity": float(requested_quantity),
                    "quantized_quantity": quantized,
                    "quantity_error": error,
                    "requested_notional": requested_notional,
                    "quantized_notional": quantized_notional,
                    "price": price,
                    "reason": "venue_quantity_step",
                }
            )
        return float(quantized)

    def check_funding_coverage(asset: str, timestamp: pd.Timestamp) -> None:
        # A declared schedule is what makes a missing settlement observable.  A
        # union funding panel can legitimately contain NaN for an asset on a
        # timestamp where that asset does not settle (for example an 8h asset
        # in a panel that also contains 4h assets), so only gaps longer than the
        # declared interval are failures.  ``skip`` is an explicitly labelled
        # research-only policy; live callers must not use it.
        if cfg.funding_missing_policy != "error" or not funding_intervals:
            return
        interval = funding_intervals.get(asset)
        if interval is None:
            raise ValueError(f"missing funding interval for held asset {asset}")
        times = funding_times.get(asset)
        if times is None or times.empty:
            raise ValueError(f"funding gap for held asset {asset} at {timestamp}: no settlements")
        position = times.searchsorted(timestamp, side="right") - 1
        if position < 0:
            raise ValueError(f"funding gap for held asset {asset} at {timestamp}: no prior settlement")
        last_settlement = pd.Timestamp(times[position])
        active_interval = effective_historical_interval_hours(
            times,
            position,
            declared_interval_hours=interval,
        )
        if timestamp - last_settlement > pd.Timedelta(hours=active_interval + 0.25):
            raise ValueError(
                f"funding gap for held asset {asset} at {timestamp}: "
                f"last settlement {last_settlement}"
            )

    def carried_rate(asset: str, timestamp: pd.Timestamp) -> float:
        """Last observed settlement rate for an explicitly labelled carry stress."""

        times = funding_times.get(asset)
        if times is None or times.empty:
            raise ValueError(f"no prior funding for held asset {asset} at {timestamp}")
        position_index = times.searchsorted(timestamp, side="right") - 1
        if position_index < 0:
            raise ValueError(f"no prior funding for held asset {asset} at {timestamp}")
        last_settlement = pd.Timestamp(times[position_index])
        gap_hours = (timestamp - last_settlement).total_seconds() / 3600.0
        if gap_hours > cfg.funding_carry_max_hours:
            raise ValueError(
                f"funding carry limit exceeded for held asset {asset} at {timestamp}: "
                f"last settlement {last_settlement} is {gap_hours:.1f}h old"
            )
        return float(funding.at[last_settlement, asset])

    def settlement_due(asset: str, timestamp: pd.Timestamp) -> bool:
        """True when the asset's declared schedule says a settlement happened here."""

        interval = funding_intervals.get(asset)
        if interval is None:
            # With no declared schedule the legacy row-presence rule applies:
            # a missing rate at a funding-panel timestamp is treated as due.
            return True
        times = funding_times.get(asset)
        if times is None or times.empty:
            return True
        position_index = times.searchsorted(timestamp, side="left") - 1
        if position_index < 0:
            return True
        last_settlement = pd.Timestamp(times[position_index])
        active_interval = effective_historical_interval_hours(
            times,
            position_index,
            declared_interval_hours=interval,
        )
        gap_hours = (timestamp - last_settlement).total_seconds() / 3600.0
        return gap_hours >= active_interval - 0.25

    def adverse_median_rate(asset: str, timestamp: pd.Timestamp) -> float:
        """Cross-sectional long-adverse median, an explicit worst-case stress fill."""

        if adverse_median is None or adverse_median.empty:
            raise ValueError("stress_median funding policy requires funding rates")
        history = adverse_median.loc[:timestamp].dropna()
        if history.empty:
            raise ValueError(f"no adverse funding observation for held asset {asset} at {timestamp}")
        last_time = pd.Timestamp(history.index[-1])
        gap_hours = (timestamp - last_time).total_seconds() / 3600.0
        if gap_hours > cfg.funding_carry_max_hours:
            raise ValueError(
                f"funding carry limit exceeded for held asset {asset} at {timestamp}: "
                f"last adverse median {last_time} is {gap_hours:.1f}h old"
            )
        return float(history.iloc[-1])

    def account_equity(timestamp: pd.Timestamp, *, column: str = "close") -> float:
        value = cash
        for asset, position in positions.items():
            price = mark(asset, timestamp, column)
            value += position.margin + position.side * position.quantity * (price - position.entry_price)
        return value

    def close_position(
        asset: str,
        timestamp: pd.Timestamp,
        price: float,
        *,
        reason: str,
        fee_rate_override: float | None = None,
    ) -> float:
        nonlocal cash
        position = positions.pop(asset)
        pnl = position.side * position.quantity * (price - position.entry_price)
        notional = position.quantity * price
        rate = fee_rate if fee_rate_override is None else fee_rate_override
        fee = notional * rate
        settlement = position.margin + pnl - fee
        bad_debt = max(0.0, -settlement)
        cash += max(0.0, settlement)
        trades.append(
            {
                "timestamp": timestamp,
                "asset": asset,
                "side": "long" if position.side > 0 else "short",
                "action": "close",
                "quantity": position.quantity,
                "price": price,
                "notional": notional,
                "fee": fee,
                "margin": position.margin,
                "reason": reason,
            }
        )
        return bad_debt

    def liquidate_position(asset: str, timestamp: pd.Timestamp) -> None:
        position = positions[asset]
        candle = bar(asset, timestamp)
        open_price = float(candle["open"])
        effective_margin_ratio = position.margin / (position.quantity * position.entry_price)
        if effective_margin_ratio <= 0.0:
            theoretical = open_price
            trigger = open_price
        else:
            theoretical = liquidation_price(
                side="long" if position.side > 0 else "short",
                entry_price=position.entry_price,
                margin_ratio=min(effective_margin_ratio, 0.999999),
                maintenance_margin_rate=position.maintenance_margin_rate,
            )
            if position.side > 0:
                trigger = open_price if open_price <= theoretical else theoretical
                if open_price > theoretical and float(candle["low"]) > theoretical:
                    return
            else:
                trigger = open_price if open_price >= theoretical else theoretical
                if open_price < theoretical and float(candle["high"]) < theoretical:
                    return
        market_open = immediate_market_open(asset, timestamp)
        if position.side > 0:
            if open_price <= theoretical and market_open is not None:
                execution_base = market_open
                fill_source = "market_open_gap"
            else:
                execution_base = trigger
                fill_source = "trigger_plus_slippage"
            execution_price = execution_base * (1.0 - cfg.liquidation_slippage_bps / 10_000.0)
        else:
            if open_price >= theoretical and market_open is not None:
                execution_base = market_open
                fill_source = "market_open_gap"
            else:
                execution_base = trigger
                fill_source = "trigger_plus_slippage"
            execution_price = execution_base * (1.0 + cfg.liquidation_slippage_bps / 10_000.0)
        margin_before = position.margin
        bad_debt = close_position(
            asset,
            timestamp,
            execution_price,
            reason="liquidation",
            fee_rate_override=liquidation_fee_rate,
        )
        liquidation_events.append(
            {
                "trigger_timestamp": timestamp,
                "asset": asset,
                "side": "long" if position.side > 0 else "short",
                "entry_price": position.entry_price,
                "liquidation_price": theoretical,
                "execution_price": execution_price,
                "quantity": position.quantity,
                "margin_before": margin_before,
                "bad_debt": bad_debt,
                "fill_source": fill_source,
            }
        )

    def stop_out_long(asset: str, timestamp: pd.Timestamp) -> None:
        """Close a long after a pre-registered adverse mark-price move."""
        if cfg.long_stop_loss_pct is None:
            return
        position = positions.get(asset)
        if position is None or position.side <= 0:
            return
        candle = bar(asset, timestamp)
        trigger = position.entry_price * (1.0 - float(cfg.long_stop_loss_pct))
        open_price = float(candle["open"])
        market_open = immediate_market_open(asset, timestamp)
        if open_price <= trigger:
            raw_execution = market_open if market_open is not None else open_price
            fill_source = "market_open_gap" if market_open is not None else "mark_open_gap"
            if market_open is None:
                downgrade_events.append(
                    {
                        "timestamp": timestamp,
                        "asset": asset,
                        "mark_price": open_price,
                        "context": "long_stop_gap",
                    }
                )
        elif float(candle["low"]) <= trigger:
            raw_execution = trigger
            fill_source = "trigger_plus_slippage"
        else:
            return
        execution_price = raw_execution * (1.0 - cfg.liquidation_slippage_bps / 10_000.0)
        close_position(
            asset,
            timestamp,
            execution_price,
            reason="stop_loss",
            # The stop price already includes liquidation/stop slippage.
            fee_rate_override=liquidation_fee_rate,
        )
        stop_events.append(
            {
                "timestamp": timestamp,
                "asset": asset,
                "side": "long",
                "trigger_price": trigger,
                "execution_price": execution_price,
                "fill_source": fill_source,
                "mark_open": open_price,
                "mark_high": float(candle["high"]),
                "market_open": market_open,
            }
        )

    def stop_out_short(asset: str, timestamp: pd.Timestamp) -> None:
        """Close a short after a pre-registered adverse mark-price move."""
        if cfg.short_stop_loss_pct is None:
            return
        position = positions.get(asset)
        if position is None or position.side >= 0:
            return
        candle = bar(asset, timestamp)
        trigger = position.entry_price * (1.0 + float(cfg.short_stop_loss_pct))
        spec = contract_specs.get(asset) if contract_specs is not None else None
        if spec is not None:
            # The live executor rounds an adverse short stop up to the venue
            # price grid.  Use the same trigger here so a 20% backtest stop
            # cannot fire at a price the venue can never hold.
            trigger = float(spec.round_up_price(trigger))
        open_price = float(candle["open"])
        market_open = immediate_market_open(asset, timestamp)
        if open_price >= trigger:
            raw_execution = market_open if market_open is not None else open_price
            fill_source = "market_open_gap" if market_open is not None else "mark_open_gap"
            if market_open is None:
                downgrade_events.append(
                    {
                        "timestamp": timestamp,
                        "asset": asset,
                        "mark_price": open_price,
                        "context": "short_stop_gap",
                    }
                )
        elif float(candle["high"]) >= trigger:
            raw_execution = trigger
            fill_source = "trigger_plus_slippage"
        else:
            return
        execution_price = raw_execution * (1.0 + cfg.liquidation_slippage_bps / 10_000.0)
        close_position(
            asset,
            timestamp,
            execution_price,
            reason="stop_loss",
            # The stop price already includes liquidation/stop slippage.
            fee_rate_override=liquidation_fee_rate,
        )
        stop_events.append(
            {
                "timestamp": timestamp,
                "asset": asset,
                "side": "short",
                "trigger_price": trigger,
                "execution_price": execution_price,
                "fill_source": fill_source,
                "mark_open": open_price,
                "mark_high": float(candle["high"]),
                "market_open": market_open,
            }
        )
        active_windows = [
            window
            for window in reentry_windows.get(asset, ())
            if window[0] <= timestamp < window[1]
        ]
        if active_windows:
            blocked_short_reentry[asset] = max(active_windows, key=lambda item: item[0])
            blocked_short_stop_price[asset] = float(execution_price)
            blocked_short_stop_time[asset] = timestamp

    def open_position(
        asset: str,
        timestamp: pd.Timestamp,
        side: int,
        notional: float,
        price: float,
    ) -> None:
        nonlocal cash
        if notional <= 0.0:
            return
        ratio = _margin_ratio(cfg, side)
        requested_notional = float(notional)
        max_notional = max(0.0, cash / (ratio + fee_rate))
        if requested_notional > max_notional:
            requested_notional = max_notional
        quantity = quantize_order(
            asset,
            timestamp,
            "open",
            requested_notional / price,
            price,
        )
        if quantity <= 0.0:
            return
        notional = quantity * price
        margin = notional * ratio
        fee = notional * fee_rate
        cash -= margin + fee
        position = _Position(
            asset=asset,
            side=side,
            quantity=quantity,
            entry_price=price,
            entry_time=timestamp,
            margin=margin,
            margin_ratio=ratio,
            maintenance_margin_rate=cfg.maintenance_margin_rate,
        )
        positions[asset] = position
        trades.append(
            {
                "timestamp": timestamp,
                "asset": asset,
                "side": "long" if side > 0 else "short",
                "action": "open",
                "quantity": quantity,
                "price": price,
                "notional": notional,
                "fee": fee,
                "margin": margin,
                "reason": "rebalance",
            }
        )
        position_entries.append(
            {
                "timestamp": timestamp,
                "asset": asset,
                "side": "long" if side > 0 else "short",
                "quantity": quantity,
                "entry_price": price,
                "notional": notional,
                "margin": margin,
                "margin_ratio": ratio,
                "liquidation_price": liquidation_price(
                    side="long" if side > 0 else "short",
                    entry_price=price,
                    margin_ratio=ratio,
                    maintenance_margin_rate=cfg.maintenance_margin_rate,
                ),
            }
        )

    def reduce_position(
        asset: str,
        timestamp: pd.Timestamp,
        price: float,
        quantity: float,
        *,
        reason: str = "rebalance",
    ) -> None:
        nonlocal cash
        position = positions[asset]
        quantity = min(float(quantity), position.quantity)
        if quantity <= 1e-15:
            return
        if quantity >= position.quantity - 1e-15:
            close_position(asset, timestamp, price, reason=reason)
            return
        quantity = quantize_order(
            asset,
            timestamp,
            "reduce",
            quantity,
            price,
        )
        if quantity <= 1e-15:
            return
        if quantity >= position.quantity - 1e-15:
            close_position(asset, timestamp, price, reason=reason)
            return
        fraction = quantity / position.quantity
        released_margin = position.margin * fraction
        pnl = position.side * quantity * (price - position.entry_price)
        notional = quantity * price
        fee = notional * fee_rate
        cash += released_margin + pnl - fee
        position.quantity -= quantity
        position.margin -= released_margin
        trades.append(
            {
                "timestamp": timestamp,
                "asset": asset,
                "side": "long" if position.side > 0 else "short",
                "action": "reduce",
                "quantity": quantity,
                "price": price,
                "notional": notional,
                "fee": fee,
                "margin": released_margin,
                "reason": reason,
            }
        )

    def increase_position(
        asset: str,
        timestamp: pd.Timestamp,
        price: float,
        additional_notional: float,
    ) -> None:
        nonlocal cash
        position = positions[asset]
        if additional_notional <= 0.0:
            return
        ratio = position.margin_ratio
        requested_notional = float(additional_notional)
        max_notional = max(0.0, cash / (ratio + fee_rate))
        if requested_notional > max_notional:
            requested_notional = max_notional
        quantity = quantize_order(
            asset,
            timestamp,
            "increase",
            requested_notional / price,
            price,
        )
        if quantity <= 0.0:
            return
        additional_notional = quantity * price
        margin = additional_notional * ratio
        fee = additional_notional * fee_rate
        old_quantity = position.quantity
        new_quantity = old_quantity + quantity
        position.entry_price = (
            old_quantity * position.entry_price + quantity * price
        ) / new_quantity
        position.quantity = new_quantity
        position.margin += margin
        cash -= margin + fee
        trades.append(
            {
                "timestamp": timestamp,
                "asset": asset,
                "side": "long" if position.side > 0 else "short",
                "action": "increase",
                "quantity": quantity,
                "price": price,
                "notional": additional_notional,
                "fee": fee,
                "margin": margin,
                "reason": "rebalance",
            }
        )
        position_entries.append(
            {
                "timestamp": timestamp,
                "asset": asset,
                "side": "long" if position.side > 0 else "short",
                "quantity": new_quantity,
                "entry_price": position.entry_price,
                "notional": new_quantity * price,
                "margin": position.margin,
                "margin_ratio": position.margin_ratio,
                "liquidation_price": liquidation_price(
                    side="long" if position.side > 0 else "short",
                    entry_price=position.entry_price,
                    margin_ratio=position.margin_ratio,
                    maintenance_margin_rate=position.maintenance_margin_rate,
                ),
            }
        )

    def normalize_isolated_margins(timestamp: pd.Timestamp) -> None:
        """Move free cash to/from each leg to restore its target buffer."""

        nonlocal cash
        for asset in sorted(positions):
            position = positions[asset]
            price = mark(asset, timestamp, "open")
            target_margin = position.quantity * price * position.margin_ratio
            delta = target_margin - position.margin
            threshold = max(float(cfg.min_margin_delta_usdt), 1e-12)
            if abs(delta) <= threshold:
                continue
            equity_before = account_equity(timestamp)
            cash_before = cash
            margin_before = position.margin
            if delta > 0.0:
                amount = min(delta, max(0.0, cash))
                if amount <= threshold:
                    order_skips.append(
                        {
                            "timestamp": timestamp,
                            "asset": asset,
                            "action": "margin_add",
                            "requested_quantity": 0.0,
                            "quantized_quantity": 0.0,
                            "requested_notional": delta,
                            "quantized_notional": 0.0,
                            "price": price,
                            "reason": "insufficient_free_cash_for_margin_add",
                        }
                    )
                    continue
                cash -= amount
                position.margin += amount
                operation = "add"
            else:
                amount = min(-delta, position.margin)
                if amount <= threshold:
                    continue
                position.margin -= amount
                cash += amount
                operation = "remove"
            margin_events.append(
                {
                    "timestamp": timestamp,
                    "asset": asset,
                    "side": "long" if position.side > 0 else "short",
                    "operation": operation,
                    "amount": amount,
                    "margin_before": margin_before,
                    "margin_after": position.margin,
                    "target_margin": target_margin,
                    "cash_before": cash_before,
                    "cash_after": cash,
                    "equity_before": equity_before,
                    "equity_after": account_equity(timestamp),
                    "reason": "daily_isolated_margin_normalization",
                }
            )

    def reduce_gross_to_target(timestamp: pd.Timestamp) -> None:
        """Reduce positions at an executable price after a prior close breach."""
        if cfg.hard_gross_exposure is None or not positions:
            return
        equity = account_equity(timestamp, column="open")
        if equity <= 0.0:
            return
        gross_notional = sum(
            position.quantity * mark(asset, timestamp, "open")
            for asset, position in positions.items()
        )
        gross_ratio = gross_notional / equity
        if gross_ratio <= cfg.max_gross_exposure + 1e-12:
            return
        reduction_fraction = max(
            0.0,
            1.0 - cfg.max_gross_exposure / gross_ratio,
        )
        if reduction_fraction <= 0.0:
            return
        for asset in list(positions):
            position = positions.get(asset)
            if position is None:
                continue
            reduce_position(
                asset,
                timestamp,
                fill_price(asset, timestamp),
                position.quantity * reduction_fraction,
                reason="gross_guard",
            )


    def rebalance(timestamp: pd.Timestamp, target: pd.Series) -> None:
        equity = account_equity(timestamp, column="open")
        for asset in list(blocked_short_reentry):
            if float(target.get(asset, 0.0)) >= -1e-15:
                clear_blocked_short_reentry(asset)
        desired: dict[str, tuple[int, float]] = {}
        for asset, weight in target.items():
            weight = float(weight)
            if abs(weight) <= 1e-15:
                continue
            if asset not in candles:
                raise ValueError(f"target asset {asset} is absent from mark_candles")
            side = 1 if weight > 0 else -1
            blocked_window = blocked_short_reentry.get(asset)
            if side < 0 and blocked_window is not None:
                active_windows = [
                    window
                    for window in reentry_windows.get(asset, ())
                    if window[0] <= timestamp < window[1]
                ]
                current_window = (
                    max(active_windows, key=lambda item: item[0])
                    if active_windows
                    else None
                )
                if current_window is None or current_window[0] > blocked_window[0]:
                    clear_blocked_short_reentry(asset)
                elif timestamp < blocked_window[1]:
                    if (
                        cfg.short_stop_reentry_rearm_ma_days is not None
                        and short_reentry_ma_confirmed(asset, timestamp)
                    ):
                        clear_blocked_short_reentry(asset)
                    elif cfg.short_stop_reentry_rearm_below_stop:
                        stop_price = blocked_short_stop_price.get(asset)
                        last_close = last_completed_daily_close(asset, timestamp)
                        if (
                            stop_price is not None
                            and last_close is not None
                            and last_close < stop_price
                        ):
                            clear_blocked_short_reentry(asset)
                        else:
                            continue
                    else:
                        # A stop ends this reversal episode.  Do not reopen the
                        # same short merely because another asset caused a
                        # rebalance before the episode's scheduled expiry, or
                        # before the explicit post-stop confirmation.
                        continue
            desired[asset] = (1 if weight > 0 else -1, abs(weight) * equity)
        required_margin = sum(
            notional * _margin_ratio(cfg, side) for side, notional in desired.values()
        )
        scale = 1.0
        if required_margin > cfg.max_margin_utilization * equity:
            scale = cfg.max_margin_utilization * equity / required_margin
        desired = {
            asset: (side, notional * scale)
            for asset, (side, notional) in desired.items()
        }

        effective = desired
        if cfg.rebalance_no_trade_band > 0.0 and equity > 0.0:
            band_notional = cfg.rebalance_no_trade_band * equity
            current_gross = sum(
                position.quantity * fill_price(asset, timestamp)
                for asset, position in positions.items()
            )
            gross_cap = cfg.max_gross_exposure * equity
            # A no-trade buffer must never preserve an already breached gross
            # limit. It is also discarded if holding the buffer would create a
            # new breach after the target schedule adds other positions.
            if current_gross <= gross_cap + 1e-12:
                buffered: dict[str, tuple[int, float]] = {}
                for asset, (side, target_notional) in desired.items():
                    current = positions.get(asset)
                    if current is None or current.side != side:
                        buffered[asset] = (side, target_notional)
                        continue
                    price = fill_price(asset, timestamp)
                    current_notional = current.quantity * price
                    delta = target_notional - current_notional
                    if abs(delta) <= band_notional + 1e-12:
                        buffered[asset] = (side, current_notional)
                    else:
                        buffered_notional = max(
                            0.0,
                            target_notional - np.sign(delta) * band_notional,
                        )
                        buffered[asset] = (side, buffered_notional)
                projected_gross = sum(notional for _, notional in buffered.values())
                if projected_gross <= gross_cap + 1e-12:
                    effective = buffered

        # Reduce or close first so the released cash can fund increases.
        for asset in list(positions):
            price = fill_price(asset, timestamp)
            current = positions[asset]
            target_entry = effective.get(asset)
            if target_entry is None or target_entry[0] != current.side:
                close_position(asset, timestamp, price, reason="rebalance")
                continue
            desired_quantity = target_entry[1] / price
            if desired_quantity < current.quantity - 1e-12:
                reduce_position(
                    asset,
                    timestamp,
                    price,
                    current.quantity - desired_quantity,
                )

        # Open or increase only after reductions have settled.
        for asset, (side, notional) in effective.items():
            price = fill_price(asset, timestamp)
            current = positions.get(asset)
            if current is None:
                open_position(asset, timestamp, side, notional, price)
            else:
                current_notional = current.quantity * price
                if notional > current_notional + 1e-12:
                    increase_position(
                        asset,
                        timestamp,
                        price,
                        notional - current_notional,
                    )

    previous_gross_exposure = 0.0
    for timestamp in index:
        timestamp = pd.Timestamp(timestamp)

        # A provider gap after a delisting cannot be carried indefinitely.
        # ``exit_last`` closes on the first gap; ``carry`` is an explicit
        # diagnostic policy with a hard hour limit; ``error`` is production.
        if cfg.missing_mark_policy in {"exit_last", "carry"}:
            for asset in list(positions):
                frame = candles.get(asset)
                if frame is None:
                    raise ValueError(f"missing mark history for held asset {asset}")
                if timestamp not in frame.index:
                    prior = frame.index[frame.index < timestamp]
                    if prior.empty:
                        raise ValueError(f"no prior mark for held asset {asset} at {timestamp}")
                    last_time = pd.Timestamp(prior[-1])
                    hours = (timestamp - last_time).total_seconds() / 3600.0
                    if cfg.missing_mark_policy == "exit_last" or hours > cfg.missing_mark_max_carry_hours:
                        close_position(
                            asset,
                            timestamp,
                            float(frame.at[last_time, "close"]),
                            reason="missing_mark_exit",
                        )
                    else:
                        mark_carries.append(
                            {
                                "timestamp": timestamp,
                                "asset": asset,
                                "last_mark_time": last_time,
                                "hours": hours,
                                "price": float(frame.at[last_time, "close"]),
                            }
                        )

        if (
            cfg.hard_gross_exposure is not None
            and previous_gross_exposure > cfg.hard_gross_exposure + 1e-12
        ):
            reduce_gross_to_target(timestamp)

        # Funding is settled before the hourly liquidation check.
        for asset in positions:
            check_funding_coverage(asset, timestamp)
        if timestamp in funding.index:
            for asset, position in list(positions.items()):
                rate: float | None = None
                carried = False
                if asset in funding.columns:
                    raw_rate = funding.at[timestamp, asset]
                    if not pd.isna(raw_rate):
                        rate = float(raw_rate)
                if rate is None:
                    # The panel index is the union of every asset's settlements.
                    # A NaN on another asset's settlement hour is not a missing
                    # settlement for this asset; requiring a rate there would
                    # make a valid 8h asset fail whenever a 4h asset settles.
                    if not settlement_due(asset, timestamp):
                        continue
                    if cfg.funding_missing_policy == "error":
                        if asset not in funding.columns:
                            raise ValueError(
                                f"missing funding column for held asset {asset} at {timestamp}"
                            )
                        raise ValueError(f"missing funding for held asset {asset} at {timestamp}")
                    if cfg.funding_missing_policy == "skip":
                        continue
                    if cfg.funding_missing_policy == "carry_last":
                        rate = carried_rate(asset, timestamp)
                    else:
                        rate = adverse_median_rate(asset, timestamp)
                    carried = True
                if cfg.funding_stress == "long-adverse" and position.side > 0:
                    rate = max(rate, 0.0)
                elif cfg.funding_stress == "short-adverse" and position.side < 0:
                    rate = min(rate, 0.0)
                elif cfg.funding_stress == "two-sided-adverse":
                    rate = abs(rate) if position.side > 0 else -abs(rate)
                elif cfg.funding_stress != "none":
                    # A side-specific stress must not let income on the other
                    # side offset the adverse funding being tested.
                    rate = 0.0
                rate *= cfg.funding_multiplier
                price = mark(asset, timestamp, "open")
                notional = position.quantity * price
                amount = -position.side * rate * notional
                position.margin += amount
                funding_events.append(
                    {
                        "timestamp": timestamp,
                        "asset": asset,
                        "side": "long" if position.side > 0 else "short",
                        "rate": rate,
                        "notional": notional,
                        "amount": amount,
                        "carried": carried,
                    }
                )

        # Pre-registered side-specific stops are checked before liquidation.
        # With the standard 50% margin buffer, a 20% stop is crossed well
        # before the isolated-leg liquidation price.
        for asset in list(positions):
            stop_out_long(asset, timestamp)
            stop_out_short(asset, timestamp)

        # A funding deficit or a mark-path breach liquidates the isolated leg.
        for asset in list(positions):
            liquidate_position(asset, timestamp)

        if timestamp in execution_times:
            target = execution_times[timestamp]
            target_changed = not _target_equal(last_target, target)
            if target_changed:
                rebalance(timestamp, target)
                last_target = target.copy()
                for asset in positions:
                    check_funding_coverage(asset, timestamp)
            if cfg.normalize_isolated_margin == "daily" or (
                cfg.normalize_isolated_margin == "rebalance" and target_changed
            ):
                normalize_isolated_margins(timestamp)

        equity = account_equity(timestamp)
        gross_notional = sum(
            position.quantity * mark(asset, timestamp)
            for asset, position in positions.items()
        )
        gross_ratio = gross_notional / equity if equity > 0.0 else float("nan")
        equity_values.append(equity)
        cash_values.append(cash)
        gross_values.append(gross_ratio)
        previous_gross_exposure = gross_ratio

    equity_curve = pd.Series(equity_values, index=index, name="equity")
    cash_curve = pd.Series(cash_values, index=index, name="cash")
    gross_exposure = pd.Series(gross_values, index=index, name="gross_exposure")
    daily_equity = equity_curve.resample("1D").last().dropna()
    # The first daily point is not a free baseline: the engine can open at the
    # first execution hour and mark the book to the same day's close.  Treating
    # that first row as a zero return drops real PnL (the live OOS run's first
    # day moved 500 -> 515.35 before this fix).  Measure the first completed
    # daily point against the engine's initial capital instead.
    daily_returns = daily_equity.pct_change()
    if not daily_equity.empty:
        daily_returns.iloc[0] = float(daily_equity.iloc[0]) / float(
            cfg.initial_capital
        ) - 1.0
    daily_returns = daily_returns.fillna(0.0)
    drawdown = equity_curve / equity_curve.cummax() - 1.0
    return DerivativeBacktestResult(
        equity_curve=equity_curve,
        cash_curve=cash_curve,
        gross_exposure=gross_exposure,
        daily_equity=daily_equity,
        daily_returns=daily_returns,
        drawdown=drawdown,
        trades=pd.DataFrame(trades, columns=_TRADE_COLUMNS),
        funding=pd.DataFrame(funding_events, columns=_FUNDING_COLUMNS),
        liquidations=pd.DataFrame(liquidation_events, columns=_LIQUIDATION_COLUMNS),
        positions=pd.DataFrame(position_entries, columns=_POSITION_COLUMNS),
        margin_events=pd.DataFrame(margin_events, columns=_MARGIN_EVENT_COLUMNS),
        order_quantizations=pd.DataFrame(
            order_quantizations,
            columns=_ORDER_QUANTIZATION_COLUMNS,
        ),
        order_skips=pd.DataFrame(order_skips, columns=_ORDER_SKIP_COLUMNS),
        mark_carries=pd.DataFrame(mark_carries, columns=_MARK_CARRY_COLUMNS),
        fill_downgrades=pd.DataFrame(downgrade_events, columns=_FILL_DOWNGRADE_COLUMNS),
        stop_events=pd.DataFrame(stop_events, columns=_STOP_EVENT_COLUMNS),
    )


__all__ = ["DerivativeBacktestConfig", "DerivativeBacktestResult", "run_derivative_backtest"]
