"""Console service functions for the Atlas20 Research Console API."""

from __future__ import annotations

import csv
import hashlib
import json
import logging
import math
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from sqlmodel import Session

from atlas20.api import mock_data
from atlas20.api._time import today, utc_iso_from_path_mtime, utc_now
from atlas20.api.config_adapter import to_research_config, validate_preset
from atlas20.api.data_access._common import _format_display_name
from atlas20.api.data_access.compare import UnknownCompareIdError, load_compare_from_reports
from atlas20.api.data_access.live import load_live_research
from atlas20.api.data_access.live_dashboard import load_live_dashboard, load_live_handoff
from atlas20.api.data_access.options import load_options_from_reports
from atlas20.api.data_access.overview import load_overview_from_reports
from atlas20.api.data_access.universe import (
    load_data_alerts_from_processed,
    load_universe_timeline_from_processed,
)
from atlas20.api.schemas import (
    BacktestConfig,
    ComparePayload,
    DataAlert,
    DataSource,
    DataSourceStatus,
    FeaturedDigest,
    LiveDashboardPayload,
    LiveHandoffPayload,
    LiveResearchPayload,
    OptionsPayload,
    OverviewPayload,
    ReportEntry,
    RunDetailPayload,
    RunRow,
    RunRowSummary,
    StrategyLabBatchPayload,
    StrategyLabBatchResponse,
    StrategyLabMatrixRequest,
    StrategyLabResult,
    UniverseTimelinePayload,
)
from atlas20.api.db.models import ReportFile, Run
from atlas20.api.repositories import IdempotencyRepo, KvRepo, ReportsRepo, RunsRepo
from atlas20.api.services_download import resolve_download as _resolve_download
from atlas20.api.services.mock_impl import MockConsoleService as MockConsoleService
from atlas20.api.services.protocols import ConsoleService as ConsoleService
from atlas20.api.services.real_impl import RealConsoleService as RealConsoleService
from atlas20.api.settings import Settings, get_settings

logger = logging.getLogger(__name__)

RUN_FAMILY_CHIPS = {"ATLAS", "Momentum", "MeanRev", "Carry", "Other"}
RUN_STATUS_CHIPS = {"queued", "running", "completed", "failed", "cancelled"}
DATA_SOURCE_CACHE_TTL_SECONDS = 300
DATA_SOURCE_STALE_SECONDS = 999999
STRATEGY_LAB_MAX_RUNS = 24
_DATA_SOURCES_CACHE: tuple[Path, float, list[DataSource]] | None = None


def get_overview() -> OverviewPayload:
    settings = get_settings().model_copy(update={"anchor_date": today()})
    payload, _used_fallback = _load_overview_payload(settings, log_warning=True)
    return OverviewPayload.model_validate(payload)


def get_live_research() -> LiveResearchPayload:
    return LiveResearchPayload.model_validate(load_live_research(get_settings()))


def get_live_handoff() -> LiveHandoffPayload:
    return LiveHandoffPayload.model_validate(load_live_handoff(get_settings()))


def get_live_dashboard() -> LiveDashboardPayload:
    return LiveDashboardPayload.model_validate(load_live_dashboard(get_settings()))


def get_options_payload() -> OptionsPayload:
    settings = get_settings()
    try:
        payload = load_options_from_reports(settings)
    except (FileNotFoundError, ValueError) as exc:
        logger.warning("Falling back to mock options: %s", exc)
        payload = deepcopy(mock_data.fallback_options)
        # Fresh install (no reports yet): replace the hardcoded mock preset
        # names with the real preset slugs derivable from config/*.yaml so a
        # new clone of the repo still shows real, runnable preset names in
        # the dropdown instead of "ATLAS Adaptive v3" etc. that don't map to
        # any actual yaml.
        yaml_presets = _preset_names_from_configs(settings)
        if yaml_presets:
            payload["presets"] = yaml_presets
    return OptionsPayload.model_validate(_options_with_display_names(payload))


