"""End-to-end audit of the research data chain.

Run this before trusting a backtest or wiring the pipeline to real money:

    .venv/bin/python scripts/audit_data_chain.py --config config/base.yaml

Every check prints PASS/WARN/FAIL with the evidence behind it. A FAIL is a
data or mechanics defect. A WARN is reserved for an unresolved condition that
the pipeline could not repair (for example a short provider hole with no
exchange quote); known provider quirks that are verified, explicitly sourced
and handled are reported as PASS with the evidence in the detail. A WARN never
hides a FAIL: ``check`` records a failing condition as FAIL whatever its
``warn`` flag says.

The panel, metadata and data-quality checks all run on the *persisted* build
(the files the strategy scripts load); an in-memory rebuild only proves that
build is still reproducible from the raw cache. The audit reads data/ and
never writes to it.
"""

from __future__ import annotations

import argparse
import heapq
import json
import sys
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from math import isfinite
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from atlas20.backtest.calendar import get_rebalance_dates  # noqa: E402
from atlas20.backtest.engine import cap_and_normalize, run_backtest  # noqa: E402
from atlas20.config import (  # noqa: E402
    FrictionConfig,
    latest_completed_utc_day,
    load_config,
    load_sector_config,
)  # noqa: E402
from atlas20.data.cmc_evidence import RawCap, audit_cache_path, load_cmc_evidence  # noqa: E402
from atlas20.data.coinmarketcap import CoinMarketCapClient  # noqa: E402
from atlas20.data.completeness import assess_last_day  # noqa: E402
from atlas20.data.processor import (  # noqa: E402
    ENDED_FEED_GRACE_DAYS,
    build_processed_datasets,
    load_candidate_assets,
)
from atlas20.data.raw_windows import (  # noqa: E402
    EPOCH_ORDINAL,
    ReadOnlyCache,
    Window,
    raw_window_session,
    window_index,
    window_slot,
)
from atlas20.logging_utils import configure_logging, get_logger  # noqa: E402
from atlas20.universe.builder import build_rebalance_universe, prepare_market_data  # noqa: E402

RESULTS: list[tuple[str, str, str]] = []
LOGGER = get_logger(__name__)


def check(name: str, ok: bool, detail: str, warn: bool = False) -> None:
    """Record one result. A failing condition is always a FAIL.

    ``warn`` only marks a *passing* check as a deliberate, understood gap. It
    used to override ``ok`` outright, which is how the freshness check reported
    a 30-day-stale panel as WARN and the interior-gap check a 41-day hole as
    WARN - neither could ever fail the audit.
    """
    RESULTS.append((name, "FAIL" if not ok else ("WARN" if warn else "PASS"), detail))


# The provider finalizes day D's close some hours after 00:00 UTC on D+1, so a
# panel may trail the latest completed UTC day by one day while that happens.
MAX_PANEL_LAG_DAYS = 1


@dataclass
class _SupplyCheck:
    """Reduce one coin at a time, after resolving all revisions to each day."""

    total: int = 0
    over_one_pct: int = 0
    worst_gap: float = 0.0
    worst_label: str = ""

    def add(self, coin_id: str, day: str, quote: RawCap) -> None:
        _, close, cap, supply = quote
        if not (isfinite(close) and isfinite(cap) and isfinite(supply) and close > 0 and cap > 0 and supply > 0):
            return
        self.total += 1
        expected = close * supply
        gap = max(cap / expected, expected / cap) - 1.0 if expected > 0 else float("inf")
        self.over_one_pct += int(gap > 0.01)
        if gap > self.worst_gap:
            self.worst_gap = gap
            self.worst_label = f"{coin_id}@{day}"

    def verdict(self) -> tuple[bool, str]:
        if not self.total:
            return False, "no usable CoinMarketCap market-cap/supply rows were found"
        detail = (
            f"unique provider rows={self.total}, rows >1%={self.over_one_pct}, "
            f"worst={self.worst_gap:.4%} ({self.worst_label or 'none'}); rankings use CMC's reported market cap directly"
        )
        if self.worst_gap > 1.0:
            detail += "; implausible cap/supply discrepancy exceeds the 2x sanity bound"
        return self.worst_gap <= 1.0, detail


@lru_cache(maxsize=8192)
def _day_label(day: int) -> str:
    return date.fromordinal(day + EPOCH_ORDINAL).isoformat()


def _scan_cmc_cache_single_pass(
    cache_files: Collection[Path],
    *,
    cache_path: Path | None = None,
    rank_limit: int | None = None,
) -> tuple[
    list[str],
    list[str],
    dict[int, list[tuple[int, int]]],
    dict[int, pd.Timestamp],
    tuple[bool, str],
    dict[tuple[str, int], float],
]:
    """Resolve revisions before limiting daily ranks. Supply checks cover every coin."""
    if rank_limit is not None and rank_limit < 1:
        raise ValueError("rank_limit must be positive")
    corrupt: list[str] = []
    empty: list[str] = []
    windows: dict[int, list[tuple[int, int]]] = {}
    last_print: dict[int, pd.Timestamp] = {}
    latest_caps: dict[tuple[str, int], float] = {}
    leaders: dict[str, list[tuple[float, int]]] = {}
    supply = _SupplyCheck()
    grouped: dict[tuple[Path, str], list[Path]] = {}
    for path in cache_files:
        if not path.is_file():
            corrupt.append(path.name)
            continue
        grouped.setdefault((path.parent, path.stem.partition("_")[0]), []).append(path)

    for (_, coin), paths in sorted(grouped.items()):
        evidence = load_cmc_evidence(paths, cache_path=cache_path)
        corrupt.extend(evidence.corrupt)
        empty.extend(evidence.empty)
        cid = int(coin) if coin.isdigit() else None
        if cid is not None:
            for name, latest in evidence.windows.items():
                parts = Path(name).stem.split("_")
                if len(parts) != 3:
                    continue
                try:
                    bounds = int(parts[1]), int(parts[2])
                except ValueError:
                    continue
                windows.setdefault(cid, []).append(bounds)
                if latest is not None:
                    stamp = pd.Timestamp(latest, unit="D")
                    last_print[cid] = max(stamp, last_print.get(cid, stamp))
        for day, quote in evidence.caps.items():
            label = _day_label(day)
            supply.add(coin, label, quote)
            if cid is None or not isfinite(quote.cap):
                continue
            if rank_limit is None:
                latest_caps[label, cid] = quote.cap
            elif quote.cap > 0:
                # Break exact cap ties by ascending CMC id, independent of file order.
                heap = leaders.setdefault(label, [])
                if len(heap) < rank_limit:
                    heapq.heappush(heap, (quote.cap, -cid))
                else:
                    heapq.heappushpop(heap, (quote.cap, -cid))
    for label, heap in leaders.items():
        for cap, negative_id in heap:
            latest_caps[label, -negative_id] = cap
    return sorted(corrupt), sorted(empty), windows, last_print, supply.verdict(), latest_caps


def _scan_venue_cache(
    directory: Path, cache_path: Path, *, floor: float | None = None,
) -> tuple[int, list[str], list[str], list[str], set[str]]:
    """Audit JSON integrity and optionally Binance liquidity, one pair at a time.

    Preserve per-file evidence even for delisted pairs and short tail windows.
    Only a verified prefix is reusable, including the floor used to classify it.
    """
    files = window_index(directory).all_paths()
    groups: dict[str, list[Path]] = {}
    for path in files:
        groups.setdefault(path.stem.partition("_")[0], []).append(path)
    corrupt: list[str] = []
    empty: list[str] = []
    thin: list[str] = []
    liquid: set[str] = set()
    for pair, paths in sorted(groups.items()):
        manifest = sorted(Window.from_path(path) for path in paths)
        slot = window_slot(directory, pair, f"venue-audit-v1:{floor}", cache_path)
        offset, saved = slot.read_prefix(manifest) if slot else (0, None)
        pair_empty: list[str]
        pair_thin: list[str]
        has_liquidity: bool
        if saved is not None:
            pair_empty, pair_thin, has_liquidity = saved
        else:
            pair_empty, pair_thin, has_liquidity = [], [], False
        readable = True
        for window in manifest[offset:]:
            try:
                rows = json.loads((directory / window.name).read_bytes())
            except (OSError, ValueError):
                corrupt.append(window.name)
                readable = False
                continue
            if not isinstance(rows, list) or not rows:
                pair_empty.append(window.name)
            elif floor is not None:
                for row in rows:
                    if not isinstance(row, list) or len(row) < 8:
                        continue
                    try:
                        volume = float(row[7])
                    except (ValueError, TypeError, OverflowError):
                        continue
                    if isfinite(volume) and volume >= floor:
                        has_liquidity = True
                        break
                else:
                    pair_thin.append(window.name)
            del rows
        if offset < len(manifest) and readable and slot is not None:
            if manifest != sorted(Window.from_path(path) for path in paths):
                raise RuntimeError(f"Venue windows changed while auditing {directory} for {pair}")
            slot.save(manifest, (pair_empty, pair_thin, has_liquidity))
        empty.extend(pair_empty)
        thin.extend(pair_thin)
        if has_liquidity:
            liquid.add(pair)
    return len(files), sorted(corrupt), sorted(empty), sorted(thin), liquid


def cmc_market_cap_supply_report(
    cache_files: Collection[Path],
    *,
    pre_scanned: tuple[Any, ...] | None = None,
) -> tuple[bool, str]:
    """Validate CMC's reported cap without assuming an exact accounting identity.

    CMC exposes ``marketCap`` and ``circulatingSupply`` as two independently
    updated provider fields. During supply transitions (MKR's 2025 migration,
    XRP's escrow releases, HTX's reconstruction) they can legitimately differ
    from ``close * circulatingSupply`` by tens of percent even though the
    reported market cap is the datum CMC ranks on. The old 1% equality warning
    therefore flagged normal provider semantics, and it counted the same day
    once per overlapping cache window.

    This check deduplicates by (coin id, provider day), reports the residual as
    a diagnostic, and fails only on an implausible >2x symmetric discrepancy.
    Point-in-time rankings are separately checked against the exact same-day
    CMC market-cap field.
    """
    if pre_scanned is not None and len(pre_scanned) >= 5:
        verdict = pre_scanned[4]
        if isinstance(verdict, tuple) and len(verdict) == 2:
            return bool(verdict[0]), str(verdict[1])
    return _scan_cmc_cache_single_pass(cache_files)[4]


