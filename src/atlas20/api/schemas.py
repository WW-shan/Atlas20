"""Pydantic schemas for the Atlas20 R3 API contract."""

from __future__ import annotations

from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from atlas20.api import _time


RunStatusEnum = Literal["queued", "running", "completed", "failed", "cancelled"]
StrategyFamily = Literal["ATLAS", "Momentum", "MeanRev", "Carry", "Other"]
ChartRange = Literal["1M", "3M", "YTD", "1Y", "ALL"]
DataSourceKind = Literal["real", "fallback"]
RunId = Annotated[str, StringConstraints(pattern=r"^btk_\d{4,6}$")]
ReportId = Annotated[str, StringConstraints(pattern=r"^[a-z0-9_-]{1,64}$")]


class ApiModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True)


class StrictApiModel(BaseModel):
    """Request models reject unknown keys to surface frontend/backend drift."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")


class ChampionSummary(ApiModel):
    strategy: str
    display_name: str
    window_start: str
    window_end: str
    min_history_days: int | None = None
    min_daily_dollar_volume: float | None = None
    leader_pool: str | None = None
    rebalance_frequency: str | None = None
    regime_mode: str | None = None
    risk_off_asset: str | None = None
    initial_asset: str | None = None
    btc_stop_lookback_days: int | None = None
    btc_stop_confirm_days: int | None = None
    weight_momentum_rank: float | None = None
    weight_ret_21_rank: float | None = None
    weight_ret_42_rank: float | None = None
    weight_near_high_rank: float | None = None
    multiple: float
    total_return: float | None = None
    cagr: float
    sharpe: float
    max_drawdown: float
    annualized_turnover: float
    monthly_win_rate: float
    ending_equity: float


class StrategySummary(ApiModel):
    strategy: str
    multiple: float
    cagr: float
    sharpe: float
    max_drawdown: float
    annualized_turnover: float | None = None
    monthly_win_rate: float | None = None


class SeriesPoint(ApiModel):
    date: str
    value: float


class SelectionHistoryRow(ApiModel):
    rebalance_date: str
    coin_id: str
    coin_rank: int
    coin_score: float | None = None
    coin_weight: float


class Aum(ApiModel):
    current: float
    deltaPct: float
    sparkline: list[float]


class StrategyBreakdownItem(ApiModel):
    family: str
    count: int


class StrategiesBreakdown(ApiModel):
    total: int
    breakdown: list[StrategyBreakdownItem]


class RegimeInfo(ApiModel):
    label: Literal["RISK-ON", "NEUTRAL", "RISK-OFF"]
    score: float
    model: str


class RebalanceSwap(ApiModel):
    out: str
    in_: str = Field(alias="in")
    deltaPct: float


class RebalanceInfo(ApiModel):
    ts: str
    swaps: list[RebalanceSwap]


class EquityOverlayPoint(ApiModel):
    ts: str
    atlas: float
    btc: float


class EquityOverlay(ApiModel):
    series: list[EquityOverlayPoint]
    range: ChartRange
    atlas_label: str
    btc_label: str


class HeroKpi(ApiModel):
    ytdReturn: float
    sharpe: float
    maxDd: float
    winRate: float


class OverviewPayload(ApiModel):
    champion: ChampionSummary
    top_strategies: list[StrategySummary]
    equity_curve: list[SeriesPoint]
    daily_returns: list[SeriesPoint]
    selection_history: list[SelectionHistoryRow]
    aum: Aum
    strategies: StrategiesBreakdown
    regime: RegimeInfo
    rebalance: RebalanceInfo
    equity_overlay: EquityOverlay
    hero_kpi: HeroKpi
    last_sync_seconds: int
    data_source: DataSourceKind = "real"


class LiveWeight(ApiModel):
    asset: str
    target: float | None = None
    current: float | None = None


class LiveDataQuality(ApiModel):
    complete: bool
    date: str | None = None
    market_cap_coverage: float | None = None
    median_volume_ratio: float | None = None
    reasons: list[str] = Field(default_factory=list)


class LiveFrozenMetrics(ApiModel):
    trial_id: str
    fill_hours: float | None = None
    fill_policy: str | None = None
    multiple: float | None = None
    sharpe: float | None = None
    max_drawdown: float | None = None
    rolling_1y_worst: float | None = None
    best_year_removed: float | None = None
    turnover_annual: float | None = None
    avg_gross_exposure: float | None = None
    observed_weight_share: float | None = None
    deflated_sharpe_probability: float | None = None


class LiveSpotPayload(ApiModel):
    trial_id: str
    status: Literal["provisional", "validated"]
    signal_date: str | None = None
    panel_last_date: str | None = None
    next_check_date: str | None = None
    gross_exposure: float | None = None
    current_gross_exposure: float | None = None
    btc_gate_open: bool
    trade_required: bool
    cost_bps: float | None = None
    rule: str
    weights: list[LiveWeight] = Field(default_factory=list)
    data_quality: LiveDataQuality
    frozen: list[LiveFrozenMetrics] = Field(default_factory=list)


class LiveOosStressRow(ApiModel):
    fill_policy: str | None = None
    cost_bps: float | None = None
    multiple: float | None = None
    cagr: float | None = None
    sharpe: float | None = None
    max_drawdown: float | None = None


class LiveOosPayload(ApiModel):
    trial_id: str
    start: str | None = None
    end: str | None = None
    days: int
    fill_policy: str | None = None
    cost_bps: float | None = None
    multiple: float
    cagr: float | None = None
    sharpe: float | None = None
    max_drawdown: float | None = None
    benchmark_fill_policy: str | None = None
    benchmark_multiple: float
    benchmark_cagr: float | None = None
    benchmark_sharpe: float | None = None
    benchmark_max_drawdown: float | None = None
    stress: list[LiveOosStressRow] = Field(default_factory=list)


class LiveExecutionPayload(ApiModel):
    status: str
    execution_hint: str | None = None
    signal_date: str | None = None
    spec: str | None = None
    equity_before: float | None = None
    equity_after: float | None = None
    balance_after: float | None = None
    position_value: float | None = None
    traded: bool
    margin_mode: str | None = None
    failures: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class LiveAuditCheck(ApiModel):
    check: str
    detail: str
    hard: bool
    ok: bool


class LiveHealthPayload(ApiModel):
    status: Literal["healthy", "attention"]
    checked_at: str | None = None
    audit_exit: int | None = None
    issues: list[str] = Field(default_factory=list)
    hard_failures: int
    equity: float | None = None
    position_value: float | None = None
    signal_date: str | None = None
    spec: str | None = None
    checks: list[LiveAuditCheck] = Field(default_factory=list)


class LiveEquivalencePayload(ApiModel):
    passed: bool
    checked_at: str | None = None
    backtest_end: str | None = None
    live_end: str | None = None
    differing_event_days: int
    differences: list[str] = Field(default_factory=list)
    events_only_in_backtest: list[str] = Field(default_factory=list)
    events_only_in_live: list[str] = Field(default_factory=list)
    overlapping_event_days: int
    spec: str | None = None
    trial_id_backtest: str | None = None
    trial_id_live: str | None = None


class LiveJournalRow(ApiModel):
    date: str | None = None
    run_at_utc: str | None = None
    signal_date: str | None = None
    equity: float | None = None
    position_value: float | None = None
    cash: float | None = None
    day_pnl: float | None = None
    day_return: float | None = None
    fees_today: float | None = None
    funding_total: float | None = None
    unrealised_pnl: float | None = None
    positions: int | None = None
    trades: int | None = None
    notes: list[str] = Field(default_factory=list)


class LiveDerivativesPayload(ApiModel):
    execution: LiveExecutionPayload
    health: LiveHealthPayload
    equivalence: LiveEquivalencePayload
    journal: list[LiveJournalRow] = Field(default_factory=list)


class LiveArtifactStatus(ApiModel):
    id: str
    section: str
    path: str
    available: bool


class LiveResearchPayload(ApiModel):
    spot: LiveSpotPayload | None = None
    oos: LiveOosPayload | None = None
    derivatives: LiveDerivativesPayload | None = None
    artifacts: list[LiveArtifactStatus]


HandoffRegimeState = Literal[
    "IDLE_CASH_READY",
    "WARMUP_DRAIN",
    "PRE_OPEN_RECLAIM_WARNING",
    "ACTIVE_TREND",
]

LeaderboardFrontierStatus = Literal[
    "TOP1_LEADER",
    "TOP3_FRONTIER",
    "HYSTERESIS_HOLD",
    "BELOW_FRONTIER",
    "FAIL_BTC_HURDLE",
    "NEGATIVE_MOMENTUM",
]

FillLiquidityRole = Literal["MAKER", "TAKER", "BLENDED"]
LiveGateState = Literal["ok", "warning", "pending", "error"]


class LiveHandoffPayload(ApiModel):
    schema_version: Literal["1.0"] = "1.0"
    active_track: str
    tracked_spec: str
    venue: Literal["bitget_uta_v3"] = "bitget_uta_v3"
    as_of_utc: str
    signal_date: str | None = None
    latest_event_date: str | None = None
    regime_state: HandoffRegimeState
    cutover_pending: bool
    handoff_reason_zh: str
    wakeup_sma_price: float | None = None
    wakeup_sma_window: int | None = None
    btc_distance_to_wakeup_pct: float | None = None
    warmup_drain_threshold_pct: float = -4.0
    target_gross_exposure: float
    current_gross_exposure: float
    required_margin_fraction: float
    raw_required_margin_fraction: float | None = None
    margin_cap_bound: bool = False
    safety_reserve_fraction: float
    idle_allocatable_fraction: float
    incremental_reclaim_fraction: float
    account_equity_usdt: float
    available_usdt: float
    locked_margin_usdt: float
    idle_allocatable_usdt: float
    btc_price: float | None = None
    btc_sma_75: float | None = None
    btc_sma_100: float | None = None
    btc_sma_125: float | None = None
    g4p_btc_ramp: float = 0.0
    b2_breadth_ramp: float = 0.0
    b2_breadth_mean: float | None = None
    d1_dispersion_scalar: float = 1.0
    next_prepare_utc: str = "00:18:00Z"
    next_execute_utc: str = "01:05:00Z"
    prepared_manifest_ok: bool


class LivePeerArbStatus(ApiModel):
    dashboard_url: str
    reachable: bool
    mode: str | None = None
    deployed_usd: float | None = None
    eod_equity_usd: float | None = None
    unrealized_pnl_usd: float | None = None
    burn_in_status: str | None = None
    active_pairs: int | None = None
    as_of_utc: str | None = None


class LiveDashboardAccountSummary(ApiModel):
    equity_usdt: float
    cash_usdt: float
    locked_margin_usdt: float
    gross_position_notional_usdt: float
    gross_exposure_multiple: float
    margin_utilization: float
    unrealised_pnl_usdt: float
    day_pnl_usdt: float | None = None
    day_return_pct: float | None = None
    cumulative_return_pct: float | None = None
    max_drawdown_pct: float | None = None
    active_track: str
    tracked_spec: str
    snapshot_spec: str | None = None
    as_of_utc: str
    pre_cutover_fallback_notice: str | None = None


class LiveG4pLayer(ApiModel):
    ramp_value: float
    gate_open: bool
    btc_price: float | None = None
    sma_75: float | None = None
    sma_100: float | None = None
    sma_125: float | None = None
    wakeup_sma_price: float | None = None
    wakeup_sma_window: int | None = None
    daily_vol_60d: float | None = None
    distance_to_wakeup_pct: float | None = None


class LiveB2Layer(ApiModel):
    breadth_40d: float | None = None
    breadth_50d: float | None = None
    breadth_60d: float | None = None
    breadth_mean: float | None = None
    ramp_low: float
    ramp_high: float
    book_b_ramp: float
    two_book_scalar: float


class LiveD1Layer(ApiModel):
    dispersion_14d: float | None = None
    dispersion_21d: float | None = None
    dispersion_28d: float | None = None
    scalar: float


class LiveLeaderboardRow(ApiModel):
    rank: int
    asset: str
    symbol: str
    bitget_symbol: str | None = None
    close: float | None = None
    uni5_score: float | None = None
    fast_agree_ratio: float
    vs_btc_excess: float | None = None
    hurdles_passed: int
    top3_frontier_status: LeaderboardFrontierStatus
    vol_60d: float | None = None
    target_weight: float


class LiveL106Funnel(ApiModel):
    signal_date: str | None = None
    layer1_g4p: LiveG4pLayer
    layer2_b2: LiveB2Layer
    layer3_d1: LiveD1Layer
    combined_macro_multiplier: float
    top3_eligible_mean_score: float | None = None
    btc_uni5_score: float | None = None
    leaderboard: list[LiveLeaderboardRow] = Field(default_factory=list)


class LivePositionRow(ApiModel):
    symbol: str
    asset: str
    side: Literal["long", "short"]
    qty: float
    entry_price: float
    mark_price: float
    notional_usdt: float
    isolated_margin_usdt: float
    margin_ratio_pct: float
    leverage: float
    unrealised_pnl_usdt: float
    liquidation_price: float | None = None
    distance_to_liq_pct: float | None = None
    stop_loss_price: float | None = None
    buffer_healthy: bool


class LiveChildFillRow(ApiModel):
    order_id: str
    leg_type: str
    qty: float
    avg_price: float
    notional_usdt: float
    fee_usdt: float
    fee_bps: float
    status: str


class LiveFillRow(ApiModel):
    date: str
    triggered_at: str | None = None
    order_id: str
    symbol: str
    action: str
    side: str
    position_side: str
    qty: float
    avg_price: float
    notional_usdt: float
    fee_usdt: float
    realized_fee_bps: float
    liquidity_role: FillLiquidityRole
    maker_share_pct: float
    child_leg_count: int
    child_fills: list[LiveChildFillRow] = Field(default_factory=list)
    reason: str | None = None


class LiveEquityPoint(ApiModel):
    date: str
    equity_usdt: float
    cash_usdt: float
    position_value_usdt: float
    day_return_pct: float
    cumulative_return_pct: float
    drawdown_pct: float


class LiveGateStatus(ApiModel):
    id: str
    label: str
    schedule: str
    state: LiveGateState
    detail: str
    checked_at: str | None = None


class LiveCacheMeta(ApiModel):
    cached: bool
    compute_ms: float


class LiveDashboardPayload(ApiModel):
    account: LiveDashboardAccountSummary
    handoff: LiveHandoffPayload
    peer_arb_url: str = "http://127.0.0.1:8787"
    peer_arb: LivePeerArbStatus | None = None
    funnel: LiveL106Funnel
    positions: list[LivePositionRow] = Field(default_factory=list)
    recent_fills: list[LiveFillRow] = Field(default_factory=list)
    equity_curve: list[LiveEquityPoint] = Field(default_factory=list)
    gates: list[LiveGateStatus] = Field(default_factory=list)
    cache_meta: LiveCacheMeta


class RunWindow(ApiModel):
    start: str
    end: str


class RunRow(ApiModel):
    run_id: str
    strategy: str
    selected_strategy: str | None = None
    strategy_family: StrategyFamily | None = None
    universe: str
    window: RunWindow
    status: RunStatusEnum
    return_pct: float | None = None
    sharpe: float | None = None
    max_dd: float | None = None
    duration_s: int | None = None
    eta_s: int | None = None
    spark: list[float] | None = None
    created_at: str
    favorited: bool | None = None


class RunRowSummary(ApiModel):
    run_id: str
    strategy: str
    status: RunStatusEnum
    duration_s: int | None = None
    eta_s: int | None = None
    params_summary: str
    favorited: bool | None = None


class RunDetailEquityOverlay(ApiModel):
    series: list[EquityOverlayPoint]


class RunDetailSeriesPoint(ApiModel):
    ts: str
    atlas: float
    btc: float


class RunKpi(ApiModel):
    cagr: float
    sharpe: float
    sortino: float
    max_dd: float
    calmar: float
    win_rate: float


class RunTurnoverRow(ApiModel):
    strategy: str
    annualized_turnover: float | None = None
    avg_turnover_per_rebalance: float | None = None
    average_holdings: float | None = None


class RunTradeRow(ApiModel):
    rebalance_date: str
    strategy: str | None = None
    coin_id: str
    coin_rank: int | None = None
    coin_score: float | None = None
    coin_weight: float | None = None


class RunDetailPayload(RunRow):
    selected_strategy: str | None = None
    equity_overlay: RunDetailEquityOverlay
    kpi: RunKpi
    drawdown_series: list[RunDetailSeriesPoint] = Field(default_factory=list)
    return_series: list[RunDetailSeriesPoint] = Field(default_factory=list)
    turnover_rows: list[RunTurnoverRow] = Field(default_factory=list)
    trade_rows: list[RunTradeRow] = Field(default_factory=list)


class RunsListResponse(ApiModel):
    items: list[RunRow]
    total: int
    page: int
    pageSize: int


class BacktestUniverse(StrictApiModel):
    topN: int = Field(ge=1, le=50)
    excludeStable: bool
    excludeWrapped: bool


class BacktestWindow(StrictApiModel):
    start: date
    end: date
    rebalance: Literal["Weekly", "Biweekly", "Monthly"]

    @model_validator(mode="after")
    def validate_date_order(self) -> "BacktestWindow":
        if self.start > self.end:
            raise ValueError("start must be on or before end")
        return self


class BacktestAllocation(StrictApiModel):
    positionPct: float = Field(ge=0)
    slots: int = Field(ge=1)


class BacktestCosts(StrictApiModel):
    feeBps: float = Field(ge=0)
    slippageBps: float = Field(ge=0)


class BacktestConfig(StrictApiModel):
    preset: str
    universe: BacktestUniverse
    window: BacktestWindow
    allocation: BacktestAllocation
    costs: BacktestCosts

    @model_validator(mode="after")
    def validate_resources(self) -> "BacktestConfig":
        if (self.window.end - self.window.start).days > 365 * 10:
            raise ValueError("window span must not exceed 10 years")
        if self.window.end > _time.today():
            raise ValueError("end date must not be in the future")
        if self.allocation.slots > self.universe.topN:
            raise ValueError("allocation.slots must be ≤ universe.topN")
        if self.costs.feeBps + self.costs.slippageBps > 1000:
            raise ValueError("costs.feeBps + costs.slippageBps must be ≤ 1000")
        return self


class OptionsUniverseSize(ApiModel):
    topN: int
    label: str


class OptionsRebalance(ApiModel):
    value: Literal["Weekly", "Biweekly", "Monthly"]
    label: str


class PresetOption(ApiModel):
    slug: str
    display_name: str


class StrategyOption(ApiModel):
    strategy: str
    display_name: str


class OptionsPayload(ApiModel):
    presets: list[PresetOption]
    strategies: list[StrategyOption] = Field(default_factory=list)
    universes: list[OptionsUniverseSize]
    rebalances: list[OptionsRebalance]
    feeBpsRange: list[float]
    slippageBpsRange: list[float]
    sectors: list[str]
    latestVerifiedDate: str | None = None


class StrategyLabMatrixRequest(StrictApiModel):
    presets: list[str] = Field(min_length=1)
    top_ns: list[int] = Field(alias="topNs", min_length=1)
    rebalances: list[Literal["Weekly", "Biweekly", "Monthly"]] = Field(min_length=1)
    base_config: BacktestConfig = Field(alias="baseConfig")


class StrategyLabResult(ApiModel):
    run_id: str
    preset: str
    topN: int
    rebalance: Literal["Weekly", "Biweekly", "Monthly"]
    status: RunStatusEnum
    return_pct: float | None = None
    sharpe: float | None = None
    max_dd: float | None = None
    calmar: float | None = None


class StrategyLabBatchResponse(ApiModel):
    batch_id: str
    runs: list[RunRowSummary]
    total: int


class StrategyLabBatchPayload(ApiModel):
    batch_id: str
    status_counts: dict[str, int]
    runs: list[RunRow]
    results: list[StrategyLabResult]


class HistoryFilter(StrictApiModel):
    q: str = ""
    chips: list[str] = Field(default_factory=list)
    dateRange: Literal["7d", "30d", "90d", "ytd", "all"] = "30d"
    page: int = Field(default=1, ge=1)
    pageSize: int = Field(default=14, ge=1)


CompareMetricKey = Literal[
    "cagr",
    "sharpe",
    "sortino",
    "max_dd",
    "calmar",
    "win_rate",
    "avg_turnover",
    "trades_per_year",
]


class CompareMetrics(ApiModel):
    cagr: dict[str, float]
    sharpe: dict[str, float]
    sortino: dict[str, float]
    max_dd: dict[str, float]
    calmar: dict[str, float]
    win_rate: dict[str, float]
    avg_turnover: dict[str, float]
    trades_per_year: dict[str, float]


class CompareSharedHolding(ApiModel):
    symbol: str
    count: int
    total: int


class CompareOverlap(ApiModel):
    symbols: list[str]
    matrix: list[list[float]]
    sharedHoldings: list[CompareSharedHolding]


class CompareEquityPoint(ApiModel):
    ts: str
    values: dict[str, float]


class ComparePayload(ApiModel):
    strategies: list[StrategyOption] = Field(default_factory=list)
    equity: list[CompareEquityPoint]
    metrics: CompareMetrics
    overlap: CompareOverlap
    data_source: DataSourceKind = "real"


class UniverseTimelineSegment(ApiModel):
    token: str
    start: str
    end: str


class UniverseRotation(ApiModel):
    ts: str
    label: str


class UniverseRange(ApiModel):
    start: str
    end: str


class UniverseTimelinePayload(ApiModel):
    tokens: list[str]
    segments: list[UniverseTimelineSegment]
    rotations: list[UniverseRotation]
    range: UniverseRange
    data_source: DataSourceKind = "real"


DataSourceStatus = Literal["healthy", "degraded", "error"]


class DataSource(ApiModel):
    id: str
    name: str
    status: DataSourceStatus
    last_sync_seconds: int


DataAlertSeverity = Literal["rose", "cyan", "emerald"]
DataAlertIcon = Literal["alert-triangle", "info", "check-circle"]


class DataAlert(ApiModel):
    id: str
    severity: DataAlertSeverity
    title: str
    meta: str
    ts: str
    icon: DataAlertIcon
    source: str


DataFreshnessStatus = Literal[
    "ok",
    "pending",
    "running",
    "stale",
    "missing",
    "failed",
    "stalled",
    "disabled",
]


class DataFreshness(ApiModel):
    status: DataFreshnessStatus
    reason: str
    checked_at: str
    last_success_at: str | None = None
    last_success_date: str | None = None
    latest_primary_date: str | None = None
    latest_independent_date: str | None = None
    scheduled_for: str
    deadline: str
    no_advance_days: int
    source_dates: dict[str, str | None]


ReportFormat = Literal["markdown", "pdf", "png", "csv", "bundle"]
ReportStatus = Literal["ready", "generating"]
ReportThumbKind = Literal["equity", "lines", "heatmap", "bars", "horizontal-bars", "sparkbar"]


class FeaturedDigest(ApiModel):
    id: str
    title: str
    subtitle: str
    formats: list[ReportFormat]
    defaultFormat: ReportFormat
    generated_at: str


class ReportEntry(ApiModel):
    id: str
    title: str
    subtitle: str
    thumbnail: ReportThumbKind
    status: ReportStatus
    highlight: bool | None = None
    generated_at: str
    size_bytes: int
    report_type: Literal["weekly", "run", "compare", "universe"]


class GeneratedReportFile(ApiModel):
    id: str
    run_id: str | None = None
    kind: ReportFormat
    path: str
    sha256: str
    size_bytes: int
    generated_at: str


class GenerateReportRequest(StrictApiModel):
    run_id: RunId | None = None
    type: Literal["weekly", "run", "compare", "universe"] = "run"
    formats: list[ReportFormat] = Field(default_factory=list, min_length=1)
    format: ReportFormat | None = None
    strategy: str | None = None
    notes: str | None = None

    @model_validator(mode="before")
    @classmethod
    def normalize_single_format(cls, data: object) -> object:
        if isinstance(data, dict) and not data.get("formats") and data.get("format"):
            data = dict(data)
            data["formats"] = [data["format"]]
        return data


class GenerateReportResponse(ApiModel):
    job_id: str
    status: Literal["completed"]
    files: list[GeneratedReportFile]
    warnings: list[str]