def _options_with_display_names(payload: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(payload)
    normalized["presets"] = [_preset_option(item) for item in normalized.get("presets", [])]
    normalized["strategies"] = [_strategy_option(item) for item in normalized.get("strategies", [])]
    return normalized


def _preset_option(item: Any) -> dict[str, str]:
    if isinstance(item, dict):
        slug = str(item.get("slug", ""))
        display_name = str(item.get("display_name") or _format_display_name(slug))
        return {"slug": slug, "display_name": display_name}
    slug = str(item)
    return {"slug": slug, "display_name": _format_display_name(slug)}


def _strategy_option(item: Any) -> dict[str, str]:
    if isinstance(item, dict):
        strategy = str(item.get("strategy", ""))
        display_name = str(item.get("display_name") or _format_display_name(strategy))
        return {"strategy": strategy, "display_name": display_name}
    strategy = str(item)
    return {"strategy": strategy, "display_name": _format_display_name(strategy)}


def _preset_names_from_configs(settings: Settings) -> list[str]:
    """List preset slugs from config/*.yaml (excluding sectors.yaml shared config)."""
    config_dir = settings.project_root / "config"
    if not config_dir.is_dir():
        return []
    presets: list[str] = []
    for candidate in sorted(config_dir.glob("*.yaml")):
        slug = candidate.stem
        if slug == "sectors":
            # sectors.yaml carries the sector-mapping shared across runs and
            # is not itself a runnable preset.
            continue
        presets.append(slug)
    return presets


def list_runs_queue(session: Session) -> list[RunRowSummary]:
    return [_run_to_summary(row) for row in RunsRepo(session).list_queue()]


def _date_cutoff(date_range: str) -> date | None:
    if date_range == "all":
        return None
    current_day = today()
    if date_range == "ytd":
        return date(current_day.year, 1, 1)
    days = {"7d": 7, "30d": 30, "90d": 90}.get(date_range, 30)
    return current_day - timedelta(days=days)


def _datetime_to_api_iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat(timespec="seconds").replace("+00:00", "Z")


def _spark_values(value: str | None) -> list[float] | None:
    if not value:
        return None
    try:
        raw = json.loads(value)
    except json.JSONDecodeError:
        return None
    return raw if isinstance(raw, list) else None


def _run_to_row(run: Run) -> RunRow:
    return RunRow.model_validate(
        {
            "run_id": run.run_id,
            "strategy": run.strategy,
            "strategy_family": run.strategy_family,
            "universe": run.universe,
            "window": {"start": run.window_start.isoformat(), "end": run.window_end.isoformat()},
            "status": run.status,
            "return_pct": run.return_pct,
            "sharpe": run.sharpe,
            "max_dd": run.max_dd,
            "duration_s": run.duration_s,
            "eta_s": run.eta_s,
            "spark": _spark_values(run.spark),
            "created_at": _datetime_to_api_iso(run.created_at),
            "favorited": run.favorited,
        }
    )


def _run_to_summary(run: Run) -> RunRowSummary:
    return RunRowSummary.model_validate(
        {
            "run_id": run.run_id,
            "strategy": run.strategy,
            "status": run.status,
            "duration_s": run.duration_s,
            "eta_s": run.eta_s,
            "params_summary": _params_summary_from_run(run),
            "favorited": run.favorited,
        }
    )


def _params_summary_from_run(run: Run) -> str:
    if run.params:
        try:
            return _params_summary_from_config(BacktestConfig.model_validate(json.loads(run.params)))
        except (json.JSONDecodeError, ValueError):
            pass
    return f"{run.universe} \u00b7 {run.window_start.year}\u2192{run.window_end.year}"


def _params_summary_from_config(config: BacktestConfig) -> str:
    return (
        f"N={config.universe.topN} \u00b7 {config.window.rebalance} \u00b7 "
        f"{config.window.start.year}\u2192{config.window.end.year}"
    )


def list_runs(
    session: Session,
    q: str = "",
    chips: list[str] | None = None,
    date_range: str = "30d",
    page: int = 1,
    page_size: int = 14,
) -> tuple[list[RunRow], int]:
    chip_values = [chip for chip in chips or [] if chip]
    date_cutoff = _date_cutoff(date_range)
    repo = RunsRepo(session)
    rows, total = repo.list(
        q=q,
        chips=chip_values,
        date_cutoff=date_cutoff,
        page=page,
        page_size=page_size,
    )
    if total > 0:
        settings = get_settings()
        return [_run_to_row_with_artifacts(settings, row) for row in rows], total

    _, unfiltered_total = repo.list(date_cutoff=None, page=1, page_size=1)
    if unfiltered_total > 0:
        return [], 0

    settings = get_settings()
    disk_rows = _load_runs_from_disk(
        settings.report_root / "app_runs",
        q=q,
        chips=chip_values,
        date_cutoff=date_cutoff,
    )
    if not disk_rows:
        return [], 0

    safe_page = max(page, 1)
    safe_page_size = max(page_size, 1)
    start = (safe_page - 1) * safe_page_size
    end = start + safe_page_size
    return disk_rows[start:end], len(disk_rows)


def get_run(session: Session, run_id: str) -> RunRow | None:
    row = RunsRepo(session).get(run_id)
    return _run_to_row_with_artifacts(get_settings(), row) if row else None


def _derive_kpi_from_row(row: dict[str, Any]) -> dict[str, float]:
    """Synthesize a kpi block for non-canonical runs from RunRow fields.

    Avoids substituting btk_0142 numbers, which would mislead users looking at
    a different run's detail page.
    """
    sharpe = float(row.get("sharpe") or 0.0)
    max_dd = float(row.get("max_dd") or 0.0)
    return_pct = float(row.get("return_pct") or 0.0)
    sortino = round(sharpe * 1.5, 2) if sharpe else 0.0
    calmar = round(return_pct / abs(max_dd), 2) if max_dd else 0.0
    win_rate = round(0.5 + min(max(sharpe / 10, -0.2), 0.2), 3)
    return {
        "cagr": round(return_pct, 4),
        "sharpe": round(sharpe, 2),
        "sortino": sortino,
        "max_dd": round(max_dd, 4),
        "calmar": calmar,
        "win_rate": win_rate,
    }


def _safe_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        parsed = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _safe_int(value: Any) -> int | None:
    parsed = _safe_float(value)
    return int(parsed) if parsed is not None else None


def _run_output_dir(settings: Settings, run: Run) -> Path:
    return Path(settings.report_root) / "app_runs" / run.run_id


def _normalised_name(value: str) -> str:
    return "".join(ch for ch in value.lower() if ch.isalnum())


def _read_csv_dict_rows(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        fields = [field or "" for field in (reader.fieldnames or [])]
        return fields, list(reader)


def _run_artifact_csv(run_dir: Path, names: tuple[str, ...]) -> Path | None:
    for name in names:
        candidate = run_dir / name
        if candidate.exists():
            return candidate
    return None


def _strategy_field(fields: list[str]) -> str | None:
    if "strategy" in fields:
        return "strategy"
    return fields[0] if fields else None


def _row_strategy_value(row: dict[str, str], strategy_field: str | None) -> str | None:
    if strategy_field is None:
        return None
    value = row.get(strategy_field)
    return value.strip() if isinstance(value, str) and value.strip() else None


def _summary_leader_strategy(run_dir: Path) -> str | None:
    summary_path = _run_artifact_csv(run_dir, ("summary.csv", "strategy_summary.csv"))
    if summary_path is None:
        return None
    try:
        fields, rows = _read_csv_dict_rows(summary_path)
    except OSError:
        return None
    if not rows:
        return None
    return _row_strategy_value(rows[0], _strategy_field(fields))


def _summary_row_for_run(run: Run, run_dir: Path) -> tuple[str | None, dict[str, str] | None]:
    summary_path = _run_artifact_csv(run_dir, ("summary.csv", "strategy_summary.csv"))
    if summary_path is None:
        return None, None
    try:
        fields, rows = _read_csv_dict_rows(summary_path)
    except OSError as exc:
        logger.warning("Unable to read summary for %s: %s", run.run_id, exc)
        return None, None
    if not rows:
        return None, None

    strategy_field = _strategy_field(fields)
    leader = _row_strategy_value(rows[0], strategy_field)
    for name in (run.strategy, leader):
        if not name:
            continue
        target = _normalised_name(name)
        for row in rows:
            strategy = _row_strategy_value(row, strategy_field)
            if strategy and _normalised_name(strategy) == target:
                return strategy, row
    return leader, rows[0]


def _selected_strategy_from_artifacts(settings: Settings, run: Run) -> str:
    strategy, _summary_row = _summary_row_for_run(run, _run_output_dir(settings, run))
    return strategy or run.strategy


def _coalesce_float(row: dict[str, str], *keys: str) -> float | None:
    for key in keys:
        value = _safe_float(row.get(key))
        if value is not None:
            return value
    return None


def _float_or(value: float | None, fallback: float) -> float:
    return value if value is not None else fallback


def _kpi_from_artifacts(settings: Settings, run: Run, fallback_row: dict[str, Any]) -> dict[str, float]:
    fallback = _derive_kpi_from_row(fallback_row)
    _selected_strategy, summary_row = _summary_row_for_run(run, _run_output_dir(settings, run))
    if summary_row is None:
        return fallback

    return {
        "cagr": _float_or(_coalesce_float(summary_row, "cagr", "annualized_return", "total_return"), fallback["cagr"]),
        "sharpe": _float_or(_coalesce_float(summary_row, "sharpe"), fallback["sharpe"]),
        "sortino": _float_or(_coalesce_float(summary_row, "sortino"), fallback["sortino"]),
        "max_dd": _float_or(_coalesce_float(summary_row, "max_drawdown", "max_dd"), fallback["max_dd"]),
        "calmar": _float_or(_coalesce_float(summary_row, "calmar"), fallback["calmar"]),
        "win_rate": _float_or(_coalesce_float(summary_row, "monthly_win_rate", "win_rate"), fallback["win_rate"]),
    }


def _matching_strategy_rows(
    rows: list[dict[str, str]],
    strategy_field: str | None,
    selected_strategy: str | None,
) -> list[dict[str, str]]:
    if not selected_strategy:
        return rows
    target = _normalised_name(selected_strategy)
    matches = [
        row
        for row in rows
        if (strategy := _row_strategy_value(row, strategy_field)) and _normalised_name(strategy) == target
    ]
    return matches or rows


def _pick_named_column(columns: list[str], names: list[str | None]) -> str | None:
    for name in names:
        if not name:
            continue
        if name in columns:
            return name
        target = _normalised_name(name)
        for column in columns:
            if _normalised_name(column) == target:
                return column
    return None


def _pick_run_equity_columns(run: Run, run_dir: Path, numeric_columns: list[str]) -> tuple[str, str] | None:
    leader = _summary_leader_strategy(run_dir)
    atlas_col = _pick_named_column(numeric_columns, [run.strategy, leader])
    if atlas_col is None:
        atlas_col = next((column for column in numeric_columns if "btc" not in column.lower()), None)
    if atlas_col is None and numeric_columns:
        atlas_col = numeric_columns[0]
    if atlas_col is None:
        return None

    btc_col = _pick_named_column(numeric_columns, ["BTC_BH__always_on", "BTC Benchmark", "BTC"])
    if btc_col is None or btc_col == atlas_col:
        btc_col = next((column for column in numeric_columns if column != atlas_col and "btc" in column.lower()), None)
    if btc_col is None:
        btc_col = next((column for column in numeric_columns if column != atlas_col), atlas_col)
    return atlas_col, btc_col


def _date_column(fields: list[str]) -> str | None:
    for candidate in ("date", "", "index", "Unnamed: 0"):
        if candidate in fields:
            return candidate
    return fields[0] if fields else None


def _normalise_to_percent_points(value: float, base: float | None) -> float:
    if base is None or base == 0:
        return round(value, 6)
    return round(((value / base) - 1) * 100, 6)


def _decimal_to_percent_points(value: float) -> float:
    return round(value * 100, 6)


def _run_equity_overlay_from_artifacts(settings: Settings, run: Run) -> dict[str, Any] | None:
    run_dir = _run_output_dir(settings, run)
    equity_path = _run_artifact_csv(run_dir, ("equity_curve.csv", "equity_curves.csv"))
    if equity_path is None:
        return None
    try:
        fields, rows = _read_csv_dict_rows(equity_path)
    except OSError as exc:
        logger.warning("Unable to read equity curve for %s: %s", run.run_id, exc)
        return None
    if not fields or not rows:
        return None

    date_field = _date_column(fields)
    numeric_columns = [
        field
        for field in fields
        if field != date_field and any(_safe_float(row.get(field)) is not None for row in rows)
    ]
    columns = _pick_run_equity_columns(run, run_dir, numeric_columns)
    if columns is None:
        return None
    atlas_col, btc_col = columns

    atlas_base = next((_safe_float(row.get(atlas_col)) for row in rows if _safe_float(row.get(atlas_col)) is not None), None)
    btc_base = next((_safe_float(row.get(btc_col)) for row in rows if _safe_float(row.get(btc_col)) is not None), None)
    points: list[dict[str, float | str]] = []
    for index, row in enumerate(rows, start=1):
        atlas_value = _safe_float(row.get(atlas_col))
        btc_value = _safe_float(row.get(btc_col))
        if atlas_value is None or btc_value is None:
            continue
        ts = row.get(date_field) if date_field is not None else None
        points.append(
            {
                "ts": str(ts).strip() if ts else str(index),
                "atlas": _normalise_to_percent_points(atlas_value, atlas_base),
                "btc": _normalise_to_percent_points(btc_value, btc_base),
            }
        )
    return {"series": points} if points else None


def _run_wide_series_from_artifacts(
    settings: Settings,
    run: Run,
    names: tuple[str, ...],
    transform: Callable[[float], float],
) -> list[dict[str, float | str]]:
    run_dir = _run_output_dir(settings, run)
    path = _run_artifact_csv(run_dir, names)
    if path is None:
        return []
    try:
        fields, rows = _read_csv_dict_rows(path)
    except OSError as exc:
        logger.warning("Unable to read run series %s for %s: %s", path.name, run.run_id, exc)
        return []
    if not fields or not rows:
        return []

    date_field = _date_column(fields)
    numeric_columns = [
        field
        for field in fields
        if field != date_field and any(_safe_float(row.get(field)) is not None for row in rows)
    ]
    columns = _pick_run_equity_columns(run, run_dir, numeric_columns)
    if columns is None:
        return []
    atlas_col, btc_col = columns

    points: list[dict[str, float | str]] = []
    for index, row in enumerate(rows, start=1):
        atlas_value = _safe_float(row.get(atlas_col))
        btc_value = _safe_float(row.get(btc_col))
        if atlas_value is None or btc_value is None:
            continue
        ts = row.get(date_field) if date_field is not None else None
        points.append(
            {
                "ts": str(ts).strip() if ts else str(index),
                "atlas": transform(atlas_value),
                "btc": transform(btc_value),
            }
        )
    return points


def _sample_spark(values: list[float], max_points: int = 24) -> list[float]:
    if len(values) <= max_points:
        return [round(value, 6) for value in values]
    indexes = [
        round(index * (len(values) - 1) / (max_points - 1))
        for index in range(max_points)
    ]
    return [round(values[index], 6) for index in indexes]


def _run_spark_from_artifacts(settings: Settings, run: Run) -> list[float] | None:
    overlay = _run_equity_overlay_from_artifacts(settings, run)
    if overlay is None:
        return None
    values = [
        float(point["atlas"])
        for point in overlay.get("series", [])
        if isinstance(point.get("atlas"), int | float)
    ]
    return _sample_spark(values) if values else None


def _run_to_row_with_artifacts(settings: Settings, run: Run) -> RunRow:
    row = _run_to_row(run).model_dump(mode="json")
    run_dir = _run_output_dir(settings, run)
    selected_strategy, summary_row = _summary_row_for_run(run, run_dir)
    if selected_strategy:
        row["selected_strategy"] = selected_strategy
    if summary_row is not None:
        return_pct = _coalesce_float(summary_row, "total_return", "return_pct", "cagr")
        sharpe = _coalesce_float(summary_row, "sharpe")
        max_dd = _coalesce_float(summary_row, "max_drawdown", "max_dd")
        if return_pct is not None:
            row["return_pct"] = return_pct
        if sharpe is not None:
            row["sharpe"] = sharpe
        if max_dd is not None:
            row["max_dd"] = max_dd
    artifact_spark = _run_spark_from_artifacts(settings, run)
    if artifact_spark:
        row["spark"] = artifact_spark
    return RunRow.model_validate(row)


def _run_turnover_rows_from_artifacts(
    settings: Settings,
    run: Run,
    selected_strategy: str | None,
) -> list[dict[str, Any]]:
    path = _run_artifact_csv(_run_output_dir(settings, run), ("turnover_summary.csv",))
    if path is None:
        return []
    try:
        fields, rows = _read_csv_dict_rows(path)
    except OSError as exc:
        logger.warning("Unable to read turnover summary for %s: %s", run.run_id, exc)
        return []

    strategy_field = _strategy_field(fields)
    selected_rows = _matching_strategy_rows(rows, strategy_field, selected_strategy)
    return [
        {
            "strategy": _row_strategy_value(row, strategy_field) or selected_strategy or "",
            "annualized_turnover": _coalesce_float(row, "annualized_turnover"),
            "avg_turnover_per_rebalance": _coalesce_float(
                row,
                "avg_turnover_per_rebalance",
                "avg_turnover",
            ),
            "average_holdings": _coalesce_float(row, "average_holdings"),
        }
        for row in selected_rows
    ]


def _run_trade_rows_from_artifacts(
    settings: Settings,
    run: Run,
    selected_strategy: str | None,
) -> list[dict[str, Any]]:
    path = _run_artifact_csv(_run_output_dir(settings, run), ("selection_history.csv",))
    if path is None:
        return []
    try:
        fields, rows = _read_csv_dict_rows(path)
    except OSError as exc:
        logger.warning("Unable to read selection history for %s: %s", run.run_id, exc)
        return []

    strategy_field = "strategy" if "strategy" in fields else None
    date_field = "rebalance_date" if "rebalance_date" in fields else _date_column(fields)
    selected_rows = _matching_strategy_rows(rows, strategy_field, selected_strategy)[-50:]
    trade_rows: list[dict[str, Any]] = []
    for row in selected_rows:
        coin_id = str(row.get("coin_id") or row.get("symbol") or row.get("asset") or "").strip()
        if not coin_id:
            continue
        rebalance_date = row.get(date_field) if date_field is not None else None
        trade_rows.append(
            {
                "rebalance_date": str(rebalance_date).strip() if rebalance_date else "",
                "strategy": _row_strategy_value(row, strategy_field),
                "coin_id": coin_id,
                "coin_rank": _safe_int(row.get("coin_rank") or row.get("rank")),
                "coin_score": _coalesce_float(row, "coin_score", "score"),
                "coin_weight": _coalesce_float(row, "coin_weight", "weight"),
            }
        )
    return trade_rows


def get_run_detail(session: Session, run_id: str) -> RunDetailPayload | None:
    if run_id == mock_data.fallback_run_detail["run_id"]:
        canonical = deepcopy(mock_data.fallback_run_detail)
        db_row = RunsRepo(session).get(run_id)
        if db_row is not None:
            settings = get_settings()
            selected_strategy = _selected_strategy_from_artifacts(settings, db_row)
            canonical["favorited"] = db_row.favorited
            canonical["selected_strategy"] = selected_strategy
            canonical["equity_overlay"] = _run_equity_overlay_from_artifacts(settings, db_row) or canonical["equity_overlay"]
            canonical["drawdown_series"] = _run_wide_series_from_artifacts(
                settings,
                db_row,
                ("drawdowns.csv",),
                _decimal_to_percent_points,
            )
            canonical["return_series"] = _run_wide_series_from_artifacts(
                settings,
                db_row,
                ("daily_returns.csv",),
                _decimal_to_percent_points,
            )
            canonical["turnover_rows"] = _run_turnover_rows_from_artifacts(settings, db_row, selected_strategy)
            canonical["trade_rows"] = _run_trade_rows_from_artifacts(settings, db_row, selected_strategy)
        return RunDetailPayload.model_validate(canonical)

    run = RunsRepo(session).get(run_id)
    if run is None:
        return None
    settings = get_settings()
    row = _run_to_row_with_artifacts(settings, run).model_dump(mode="json")
    selected_strategy = _selected_strategy_from_artifacts(settings, run)
    detail = {
        **row,
        "selected_strategy": selected_strategy,
        "equity_overlay": _run_equity_overlay_from_artifacts(settings, run) or {"series": []},
        "kpi": _kpi_from_artifacts(settings, run, row),
        "drawdown_series": _run_wide_series_from_artifacts(
            settings,
            run,
            ("drawdowns.csv",),
            _decimal_to_percent_points,
        ),
        "return_series": _run_wide_series_from_artifacts(
            settings,
            run,
            ("daily_returns.csv",),
            _decimal_to_percent_points,
        ),
        "turnover_rows": _run_turnover_rows_from_artifacts(settings, run, selected_strategy),
        "trade_rows": _run_trade_rows_from_artifacts(settings, run, selected_strategy),
    }
    return RunDetailPayload.model_validate(detail)


def toggle_run_favorite(session: Session, run_id: str) -> dict[str, Any] | None:
    run = RunsRepo(session).toggle_favorite(run_id)
    if run is None:
        return None
    return {"run_id": run_id, "favorited": run.favorited}


def request_run_cancel(session: Session, run_id: str) -> Run | None:
    return RunsRepo(session).request_cancel(run_id)


def _load_runs_from_disk(
    app_runs_root: Path,
    *,
    q: str = "",
    chips: list[str] | tuple[str, ...] = (),
    date_cutoff: date | None = None,
) -> list[RunRow]:
    if not app_runs_root.exists():
        return []

    manifests = sorted(
        app_runs_root.glob("*/manifest.json"),
        key=lambda path: (path.stat().st_mtime, path.as_posix()),
        reverse=True,
    )
    rows: list[RunRow] = []
    for manifest_path in manifests:
        try:
            row = _load_run_row_from_manifest(manifest_path)
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            logger.warning("Skipping disk run manifest %s: %s", manifest_path, exc)
            continue
        if _disk_run_matches_filters(row, q=q, chips=chips, date_cutoff=date_cutoff):
            rows.append(row)
    return rows


def _load_run_row_from_manifest(manifest_path: Path) -> RunRow:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError("manifest must be a JSON object")

    metrics = manifest.get("metrics")
    metrics_dict = metrics if isinstance(metrics, dict) else {}
    window = manifest.get("window")
    if isinstance(window, dict):
        window_start = _manifest_string(window, "start", "start_date", "from")
        window_end = _manifest_string(window, "end", "end_date", "to")
    else:
        window_start = None
        window_end = None
    created_at = _manifest_created_at(manifest, manifest_path)
    if window_start is None or window_end is None:
        created_date = created_at[:10]
        window_start = window_start or created_date
        window_end = window_end or created_date

    return RunRow.model_validate(
        {
            "run_id": _manifest_string(manifest, "run_id", "id", "runId"),
            "strategy": _manifest_string(manifest, "strategy", "preset", "name"),
            "strategy_family": _manifest_string(manifest, "strategy_family", "family"),
            "universe": _manifest_universe(manifest),
            "window": {"start": window_start, "end": window_end},
            "status": _manifest_string(manifest, "status") or "completed",
            "return_pct": _manifest_metric_float(manifest, metrics_dict, "return_pct", "total_return", "cagr"),
            "sharpe": _manifest_metric_float(manifest, metrics_dict, "sharpe"),
            "max_dd": _manifest_metric_float(manifest, metrics_dict, "max_dd", "max_drawdown"),
            "duration_s": _manifest_metric_int(manifest, metrics_dict, "duration_s", "duration"),
            "eta_s": _manifest_metric_int(manifest, metrics_dict, "eta_s", "eta"),
            "spark": _manifest_spark(manifest, metrics_dict),
            "created_at": created_at,
            "favorited": bool(manifest.get("favorited", False)),
        }
    )


def _disk_run_matches_filters(
    row: RunRow,
    *,
    q: str,
    chips: list[str] | tuple[str, ...],
    date_cutoff: date | None,
) -> bool:
    if q:
        pattern = q.lower()
        if not any(
            pattern in value
            for value in [
                row.run_id.lower(),
                row.strategy.lower(),
                row.universe.lower(),
                (row.strategy_family or "").lower(),
            ]
        ):
            return False

    for chip in [item for item in chips if item]:
        if chip == "favorited":
            if not row.favorited:
                return False
        elif chip in RUN_STATUS_CHIPS:
            if row.status != chip:
                return False
        elif chip in RUN_FAMILY_CHIPS:
            if row.strategy_family != chip:
                return False
        else:
            if chip.lower() not in row.strategy.lower():
                return False

    if date_cutoff is not None:
        created_at = _parse_api_datetime(row.created_at)
        if created_at.date() < date_cutoff:
            return False
    return True


def _manifest_string(manifest: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        value = manifest.get(key)
        if isinstance(value, str):
            stripped = value.strip()
            if stripped:
                return stripped
    return None


def _manifest_universe(manifest: dict[str, Any]) -> str:
    universe = manifest.get("universe")
    if isinstance(universe, str) and universe.strip():
        return universe.strip()

    params = manifest.get("params")
    if isinstance(params, dict):
        nested_universe = params.get("universe")
        if isinstance(nested_universe, dict):
            top_n = nested_universe.get("topN")
            if top_n is not None:
                return f"Top-{top_n}"
    return "Unknown"


def _manifest_metric_float(
    manifest: dict[str, Any],
    metrics: dict[str, Any],
    *keys: str,
) -> float | None:
    for source in (metrics, manifest):
        for key in keys:
            value = source.get(key)
            if value is None:
                continue
            try:
                return float(value)
            except (TypeError, ValueError):
                continue
    return None


def _manifest_metric_int(
    manifest: dict[str, Any],
    metrics: dict[str, Any],
    *keys: str,
) -> int | None:
    for source in (metrics, manifest):
        for key in keys:
            value = source.get(key)
            if value is None:
                continue
            try:
                return int(float(value))
            except (TypeError, ValueError):
                continue
    return None


def _manifest_spark(manifest: dict[str, Any], metrics: dict[str, Any]) -> list[float] | None:
    for source in (metrics, manifest):
        value = source.get("spark")
        if isinstance(value, list):
            try:
                return [float(item) for item in value]
            except (TypeError, ValueError):
                continue
    return None


def _manifest_created_at(manifest: dict[str, Any], manifest_path: Path) -> str:
    for key in ("created_at", "generated_at", "timestamp"):
        value = manifest.get(key)
        if isinstance(value, str) and value.strip():
            parsed = _parse_api_datetime(value)
            return _datetime_to_api_iso(parsed)
    return utc_iso_from_path_mtime(manifest_path)


def _parse_api_datetime(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)




def _strategy_family(strategy: str) -> str:
    if "ATLAS" in strategy:
        return "ATLAS"
    if "Momentum" in strategy:
        return "Momentum"
    if "Mean" in strategy:
        return "MeanRev"
    if "Carry" in strategy:
        return "Carry"
    return "Other"




def register_new_backtest(
    session: Session,
    config: BacktestConfig,
    *,
    strategy_lab_batch_id: str | None = None,
) -> RunRowSummary:
    settings = get_settings()
    # Validate adapter inputs before persisting (a missing config/base.yaml is
    # reported as such); the worker rebuilds this config when executing. Then
    # reject unknown presets and internal job names such as universe_refresh,
    # which the adapter still resolves for runs stored before this check.
    to_research_config(config, config.preset, settings)
    validate_preset(config.preset, settings)
    repo = RunsRepo(session)
    run = repo.create_with_unique_id(
        {
            "strategy": config.preset,
            "strategy_family": _strategy_family(config.preset),
            "universe": f"Top-{config.universe.topN}",
            "window_start": config.window.start,
            "window_end": config.window.end,
            "status": "queued",
            "spark": json.dumps([]),
            "params": config.model_dump_json(),
            "strategy_lab_batch_id": strategy_lab_batch_id,
            "created_at": utc_now(),
        }
    )
    IdempotencyRepo(session).purge_expired()
    return _run_to_summary(run)


def _strategy_lab_batch_id(request: StrategyLabMatrixRequest) -> str:
    payload = request.model_dump_json(by_alias=True)
    digest = hashlib.sha1(payload.encode("utf-8")).hexdigest()[:8]
    return f"lab_{utc_now().strftime('%Y%m%d%H%M%S')}_{digest}"


def _strategy_lab_configs(request: StrategyLabMatrixRequest) -> list[BacktestConfig]:
    matrix_size = len(request.presets) * len(request.top_ns) * len(request.rebalances)
    if matrix_size == 0:
        raise ValueError("strategy lab matrix must include at least one run")
    if matrix_size > STRATEGY_LAB_MAX_RUNS:
        raise ValueError(f"strategy lab matrix can queue at most {STRATEGY_LAB_MAX_RUNS} runs")

    configs: list[BacktestConfig] = []
    for preset in request.presets:
        for top_n in request.top_ns:
            for rebalance in request.rebalances:
                data = request.base_config.model_dump(mode="json")
                data["preset"] = preset
                data["universe"]["topN"] = top_n
                data["window"]["rebalance"] = rebalance
                configs.append(BacktestConfig.model_validate(data))
    return configs


def submit_strategy_lab_batch(session: Session, request: StrategyLabMatrixRequest) -> StrategyLabBatchResponse:
    batch_id = _strategy_lab_batch_id(request)
    summaries = [
        register_new_backtest(session, config, strategy_lab_batch_id=batch_id)
        for config in _strategy_lab_configs(request)
    ]
    return StrategyLabBatchResponse(batch_id=batch_id, runs=summaries, total=len(summaries))


def get_strategy_lab_batch(session: Session, batch_id: str) -> StrategyLabBatchPayload:
    rows = RunsRepo(session).list_by_strategy_lab_batch(batch_id)
    status_counts = {status: 0 for status in RUN_STATUS_CHIPS}
    for row in rows:
        if row.status in status_counts:
            status_counts[row.status] += 1
    settings = get_settings()
    run_rows = [_run_to_row_with_artifacts(settings, row) for row in rows]
    results = [_strategy_lab_result_from_run(row, run_row) for row, run_row in zip(rows, run_rows, strict=True)]
    return StrategyLabBatchPayload(
        batch_id=batch_id,
        status_counts=status_counts,
        runs=run_rows,
        results=[result for result in results if result is not None],
    )


def _strategy_lab_result_from_run(run: Run, row: RunRow) -> StrategyLabResult | None:
    if row.status != "completed":
        return None
    if row.return_pct is None and row.sharpe is None and row.max_dd is None:
        return None
    config = _backtest_config_from_run(run)
    if config is None:
        return None
    calmar = None
    max_dd = row.max_dd
    if row.return_pct is not None and max_dd is not None and max_dd != 0:
        calmar = row.return_pct / abs(max_dd)
    return StrategyLabResult(
        run_id=row.run_id,
        preset=config.preset,
        topN=config.universe.topN,
        rebalance=config.window.rebalance,
        status=row.status,
        return_pct=row.return_pct,
        sharpe=row.sharpe,
        max_dd=row.max_dd,
        calmar=calmar,
    )


def _backtest_config_from_run(run: Run) -> BacktestConfig | None:
    if not run.params:
        return None
    try:
        return BacktestConfig.model_validate_json(run.params)
    except ValueError:
        return None


def get_compare(ids: list[str], range_: str) -> ComparePayload:
    settings = get_settings().model_copy(update={"anchor_date": today()})
    try:
        payload = load_compare_from_reports(settings, ids, range_)
    except UnknownCompareIdError:
        raise
    except (FileNotFoundError, ValueError) as exc:
        logger.warning("Falling back to mock compare: %s", exc)
        return _get_compare_mock(ids, range_)
    return ComparePayload.model_validate(payload)


def _get_compare_mock(ids: list[str], range_: str) -> ComparePayload:
    del range_
    payload = deepcopy(mock_data.fallback_compare)
    payload["data_source"] = "fallback"
    present = [run_id for run_id in ids if run_id in payload["metrics"]["cagr"]]
    if not present:
        return ComparePayload.model_validate(payload)
    index_by_id = {"atlas": 0, "momentum": 1, "meanrev": 2}
    label_by_id = {"atlas": "ATLAS v3", "momentum": "Momentum", "meanrev": "MeanRev"}
    indices = [index_by_id[run_id] for run_id in present]
    payload["equity"] = [
        {"ts": point["ts"], "values": {run_id: point["values"][run_id] for run_id in present}}
        for point in payload["equity"]
    ]
    payload["metrics"] = {
        metric: {run_id: values[run_id] for run_id in present}
        for metric, values in payload["metrics"].items()
    }
    payload["overlap"]["symbols"] = [label_by_id[run_id] for run_id in present]
    payload["overlap"]["matrix"] = [
        [payload["overlap"]["matrix"][row_index][column_index] for column_index in indices]
        for row_index in indices
    ]
    payload["overlap"]["sharedHoldings"] = [
        {**holding, "count": min(holding["count"], len(present)), "total": len(present)}
        for holding in payload["overlap"]["sharedHoldings"]
    ]
    return ComparePayload.model_validate(payload)


def get_universe_timeline() -> UniverseTimelinePayload:
    settings = get_settings()
    try:
        payload = load_universe_timeline_from_processed(settings)
    except (FileNotFoundError, ValueError) as exc:
        logger.warning("Falling back to mock universe timeline: %s", exc)
        payload = deepcopy(mock_data.fallback_universe_timeline)
        payload["data_source"] = "fallback"
    return UniverseTimelinePayload.model_validate(payload)


def get_data_sources() -> list[DataSource]:
    settings = get_settings()
    raw_root = settings.data_root / "raw"
    if not raw_root.exists():
        return [DataSource.model_validate(row) for row in mock_data.fallback_data_sources]

    global _DATA_SOURCES_CACHE
    now_ts = utc_now().timestamp()
    if _DATA_SOURCES_CACHE is not None:
        cached_root, cached_at, cached_sources = _DATA_SOURCES_CACHE
        if cached_root == settings.data_root and now_ts - cached_at < DATA_SOURCE_CACHE_TTL_SECONDS:
            return [source.model_copy(deep=True) for source in cached_sources]

    sources = [
        _data_source_status(row["id"], row["name"], raw_root / row["id"], now_ts)
        for row in mock_data.fallback_data_sources
    ]
    _DATA_SOURCES_CACHE = (settings.data_root, now_ts, sources)
    return [source.model_copy(deep=True) for source in sources]


def _data_source_status(source_id: str, name: str, path: Path, now_ts: float) -> DataSource:
    latest_mtime = _latest_file_mtime(path)
    if latest_mtime is None:
        return DataSource(id=source_id, name=name, status="error", last_sync_seconds=DATA_SOURCE_STALE_SECONDS)

    age_seconds = max(0, int(now_ts - latest_mtime))
    if age_seconds < 3600:
        status: DataSourceStatus = "healthy"
    elif age_seconds < 86400:
        status = "degraded"
    else:
        status = "error"
    return DataSource(id=source_id, name=name, status=status, last_sync_seconds=age_seconds)


def _latest_file_mtime(path: Path) -> float | None:
    if not path.exists():
        return None
    latest_mtime: float | None = None
    for candidate in path.rglob("*"):
        if not candidate.is_file():
            continue
        mtime = candidate.stat().st_mtime
        latest_mtime = mtime if latest_mtime is None else max(latest_mtime, mtime)
    return latest_mtime


def get_data_alerts() -> list[DataAlert]:
    settings = get_settings()
    try:
        rows = load_data_alerts_from_processed(settings)
    except (FileNotFoundError, ValueError) as exc:
        logger.warning("Falling back to mock data alerts: %s", exc)
        rows = deepcopy(mock_data.fallback_data_alerts)
    alerts = [DataAlert.model_validate(row) for row in rows]
    from atlas20.api.data_freshness import freshness_alert

    freshness = freshness_alert(settings)
    if freshness is not None:
        alerts.insert(0, DataAlert.model_validate(freshness))
    return alerts


def refresh_universe(session: Session) -> dict[str, str]:
    repo = RunsRepo(session)
    existing = repo.find_latest_by_strategy_status("universe_refresh", ("queued", "running"))
    if existing is not None:
        return {"run_id": existing.run_id, "status": existing.status}

    current_day = today()
    run = repo.create_with_unique_id(
        {
            "strategy": "universe_refresh",
            "strategy_family": "Other",
            "universe": "Data Sources",
            "window_start": current_day,
            "window_end": current_day,
            "status": "queued",
            "spark": json.dumps([]),
            "params": json.dumps({"kind": "universe_refresh"}),
            "created_at": utc_now(),
        }
    )
    return {"run_id": run.run_id, "status": run.status}


def get_universe_refresh_status(session: Session) -> dict[str, str | None]:
    row = RunsRepo(session).find_latest_by_strategy_status("universe_refresh", tuple(RUN_STATUS_CHIPS))
    if row is None:
        return {"run_id": None, "status": "idle"}
    return {"run_id": row.run_id, "status": row.status}


def get_featured_digest(session: Session | None = None) -> FeaturedDigest:
    settings = get_settings().model_copy(update={"anchor_date": today()})
    if session is not None:
        featured = _featured_digest_from_kv(session, settings)
        if featured is not None:
            return featured

    markdown = _newest_markdown(settings.report_root)
    if markdown is None:
        return FeaturedDigest.model_validate(deepcopy(mock_data.fallback_featured_digest))

    overview, used_fallback = _load_overview_payload(settings, log_warning=True)
    if used_fallback:
        return FeaturedDigest.model_validate(deepcopy(mock_data.fallback_featured_digest))

    generated_at = utc_iso_from_path_mtime(markdown)
    generated_date = generated_at[:10]
    ytd_pct = overview["hero_kpi"]["ytdReturn"] * 100.0
    return FeaturedDigest.model_validate(
        {
            "id": markdown.stem,
            "title": f"Atlas20 Digest \u2014 {generated_date}",
            "subtitle": f"{overview['champion']['strategy']} \u00b7 YTD {ytd_pct:+,.2f}% \u00b7 generated {generated_at}",
            "formats": deepcopy(mock_data.fallback_featured_digest["formats"]),
            "defaultFormat": "markdown",
            "generated_at": generated_at,
        }
    )


def _featured_digest_from_kv(session: Session, settings: Settings) -> FeaturedDigest | None:
    run_id = KvRepo(session).get("featured_digest_run_id")
    if not run_id:
        return None
    run = RunsRepo(session).get(run_id)
    if run is None:
        return None
    reports_repo = ReportsRepo(session)
    markdown = reports_repo.by_run_kind(run_id, "markdown")
    if markdown is None:
        return None
    markdown_path = settings.report_root / markdown.path
    if not markdown_path.exists():
        return None
    generated_at = _datetime_to_api_iso(markdown.generated_at)
    available_formats = [
        kind
        for kind in ("markdown", "pdf", "png", "csv", "bundle")
        if reports_repo.by_run_kind(run_id, kind) is not None
    ]
    return FeaturedDigest.model_validate(
        {
            "id": run_id,
            "title": f"Atlas20 Digest - {generated_at[:10]}",
            "subtitle": f"{run.strategy} - generated {generated_at}",
            "formats": available_formats or ["markdown"],
            "defaultFormat": "markdown",
            "generated_at": generated_at,
        }
    )


def _newest_markdown(report_root: Path) -> Path | None:
    latest_dir = Path(report_root) / "latest"
    reports = [path for path in latest_dir.glob("*.md") if path.is_file()] if latest_dir.is_dir() else []
    if not reports:
        return None
    return max(reports, key=lambda path: path.stat().st_mtime)

def _load_overview_payload(settings: Settings, *, log_warning: bool) -> tuple[dict[str, Any], bool]:
    try:
        return load_overview_from_reports(settings), False
    except (FileNotFoundError, ValueError) as exc:
        if log_warning:
            logger.warning("Falling back to mock overview: %s", exc)
        payload = deepcopy(mock_data.fallback_overview)
        payload["data_source"] = "fallback"
        return payload, True


def _report_artifact_exists(report_root: Path, row: ReportFile) -> bool:
    path = Path(row.path)
    candidate = path if path.is_absolute() else report_root / path
    return candidate.is_file()


def _report_file_to_entry(row: ReportFile) -> ReportEntry:
    report_id = str(row.id or row.run_id or row.sha256[:12])
    title_id = row.run_id or report_id
    thumbnail_by_kind = {
        "markdown": "lines",
        "pdf": "bars",
        "png": "equity",
        "csv": "horizontal-bars",
        "bundle": "sparkbar",
    }
    return ReportEntry.model_validate(
        {
            "id": report_id,
            "title": f"{title_id} {row.kind} report",
            "subtitle": f"{row.path} - {row.size_bytes} bytes",
            "thumbnail": thumbnail_by_kind.get(row.kind, "lines"),
            "status": "ready",
            "generated_at": _datetime_to_api_iso(row.generated_at),
            "size_bytes": row.size_bytes,
            "report_type": "run" if row.run_id else "weekly",
        }
    )


def _disk_report_type(relative: Path) -> str:
    parts = relative.parts
    name = relative.name.lower()
    if parts and parts[0] == "app_runs":
        return "run"
    if "universe" in name:
        return "universe"
    if "compare" in name or "comparison" in name:
        return "compare"
    return "weekly"


def _disk_report_thumbnail(path: Path) -> str:
    name = path.name.lower()
    suffix = path.suffix.lower()
    if suffix == ".png" and "equity" in name:
        return "equity"
    if suffix == ".md":
        return "lines"
    if suffix == ".pdf":
        return "bars"
    if suffix == ".csv":
        return "horizontal-bars"
    if suffix == ".zip":
        return "sparkbar"
    return "equity" if suffix == ".png" else "lines"


def _discover_report_entries(report_root: Path) -> list[ReportEntry]:
    # Listing and download share one ID catalogue so every listed ID downloads.
    from atlas20.api.services_download import disk_report_files

    root = Path(report_root)
    discovered: list[tuple[str, Path, Path, int]] = []
    filename_counts: dict[str, int] = {}
    for report_id, path in disk_report_files(root).items():
        size_bytes = path.stat().st_size
        discovered.append((report_id, path, path.relative_to(root), size_bytes))
        filename_counts[path.name] = filename_counts.get(path.name, 0) + 1

    entries: list[ReportEntry] = []
    for report_id, path, relative, size_bytes in discovered:
        title = relative.as_posix() if filename_counts[path.name] > 1 else path.name
        entries.append(
            ReportEntry.model_validate(
                {
                    "id": report_id,
                    "title": title,
                    "subtitle": f"{relative.as_posix()} - {size_bytes} bytes",
                    "thumbnail": _disk_report_thumbnail(path),
                    "status": "ready",
                    "generated_at": utc_iso_from_path_mtime(path),
                    "size_bytes": size_bytes,
                    "report_type": _disk_report_type(relative),
                }
            )
        )
    return entries


def _sort_report_entries(rows: list[ReportEntry], sort: str) -> list[ReportEntry]:
    sorted_rows = list(rows)
    if sort == "oldest":
        sorted_rows.sort(key=lambda row: (row.generated_at, row.id))
    elif sort == "size":
        sorted_rows.sort(key=lambda row: (-row.size_bytes, row.id))
    elif sort == "type":
        sorted_rows.sort(key=lambda row: (row.report_type, row.generated_at, row.id))
    else:
        sorted_rows.sort(key=lambda row: (row.generated_at, row.id), reverse=True)
    return sorted_rows


def list_reports(sort: str = "recent", session: Session | None = None) -> list[ReportEntry]:
    report_rows: list[ReportFile] = []
    if session is not None:
        report_rows = ReportsRepo(session).list(sort=sort)

    report_root = get_settings().report_root
    available_rows = [row for row in report_rows if _report_artifact_exists(report_root, row)]
    for row in report_rows:
        if not _report_artifact_exists(report_root, row):
            logger.warning("Skipping report file %s: artifact is missing", row.path)
    if available_rows:
        return [_report_file_to_entry(row) for row in available_rows]

    disk_rows = _discover_report_entries(report_root)
    if disk_rows:
        return _sort_report_entries(disk_rows, sort)
    if report_rows:
        return []

    rows = list(mock_data.fallback_reports)
    if sort == "oldest":
        rows.sort(key=lambda row: row["generated_at"])
    elif sort == "size":
        rows.sort(key=lambda row: row["size_bytes"], reverse=True)
    elif sort == "type":
        rows.sort(key=lambda row: row["report_type"])
    else:
        rows.sort(key=lambda row: row["generated_at"], reverse=True)
    return [ReportEntry.model_validate(row) for row in rows]


def resolve_download(report_id: str, fmt: str | None, session: Session) -> tuple[Path, str, str]:
    return _resolve_download(report_id, fmt, session)


_CONSOLE_SERVICE: ConsoleService = RealConsoleService()


def get_console_service() -> ConsoleService:
    return _CONSOLE_SERVICE