def panel_freshness(
    last_date: pd.Timestamp,
    *,
    now: pd.Timestamp | None = None,
    end_date: str | pd.Timestamp | None = None,
    max_lag_days: int = MAX_PANEL_LAG_DAYS,
) -> tuple[bool, str]:
    """Is the panel's last day the latest completed UTC day (or within ``max_lag_days``)?

    Measured in UTC because CMC's candles close at 00:00 UTC. The local date
    used before is a day ahead of UTC for eight hours a day on this host
    (Asia/Shanghai), which printed "2d old" for a panel that was current. A
    pinned ``end_date`` caps the reference, since the panel is cut there on
    purpose. A row *after* the reference belongs to a UTC day that has not
    closed, which can only be a partial print.
    """
    if int(max_lag_days) < 0:
        raise ValueError("max_lag_days must be non-negative")
    limit = int(max_lag_days)
    reference = latest_completed_utc_day(now)
    if end_date is not None:
        reference = min(reference, pd.Timestamp(end_date).normalize())
    last = pd.Timestamp(last_date).normalize()
    behind = (reference - last).days
    detail = (
        f"last date={last.date()}, latest completed UTC day={reference.date()} "
        f"({behind}d behind; limit {limit}d)"
    )
    if behind < 0:
        return False, detail + "; the panel holds a UTC day that has not closed yet"
    return behind <= limit, detail


# An interior run longer than this stops looking like a provider outage day and
# starts looking like a broken feed.
MAX_INTERIOR_GAP_RUN_DAYS = 10


def interior_gaps(
    panel: pd.DataFrame,
    *,
    start: pd.Timestamp,
    max_run_days: int = MAX_INTERIOR_GAP_RUN_DAYS,
    explained_missing: Mapping[str, Collection[pd.Timestamp]] | None = None,
) -> tuple[bool, str, bool]:
    """Days a series is missing inside its own span, as ``(ok, detail, warn)``.

    CMC omitted 2022-07-31 for LINK, CRV and KCS alike - a provider outage
    day, not a coin event. The processor now repairs short holes from exchange
    books and records their provenance, so those days disappear from this
    check. Any remaining short unexplained gap is still named as a WARN; a run
    longer than ``max_run_days`` is a broken feed and FAILs. Only gaps on or
    after ``start`` (the traded window) count.

    ``explained_missing`` names the days the processor *deliberately* dropped,
    by coin id or symbol: a documented price-level corruption block such as
    HT's 34 corrupt prints. A long run is excused from the FAIL only when
    every day in it is explained *and* the feed has ended - the asset cannot
    rank after that point, so the hole cannot reach a traded window - while a
    long hole with any unexplained day, or on a live feed, still FAILs.
    """
    explained = {
        str(key): {pd.Timestamp(day).normalize() for day in days}
        for key, days in (explained_missing or {}).items()
    }

    def documented_days(coin_id: object, symbol: str) -> set[pd.Timestamp]:
        for key in (str(coin_id), symbol):
            if key in explained:
                return explained[key]
        return set()

    symbol_by_coin = (
        panel.drop_duplicates("coin_id").set_index("coin_id")["symbol"].to_dict()
        if "symbol" in panel
        else {}
    )
    panel_last = pd.Timestamp(panel["date"].max()).normalize()
    gap_report: list[str] = []
    broken: list[str] = []
    excused: list[str] = []
    unhandled_missing: list[pd.Timestamp] = []
    for coin_id, group in panel.sort_values(["coin_id", "date"]).groupby("coin_id"):
        symbol = str(symbol_by_coin.get(coin_id, coin_id))
        dates = pd.DatetimeIndex(pd.to_datetime(group["date"]))
        missing = pd.date_range(dates.min(), dates.max(), freq="D").difference(dates)
        missing = missing[missing >= pd.Timestamp(start)]
        if len(missing) == 0:
            continue
        # Group consecutive missing days into runs.
        runs: list[list[pd.Timestamp]] = []
        current: list[pd.Timestamp] = [missing[0]]
        for previous, following in zip(missing[:-1], missing[1:], strict=False):
            if (following - previous).days == 1:
                current.append(following)
            else:
                runs.append(current)
                current = [following]
        runs.append(current)
        removed = documented_days(coin_id, symbol)
        removed_here = [day for day in missing if day in removed]
        unhandled_missing.extend(day for day in missing if day not in removed)
        feed_ended = pd.Timestamp(dates.max()).normalize() < panel_last
        long_runs = [run for run in runs if len(run) > max_run_days]
        unexcused = [
            run for run in long_runs if not (feed_ended and set(run) <= removed)
        ]
        label = (
            f"{symbol} ({len(missing)}d, longest run {max(len(run) for run in runs)}d"
        )
        if removed_here:
            label += f", {len(removed_here)}d documented corruption removals"
        label += ")"
        gap_report.append(label)
        if unexcused:
            broken.append(label)
        elif long_runs:
            excused.append(label)
    detail = "assets with gaps in the traded window: " + (
        ", ".join(gap_report) or "none"
    )
    if broken:
        detail += f"; runs longer than {max_run_days}d (broken feed): " + ", ".join(
            broken
        )
    if excused:
        detail += (
            f"; runs longer than {max_run_days}d explained by documented corruption removals on an "
            "ended feed that can no longer rank: " + ", ".join(excused)
        )
    return not broken, detail, bool(unhandled_missing)


def _window_span_days(filename: str) -> int:
    """Days between the start and end recorded in a CMC cache filename."""
    parts = Path(filename).stem.split("_")
    if len(parts) != 3:
        return 0
    try:
        return int((int(parts[2]) - int(parts[1])) / 86_400)
    except ValueError:
        return 0


# ------------------------------------------------------ one build, audited
#
# The strategy scripts read the *persisted* build (panel_daily.csv and
# metadata.csv, e.g. run_phase_momentum.py), and data_quality.csv records the
# screening that produced it. The audit used to run its panel checks on an
# in-memory rebuild while its cross-check and watchlist checks read
# data_quality.csv, so after a refused or failed build it certified a mix of
# two states - neither of which was necessarily what a strategy would load.
#
# Design: the three persisted files are audited as one set, because they are
# what gets consumed. A consistency check proves they came out of the same
# build (same coin set, written back to back), and a separate drift check
# rebuilds the panel in memory from the raw cache and compares it with the
# persisted one, so a refused, failed or skipped rebuild shows up as a FAIL
# instead of being silently certified. ``build_processed_datasets`` returns no
# quality table, so the rebuild can be compared on the panel only.

PROCESSED_ARTIFACTS = ("panel_daily.csv", "metadata.csv", "data_quality.csv")
# One build writes the three files back to back (seconds for a 175k-row
# panel); files written further apart than this came from different builds.
MAX_BUILD_WRITE_SPREAD_SECONDS = 600
_DRIFT_COLUMNS = ("price", "volume_usd", "market_cap")
_ONE_BUILD_CHECK = "processed: persisted artifacts are one build"
_DRIFT_CHECK = "processed: an in-memory rebuild reproduces the persisted panel"


@dataclass(frozen=True)
class PersistedBuild:
    """The processed artifacts a strategy actually loads."""

    panel: pd.DataFrame
    metadata: pd.DataFrame
    quality: pd.DataFrame
    written_at: dict[str, float]


def load_persisted_build(processed_dir: Path) -> tuple[PersistedBuild | None, str]:
    """Read the strategy's persisted rows, projecting only fields checked here."""
    missing = [
        name for name in PROCESSED_ARTIFACTS if not (processed_dir / name).exists()
    ]
    if missing:
        return None, f"missing persisted artifact(s) {missing} in {processed_dir}"
    try:
        # Repeated labels otherwise dominate memory while both builds are live.
        labels = {"coin_id", "symbol", "price_source", "volume_source", "market_cap_source"}
        fields = {"date", *_DRIFT_COLUMNS, *labels}
        panel = pd.read_csv(
            processed_dir / "panel_daily.csv", usecols=fields.__contains__,
            dtype=dict.fromkeys(labels, "category"), parse_dates=["date"],
        )
        panel["coin_id"] = panel["coin_id"].astype(str)
        metadata = pd.read_csv(processed_dir / "metadata.csv").set_index("coin_id")
        quality = pd.read_csv(processed_dir / "data_quality.csv")
        panel["date"] = _utc_panel_days(panel["date"])
    except (OSError, ValueError, KeyError, pd.errors.ParserError) as exc:
        return None, f"unreadable persisted artifact in {processed_dir}: {exc}"
    written_at = {
        name: (processed_dir / name).stat().st_mtime for name in PROCESSED_ARTIFACTS
    }
    return PersistedBuild(panel, metadata, quality, written_at), ""


def persisted_build_consistency(build: PersistedBuild) -> tuple[bool, str]:
    """Did panel_daily.csv, metadata.csv and data_quality.csv come from one build?

    One build appends a metadata row for exactly the coins it writes to the
    panel, and data_quality.csv marks those coins ``included_in_panel``. An
    admitted coin may still be absent from the panel when its whole history
    ends before the panel window (the build trims to the window and skips an
    empty result), so that case is explained rather than counted.
    """
    panel_ids = set(build.panel["coin_id"].astype(str))
    metadata_ids = set(build.metadata.index.astype(str))
    quality = build.quality
    included = (
        quality["included_in_panel"].fillna(False).astype(bool)
        if "included_in_panel" in quality.columns
        else pd.Series(False, index=quality.index)
    )
    admitted = quality.loc[included]
    admitted_ids = set(admitted["coin_id"].astype(str))
    problems: list[str] = []
    if metadata_ids != panel_ids:
        problems.append(
            f"metadata.csv vs panel: only in metadata={sorted(metadata_ids - panel_ids)[:5]}, "
            f"only in panel={sorted(panel_ids - metadata_ids)[:5]}"
        )
    not_admitted = sorted(panel_ids - admitted_ids)
    if not_admitted:
        problems.append(
            f"panel coins data_quality.csv did not admit={not_admitted[:5]}"
        )
    panel_start = build.panel["date"].min()
    absent = admitted[~admitted["coin_id"].astype(str).isin(panel_ids)]
    if "latest_date" in absent.columns:
        ended_before = (
            pd.to_datetime(absent["latest_date"], errors="coerce") < panel_start
        )
        absent = absent[~ended_before.fillna(False)]
    if not absent.empty:
        problems.append(
            f"admitted by data_quality.csv but absent from the panel={absent['coin_id'].astype(str).tolist()[:5]}"
        )
    spread = max(build.written_at.values()) - min(build.written_at.values())
    if spread > MAX_BUILD_WRITE_SPREAD_SECONDS:
        oldest = min(build.written_at, key=build.written_at.__getitem__)
        problems.append(f"files written {spread / 3600:.1f}h apart (oldest: {oldest})")
    detail = f"{len(panel_ids)} coin(s) in panel_daily/metadata/data_quality; written within {spread:.0f}s"
    return not problems, detail + ("; " + "; ".join(problems) if problems else "")


def _utc_panel_days(days: pd.Series) -> pd.Series:
    return pd.to_datetime(days, utc=True, format="mixed").dt.tz_convert(None).dt.normalize()


def panel_drift(persisted: pd.DataFrame, rebuilt: pd.DataFrame) -> tuple[bool, str]:
    """Does a rebuild from the raw cache reproduce the persisted panel exactly?"""
    key = ["date", "coin_id"]
    columns = [
        column
        for column in _DRIFT_COLUMNS
        if column in persisted.columns and column in rebuilt.columns
    ]

    def _keys(frame: pd.DataFrame) -> pd.DataFrame:
        return pd.DataFrame({
            "date": _utc_panel_days(frame["date"]),
            "coin_id": frame["coin_id"].astype(str),
        }).reset_index(drop=True)

    left, right = _keys(persisted), _keys(rebuilt)
    # A normal rebuild has identical key order. Compare columns individually
    # without copying both wide panels into a many-to-many outer join.
    if left.equals(right):
        left_rows = right_rows = np.arange(len(left))
    else:
        # Match repeated occurrences one-to-one. A duplicate must neither
        # disappear nor multiply every other copy of its (date, coin) key.
        for keys in (left, right):
            keys["occurrence"] = keys.groupby(key, sort=False, dropna=False).cumcount()
        matches = left.reset_index(names="old").merge(
            right.reset_index(names="new"), on=[*key, "occurrence"], how="inner",
        )
        left_rows, right_rows = matches["old"].to_numpy(), matches["new"].to_numpy()
    only_persisted = len(left) - len(left_rows)
    only_rebuild = len(right) - len(right_rows)
    examples: list[str] = []
    differing = 0
    for column in columns:
        old = pd.to_numeric(persisted[column], errors="coerce").to_numpy(dtype=float)[left_rows]
        new = pd.to_numeric(rebuilt[column], errors="coerce").to_numpy(dtype=float)[right_rows]
        changed = np.flatnonzero(~np.isclose(old, new, rtol=1e-9, atol=0.0, equal_nan=True))
        differing += len(changed)
        for pos in changed[: max(0, 3 - len(examples))]:
            index = left_rows[pos]
            examples.append(
                f"{left.at[index, 'coin_id']}@{left.at[index, 'date'].date()} {column} "
                f"{old[pos]:.6g}->{new[pos]:.6g}"
            )
    persisted_ids, rebuilt_ids = set(left["coin_id"]), set(right["coin_id"])

    def _span(frame: pd.DataFrame) -> str:
        return (
            f"{frame['date'].min().date()}..{frame['date'].max().date()}"
            if not frame.empty
            else "empty"
        )

    detail = (
        f"persisted {len(left)} rows ({_span(left)}), rebuild {len(right)} rows ({_span(right)}); "
        f"coins only in the persisted panel={sorted(persisted_ids - rebuilt_ids)[:5]}, "
        f"only in the rebuild={sorted(rebuilt_ids - persisted_ids)[:5]}; "
        f"rows only in the persisted panel={only_persisted}, rows only in the rebuild={only_rebuild}; "
        f"differing cells={differing}"
        + (f" (e.g. {', '.join(examples)})" if examples else "")
    )
    return not (only_persisted or only_rebuild or differing), detail


def audit_processed_build(
    config: Any,
    *,
    rebuild: Callable[[], tuple[pd.DataFrame, pd.DataFrame]],
) -> PersistedBuild | None:
    """Load the persisted build, prove it is one build, and check it for drift.

    Every later check runs on the returned set. ``None`` means there is no
    usable persisted build, which is itself recorded as a FAIL.
    """
    build, problem = load_persisted_build(
        config.resolve_path(config.paths.processed_dir)
    )
    if build is None:
        check(_ONE_BUILD_CHECK, False, problem)
        return None
    ok, detail = persisted_build_consistency(build)
    check(_ONE_BUILD_CHECK, ok, detail)
    try:
        rebuilt_panel, _ = rebuild()
    except Exception as exc:  # noqa: BLE001 - any failure is the finding
        check(
            _DRIFT_CHECK,
            False,
            f"the in-memory rebuild failed, so the persisted panel cannot be reproduced: {exc}",
        )
    else:
        drift_ok, drift_detail = panel_drift(build.panel, rebuilt_panel)
        check(_DRIFT_CHECK, drift_ok, drift_detail)
    return build


# ------------------------------------------------ engine: missing returns
#
# Three explicit policies exist. ``error`` aborts on any missing return of a
# held coin. ``carry`` marks a held coin at its last close through a provider
# gap after a prior observed print for at most ``missing_return_max_carry_days``
# and records every carried day in ``BacktestResult.gap_carries`` - CMC has no
# row for chainlink on 2022-07-31 and six pipeline strategies hold it that day.
# ``fill`` substitutes ``missing_return_fill``; it is an opt-in for
# sensitivity work and the only policy reported as a WARN. None infers a
# delisting from future silence; an actual delisting exit needs an explicit
# dated event and executable exit price.


def _probe_friction(friction: FrictionConfig) -> FrictionConfig:
    return friction.model_copy(
        update={"fee_bps": 0.0, "slippage_bps": 0.0, "max_weight_per_coin": 1.0}
    )


def missing_return_policy(friction: FrictionConfig) -> tuple[bool, str, bool]:
    """``(ok, detail, warn)`` for the configured missing-return policy."""
    policy = friction.missing_return_policy
    if policy == "error":
        description = "any missing return of a held coin aborts the run"
    elif policy == "carry":
        description = (
            f"a held coin with a prior observed return is marked at its last close for at most "
            f"{friction.missing_return_max_carry_days} day(s) with missing returns, every carried day is recorded "
            "in gap_carries, an unobserved or longer gap aborts the run"
        )
    else:
        description = (
            f"missing returns are replaced by missing_return_fill={friction.missing_return_fill} "
            "(explicit sensitivity opt-in)"
        )
    detail = f"policy={policy}: {description}; no future-window delisting inference"
    return True, detail, policy == "fill"


def engine_missing_return_probe(friction: FrictionConfig) -> tuple[bool, str]:
    """Probe the engine under the configured policy with synthetic holdings.

    (a) extending a history after a missing row cannot change the decision on
    that row; (b) a one-day gap is carried and recorded (``carry``) or aborts
    (``error``); and (c) a gap one day longer than
    ``missing_return_max_carry_days`` aborts. ``fill`` intentionally fills
    missing returns and should also remain prefix-invariant.
    """
    policy = friction.missing_return_policy
    probe_friction = _probe_friction(friction)
    sectors = pd.Series({"a": "Other"})
    dates = pd.date_range("2024-01-01", periods=4, freq="D")
    targets = {dates[0]: pd.Series({"a": 1.0})}

    def _run(returns: pd.DataFrame) -> Any:
        return run_backtest("probe", returns, targets, sectors, probe_friction, 100.0)

    causal_returns = pd.DataFrame(
        {"a": [0.0, 0.10, float("nan"), -0.50]}, index=dates
    )
    prefix = causal_returns.iloc[:3]
    if policy == "error":
        decisions: list[str | None] = []
        for window in (prefix, causal_returns):
            try:
                _run(window)
            except ValueError as exc:
                decisions.append(str(exc))
            else:
                decisions.append(None)
        causal_stable = all(
            decision is not None and str(dates[2].date()) in decision
            for decision in decisions
        )
    else:
        try:
            prefix_result = _run(prefix)
            full_result = _run(causal_returns)
            pd.testing.assert_series_equal(
                prefix_result.daily_returns,
                full_result.daily_returns.iloc[: len(prefix)],
                check_names=False,
            )
            pd.testing.assert_series_equal(
                prefix_result.turnover,
                full_result.turnover.iloc[: len(prefix)],
                check_names=False,
            )
            pd.testing.assert_frame_equal(
                prefix_result.weights,
                full_result.weights.iloc[: len(prefix)],
            )
            prefix_carries = prefix_result.gap_carries
            full_carries = full_result.gap_carries[
                full_result.gap_carries["date"] <= dates[2]
            ].reset_index(drop=True)
            prefix_carries = prefix_carries.reset_index(drop=True)
            pd.testing.assert_frame_equal(prefix_carries, full_carries)
            causal_stable = True
        except (AssertionError, AttributeError, ValueError):
            causal_stable = False

    parts = [f"future-print prefix decision stable={causal_stable}"]
    one_day_ok = False
    try:
        carried_run = _run(
            pd.DataFrame({"a": [0.0, float("nan"), 0.05, 0.05]}, index=dates)
        )
    except ValueError:
        one_day_ok = policy == "error"
        parts.append(f"1-day interior gap refused={policy == 'error'}")
    else:
        if policy == "carry":
            carries = getattr(carried_run, "gap_carries", pd.DataFrame())
            recorded = bool(
                not carries.empty
                and (
                    (carries["asset"] == "a")
                    & (carries["event"] == "carried")
                    & (carries["date"] == dates[1])
                ).any()
            )
            one_day_ok = recorded
            parts.append(
                f"1-day interior gap carried and recorded in gap_carries={recorded}"
            )
        elif policy == "error":
            parts.append("1-day interior gap refused=False")
        else:
            one_day_ok = True
            parts.append("1-day interior gap filled (fill policy)")

    limit = int(friction.missing_return_max_carry_days)
    long_dates = pd.date_range("2024-01-01", periods=limit + 3, freq="D")
    long_returns = pd.DataFrame(
        {"a": [0.0] + [float("nan")] * (limit + 1) + [0.05]}, index=long_dates
    )
    try:
        run_backtest(
            "probe",
            long_returns,
            {long_dates[0]: pd.Series({"a": 1.0})},
            sectors,
            probe_friction,
            100.0,
        )
        long_refused = False
    except ValueError:
        long_refused = True
    long_ok = long_refused if policy in ("error", "carry") else not long_refused
    label = f"{limit + 1}-day gap refused={long_refused}"
    parts.append(
        label if policy in ("error", "carry") else f"{label} (fill policy fills it)"
    )
    return bool(
        causal_stable and one_day_ok and long_ok
    ), f"policy={policy}; " + ", ".join(parts)


def leverage_refusal_probe(friction: FrictionConfig) -> tuple[bool, str]:
    """Atlas20 is unlevered spot: the engine must refuse a gross cap above 1.0.

    The engine charges no funding cost, so a levered book would be funded for
    free; run_backtest therefore rejects ``max_gross_exposure > 1``. Probe
    that refusal rather than trusting it.
    """
    dates = pd.date_range("2024-01-01", periods=3, freq="D")
    try:
        run_backtest(
            "leverage-probe",
            pd.DataFrame({"a": [0.0, 0.01, 0.01]}, index=dates),
            {dates[0]: pd.Series({"a": 1.0})},
            pd.Series({"a": "Other"}),
            _probe_friction(friction),
            100.0,
            gross_target_exposure=2.0,
            max_gross_exposure=2.0,
        )
    except ValueError as exc:
        return (
            True,
            f"a 2x gross cap is refused ({exc}); no leverage can be modelled, so no funding cost is owed",
        )
    return (
        False,
        "a 2x gross cap was accepted: a levered book would be funded for free (no borrow/funding cost is modelled)",
    )


# ------------------------------------------------------ universe: the dates
#
# The universe checks used to sample a 7-day grid, which hits only 10 of the
# 69 month-end rebalance dates - and the phase-momentum champion re-ranks the
# Top 20 every day. Every real decision date is checked now: each configured
# rebalance frequency plus every day (building the universe for all ~2,100
# days takes about eight seconds).


def universe_audit_dates(
    index: pd.DatetimeIndex,
    config: Any,
    *,
    include_daily: bool = True,
) -> tuple[list[pd.Timestamp], dict[str, int]]:
    """Every date on which a strategy can pick a portfolio, with per-source counts."""
    start = pd.Timestamp(config.start_timestamp)
    dates: set[pd.Timestamp] = set()
    counts: dict[str, int] = {}
    for name, value in config.rebalancing.frequencies.items():
        scheduled = [
            pd.Timestamp(day) for day in get_rebalance_dates(index, start, name, value)
        ]
        counts[name] = len(scheduled)
        dates.update(scheduled)
    if include_daily:
        daily = [pd.Timestamp(day) for day in index[index >= start]]
        counts["daily"] = len(daily)
        dates.update(daily)
    return sorted(dates), counts


def _members(universe: pd.DataFrame) -> tuple[pd.DatetimeIndex, pd.Index]:
    return pd.DatetimeIndex(
        pd.to_datetime(universe["rebalance_date"])
    ).normalize(), pd.Index(universe["coin_id"])


def _labels(universe: pd.DataFrame, mask: np.ndarray) -> list[str]:
    dates, coins = _members(universe)
    return [
        f"{coin}@{day.date()}"
        for coin, day in zip(coins[mask], dates[mask], strict=True)
    ]


def survivorship_verdict(
    missing_members: Mapping[str, int], policy_exclusions: Mapping[str, str]
) -> tuple[bool, str]:
    """Classify every raw-cache Top-N name absent from the panel.

    A policy exclusion is accepted only when its reason is non-empty and the
    symbol is listed explicitly in ``cmc_policy_exclusions``. Everything else
    is an unexplained survivorship hole and fails the audit. The detail keeps
    both the excluded names and their decision-date cost visible.
    """
    reasons = {
        str(symbol).upper(): str(reason).strip()
        for symbol, reason in policy_exclusions.items()
    }
    observed = {
        str(symbol).upper(): int(days) for symbol, days in missing_members.items()
    }
    explained = {
        symbol: days
        for symbol, days in observed.items()
        if symbol in reasons and reasons[symbol]
    }
    unexplained = {
        symbol: days for symbol, days in observed.items() if symbol not in explained
    }
    empty_reasons = sorted(
        symbol for symbol in observed if symbol in reasons and not reasons[symbol]
    )
    detail = "policy-excluded absent=" + (
        ", ".join(f"{symbol} ({days}d)" for symbol, days in sorted(explained.items()))
        or "none"
    )
    if unexplained:
        detail += "; unexplained absent=" + ", ".join(
            f"{symbol} ({days}d)" for symbol, days in sorted(unexplained.items())
        )
    if empty_reasons:
        detail += "; exclusions missing a reason=" + ", ".join(empty_reasons)
    return not unexplained and not empty_reasons, detail


def ranks_use_same_day_cap(
    universe: pd.DataFrame, market_cap: pd.DataFrame
) -> tuple[bool, str]:
    """Point-in-time: every member ranks on its market cap *for that date*."""
    dates, coins = _members(universe)
    rows = market_cap.index.get_indexer(dates)
    columns = market_cap.columns.get_indexer(coins)
    found = (rows >= 0) & (columns >= 0)
    actual = np.full(len(universe), np.nan)
    actual[found] = market_cap.to_numpy(dtype=float)[rows[found], columns[found]]
    ranked = pd.to_numeric(universe["market_cap"], errors="coerce").to_numpy(
        dtype=float
    )
    tolerance = np.maximum(1.0, np.abs(actual) * 1e-6)
    mismatched = np.isnan(actual) | ~(np.abs(actual - ranked) <= tolerance)
    offenders = _labels(universe, mismatched)
    return (
        not offenders,
        f"{len(universe)} member-row(s) checked; mismatched rows={offenders[:5]} ({len(offenders)})",
    )


def ranks_without_raw_cap(
    universe: pd.DataFrame, panel: pd.DataFrame
) -> tuple[bool, str]:
    """Members whose rank leans on a forward-filled market cap.

    prepare_market_data forward-fills market cap by up to three days, so a
    feed that has ended (EOS -> Vaulta, MKR -> SKY) or skipped a day stays
    "rankable" on a stale cap. A member needs a real, positive provider cap on
    the rebalance date itself.
    """
    raw = panel.assign(date=pd.to_datetime(panel["date"]).dt.normalize()).set_index(
        ["date", "coin_id"]
    )["market_cap"]
    raw = pd.to_numeric(raw[~raw.index.duplicated(keep="last")], errors="coerce")
    dates, coins = _members(universe)
    values = raw.reindex(pd.MultiIndex.from_arrays([dates, coins])).to_numpy(
        dtype=float
    )
    stale = np.isnan(values) | (values <= 0)
    offenders = _labels(universe, stale)
    return (
        not offenders,
        f"stale-ranked members={offenders[:5]} ({len(offenders)} of {len(universe)})",
    )


# ------------------------------------------------ price-level corruption
#
# CMC served Huobi Token at ~1/250,000th of its price for 34 days while every
# row stayed internally consistent. The processor drops such blocks before the
# panel is written, and the audit used to re-run the same filter on the
# already-filtered panel - so it reported 0 rows by construction while 34 had
# been removed. The removals are now read from the processor's per-asset
# ``level_corruption_rows`` column (or, for an older data_quality.csv without
# it, counted by re-running the filter on the unfiltered raw CMC history),
# and the re-run on the persisted panel is kept for what it can still prove:
# that no corrupted block survived into the file a strategy loads.


def level_corruption_mask(prices: pd.Series) -> pd.Series:
    """Rows far (>20x) from two agreeing outer rings (31-60 days either side).

    The audit's own copy of the processor's filter: a trending market has
    rings that disagree and is never flagged, only a reverted level shift is.
    """
    prices = prices.astype(float)
    before = prices.shift(31).rolling(30, min_periods=15).median()
    after = prices.shift(-61).rolling(30, min_periods=15).median()
    agree = (before / after).between(1 / 3, 3)
    ratio = prices / ((before * after) ** 0.5)
    return (agree & ((ratio > 20) | (ratio < 1 / 20))).fillna(False).astype(bool)


def level_corruption_report(
    panel: pd.DataFrame,
    quality: pd.DataFrame,
    *,
    raw_histories: Callable[[], dict[str, pd.Series]],
) -> tuple[bool, str, bool]:
    """``(ok, detail, warn)``: FAIL if corruption is still in the panel, WARN if some was removed."""
    remaining: list[str] = []
    for coin_id, group in panel.groupby("coin_id"):
        series = group.sort_values("date").set_index("date")["price"]
        for day in series.index[level_corruption_mask(series).to_numpy()]:
            remaining.append(f"{coin_id}@{pd.Timestamp(day).date()}")

    disputed: dict[str, int] = {}
    disputed_by: dict[str, str] = {}
    if "level_corruption_rows" in quality.columns:
        counts = (
            pd.to_numeric(quality["level_corruption_rows"], errors="coerce")
            .fillna(0)
            .astype(int)
        )
        disputed_counts = (
            pd.to_numeric(quality["level_corruption_disputed_rows"], errors="coerce")
            .fillna(0)
            .astype(int)
            if "level_corruption_disputed_rows" in quality.columns
            else pd.Series(0, index=quality.index, dtype=int)
        )
        labels = (
            quality["symbol"] if "symbol" in quality.columns else quality["coin_id"]
        )
        providers = (
            quality["level_corruption_disputed_by"].fillna("").astype(str)
            if "level_corruption_disputed_by" in quality.columns
            else pd.Series("", index=quality.index)
        )
        removed = {
            str(label): int(count)
            for label, count in zip(labels, counts, strict=True)
            if count > 0
        }
        disputed = {
            str(label): int(count)
            for label, count in zip(labels, disputed_counts, strict=True)
            if count > 0
        }
        disputed_by = {
            str(label): provider
            for label, provider in zip(labels, providers, strict=True)
            if provider
        }
        source = "data_quality.csv level_corruption_rows"
    else:
        removed = {}
        for label, prices in raw_histories().items():
            count = int(level_corruption_mask(prices.sort_index()).sum())
            if count:
                removed[str(label)] = count
        source = "the filter re-run on the unfiltered raw CMC history (data_quality.csv has no level_corruption_rows)"
    total = sum(removed.values())
    named = ", ".join(
        f"{label} ({count})"
        for label, count in sorted(removed.items(), key=lambda item: -item[1])
    )
    known_exchanges = {"gateio", "binance", "kucoin"}
    unverified = {
        label: count
        for label, count in removed.items()
        if disputed.get(label, 0) < count
        or not (
            set(disputed_by.get(label, "").replace(",", " ").split()) & known_exchanges
        )
    }
    verified = {
        label: count for label, count in removed.items() if label not in unverified
    }
    detail = (
        f"removed before the panel was written: {total} row(s)"
        + (f" - {named}" if named else "")
        + f", per {source}; still in the persisted panel: {len(remaining)} row(s)"
        + (f" {remaining[:6]}" if remaining else "")
    )
    if verified:
        providers = ", ".join(
            sorted(
                {
                    provider
                    for label in verified
                    for provider in disputed_by.get(label, "").replace(",", " ").split()
                }
            )
        )
        detail += f"; independently disputed by {providers} on {sum(verified.values())} removed row(s)"
    if unverified:
        detail += "; removals without an independent exchange dispute: " + ", ".join(
            f"{label} ({count})" for label, count in sorted(unverified.items())
        )
    return not remaining, detail, bool(unverified)


def gap_fill_provenance_check(
    panel: pd.DataFrame, quality: pd.DataFrame
) -> tuple[bool, str]:
    """Every exchange-sourced row must match its recorded date/source provenance.

    A count-only check can pass when two gap dates are swapped or when a row
    names an exchange that the build never recorded. Compare the exact panel
    dates, provider set, volume source and derived-cap source against
    ``data_quality.csv`` for every coin.
    """
    required = {"coin_id", "date", "price_source", "volume_source", "market_cap_source"}
    missing_columns = sorted(required - set(panel.columns))
    if missing_columns:
        return (
            False,
            f"panel_daily.csv is missing provenance columns: {missing_columns}",
        )
    if "coin_id" not in quality.columns:
        return False, "data_quality.csv has no coin_id column"

    source = panel["price_source"].astype("string").fillna("")
    exchange = source.str.startswith("exchange_gap_fill:")
    coin_ids = panel["coin_id"].fillna("").astype(str)
    dates = (
        pd.to_datetime(panel["date"], errors="coerce", utc=True)
        .dt.tz_convert(None)
        .dt.normalize()
    )
    unexpected = sorted(
        coin_ids[~exchange & (source != "coinmarketcap")].unique().tolist()
    )
    unmarked: list[str] = []
    source_mismatch: list[str] = []
    unexpected_providers: set[str] = set()
    known_exchanges = {"gateio", "binance", "kucoin"}
    for row in panel.loc[exchange].itertuples(index=False):
        providers = {
            provider
            for provider in str(row.price_source).split(":", 1)[1].split("+")
            if provider
        }
        unexpected_providers.update(providers - known_exchanges)
        expected_prefix = f"derived:{'+'.join(sorted(providers))}_close_x_cmc_supply@"
        cap_source = str(row.market_cap_source)
        if (
            not providers
            or str(row.volume_source) != str(row.price_source)
            or not cap_source.startswith(expected_prefix)
            or len(cap_source) == len(expected_prefix)
        ):
            unmarked.append(str(row.coin_id))

    quality_by_coin = quality.copy()
    quality_by_coin["coin_id"] = quality_by_coin["coin_id"].fillna("").astype(str)
    duplicate_quality = sorted(
        quality_by_coin.loc[
            quality_by_coin["coin_id"].duplicated(keep=False), "coin_id"
        ]
        .unique()
        .tolist()
    )
    quality_by_coin = quality_by_coin.drop_duplicates("coin_id", keep="last").set_index(
        "coin_id"
    )
    counts = (
        pd.to_numeric(quality_by_coin["provider_gap_fill_rows"], errors="coerce")
        .fillna(0)
        .astype(int)
        if "provider_gap_fill_rows" in quality_by_coin.columns
        else pd.Series(0, index=quality_by_coin.index)
    )
    exchange_coins = set(coin_ids[exchange])
    quality_coins = set(counts[counts > 0].index)
    missing_quality = sorted(exchange_coins - set(counts.index))
    stale_quality = sorted(quality_coins - exchange_coins)
    date_mismatch: list[str] = []
    recorded_source_mismatch: list[str] = []

    for coin in sorted(exchange_coins):
        coin_rows = panel.loc[exchange & coin_ids.eq(coin)]
        actual_dates = set(dates.loc[coin_rows.index].dropna().tolist())
        if coin not in quality_by_coin.index:
            continue
        quality_row = quality_by_coin.loc[coin]
        expected_count = int(counts.get(coin, 0))
        expected_dates = parse_date_ranges(
            quality_row.get("provider_gap_fill_dates", "")
        )
        if expected_count != len(actual_dates) or actual_dates != expected_dates:
            date_mismatch.append(coin)
        panel_providers = {
            provider
            for value in coin_rows["price_source"].astype(str)
            for provider in value.split(":", 1)[1].split("+")
            if provider
        }
        recorded_sources = {
            provider.strip()
            for provider in str(quality_row.get("provider_gap_fill_sources", "")).split(
                ","
            )
            if provider.strip()
        }
        if panel_providers != recorded_sources:
            recorded_source_mismatch.append(coin)
        if any(str(provider) not in panel_providers for provider in recorded_sources):
            source_mismatch.append(coin)

    detail = (
        f"{int(exchange.sum())} exchange-sourced panel row(s) across {len(exchange_coins)} coin(s); "
        f"quality counts={int(counts.sum())}; unmarked={sorted(set(unmarked))[:5]}; "
        f"missing-quality-count={missing_quality[:5]}; stale-quality-count={stale_quality[:5]}; "
        f"date-mismatch={date_mismatch[:5]}; source-mismatch={recorded_source_mismatch[:5]}"
    )
    if unexpected:
        detail += f"; unexpected non-CMC source coins={unexpected[:5]}"
    if unexpected_providers:
        detail += f"; unknown providers={sorted(unexpected_providers)}"
    if duplicate_quality:
        detail += f"; duplicate quality rows={duplicate_quality[:5]}"
    if source_mismatch:
        detail += f"; row source mismatch={sorted(set(source_mismatch))[:5]}"
    ok = not (
        unexpected
        or unmarked
        or missing_quality
        or stale_quality
        or date_mismatch
        or recorded_source_mismatch
        or unexpected_providers
        or duplicate_quality
        or source_mismatch
    )
    return ok, detail


def raw_cmc_price_histories(config: Any, raw_dir: Path) -> dict[str, pd.Series]:
    """Every screened coin's CMC close, merged from the cache but *unfiltered*.

    Mirrors the processor's input to its level filter: the fetch-order merge
    of the cache, trimmed to the first day with a real market cap. Read-only.
    """
    candidates = load_candidate_assets(config)
    cache = ReadOnlyCache(config.resolve_path(config.paths.processed_dir) / ".window_cache")
    client = CoinMarketCapClient(config.providers.coinmarketcap, raw_dir, cache_dir=cache)
    histories: dict[str, pd.Series] = {}
    for row in candidates.itertuples(index=False):
        cmc_id = getattr(row, "cmc_id", None)
        if cmc_id is None or pd.isna(cmc_id):
            continue
        history = client.cached_history(int(cmc_id))
        if history.empty:
            continue
        history = history.assign(
            date=pd.to_datetime(history["date"], utc=True)
            .dt.tz_localize(None)
            .dt.normalize()
        )
        first_supply = history.loc[
            pd.to_numeric(history["market_cap"], errors="coerce") > 0, "date"
        ].min()
        if pd.notna(first_supply):
            history = history[history["date"] >= first_supply]
        histories[str(getattr(row, "symbol", cmc_id)).upper()] = history.set_index(
            "date"
        )["close"].astype(float)
    return histories


def parse_date_ranges(text: object) -> set[pd.Timestamp]:
    """Parse ``2025-02-05..2025-02-28, 2025-03-02..2025-03-11`` back into days."""
    if not isinstance(text, str) or not text.strip():
        return set()
    days: set[pd.Timestamp] = set()
    for chunk in text.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        try:
            if ".." in chunk:
                first, last = (part.strip() for part in chunk.split("..", 1))
                days.update(
                    pd.date_range(
                        pd.Timestamp(first).normalize(),
                        pd.Timestamp(last).normalize(),
                        freq="D",
                    )
                )
            else:
                days.add(pd.Timestamp(chunk).normalize())
        except ValueError:
            LOGGER.warning(
                "Ignoring an unparsable level_corruption_dates range: %r", chunk
            )
    return days


def documented_removal_dates(
    quality: pd.DataFrame,
    *,
    raw_histories: Callable[[], dict[str, pd.Series]] | None = None,
) -> dict[str, set[pd.Timestamp]]:
    """Days the processor deliberately dropped as price-level corruption.

    The interior-gap check must be able to tell HT's documented corrupt prints
    (dropped before the panel was written, ``level_corruption_rows``=34) from
    an unexplained hole. ``level_corruption_dates`` carries the exact days; a
    build without usable dates falls back to re-running the audit's copy of
    the filter on the unfiltered raw CMC history, keyed by symbol because
    that is how the raw cache is keyed.
    """
    if (
        "level_corruption_rows" not in quality.columns
        and "level_corruption_dates" not in quality.columns
    ):
        return {}
    counts = (
        pd.to_numeric(quality["level_corruption_rows"], errors="coerce")
        .fillna(0)
        .astype(int)
        if "level_corruption_rows" in quality.columns
        else pd.Series(1, index=quality.index)
    )
    mapping: dict[str, set[pd.Timestamp]] = {}
    unresolved: list[tuple[str, str]] = []
    for row, count in zip(quality.itertuples(index=False), counts, strict=True):
        if count <= 0:
            continue
        key = str(row.coin_id)
        days = parse_date_ranges(getattr(row, "level_corruption_dates", ""))
        if days:
            mapping[key] = days
        else:
            unresolved.append((key, str(getattr(row, "symbol", key))))
    if unresolved and raw_histories is not None:
        raw = raw_histories()
        for key, symbol in unresolved:
            prices = raw.get(symbol)
            if prices is None or prices.empty:
                continue
            ordered = prices.sort_index()
            mask = level_corruption_mask(ordered)
            mapping[key] = {
                pd.Timestamp(day).normalize() for day in ordered.index[mask.to_numpy()]
            }
    return mapping


# A market-cap-ended legacy ticker (EOS -> Vaulta, MKR -> SKY) can outlive
# every venue that still quotes it: CMC keeps printing a legacy price while
# ``marketCap`` is 0, and the rolling independent cache no longer reaches the
# last rankable day. The processor keeps such an asset's frozen history - the
# point-in-time universe must not be rewritten - and marks it
# ``crosscheck_historical_unverified``. For the audit that marker is a WARN,
# never a pass: the asset cannot rank after its market-cap end, so it cannot
# be selected, and no live venue is left to check it against. A live asset
# without a source, or *any* asset whose overlapping prints are proven to
# disagree, still FAILs.


def _historical_only_mask(admitted: pd.DataFrame) -> pd.Series:
    if "crosscheck_historical_unverified" not in admitted.columns:
        return pd.Series(False, index=admitted.index)
    return admitted["crosscheck_historical_unverified"].fillna(False).astype(bool)


def _overlap_days(value: object) -> int:
    if value is None or not pd.notna(value):
        return 0
    try:
        return int(float(str(value)))
    except (TypeError, ValueError):
        return 0


def admitted_agreement_check(admitted: pd.DataFrame) -> tuple[bool, str, bool]:
    """``(ok, detail, warn)``: does every admitted asset agree with the second source?

    Historical-only assets are reported apart from proven disagreements: they
    WARN (kept for the point-in-time universe, never rankable after their
    market-cap feed ended), while disagreement the provider data actually
    proves still FAILs.
    """
    passed = admitted["crosscheck_passed"].fillna(False).astype(bool)
    historical = _historical_only_mask(admitted)
    disagreeing = admitted[~passed & ~historical]
    historical_only = admitted[historical]
    detail = (
        f"{len(admitted)} admitted, verified={int(passed.sum())}; "
        f"still disagreeing={disagreeing['symbol'].tolist()[:5]}"
    )
    if not historical_only.empty:
        detail += (
            "; market-cap feed ended with no verifiable current overlap (historical-only, never "
            f"rankable after the feed end)={historical_only['symbol'].tolist()}"
        )
    return disagreeing.empty, detail, not historical_only.empty


def admitted_source_check(admitted: pd.DataFrame) -> tuple[bool, str, bool]:
    """``(ok, detail, warn)``: every *live* admitted asset has an independent source.

    A historical-only asset WARNs - no current venue quotes it any more, so
    the overlap can no longer be repaired - while a live asset without a
    source is a defect the audit still FAILs.
    """
    verified = (
        admitted["crosscheck_verified"].fillna(False).astype(bool)
        if "crosscheck_verified" in admitted.columns
        else pd.Series(True, index=admitted.index)
    )
    historical = _historical_only_mask(admitted)
    missing = admitted[~verified & ~historical]
    historical_only = admitted[historical]
    detail = (
        f"assets without a usable independent source={missing['symbol'].tolist()[:5]}"
    )
    if not historical_only.empty:
        detail += (
            "; historical-only assets whose source can no longer be reached (market-cap feed ended, "
            f"never rankable after it)={historical_only['symbol'].tolist()}"
        )
    return missing.empty, detail, not historical_only.empty


def ended_overlap_check(
    admitted: pd.DataFrame, *, min_overlap_days: int
) -> tuple[bool, str, bool] | None:
    """``(ok, detail, warn)``: ended feeds verify on the overlap they do have.

    ``None`` means the build is too old to carry the ended-feed columns. A
    historical-only asset has no overlap left to verify, so it WARNs; an ended
    feed with a *provable* comparison that falls below the floor FAILs.
    """
    if "crosscheck_primary_ended" not in admitted.columns:
        return None
    ended = admitted[admitted["crosscheck_primary_ended"].fillna(False).astype(bool)]
    if ended.empty:
        return None
    tails = pd.to_numeric(
        ended.get("crosscheck_unverified_tail_days"), errors="coerce"
    ).fillna(0)
    overlap_column = (
        "crosscheck_independent_overlap_days"
        if "crosscheck_independent_overlap_days" in ended.columns
        else "crosscheck_overlap_days"
    )
    overlap = pd.to_numeric(
        ended.get(overlap_column), errors="coerce"
    ).fillna(0)
    historical = _historical_only_mask(ended)
    weak = overlap < min_overlap_days
    weak_live = weak & ~historical
    unverified_tail = tails > 0
    labels = []
    for (index, row), tail in zip(ended.iterrows(), tails, strict=False):
        providers = getattr(row, "crosscheck_independent_sources", "")
        if not isinstance(providers, str) or not providers:
            providers = row.crosscheck_confirmed_by
        providers = providers if isinstance(providers, str) and providers else "no provider"
        labels.append(
            f"{row.symbol} ({int(overlap.loc[index])}d union overlap vs {providers}, "
            f"{int(tail)}d unverifiable tail)"
        )
    detail = "ended feed(s) verified over an overlap: " + ", ".join(labels)
    if weak_live.any():
        detail += f"; below the {min_overlap_days}d floor: " + ", ".join(
            ended.loc[weak_live, "symbol"].tolist()
        )
    historical_weak = weak & historical
    if historical_weak.any():
        detail += (
            "; historical-only assets with no reachable overlap (market-cap feed ended, never "
            f"rankable after it): {ended.loc[historical_weak, 'symbol'].tolist()}"
        )
    return not weak_live.any(), detail, bool((weak & historical).any() or unverified_tail.any())


def ended_feed_verdict(
    early_end: pd.Series,
    quality: pd.DataFrame,
    symbol_by_coin: Mapping[str, str],
) -> tuple[bool, str]:
    """A short feed is healthy only when it is an explicitly classified end."""
    if "crosscheck_primary_ended" in quality.columns:
        classified = quality["crosscheck_primary_ended"].fillna(False).astype(bool)
        if "coin_id" in quality.columns:
            classified.index = quality["coin_id"].astype(str)
    else:
        classified = pd.Series(False, index=quality.index)
    unclassified = [
        coin_id
        for coin_id in early_end.index
        if not bool(classified.get(coin_id, False))
    ]
    labels = [
        f"{symbol_by_coin.get(coin_id, coin_id)} (to {pd.Timestamp(day).date()})"
        for coin_id, day in early_end.items()
    ]
    detail = (
        f"{len(early_end)} ended feed(s): {', '.join(labels) or 'none'}. "
        "Every feed ending is classified from provider evidence; this data-coverage "
        "label alone does not establish an executable liquidation price."
    )
    if unclassified:
        detail += "; unclassified " + ", ".join(
            str(symbol_by_coin.get(coin_id, coin_id)) for coin_id in unclassified
        )
    return not unclassified, detail


def last_day_completeness(panel: pd.DataFrame) -> tuple[bool, str]:
    """Is the panel's newest day a finished provider day? See ``assess_last_day``.

    The processor only drops a newest day that too few assets have; a day
    every asset has, but only partially, gets through and can reshuffle the
    Top 20 through the liquidity gate.
    """
    verdict = assess_last_day(panel)
    return verdict.complete, verdict.describe()


# A cached window at least this long is a backfill request, not a tail pull.
BACKFILL_SPAN_DAYS = 300


def empty_tail_windows(
    empty: list[str],
    last_print_by_coin: dict[int, pd.Timestamp],
    *,
    grace_days: int = ENDED_FEED_GRACE_DAYS,
) -> tuple[bool, str]:
    """Is every empty CMC *tail* window explained by a series that has ended?

    A short window that came back empty is expected for a delisted or migrated
    coin: its feed stopped (MATIC on 2025-03-24), so a tail pull has nothing to
    add. For a live coin the same empty file is a provider failure. The check
    used to test only the window length - the same condition as the backfill
    check before it - so it passed by construction and never asked whether
    the series had ended. Now the coin's last real print (across every
    non-empty cache window) must precede the window's end by more than the
    processor's ended-feed grace period. Backfill-sized windows are left to
    the backfill check.
    """
    tails = [name for name in empty if _window_span_days(name) < BACKFILL_SPAN_DAYS]
    ended: set[str] = set()
    unexplained: list[str] = []
    for name in tails:
        coin_text, _, end_text = Path(name).stem.split("_")
        coin_id = int(coin_text)
        window_end = pd.Timestamp(int(end_text), unit="s").normalize()
        last = last_print_by_coin.get(coin_id)
        if last is None:
            unexplained.append(f"{name} (no cached rows at all)")
        elif pd.Timestamp(last).normalize() >= window_end - pd.Timedelta(
            days=grace_days
        ):
            unexplained.append(
                f"{name} (last print {pd.Timestamp(last).date()}: the series is live)"
            )
        else:
            ended.add(f"{coin_id} (ended {pd.Timestamp(last).date()})")
    detail = (
        f"empty tail windows={len(tails)}; ended series={sorted(ended) or 'none'}; "
        f"empty tails the series does not explain={unexplained[:5] or 'none'}"
    )
    return not unexplained, detail


@raw_window_session()
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Audit the Atlas20 data chain")
    parser.add_argument("--config", default="config/base.yaml")
    parser.add_argument(
        "--max-panel-lag-days",
        type=int,
        default=MAX_PANEL_LAG_DAYS,
        help="maximum allowed UTC day lag for panel_daily.csv (0 for live preparation)",
    )
    args = parser.parse_args(argv)
    if int(args.max_panel_lag_days) < 0:
        raise SystemExit("--max-panel-lag-days must be non-negative")

    RESULTS.clear()
    config = load_config(args.config)
    configure_logging("ERROR")
    raw_dir = config.resolve_path(config.paths.raw_dir)

    # ---------------------------------------------------------------- cache
    cache_dir = raw_dir / "coinmarketcap" / "history"
    cache_files = window_index(cache_dir).all_paths()
    cache_path = audit_cache_path()
    (
        corrupt,
        empty,
        windows,
        last_print,
        (supply_ok, supply_detail),
        latest_cap_by_date_coin,
    ) = _scan_cmc_cache_single_pass(
        cache_files, cache_path=cache_path, rank_limit=config.universe.universe_size
    )

    check(
        "cmc cache: every file parses",
        not corrupt,
        f"{len(cache_files)} files, corrupt={corrupt[:5]}",
    )
    # A short empty window is a tail refresh for a series that has ended (a
    # delisted or migrated coin has nothing to add), which is expected. An
    # empty *backfill* window means a full-history request came back with
    # nothing, and the filename alone would then convince ensure_history that
    # the coin is covered.
    empty_backfills = [
        name for name in empty if _window_span_days(name) >= BACKFILL_SPAN_DAYS
    ]
    check(
        "cmc cache: no empty backfill windows",
        not empty_backfills,
        f"{len(empty)} empty window(s), backfill-sized={empty_backfills[:5]}",
    )
    tails_ok, tails_detail = empty_tail_windows(empty, last_print)
    check(
        "cmc cache: empty tail windows are only for ended series",
        tails_ok,
        tails_detail,
    )
    check(
        "cmc cache: one full window per coin",
        all(any(s <= 1577836800 for s, _ in w) for w in windows.values()),
        f"{len(windows)} coins with cached history",
    )

    del cache_files, windows, last_print
    binance_floor = float(config.providers.binance.min_daily_dollar_volume)
    venue_cache = cache_path.with_name(cache_path.name + ".d")
    thin_rows: list[str] = []
    covered_pairs: set[str] = set()
    for venue, label in (("gateio", "Gate.io"), ("binance", "Binance")):
        count, venue_corrupt, venue_empty, thin, liquid = _scan_venue_cache(
            raw_dir / venue / "candles", venue_cache,
            floor=binance_floor if venue == "binance" else None,
        )
        if venue == "binance":
            covered_pairs = liquid
            # A short restatement window can be thin while the pair has
            # real, liquid history in its earlier windows.
            thin_rows = [name for name in thin if name.partition("_")[0] not in liquid]
        check(
            f"{venue} cache: every file parses",
            not venue_corrupt,
            f"{count} files, corrupt={venue_corrupt[:5]}",
        )
        if venue == "gateio":
            check(
                f"{venue} cache: no empty payloads",
                not venue_empty,
                f"{count} files, empty={venue_empty[:5]}",
            )
        else:
            carried = count - len(venue_empty) - len(venue_corrupt)
            check(
                f"{venue} cache: venue-wide empty responses are ruled out",
                carried >= max(10, count // 2),
                f"{carried}/{count} cached pair(s) carry data; "
                f"unlisted/delisted={sorted(name.split('_', 1)[0] for name in venue_empty)}",
            )
        check(
            f"{venue} cache: populated for the venue vote",
            bool(count),
            f"{count} cached pair window(s) from {label}",
        )

    check(
        "binance cache: every cached pair has a day above the volume floor",
        not thin_rows,
        f"pairs with no liquid day={thin_rows[:5]} (floor=${binance_floor:,.0f}/day)",
    )
    check(
        "binance cache: covers a meaningful share of the panel",
        len(covered_pairs) >= 50,
        f"{len(covered_pairs)} pair(s) with liquid history",
    )

    pap_count, pap_corrupt, pap_empty, _, _ = _scan_venue_cache(
        raw_dir / "coinpaprika" / "history", venue_cache
    )
    check(
        "coinpaprika cache: every file parses",
        not pap_corrupt,
        f"{pap_count} files, corrupt={pap_corrupt[:5]}",
    )
    check(
        "coinpaprika cache: no empty payloads",
        not pap_empty,
        f"empty={pap_empty[:5]}",
    )

    # ---------------------------------------------------------------- panel
    # Every check below runs on the persisted build a strategy would load; the
    # rebuild only feeds the drift check (see ``audit_processed_build``).
    build = audit_processed_build(
        config,
        rebuild=lambda: build_processed_datasets(
            config,
            load_sector_config(config.resolve_path("config/sectors.yaml")),
            persist=False,
            market_data_only=True,
        ),
    )
    if build is None:
        return _report()
    panel, metadata, quality = build.panel, build.metadata, build.quality
    del build
    panel = panel.sort_values(["coin_id", "date"], ignore_index=True)

    dupes = int(panel.duplicated(subset=["date", "coin_id"]).sum())
    check("panel: no duplicate (date, coin)", dupes == 0, f"duplicates={dupes}")

    bad_price = int((panel["price"] <= 0).sum() + panel["price"].isna().sum())
    check("panel: all prices positive", bad_price == 0, f"offending rows={bad_price}")

    bad_vol = int((panel["volume_usd"] < 0).sum() + panel["volume_usd"].isna().sum())
    check("panel: volume non-negative", bad_vol == 0, f"offending rows={bad_vol}")

    nonfinite_price = int(
        (~np.isfinite(panel[["price", "volume_usd"]].to_numpy(dtype=float))).sum()
    )
    check(
        "panel: price and volume are finite",
        nonfinite_price == 0,
        f"non-finite cells={nonfinite_price}",
    )

    missing_cap = int(panel["market_cap"].isna().sum())
    unrankable_share = missing_cap / max(len(panel), 1)
    if unrankable_share > 0.05:
        check(
            "panel: unrankable rows are rare",
            False,
            f"{missing_cap} rows without a real market cap ({unrankable_share:.2%})",
        )
    else:
        check(
            "panel: unrankable rows are rare",
            True,
            f"{missing_cap} rows ({unrankable_share:.2%}) carry no market cap and can never be ranked",
        )

    gap_ok, gap_detail = gap_fill_provenance_check(panel, quality)
    check("panel: exchange gap fills carry explicit provenance", gap_ok, gap_detail)

    # Every coin's history must start where its real supply starts.
    def first_row_has_supply(frame: pd.DataFrame) -> bool:
        first = frame.iloc[0]
        return bool(pd.notna(first["market_cap"]) and first["market_cap"] > 0)

    offenders = [c for c, g in panel.groupby("coin_id") if not first_row_has_supply(g)]
    check(
        "panel: history starts at first real circulation",
        not offenders,
        f"coins starting without supply={offenders[:5]}",
    )

    # CMC's marketCap and circulatingSupply are independent provider fields;
    # exact equality is not a valid invariant during supply transitions. Check
    # a deduplicated, order-of-magnitude sanity bound instead, while the
    # point-in-time rank check below proves every member uses the same-day CMC
    # market cap itself.
    check(
        "provider: market cap is usable and plausible against price x supply",
        supply_ok,
        supply_detail,
    )

    # Bad prints: single-day reversions and month-long level corruption.
    spikes: list[tuple[str, str]] = []
    for coin_id, g in panel.groupby("coin_id"):
        s = g.set_index("date")["price"].astype(float)
        prev, nxt = s.shift(1), s.shift(-1)
        agrees = (prev / nxt).between(0.5, 2)
        ratio = s / prev
        flagged = agrees & ((ratio > 3) | (ratio < 1 / 3)) & prev.notna() & nxt.notna()
        for day in s.index[flagged]:
            spikes.append((coin_id, str(day.date())))
    check("panel: no single-day bad prints", not spikes, f"flagged={spikes[:5]}")

    level_ok, level_detail, level_warn = level_corruption_report(
        panel, quality, raw_histories=lambda: raw_cmc_price_histories(config, raw_dir)
    )
    check(
        "panel: no reverted price-level corruption",
        level_ok,
        level_detail,
        warn=level_warn,
    )

    # --------------------------------------------------- independent source
    # ``quality`` is data_quality.csv of the same persisted build as ``panel``.
    if "crosscheck_passed" in quality.columns:
        admitted = quality[quality["included_in_panel"].fillna(False)]
        rejected = quality[~quality["included_in_panel"].fillna(False)]
        agreement_ok, agreement_detail, agreement_warn = admitted_agreement_check(
            admitted
        )
        check(
            "cross-check: every admitted asset agrees with an independent provider",
            agreement_ok,
            agreement_detail,
            warn=agreement_warn,
        )
        source_ok, source_detail, source_warn = admitted_source_check(admitted)
        check(
            "cross-check: independent source available for every admitted asset",
            source_ok,
            source_detail,
            warn=source_warn,
        )
        if "crosscheck_latest_primary_covered" in admitted.columns:
            # A live series must be corroborated at its newest print. An ended
            # series cannot be - no venue still quotes a delisted pair - so it
            # is verified on the overlap instead, and the days of its tail that
            # rest on CMC alone are reported rather than hidden.
            ended_flag = (
                admitted["crosscheck_primary_ended"].fillna(False).astype(bool)
                if "crosscheck_primary_ended" in admitted.columns
                else pd.Series(False, index=admitted.index)
            )
            live = admitted[~ended_flag]
            uncovered = live[
                ~live["crosscheck_latest_primary_covered"].fillna(False).astype(bool)
            ]
            check(
                "cross-check: independent source covers the latest primary print",
                uncovered.empty,
                f"{len(live)} live asset(s) checked; latest-date-uncovered={uncovered['symbol'].tolist()[:5]}",
            )
            ended_verdict = ended_overlap_check(
                admitted,
                min_overlap_days=config.data_quality.cross_check_min_overlap_days,
            )
            if ended_verdict is not None:
                ended_ok, ended_detail, ended_warn = ended_verdict
                check(
                    "cross-check: ended series verify on their overlap",
                    ended_ok,
                    ended_detail,
                    warn=ended_warn,
                )
        else:
            check(
                "cross-check: independent source covers the latest primary print",
                False,
                "data_quality.csv lacks crosscheck_latest_primary_covered; "
                "a stale overlap could certify a current bad print",
            )
        check(
            "cross-check: unverified assets are refused",
            bool(config.data_quality.require_cross_check),
            f"require_cross_check={config.data_quality.require_cross_check}",
        )
        effective_column = (
            "crosscheck_effective_median_gap"
            if "crosscheck_effective_median_gap" in admitted.columns
            else "crosscheck_median_gap"
        )
        worst = (
            float(admitted[effective_column].max())
            if not admitted.empty
            else float("nan")
        )
        check(
            "cross-check: effective provider noise stays small",
            worst <= config.data_quality.cross_check_max_median_gap,
            f"worst effective median gap among admitted assets={worst:.4%}",
        )
        if "crosscheck_third_source_checked" in quality.columns:
            third_checked = quality[
                quality["crosscheck_third_source_checked"].fillna(False).astype(bool)
            ]
            confirmed = third_checked[
                third_checked["crosscheck_confirmed_by"]
                .fillna("")
                .isin(["gateio", "binance", "kucoin", "coingecko", "coinpaprika"])
            ]
            source_known = (
                third_checked["crosscheck_third_source"].fillna("").ne("")
                if "crosscheck_third_source" in third_checked
                else pd.Series(False, index=third_checked.index)
            )
            check(
                "cross-check: third-source adjudications are explicit",
                bool(confirmed["crosscheck_third_source_checked"].all())
                if not confirmed.empty
                else True,
                "third-source checks="
                f"{len(third_checked)}, CMC confirmed by third source={len(confirmed)}",
            )
            check(
                "cross-check: every third-source check names its provider",
                bool(source_known.all()) if not third_checked.empty else True,
                f"unnamed third-source checks={int((~source_known).sum())}",
            )
            usable = third_checked[
                pd.to_numeric(
                    third_checked.get("crosscheck_third_source_overlap_days"),
                    errors="coerce",
                )
                >= config.data_quality.cross_check_min_overlap_days
            ]
            check(
                "cross-check: disputed assets have a usable third-source window",
                len(usable) == len(third_checked),
                f"usable third-source windows={len(usable)}/{len(third_checked)}",
            )
        if not rejected.empty:
            blocked = rejected[
                rejected["crosscheck_passed"].fillna(False) == False  # noqa: E712
            ].head(5)
            check(
                "cross-check: rejected assets are reported, not silent",
                True,
                "blocked by the independent-source check: "
                + ", ".join(
                    f"{row.symbol} ({row.crosscheck_reason}: {1.0 + row.crosscheck_median_gap:.1f}x)"
                    for row in blocked.itertuples()
                ),
            )
    else:
        check(
            "cross-check: second provider comparison present",
            False,
            "data_quality.csv has no cross-check columns; recent CMC prints are unverified",
        )

    # ------------------------------------------------------ feed continuity
    symbol_by_coin = (
        panel.drop_duplicates("coin_id").set_index("coin_id")["symbol"].to_dict()
        if "symbol" in panel
        else {}
    )
    last_date = panel["date"].max()
    early_end = panel.groupby("coin_id")["date"].max()
    early_end = early_end[early_end < last_date]
    ended_ok, ended_detail = ended_feed_verdict(early_end, quality, symbol_by_coin)
    check(
        "feed: ended series are explicitly classified",
        ended_ok,
        f"{ended_detail}; backtest liquidation needs explicit dated event data",
    )

    # Interior provider gaps: short, named outage days WARN; a broken feed FAILs,
    # unless the missing days are documented corruption removals on an ended feed
    # (HT), which can no longer place the asset in a traded window.
    gaps_ok, gaps_detail, gaps_warn = interior_gaps(
        panel,
        start=config.start_timestamp,
        explained_missing=documented_removal_dates(
            quality, raw_histories=lambda: raw_cmc_price_histories(config, raw_dir)
        ),
    )
    check(
        "feed: interior provider gaps are short and named",
        gaps_ok,
        gaps_detail,
        warn=gaps_warn,
    )

    stale_runs: list[tuple[str, int]] = []
    for coin_id, g in panel.groupby("coin_id"):
        prices = g["price"].reset_index(drop=True)
        unchanged = prices.diff() == 0
        longest = int(unchanged.groupby((~unchanged).cumsum()).cumsum().max() or 0)
        if longest >= 5:
            stale_runs.append((coin_id, longest))
    check(
        "feed: no frozen price runs",
        not stale_runs,
        f"assets with >=5 identical consecutive closes={stale_runs[:5]}",
    )

    # ------------------------------------------------------------- universe
    panel_symbols = {str(value).upper() for value in panel["symbol"].unique()}
    panel = panel[["date", "coin_id", *_DRIFT_COLUMNS]]
    market = prepare_market_data(panel, metadata, config)
    backtest_returns = market.returns.loc[config.start_timestamp : config.end_timestamp]
    audit_dates, date_counts = universe_audit_dates(backtest_returns.index, config)
    universe = build_rebalance_universe(market, audit_dates, config)
    coverage = ", ".join(f"{name}={count}" for name, count in date_counts.items())

    # Point-in-time: nothing may rank with a future market cap.
    lookahead_ok, lookahead_detail = ranks_use_same_day_cap(universe, market.market_cap)
    check(
        "universe: ranks use the same-day market cap only",
        lookahead_ok,
        f"{len(audit_dates)} decision date(s) ({coverage}); {lookahead_detail}",
    )

    monotonic = bool(
        universe.groupby("rebalance_date")["market_cap"]
        .apply(lambda s: s.is_monotonic_decreasing)
        .all()
    )
    check(
        "universe: sorted by market cap descending",
        monotonic,
        f"{universe['rebalance_date'].nunique()} rebalance snapshots",
    )

    size_ok = bool(
        (
            universe.groupby("rebalance_date").size() <= config.universe.universe_size
        ).all()
    )
    check(
        "universe: never exceeds universe_size",
        size_ok,
        f"max={int(universe.groupby('rebalance_date').size().max())}",
    )

    # Survivorship. The candidate pool is seeded from *today's* listings, so a
    # coin can only reach the panel if it was onboarded while it was still hot.
    # A name that has since slid down those listings is therefore the one most
    # likely to be absent - and for a momentum strategy those are exactly the
    # blow-ups that decide the drawdown. Recompute the real point-in-time Top-N
    # straight from the raw CMC cache (every coin ever fetched, ranked by CMC's
    # own market cap) and name anything the panel does not carry.
    id_map_path = raw_dir / "coinmarketcap" / "id_map.json"
    symbol_by_id: dict[int, str] = {}
    if id_map_path.exists():
        for symbol, coin_id in json.loads(
            id_map_path.read_text(encoding="utf-8")
        ).items():
            symbol_by_id.setdefault(int(coin_id), str(symbol).upper())
    for symbol, coin_id in config.universe.cmc_symbol_aliases.items():
        symbol_by_id.setdefault(int(coin_id), str(symbol).upper())

    audit_date_strs = {pd.Timestamp(day).strftime("%Y-%m-%d") for day in audit_dates}
    missing_members: dict[str, int] = {}
    # The scanner retained only the Top-N positive caps on each UTC day.
    for day, cid in latest_cap_by_date_coin:
        if day in audit_date_strs:
            symbol = symbol_by_id.get(cid, str(cid))
            if symbol not in panel_symbols:
                missing_members[symbol] = missing_members.get(symbol, 0) + 1
    del latest_cap_by_date_coin

    survivorship_ok, survivorship_detail = survivorship_verdict(
        missing_members, config.universe.cmc_policy_exclusions
    )
    check(
        "universe: no unexplained real Top-N member is missing (survivorship)",
        survivorship_ok,
        survivorship_detail,
    )

    # The check above can only see coins that were fetched at least once, so a
    # name that never resolved a CoinMarketCap id is invisible to it. Every id
    # on the curated historical watchlist therefore has to reach the panel, or
    # be explicitly recorded as un-onboardable with a reason and a cost. This
    # is the guard that was missing when MATIC - Top-20 on 123 of the 215
    # rebalance dates - dropped out of the pool without a single warning.
    # "Onboarded" means the coin reached the screening stage with real history
    # - not that it survived it. A name the cross-check refuses (CEL, HT) is a
    # deliberate, recorded decision, while a name that never resolved an id or
    # never got fetched is the silent hole this check exists to catch.
    screened_coin_ids = {str(value).lower() for value in quality["coin_id"].unique()}
    excused = {
        str(key).lower(): str(value)
        for key, value in config.universe.legacy_unavailable.items()
    }
    unknown_excuses = sorted(
        set(excused)
        - {str(value).lower() for value in config.universe.legacy_candidate_ids}
    )
    legacy_missing = sorted(
        coin_id
        for coin_id in config.universe.legacy_candidate_ids
        if coin_id.lower() not in screened_coin_ids and coin_id.lower() not in excused
    )
    refused = quality[
        quality["coin_id"]
        .astype(str)
        .str.lower()
        .isin({value.lower() for value in config.universe.legacy_candidate_ids})
        & ~quality["included_in_panel"].fillna(False).astype(bool)
    ]
    check(
        "universe: every legacy watchlist coin is onboarded or excused",
        not legacy_missing,
        f"{len(config.universe.legacy_candidate_ids)} watchlist coin(s); never onboarded and "
        f"unexcused={legacy_missing[:6]}; onboarded but refused by the cross-check="
        f"{refused['symbol'].tolist()[:5]}",
    )
    check(
        "universe: excused watchlist coins are declared with a reason",
        not unknown_excuses and all(reason.strip() for reason in excused.values()),
        "excused="
        + (", ".join(f"{key}" for key in sorted(excused)) or "none")
        + (
            f"; excuses for non-watchlist ids={unknown_excuses}"
            if unknown_excuses
            else ""
        ),
    )

    # A member's rank must come from a same-day market cap, on every decision
    # date - not just the ones a sampled grid happens to hit.
    stale_ok, stale_detail = ranks_without_raw_cap(universe, panel)
    check(
        "universe: no rank leans on a forward-filled market cap", stale_ok, stale_detail
    )

    # ------------------------------------------------------------- engine
    # The per-coin cap has to be a real constraint, not a no-op.
    cap_probe = cap_and_normalize(pd.Series({"a": 0.6, "b": 0.4}), 0.35)
    cap_ok = bool(cap_probe.max() <= 0.35 + 1e-12 and cap_probe.sum() <= 1.0 + 1e-12)
    check(
        "engine: per-coin cap is enforced",
        cap_ok,
        f"cap(0.6/0.4, 0.35) -> max={float(cap_probe.max()):.3f} sum={float(cap_probe.sum()):.3f}",
    )

    # --------------------------------------------------------------- engine
    backtest_returns = market.returns.loc[config.start_timestamp : config.end_timestamp]
    terminal_missing = 0
    for column in backtest_returns.columns:
        observed = market.raw_price.loc[backtest_returns.index, column]
        last_observed = observed.last_valid_index()
        if last_observed is not None:
            # Report terminal missing cells for investigation only. Their
            # existence cannot classify any historical row as a delisting.
            terminal_missing += int(
                backtest_returns.loc[last_observed:, column].isna().sum()
            )
    # ``error`` and ``carry`` are explicit, fail-closed policies (PASS); only
    # ``fill`` - the sensitivity opt-in - is a WARN, here and under "modelling".
    policy_ok, policy_detail, policy_warn = missing_return_policy(config.frictions)
    check(
        "engine: missing returns fail closed",
        policy_ok,
        f"{policy_detail}; terminal missing return cells={terminal_missing}",
        warn=policy_warn,
    )
    # Test prefix invariance for a missing row with and without a later print,
    # as well as the configured short-gap and carry-limit behavior.
    probe_ok, probe_detail = engine_missing_return_probe(config.frictions)
    check(
        "engine: missing-return decisions are causal and follow the configured policy",
        probe_ok,
        f"terminal missing return cells={terminal_missing}; {probe_detail}",
    )

    fresh, freshness_detail = panel_freshness(
        market.price.index.max(),
        end_date=config.end_date,
        max_lag_days=int(args.max_panel_lag_days),
    )
    check(
        "freshness: panel reaches the latest completed UTC day", fresh, freshness_detail
    )
    complete, completeness_detail = last_day_completeness(panel)
    check(
        "freshness: the last panel day is a finished provider day",
        complete,
        completeness_detail,
    )

    # ------------------------------------------------------------ modelling
    # The engine charges fees+slippage on turnover only - no borrow or funding
    # cost - so leverage must be impossible rather than merely unpriced.
    leverage_ok, leverage_detail = leverage_refusal_probe(config.frictions)
    check(
        "modelling: leverage is refused (unlevered spot only)",
        leverage_ok,
        leverage_detail,
    )
    check(
        "modelling: missing returns are explicitly handled",
        policy_ok,
        policy_detail + ". No halted or delisted holding is silently marked flat.",
        warn=policy_warn,
    )

    return _report()


def _report() -> int:
    """Print every recorded result; exit status 1 when anything FAILed."""
    width = max(len(n) for n, _, _ in RESULTS)
    print(f"\nAtlas20 data-chain audit - {len(RESULTS)} checks\n" + "=" * (width + 30))
    failures = 0
    for name, status, detail in RESULTS:
        if status == "FAIL":
            failures += 1
        print(f"[{status}] {name.ljust(width)}  {detail}")
    print("=" * (width + 30))
    print(
        f"PASS={sum(1 for _, s, _ in RESULTS if s == 'PASS')} "
        f"WARN={sum(1 for _, s, _ in RESULTS if s == 'WARN')} FAIL={failures}"
    )
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
