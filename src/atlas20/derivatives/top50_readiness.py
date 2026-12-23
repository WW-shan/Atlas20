"""Fail-closed Top50 data-readiness primitives.

The module selects the executable CMC cohort without inventing a second data
format.  Ranking happens elsewhere through the production universe builder;
this layer only consumes that ranking, the current Bitget symbol map and the
existing raw evidence trees.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, time
from pathlib import Path
import hashlib
import json
import math
from typing import Any

import pandas as pd

from atlas20.config import load_config
from atlas20.derivatives.data_audit import (
    DEFAULT_EXECUTION_UTC,
    DataAuditReport,
    audit_derivatives_data,
    required_last_mark_time,
)
from atlas20.derivatives.funding_cadence import (
    analyze_funding_cadence,
    load_snapshot_funding_intervals,
)
from atlas20.derivatives.mapping import PRICE_RATIO_BOUNDS, check_mark_to_cmc, is_rwa_contract
from atlas20.logging_utils import atomic_write_text
from atlas20.universe.builder import build_rebalance_universe, prepare_market_data

TOP50_SIZE = 50
TOP20_SIZE = 20
VENUE_UNAVAILABLE = "VENUE_UNAVAILABLE"
DUPLICATE_CONTRACT = "DUPLICATE_CONTRACT"


@dataclass(frozen=True)
class SelectionMember:
    final_rank: int
    original_rank: int
    coin_id: str
    symbol: str
    bitget_symbol: str
    panel_symbol: str


@dataclass(frozen=True)
class SelectionSkip:
    original_rank: int
    coin_id: str
    symbol: str
    reason: str
    detail: str = ""

    def as_dict(self) -> dict[str, object]:
        return {"original_rank": self.original_rank, "coin_id": self.coin_id, "symbol": self.symbol,
                "reason": self.reason, **({"detail": self.detail} if self.detail else {})}


@dataclass(frozen=True)
class Top50Selection:
    as_of: date
    candidate_count: int
    members: tuple[SelectionMember, ...]
    skipped: tuple[SelectionSkip, ...]
    source_fingerprint: str


@dataclass(frozen=True)
class ReadyTop20:
    """The exact executable CMC Top20 committed by one READY payload."""

    as_of: date
    fingerprint: str
    source_fingerprint: str
    source_path: Path
    source_sha256: str
    members: tuple[SelectionMember, ...]
    skipped: tuple[SelectionSkip, ...]
    input_files: Mapping[str, str]


def _normalise_text(value: object) -> str:
    if value is None:
        return ""
    try:
        if bool(pd.isna(value)):
            return ""
    except (TypeError, ValueError):
        pass
    return str(value).strip()


def _json_records(frame: pd.DataFrame, sort_by: str) -> list[dict[str, Any]]:
    records = frame.sort_values(sort_by, kind="stable").to_dict("records")
    return [
        {str(key): value for key, value in record.items()}
        for record in records
    ]


def _source_fingerprint(ranked: pd.DataFrame, symbol_map: pd.DataFrame) -> str:
    payload = {
        "ranked": _json_records(ranked, "universe_rank"),
        "map": _json_records(symbol_map, "coin_id"),
    }
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def select_executable_top50(
    ranked: pd.DataFrame,
    symbol_map: pd.DataFrame,
    *,
    as_of: date,
    size: int = TOP50_SIZE,
    min_size: int | None = None,
    contracts: Mapping[str, Mapping[str, Any]] | None = None,
) -> Top50Selection:
    """Select up to ``size`` mapped members, skipping only absent venue contracts.

    A missing or non-normal Bitget contract does not consume a Top50 slot.  A
    selected contract with incomplete data is deliberately *not* handled here:
    it must block the readiness audit instead of silently promoting rank 51.
    ``min_size`` defaults to ``size`` so truncated candidate pools fail closed;
    callers that exhausted the entire liquidity-screened market may set
    ``min_size=TOP20_SIZE`` so low-volume weekends still certify a complete
    executable Top20 plus every available buffer member up to ``size``.
    """

    required_ranked = {"coin_id", "symbol", "universe_rank"}
    missing_ranked = required_ranked.difference(ranked.columns)
    if missing_ranked:
        raise ValueError(f"ranked is missing columns {sorted(missing_ranked)}")
    required_map = {"coin_id", "bitget_symbol", "contract_status"}
    missing_map = required_map.difference(symbol_map.columns)
    if missing_map:
        raise ValueError(f"symbol_map is missing columns {sorted(missing_map)}")
    if size <= 0:
        raise ValueError("size must be positive")
    min_required = size if min_size is None else int(min_size)
    if min_required <= 0 or min_required > size:
        raise ValueError("min_size must be in [1, size]")

    ranked_work = ranked.copy()
    ranked_work["coin_id"] = ranked_work["coin_id"].map(_normalise_text)
    ranked_work["symbol"] = ranked_work["symbol"].map(_normalise_text)
    if ranked_work["coin_id"].eq("").any():
        raise ValueError("ranked contains an empty coin_id")
    if ranked_work["coin_id"].duplicated().any():
        raise ValueError("ranked contains a duplicate coin_id")
    rank_values = pd.to_numeric(ranked_work["universe_rank"], errors="coerce")
    if rank_values.isna().any() or ((rank_values % 1) != 0).any():
        raise ValueError("ranked contains an invalid universe_rank")
    ranked_work["universe_rank"] = rank_values.astype(int)
    if ranked_work["universe_rank"].le(0).any() or sorted(
        ranked_work["universe_rank"].tolist()
    ) != list(range(1, len(ranked_work) + 1)):
        raise ValueError("ranked contains non-sequential universe_rank values")
    if ranked_work["universe_rank"].duplicated().any():
        raise ValueError("ranked contains a duplicate universe_rank")

    map_work = symbol_map.copy()
    map_work["coin_id"] = map_work["coin_id"].map(_normalise_text)
    if map_work["coin_id"].duplicated().any():
        raise ValueError("symbol_map contains a duplicate coin_id")
    mapping = map_work.set_index("coin_id", drop=False)

    members: list[SelectionMember] = []
    skipped: list[SelectionSkip] = []
    used_symbols: set[str] = set()
    for row in ranked_work.sort_values("universe_rank", kind="stable").to_dict(
        "records"
    ):
        original_rank = int(row["universe_rank"])
        coin_id = str(row["coin_id"])
        symbol = str(row["symbol"]).upper()
        mapped = mapping.loc[coin_id] if coin_id in mapping.index else None
        venue_symbol = (
            ""
            if mapped is None
            else _normalise_text(mapped.get("bitget_symbol")).upper()
        )
        status = (
            ""
            if mapped is None
            else _normalise_text(mapped.get("contract_status")).lower()
        )
        rwa = is_rwa_contract((contracts or {}).get(venue_symbol, {})) or (
            mapped is not None and (is_rwa_contract(mapped.to_dict()) or "RWA" in str(mapped.get("reason")))
        )
        if rwa or status != "normal" or not venue_symbol:
            skipped.append(
                SelectionSkip(
                    original_rank=original_rank,
                    coin_id=coin_id,
                    symbol=symbol,
                    reason=VENUE_UNAVAILABLE,
                    detail="RWA contract excluded" if rwa else "",
                )
            )
            continue
        if venue_symbol in used_symbols:
            skipped.append(
                SelectionSkip(
                    original_rank=original_rank,
                    coin_id=coin_id,
                    symbol=symbol,
                    reason=DUPLICATE_CONTRACT,
                )
            )
            continue
        used_symbols.add(venue_symbol)
        members.append(
            SelectionMember(
                final_rank=len(members) + 1,
                original_rank=original_rank,
                coin_id=coin_id,
                symbol=symbol,
                bitget_symbol=venue_symbol,
                panel_symbol=(
                    ""
                    if mapped is None
                    else _normalise_text(mapped.get("panel_symbol"))
                ),
            )
        )
        if len(members) == size:
            break

    if len(members) < min_required:
        raise ValueError(
            f"ranked pool has only {len(members)} executable member(s), require {min_required}"
        )

    return Top50Selection(
        as_of=as_of,
        candidate_count=len(ranked_work),
        members=tuple(members),
        skipped=tuple(skipped),
        source_fingerprint=_source_fingerprint(ranked_work, map_work),
    )


def load_ready_top20(
    path: Path,
    *,
    expected_as_of: date | None = None,
    expected_fingerprint: str | None = None,
    panel_path: Path | None = None,
    metadata_path: Path | None = None,
    symbol_map_path: Path | None = None,
    require_current_inputs: bool = False,
    include_top50: bool = False,
) -> ReadyTop20:
    """Load one authenticated READY payload for signal membership.

    The payload fingerprint commits the complete readiness evidence.  Live
    signal generation additionally requires the current CMC panel, metadata
    and Bitget symbol map to be byte-identical to the files that produced that
    payload.  A historical replay may disable the current-file comparison and
    still verify the immutable payload fingerprint and signal date.
    """

    path = Path(path)
    try:
        source = path.read_bytes()
        payload = json.loads(source)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"ready Top20 payload is unreadable: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("ready Top20 payload must be a JSON object")
    validate_ready_payload(payload)

    fingerprint = str(payload.get("fingerprint") or "")
    if not fingerprint.startswith("sha256:") or fingerprint != _payload_fingerprint(payload):
        raise ValueError("ready Top20 payload fingerprint does not match its contents")
    if expected_fingerprint is not None and fingerprint != expected_fingerprint:
        raise ValueError(
            "ready Top20 payload fingerprint does not match the pinned signal manifest"
        )

    try:
        as_of = date.fromisoformat(str(payload["as_of"]))
    except ValueError as exc:
        raise ValueError("ready Top20 payload has an invalid as_of") from exc
    if expected_as_of is not None and as_of != expected_as_of:
        raise ValueError(
            f"ready Top20 as_of {as_of} does not match signal date {expected_as_of}"
        )

    input_files = payload.get("input_files")
    if not isinstance(input_files, dict):
        raise ValueError("ready Top20 payload has no input file commitments")
    current_paths: dict[str, Path | None] = {
        "panel": panel_path,
        "metadata": metadata_path,
        "symbol_map": symbol_map_path,
    }
    if require_current_inputs:
        missing_paths = [name for name, value in current_paths.items() if value is None]
        if missing_paths:
            raise ValueError(
                "current input verification requires paths for "
                + ", ".join(missing_paths)
            )
        for name, candidate in current_paths.items():
            assert candidate is not None
            actual = _file_sha256(candidate)
            if actual != str(input_files.get(name) or ""):
                raise ValueError(
                    f"ready Top20 {name} input hash does not match the current file"
                )

    members: list[SelectionMember] = []
    for item in payload["members" if include_top50 else "top20"]:
        if not isinstance(item, dict):
            raise ValueError("ready Top20 members must be objects")
        if "original_rank" not in item or not _normalise_text(item.get("symbol")):
            raise ValueError("ready Top20 member has no original_rank or symbol")
        members.append(
            SelectionMember(
                final_rank=int(item["final_rank"]),
                original_rank=int(item["original_rank"]),
                coin_id=str(item["coin_id"]),
                symbol=str(item["symbol"]),
                bitget_symbol=str(item["bitget_symbol"]),
                panel_symbol=str(item.get("panel_symbol") or ""),
            )
        )

    skipped: list[SelectionSkip] = []
    raw_skipped = payload.get("skipped") or []
    if not isinstance(raw_skipped, list):
        raise ValueError("ready Top20 skipped members must be a list")
    for item in raw_skipped:
        if not isinstance(item, dict):
            raise ValueError("ready Top20 skipped members must be objects")
        skipped.append(
            SelectionSkip(
                original_rank=int(item["original_rank"]),
                coin_id=str(item["coin_id"]),
                symbol=str(item["symbol"]),
                reason=str(item["reason"]),
                detail=str(item.get("detail") or ""),
            )
        )

    return ReadyTop20(
        as_of=as_of,
        fingerprint=fingerprint,
        source_fingerprint=str(payload.get("source_fingerprint") or ""),
        source_path=path,
        source_sha256="sha256:" + hashlib.sha256(source).hexdigest(),
        members=tuple(members),
        skipped=tuple(skipped),
        input_files={str(key): str(value) for key, value in input_files.items()},
    )


def load_ready_top20_history(
    path: Path,
    *,
    expected_as_of: date | None = None,
    expected_fingerprint: str | None = None,
    panel_path: Path | None = None,
    metadata_path: Path | None = None,
    symbol_map_path: Path | None = None,
    require_current_inputs: bool = False,
    include_top50: bool = False,
) -> tuple[ReadyTop20, dict[date, ReadyTop20]]:
    """Load one pinned READY payload and every archived READY day it covers.

    The current payload is authenticated exactly like :func:`load_ready_top20`.
    Historical archives are immutable inputs to a point-in-time replay, so they
    are authenticated by their own payload fingerprint and date rather than by
    today's mutable panel, metadata and symbol map files.
    """

    current = load_ready_top20(
        path,
        expected_as_of=expected_as_of,
        expected_fingerprint=expected_fingerprint,
        panel_path=panel_path,
        metadata_path=metadata_path,
        symbol_map_path=symbol_map_path,
        require_current_inputs=require_current_inputs,
        include_top50=include_top50,
    )
    history_dir = (
        current.source_path.parent
        if current.source_path.parent.name == "ready"
        else current.source_path.parent / "ready"
    )
    history: dict[date, ReadyTop20] = {}
    if history_dir.is_dir():
        for archived_path in sorted(history_dir.glob("*.json")):
            try:
                archived_day = date.fromisoformat(archived_path.stem)
            except ValueError as exc:
                raise ValueError(
                    f"ready Top20 archive has an invalid date filename: {archived_path.name}"
                ) from exc
            if archived_day > current.as_of:
                continue
            if archived_path.resolve() == current.source_path.resolve():
                history[archived_day] = current
                continue
            archived = load_ready_top20(
                archived_path,
                expected_as_of=archived_day,
                include_top50=include_top50,
            )
            if archived_day == current.as_of and (
                archived.fingerprint != current.fingerprint
                or archived.source_sha256 != current.source_sha256
            ):
                raise ValueError(
                    "current READY payload differs from its archived snapshot"
                )
            history[archived_day] = archived
    history.setdefault(current.as_of, current)
    return current, dict(sorted(history.items()))


def _bind_ready_snapshot(
    snapshot: pd.DataFrame,
    ready: ReadyTop20,
    *,
    day: pd.Timestamp,
) -> pd.DataFrame:
    """Replace one day's candidate ranks with an authenticated READY Top20."""

    if not ready.members:
        raise ValueError("ready Top20 has no executable members")
    if len(ready.members) != TOP20_SIZE:
        raise ValueError("ready Top20 must contain exactly twenty members")
    if snapshot["coin_id"].duplicated().any():
        raise ValueError(f"universe has duplicate coin_id on {day.date()}")
    by_coin = snapshot.set_index("coin_id", drop=False)
    missing = [member.coin_id for member in ready.members if member.coin_id not in by_coin.index]
    if missing:
        raise ValueError(
            "ready Top20 member(s) are absent from the candidate market universe: "
            + ", ".join(missing)
        )
    selected: list[pd.Series] = []
    for member in ready.members:
        row = by_coin.loc[member.coin_id].copy()
        row["universe_rank"] = member.final_rank
        row["original_rank"] = member.original_rank
        selected.append(row)
    return pd.DataFrame(selected).reset_index(drop=True)


def bind_executable_top20(
    universe: pd.DataFrame,
    ready: ReadyTop20,
) -> pd.DataFrame:
    """Replace the signal date with the executable READY Top20.

    Historical dates remain the ordinary first twenty CMC-eligible names.  At
    the signal date, the READY ordering is authoritative and may include a
    lower-ranked coin that backfilled a missing Bitget contract.  Every row
    must already exist in the candidate universe, so this function cannot
    invent market history for a new member.
    """

    required = {"rebalance_date", "coin_id", "universe_rank"}
    missing_columns = required.difference(universe.columns)
    if missing_columns:
        raise ValueError(f"universe is missing columns {sorted(missing_columns)}")
    work = universe.copy()
    work["rebalance_date"] = (
        pd.to_datetime(work["rebalance_date"], utc=True)
        .dt.tz_convert(None)
        .dt.normalize()
    )
    work["coin_id"] = work["coin_id"].astype(str)
    work["universe_rank"] = pd.to_numeric(work["universe_rank"], errors="raise").astype(int)
    signal_date = pd.Timestamp(ready.as_of).normalize()
    dates = set(pd.DatetimeIndex(work["rebalance_date"].unique()))
    if signal_date not in dates:
        raise ValueError(f"universe has no signal-date snapshot on {ready.as_of}")
    if any(day > signal_date for day in dates):
        raise ValueError("universe contains dates after the ready Top20 signal date")

    rows: list[pd.DataFrame] = []
    for day in sorted(day for day in dates if day < signal_date):
        snapshot = work.loc[work["rebalance_date"] == day].sort_values(
            "universe_rank", kind="stable"
        ).head(TOP20_SIZE).copy()
        if snapshot["coin_id"].duplicated().any():
            raise ValueError(f"universe has duplicate coin_id on {day.date()}")
        snapshot["universe_rank"] = range(1, len(snapshot) + 1)
        rows.append(snapshot)

    current = _bind_ready_snapshot(
        work.loc[work["rebalance_date"] == signal_date].copy(),
        ready,
        day=signal_date,
    )
    rows.append(current)
    if not rows:
        raise ValueError("universe has no snapshots to bind")
    return (
        pd.concat(rows, ignore_index=True)
        .sort_values(["rebalance_date", "universe_rank"], kind="stable")
        .reset_index(drop=True)
    )


def bind_executable_top20_history(
    universe: pd.DataFrame,
    ready_by_date: Mapping[date, ReadyTop20],
    *,
    short_universe: str = "top20",
    ready_members: Mapping[date, tuple[SelectionMember, ...]] | None = None,
) -> pd.DataFrame:
    """Bind every READY-covered day to the membership published that day.

    Dates before the earliest archived READY snapshot retain the ordinary
    point-in-time CMC Top20.  From that day through the universe end, a missing
    READY archive is a hard error: falling back to a later or ordinary universe
    would silently restate an already observed signal.
    """

    if short_universe not in {"top20", "top50", "21-50"}:
        raise ValueError(f"unsupported short_universe: {short_universe}")
    if short_universe != "top20":
        if not ready_members or any(
            not (TOP20_SIZE <= len(ready_members.get(day, ())) <= TOP50_SIZE)
            for day in ready_by_date
        ):
            raise ValueError("a wider short pool requires authenticated READY members")
        work = universe.copy()
        work["rebalance_date"] = (
            pd.to_datetime(work["rebalance_date"], utc=True)
            .dt.tz_convert(None)
            .dt.normalize()
        )
        earliest = min(ready_by_date)
        rows: list[pd.DataFrame] = []
        for raw_day in sorted(pd.DatetimeIndex(work["rebalance_date"].unique())):
            day = pd.Timestamp(raw_day)
            snapshot = work.loc[work["rebalance_date"] == day].copy()
            if day.date() < earliest:
                snapshot = snapshot.sort_values("universe_rank", kind="stable").head(TOP50_SIZE)
                # Before READY coverage, universe_rank is the unmodified
                # point-in-time CMC rank. There is no executable backfill.
                snapshot["original_rank"] = snapshot["universe_rank"].to_numpy()
                snapshot["universe_rank"] = range(1, len(snapshot) + 1)
            else:
                members = ready_members.get(day.date())
                if members is None:
                    raise ValueError(f"missing READY snapshot for {day.date()} while binding short pool")
                by_coin = snapshot.set_index("coin_id", drop=False)
                selected = []
                for member in members:
                    row = (
                        by_coin.loc[member.coin_id].copy()
                        if member.coin_id in by_coin.index
                        else pd.Series({"rebalance_date": day, "coin_id": member.coin_id}, dtype=object)
                    )
                    row["universe_rank"] = member.final_rank
                    # The executable pool is compacted after unavailable
                    # contracts are skipped. Preserve original CMC rank for
                    # the 21-50 mechanism control rather than conflating the
                    # two coordinate systems.
                    row["original_rank"] = (
                        member.original_rank
                        if day.date() >= earliest
                        else row["universe_rank"]
                    )
                    selected.append(row)
                snapshot = pd.DataFrame(selected).reset_index(drop=True)
            rows.append(snapshot)
        bound = pd.concat(rows, ignore_index=True).sort_values(
            ["rebalance_date", "universe_rank"], kind="stable"
        ).reset_index(drop=True)
        # READY is the historical executable-membership authority. The mutable
        # processed panel may later change provider-vote/liquidity screening;
        # it must not evict a member that was actually eligible on that day.
        # Only identity fields are rebound here. Prices and all return inputs
        # continue to come from the point-in-time market frame.
        original = universe.copy()
        original["rebalance_date"] = (
            pd.to_datetime(original["rebalance_date"], utc=True)
            .dt.tz_convert(None).dt.normalize()
        )
        metadata_columns = [column for column in original.columns if column not in {
            "rebalance_date", "coin_id", "universe_rank", "original_rank"
        }]
        identities = original.loc[:, ["rebalance_date", "coin_id", *metadata_columns]].drop_duplicates(
            ["rebalance_date", "coin_id"], keep="last"
        )
        bound = bound.drop(columns=[column for column in metadata_columns if column in bound.columns])
        merged = bound.merge(
            identities,
            on=["rebalance_date", "coin_id"],
            how="left",
            validate="one_to_one",
        )
        # READY certifies the original CMC rank even if the mutable screened
        # universe later omits that member. The rank selector must consume
        # this certificate, not mistake an unavailable screened-universe row
        # for an unknown historical rank.
        merged["original_rank"] = bound["original_rank"].to_numpy()
        return merged

    required = {"rebalance_date", "coin_id", "universe_rank"}
    missing_columns = required.difference(universe.columns)
    if missing_columns:
        raise ValueError(f"universe is missing columns {sorted(missing_columns)}")
    if not ready_by_date:
        raise ValueError("ready Top20 history is empty")

    work = universe.copy()
    work["rebalance_date"] = (
        pd.to_datetime(work["rebalance_date"], utc=True)
        .dt.tz_convert(None)
        .dt.normalize()
    )
    work["coin_id"] = work["coin_id"].astype(str)
    work["universe_rank"] = pd.to_numeric(work["universe_rank"], errors="raise").astype(int)
    dates = sorted(pd.DatetimeIndex(work["rebalance_date"].unique()))
    if not dates:
        raise ValueError("universe has no snapshots to bind")
    universe_days = {day.date() for day in dates}
    for ready_day, ready in ready_by_date.items():
        if ready.as_of != ready_day:
            raise ValueError(
                f"ready Top20 history key {ready_day} does not match payload as_of {ready.as_of}"
            )
        if ready_day not in universe_days:
            raise ValueError(
                f"READY snapshot {ready_day} has no candidate universe snapshot"
            )

    earliest_ready = min(ready_by_date)
    top20_rows: list[pd.DataFrame] = []
    for day in dates:
        snapshot = work.loc[work["rebalance_date"] == day].sort_values(
            "universe_rank", kind="stable"
        ).copy()
        if day.date() < earliest_ready:
            snapshot = snapshot.head(TOP20_SIZE).copy()
            if snapshot["coin_id"].duplicated().any():
                raise ValueError(f"universe has duplicate coin_id on {day.date()}")
            snapshot["universe_rank"] = range(1, len(snapshot) + 1)
        else:
            day_ready = ready_by_date.get(day.date())
            if day_ready is None:
                raise ValueError(
                    f"missing READY snapshot for {day.date()} while binding executable universe"
                )
            snapshot = _bind_ready_snapshot(snapshot, day_ready, day=day)
        top20_rows.append(snapshot)
    return (
        pd.concat(top20_rows, ignore_index=True)
        .sort_values(["rebalance_date", "universe_rank"], kind="stable")
        .reset_index(drop=True)
    )


@dataclass(frozen=True)
class CoverageEvidence:
    first: str | None
    last: str | None
    rows: int
    missing_intervals: int
    failures: tuple[str, ...]
    warnings: tuple[str, ...] = ()


def _utc_stamp(value: object) -> pd.Timestamp:
    stamp = pd.Timestamp(value)
    if stamp.tzinfo is None:
        return stamp.tz_localize("UTC")
    return stamp.tz_convert("UTC")


def _read_ohlc(
    path: Path,
    *,
    label: str,
    now: pd.Timestamp | None,
) -> tuple[pd.DatetimeIndex, pd.DataFrame, list[str], int]:
    if not path.is_file():
        return (
            pd.DatetimeIndex([]),
            pd.DataFrame(),
            [f"missing {label} file {path}"],
            0,
        )
    try:
        frame = pd.read_csv(path)
    except (OSError, ValueError, pd.errors.ParserError, pd.errors.EmptyDataError) as exc:
        return (
            pd.DatetimeIndex([]),
            pd.DataFrame(),
            [f"unreadable {label} file: {exc}"],
            0,
        )
    required = {
        "open_time",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "quote_volume",
    }
    missing = required.difference(frame.columns)
    if missing:
        return (
            pd.DatetimeIndex([]),
            pd.DataFrame(),
            [f"missing {label} OHLCV columns {sorted(missing)}"],
            len(frame),
        )

    failures: list[str] = []
    raw_times = pd.to_datetime(frame["open_time"], utc=True, format="mixed", errors="coerce")
    numeric = frame.loc[:, ["open", "high", "low", "close", "volume", "quote_volume"]].apply(
        pd.to_numeric, errors="coerce"
    )
    finite_numeric = numeric.apply(lambda column: column.map(math.isfinite))
    invalid_row = raw_times.isna() | ~finite_numeric.all(axis=1)
    if invalid_row.any():
        failures.append(f"{int(invalid_row.sum())} invalid {label} row(s)")
    invalid_volume_rows = (
        ~finite_numeric.loc[:, ["volume", "quote_volume"]].all(axis=1)
        | (numeric.loc[:, ["volume", "quote_volume"]] < 0.0).any(axis=1)
    )
    if invalid_volume_rows.any():
        failures.append(
            f"{int(invalid_volume_rows.sum())} invalid {label} volume row(s)"
        )
    valid = ~invalid_row
    times = pd.DatetimeIndex(raw_times.loc[valid])
    clean = numeric.loc[valid].copy()
    clean.index = times
    clean = clean.sort_index()
    sorted_times = pd.DatetimeIndex(times).sort_values()
    if not pd.DatetimeIndex(raw_times.dropna()).is_monotonic_increasing:
        failures.append(f"{label} open_time is not monotonic")
    if sorted_times.duplicated().any():
        failures.append(
            f"{int(sorted_times.duplicated().sum())} duplicate {label} timestamp(s)"
        )
    non_hourly = sorted_times[sorted_times != sorted_times.floor("h")]
    if len(non_hourly):
        failures.append(
            f"{len(non_hourly)} non-hourly {label} open_time row(s), "
            f"first {non_hourly[0]}"
        )
    if not clean.empty:
        ohlc = clean.loc[:, ["open", "high", "low", "close"]]
        if (ohlc <= 0.0).any().any():
            failures.append(f"non-positive {label} price")
        invalid_ohlc = (
            clean["high"]
            < clean.loc[:, ["open", "close", "low"]].max(axis=1)
        ) | (
            clean["low"]
            > clean.loc[:, ["open", "close", "high"]].min(axis=1)
        )
        if invalid_ohlc.any():
            failures.append(f"invalid {label} OHLC relationship")
    if now is not None:
        moment = _utc_stamp(now)
        future = sorted_times[sorted_times > moment]
        if len(future):
            failures.append(
                f"{len(future)} future {label} timestamp(s), first {future[0]}"
            )
    return sorted_times, clean.sort_index(), failures, len(frame)


def _missing_failures(label: str, missing: pd.DatetimeIndex) -> list[str]:
    return [f"missing {label} {stamp.isoformat()}" for stamp in missing[:20]]


def check_panel_history(
    panel: pd.DataFrame,
    *,
    coin_id: str,
    latest_day: date,
) -> CoverageEvidence:
    """Check one coin's CMC rows from its first real print to the CMC close."""

    required = {"date", "coin_id", "price", "volume_usd", "market_cap"}
    missing_columns = required.difference(panel.columns)
    if missing_columns:
        return CoverageEvidence(
            None,
            None,
            0,
            0,
            (f"panel missing columns {sorted(missing_columns)}",),
        )
    selected = panel.loc[panel["coin_id"].astype(str).eq(str(coin_id))].copy()
    if selected.empty:
        return CoverageEvidence(None, None, 0, 0, ("missing CMC history",))

    failures: list[str] = []
    warnings: list[str] = []
    selected["date"] = (
        pd.to_datetime(selected["date"], utc=True, format="mixed", errors="coerce").dt.normalize()
    )
    if selected["date"].isna().any():
        failures.append(f"{int(selected['date'].isna().sum())} invalid CMC date row(s)")
    if selected["date"].duplicated().any():
        failures.append(
            f"{int(selected['date'].duplicated().sum())} duplicate CMC date row(s)"
        )
    for column in ("price", "volume_usd", "market_cap"):
        selected[column] = pd.to_numeric(selected[column], errors="coerce")
    price = selected["price"]
    volume = selected["volume_usd"]
    latest_day_ts = _utc_stamp(latest_day)
    latest_mask = selected["date"].eq(latest_day_ts)
    if (~price.map(math.isfinite) | (price <= 0.0)).any():
        failures.append("non-positive/non-finite CMC price")
    invalid_volume = ~volume.map(math.isfinite) | (volume < 0.0)
    if invalid_volume.any():
        failures.append("negative/non-finite CMC volume")
    latest_volumes = selected.loc[latest_mask, "volume_usd"]
    if not latest_volumes.empty and (
        ~latest_volumes.map(math.isfinite) | (latest_volumes <= 0.0)
    ).any():
        failures.append("non-positive latest CMC volume")
    historical_zero_volume = selected.loc[~latest_mask, "volume_usd"].map(
        lambda value: math.isfinite(value) and value == 0.0
    )
    if historical_zero_volume.any():
        warnings.append(
            f"{int(historical_zero_volume.sum())} historical CMC volume row(s) "
            "are zero; they are not treated as usable trading volume"
        )
    latest_caps = selected.loc[latest_mask, "market_cap"]
    if not latest_caps.empty and (
        ~latest_caps.map(math.isfinite) | (latest_caps <= 0.0)
    ).any():
        failures.append("non-positive/non-finite latest CMC market cap")
    historical_caps = selected.loc[~latest_mask, "market_cap"]
    historical_bad_caps = ~historical_caps.map(math.isfinite) | (
        historical_caps <= 0.0
    )
    if historical_bad_caps.any():
        warnings.append(
            f"{int(historical_bad_caps.sum())} historical CMC market-cap row(s) "
            "are unrankable; they are not silently carried into a rank"
        )

    dates = pd.DatetimeIndex(selected["date"].dropna().sort_values().unique())
    if dates.empty:
        return CoverageEvidence(
            None,
            None,
            len(selected),
            0,
            tuple(failures + ["no valid CMC dates"]),
            tuple(warnings),
        )
    latest = pd.Timestamp(latest_day)
    if _utc_stamp(dates.max()) > _utc_stamp(latest):
        failures.append(f"CMC series contains a future date after {latest_day}")
    expected = pd.date_range(dates.min(), _utc_stamp(latest), freq="D")
    missing = expected.difference(dates)
    failures.extend(_missing_failures("CMC day", missing))
    if dates.max().date() != latest_day:
        failures.append(f"CMC series ends {dates.max().date()}, require {latest_day}")
    return CoverageEvidence(
        first=dates.min().isoformat(),
        last=dates.max().isoformat(),
        rows=len(selected),
        missing_intervals=len(missing),
        failures=tuple(failures),
        warnings=tuple(warnings),
    )


def check_mark_coverage(
    path: Path,
    *,
    start: pd.Timestamp,
    required_end: pd.Timestamp,
    now: pd.Timestamp | None = None,
) -> CoverageEvidence:
    """Require every hourly mark bar from the contract start to a known end."""

    times, _clean, failures, rows = _read_ohlc(path, label="mark", now=now)
    start_utc = _utc_stamp(start)
    end_utc = _utc_stamp(required_end)
    if end_utc <= start_utc:
        failures.append(
            f"required completed mark start {start_utc.isoformat()} is not before "
            f"required end {end_utc.isoformat()}"
        )
        if times.empty:
            return CoverageEvidence(None, None, rows, 0, tuple(failures))
        unique_times = times.drop_duplicates()
        return CoverageEvidence(
            unique_times.min().isoformat(),
            unique_times.max().isoformat(),
            rows,
            0,
            tuple(failures),
        )
    if times.empty:
        return CoverageEvidence(
            None,
            None,
            rows,
            0,
            tuple(failures + ["empty mark file"]),
        )
    unique_times = times.drop_duplicates()
    if unique_times.min() > start_utc:
        failures.append(f"mark starts {unique_times.min()}, require {start_utc}")
    expected = pd.date_range(start_utc, end_utc, freq="h", inclusive="left")
    missing = expected.difference(unique_times)
    failures.extend(_missing_failures("hour", missing))
    if unique_times.max() < end_utc - pd.Timedelta(hours=1):
        failures.append(
            f"mark ends {unique_times.max()}, require {end_utc - pd.Timedelta(hours=1)}"
        )
    return CoverageEvidence(
        first=unique_times.min().isoformat(),
        last=unique_times.max().isoformat(),
        rows=rows,
        missing_intervals=len(missing),
        failures=tuple(failures),
    )


def check_market_execution_coverage(
    path: Path,
    *,
    required_first_day: date,
    end_day: date,
    execution_utc: time = time(1, 5),
    max_lag_minutes: float = 60.0,
    required_first_at: pd.Timestamp | None = None,
    now: pd.Timestamp | None = None,
) -> CoverageEvidence:
    """Require a usable floor market bar for each T+1 execution day."""

    if max_lag_minutes < 0.0:
        raise ValueError("max_lag_minutes must be non-negative")
    times, _clean, failures, rows = _read_ohlc(path, label="market", now=now)
    if times.empty:
        return CoverageEvidence(
            None,
            None,
            rows,
            0,
            tuple(failures + ["empty market file"]),
        )
    unique_times = times.drop_duplicates()
    if required_first_day > end_day:
        failures.append(
            "market execution start "
            f"{required_first_day.isoformat()} is after checked-through "
            f"{end_day.isoformat()}"
        )
        return CoverageEvidence(
            unique_times.min().isoformat(),
            unique_times.max().isoformat(),
            rows,
            0,
            tuple(failures),
        )
    if unique_times.min().date() > required_first_day:
        failures.append(
            "market starts "
            f"{unique_times.min().date()}, require {required_first_day} or the "
            "contract listing day"
        )
    missing_days: list[date] = []
    max_lag = pd.Timedelta(minutes=float(max_lag_minutes))
    for day in pd.date_range(required_first_day, end_day, freq="D", tz="UTC"):
        target = day + pd.Timedelta(
            hours=execution_utc.hour,
            minutes=execution_utc.minute,
        )
        if required_first_at is not None and target < _utc_stamp(required_first_at):
            continue
        earlier = unique_times[unique_times <= target]
        if earlier.empty or target - earlier[-1] > max_lag:
            missing_days.append(day.date())
    failures.extend(
        f"missing market execution coverage {day.isoformat()}" for day in missing_days
    )
    return CoverageEvidence(
        first=unique_times.min().isoformat(),
        last=unique_times.max().isoformat(),
        rows=rows,
        missing_intervals=len(missing_days),
        failures=tuple(failures),
    )


def check_market_continuity(
    path: Path,
    *,
    required_last: pd.Timestamp,
    now: pd.Timestamp | None = None,
) -> CoverageEvidence:
    """Require every hourly market bar between the first and last observation.

    Bitget returns a zero-volume candle for a quiet perpetual hour; an interior
    hole is therefore a cache/page-boundary defect, not a legitimate sparse
    trade observation.  First-to-last range remains data-derived so a genuinely
    new contract is not charged for hours before its first bar.
    """

    times, _clean, failures, rows = _read_ohlc(path, label="market", now=now)
    if times.empty:
        return CoverageEvidence(
            None,
            None,
            rows,
            0,
            tuple(failures + ["empty market file"]),
        )
    unique_times = times.drop_duplicates().sort_values()
    expected = pd.date_range(unique_times.min(), unique_times.max(), freq="h")
    missing = expected.difference(unique_times)
    failures.extend(_missing_failures("market hour", missing))
    required = _utc_stamp(required_last)
    if unique_times.max() < required:
        failures.append(
            f"market ends {unique_times.max()}, require {required}"
        )
    return CoverageEvidence(
        first=unique_times.min().isoformat(),
        last=unique_times.max().isoformat(),
        rows=rows,
        missing_intervals=len(missing),
        failures=tuple(failures),
    )


def _merge_coverage(
    primary: CoverageEvidence,
    continuity: CoverageEvidence,
) -> CoverageEvidence:
    """Combine range/execution evidence with interior-hour continuity."""

    return CoverageEvidence(
        first=primary.first or continuity.first,
        last=primary.last or continuity.last,
        rows=primary.rows,
        missing_intervals=primary.missing_intervals + continuity.missing_intervals,
        failures=tuple(dict.fromkeys((*primary.failures, *continuity.failures))),
        warnings=tuple(dict.fromkeys((*primary.warnings, *continuity.warnings))),
    )


def check_market_alignment(
    market_path: Path,
    mark_paths: tuple[Path, ...],
) -> CoverageEvidence:
    """Every market bar inside mark coverage must share the mark timestamp."""

    if not Path(market_path).is_file():
        return CoverageEvidence(
            None,
            None,
            0,
            0,
            (f"missing market file {market_path}",),
        )
    try:
        market = pd.read_csv(market_path, usecols=["open_time"])
    except (OSError, ValueError, pd.errors.ParserError, pd.errors.EmptyDataError) as exc:
        return CoverageEvidence(None, None, 0, 0, (f"unreadable market file: {exc}",))
    market_times = pd.to_datetime(market["open_time"], utc=True, format="mixed", errors="coerce")
    if market_times.isna().any():
        return CoverageEvidence(
            None,
            None,
            len(market),
            0,
            ("invalid market open_time during alignment",),
        )
    market_index = pd.DatetimeIndex(market_times)
    failures: list[str] = []
    if market_index.duplicated().any():
        failures.append(
            f"{int(market_index.duplicated().sum())} duplicate market timestamp(s)"
        )
    mark_times: set[pd.Timestamp] = set()
    for path in mark_paths:
        if not Path(path).is_file():
            failures.append(f"missing mark file for alignment: {path}")
            continue
        try:
            marks = pd.read_csv(path, usecols=["open_time"])
        except (OSError, ValueError, pd.errors.ParserError, pd.errors.EmptyDataError) as exc:
            failures.append(f"unreadable mark file for alignment: {exc}")
            continue
        parsed = pd.to_datetime(marks["open_time"], utc=True, format="mixed", errors="coerce").dropna()
        mark_times.update(pd.Timestamp(value) for value in parsed)
    if not mark_times:
        return CoverageEvidence(
            None,
            None,
            len(market_index),
            0,
            tuple(failures + ["no mark timestamps for market alignment"]),
        )
    low, high = min(mark_times), max(mark_times)
    inside = [
        pd.Timestamp(value)
        for value in market_index
        if low <= pd.Timestamp(value) <= high
    ]
    extra = sorted({value for value in inside if value not in mark_times})
    failures.extend(
        f"market timestamp has no mark bar: {stamp.isoformat()}" for stamp in extra[:20]
    )
    return CoverageEvidence(
        first=market_index.min().isoformat() if len(market_index) else None,
        last=market_index.max().isoformat() if len(market_index) else None,
        rows=len(market_index),
        missing_intervals=len(extra),
        failures=tuple(failures),
    )


def check_market_file_range(
    path: Path,
    *,
    required_first_day: date,
    required_last_day: date,
    now: pd.Timestamp | None = None,
) -> CoverageEvidence:
    """Check a market file's readable range without requiring every hour.

    Warmup market candles are observed trades, so illiquid or quiet hours are
    legitimately absent.  What matters is that the cached file is valid and
    spans the contract's warmup lifetime.
    """

    times, _clean, failures, rows = _read_ohlc(path, label="market", now=now)
    warnings: list[str] = []
    if times.empty:
        return CoverageEvidence(
            None,
            None,
            rows,
            0,
            tuple(failures + ["empty market file"]),
        )
    unique_times = times.drop_duplicates()
    first_day = unique_times.min().date()
    last_day = unique_times.max().date()
    if required_first_day > required_last_day:
        failures.append(
            f"warmup market start {required_first_day} is after required end "
            f"{required_last_day}"
        )
    if first_day > required_last_day:
        failures.append(
            f"market starts {first_day}, after required end {required_last_day}"
        )
    elif first_day > required_first_day + pd.Timedelta(days=1).to_pytimedelta():
        warnings.append(
            f"market starts later than the contract data at {first_day}; "
            f"expected first trade day {required_first_day}"
        )
    if last_day < required_last_day:
        failures.append(f"market ends {last_day}, require {required_last_day}")
    return CoverageEvidence(
        first=unique_times.min().isoformat(),
        last=unique_times.max().isoformat(),
        rows=rows,
        missing_intervals=int(last_day < required_last_day),
        failures=tuple(failures),
        warnings=tuple(warnings),
    )


def _file_sha256(path: Path) -> str | None:
    path = Path(path)
    if not path.is_file():
        return None
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _first_ohlc_timestamp(path: Path) -> pd.Timestamp | None:
    path = Path(path)
    if not path.is_file():
        return None
    try:
        frame = pd.read_csv(path, usecols=["open_time"])
    except (OSError, ValueError, pd.errors.ParserError, pd.errors.EmptyDataError):
        return None
    times = pd.to_datetime(frame["open_time"], utc=True, format="mixed", errors="coerce").dropna()
    if times.empty:
        return None
    return pd.Timestamp(times.min())


def _first_funding_timestamp(path: Path) -> pd.Timestamp | None:
    """Return the earliest valid settlement in a funding archive.

    Funding history is useful as an independent lower bound for a contract's
    observed life when Bitget omits ``openTime``.  In particular, a newly
    mapped contract can have a short live-candle cache while its funding
    archive proves that the contract was already active before the warmup
    cutoff.  The funding check still validates the archive's cadence later;
    this helper only supplies the earliest observed activity for the warmup
    completeness decision.
    """

    path = Path(path)
    if not path.is_file():
        return None
    try:
        frame = pd.read_csv(path, usecols=["funding_time"])
    except (OSError, ValueError, pd.errors.ParserError, pd.errors.EmptyDataError):
        return None
    times = pd.to_datetime(
        frame["funding_time"], utc=True, format="mixed", errors="coerce"
    ).dropna()
    if times.empty:
        return None
    return pd.Timestamp(times.min())


def check_funding_coverage(
    path: Path,
    *,
    required_start: pd.Timestamp,
    required_end: pd.Timestamp,
    interval_hours: float,
    now: pd.Timestamp | None = None,
    allowed_intervals_hours: Iterable[float] | None = None,
) -> CoverageEvidence:
    """Check exact Bitget settlements against the contract's declared cadence."""

    if not Path(path).is_file():
        return CoverageEvidence(None, None, 0, 0, (f"missing funding file {path}",))
    try:
        frame = pd.read_csv(path)
    except (OSError, ValueError, pd.errors.ParserError, pd.errors.EmptyDataError) as exc:
        return CoverageEvidence(None, None, 0, 0, (f"unreadable funding file: {exc}",))
    required = {"funding_time", "funding_rate"}
    missing = required.difference(frame.columns)
    if missing:
        return CoverageEvidence(
            None,
            None,
            len(frame),
            0,
            (f"missing funding columns {sorted(missing)}",),
        )
    failures: list[str] = []
    raw_times = pd.to_datetime(frame["funding_time"], utc=True, format="mixed", errors="coerce")
    rates = pd.to_numeric(frame["funding_rate"], errors="coerce")
    invalid = raw_times.isna() | rates.isna() | ~rates.map(math.isfinite)
    if invalid.any():
        failures.append(f"{int(invalid.sum())} invalid funding row(s)")
    if not pd.DatetimeIndex(raw_times.dropna()).is_monotonic_increasing:
        failures.append("funding_time is not monotonic")
    times = pd.DatetimeIndex(raw_times.loc[~invalid]).sort_values()
    valid_rates = rates.loc[~invalid]
    if valid_rates.empty or times.empty:
        return CoverageEvidence(
            None,
            None,
            len(frame),
            0,
            tuple(failures + ["empty funding file"]),
        )
    if times.duplicated().any():
        failures.append(
            f"{int(times.duplicated().sum())} duplicate funding timestamp(s)"
        )
    if (valid_rates.abs() > 0.10).any():
        failures.append("funding rate exceeds 10% per settlement")
    required_start_ts = _utc_stamp(required_start)
    required_end_ts = _utc_stamp(required_end)
    if required_end_ts < required_start_ts:
        failures.append(
            f"funding required end {required_end_ts.isoformat()} is before "
            f"required start {required_start_ts.isoformat()}"
        )
        return CoverageEvidence(
            times.min().isoformat(),
            times.max().isoformat(),
            len(frame),
            0,
            tuple(failures),
        )
    if now is not None and times.max() > _utc_stamp(now):
        failures.append(f"future funding timestamp {times.max()}")
    missing_settlements = pd.DatetimeIndex([])
    if not math.isfinite(float(interval_hours)) or interval_hours <= 0.0:
        failures.append(f"invalid declared funding interval {interval_hours!r}")
        irregular = pd.Series(dtype="timedelta64[ns]")
    else:
        observed_start = max(required_start_ts, pd.Timestamp(times.min()))
        prior = times[times <= observed_start]
        phase_anchor = prior[-1] if len(prior) else times.min()
        window_times = times[times >= phase_anchor]
        allowed_set = {float(interval_hours)}
        if allowed_intervals_hours is not None:
            for item in allowed_intervals_hours:
                val = float(item)
                if math.isfinite(val) and val > 0.0:
                    allowed_set.add(val)
        if len(allowed_set) <= 1:
            interval = pd.Timedelta(hours=float(interval_hours))
            # Bitget keeps a rolling funding window, so the OOS floor eventually
            # slides out of what the provider can still return.  Requiring history
            # back to required_start would then reject every asset first collected
            # after that point for a reason unrelated to data quality.  Anchor the
            # schedule on the first settlement actually observed instead, and keep
            # enforcing completeness and cadence from there to required_end.
            gaps = times.to_series().diff().dropna()
            gaps_in_window = gaps[gaps.index >= observed_start]
            irregular = gaps_in_window[gaps_in_window != interval]
            failures.extend(
                f"irregular funding interval {gap}" for gap in irregular.iloc[:20]
            )
            expected = pd.date_range(phase_anchor, required_end_ts, freq=interval)
            expected_in_window = expected[expected >= observed_start]
            missing_settlements = expected_in_window.difference(times)
            failures.extend(
                f"missing funding settlement {stamp.isoformat()}"
                for stamp in missing_settlements[:20]
            )
        else:
            analysis = analyze_funding_cadence(
                window_times,
                declared_interval_hours=float(interval_hours),
                allowed_intervals_hours=allowed_set,
                now=_utc_stamp(now) if now is not None else None,
                required_end=required_end_ts,
            )
            irregular_gaps = [*analysis.off_cadence_gaps, *analysis.isolated_regime_gaps]
            failures.extend(
                f"irregular funding interval {gap:g}h" for gap in irregular_gaps[:20]
            )
            if not analysis.tail_matches_declared and len(window_times) >= 2:
                failures.append(
                    "funding tail cadence does not match declared "
                    f"{float(interval_hours):g}h interval"
                )
            missing_settlements = pd.DatetimeIndex(
                [stamp for stamp in analysis.missing_settlements if stamp >= observed_start]
            )
            failures.extend(
                f"missing funding settlement {stamp.isoformat()}"
                for stamp in missing_settlements[:20]
            )
    return CoverageEvidence(
        first=times.min().isoformat(),
        last=times.max().isoformat(),
        rows=len(frame),
        missing_intervals=len(missing_settlements),
        failures=tuple(failures),
    )


def write_scoped_audit_inputs(
    *,
    output_dir: Path,
    selection: Top50Selection,
    panel_path: Path,
    symbol_map_path: Path,
) -> tuple[Path, Path]:
    """Write the exact panel and map slices consumed by the existing audit."""

    wanted = {member.coin_id for member in selection.members}
    panel = pd.read_csv(panel_path)
    mapping = pd.read_csv(symbol_map_path)
    for label, frame in (("panel", panel), ("symbol map", mapping)):
        if "coin_id" not in frame.columns:
            raise ValueError(f"{label} has no coin_id column")
        observed = set(frame["coin_id"].astype(str))
        missing = wanted.difference(observed)
        if missing:
            raise ValueError(
                f"scoped {label} does not cover selected member(s): "
                + ", ".join(sorted(missing))
            )
    scoped_panel = panel.loc[panel["coin_id"].astype(str).isin(wanted)].copy()
    scoped_map = mapping.loc[mapping["coin_id"].astype(str).isin(wanted)].copy()
    if scoped_map["coin_id"].astype(str).duplicated().any():
        raise ValueError("scoped symbol map contains a duplicate coin_id")
    selected_contracts = {member.coin_id: member.bitget_symbol for member in selection.members}
    for row in scoped_map.to_dict("records"):
        asset = str(row["coin_id"])
        if (
            _normalise_text(row.get("bitget_symbol")).upper() != selected_contracts[asset]
            or _normalise_text(row.get("contract_status")).lower() != "normal"
        ):
            raise ValueError(f"selected contract for {asset} changed before the scoped audit")
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    panel_out = output_dir / "panel_top50.csv"
    map_out = output_dir / "symbol_map_top50.csv"
    scoped_panel.to_csv(panel_out, index=False)
    scoped_map.to_csv(map_out, index=False)
    return panel_out, map_out


def audit_selected_top50(
    *,
    raw_dir: Path,
    scoped_panel: Path,
    scoped_symbol_map: Path,
    selection: Top50Selection,
    now: pd.Timestamp,
) -> DataAuditReport:
    """Run the existing derivatives audit over only the selected members."""

    assets = {member.coin_id for member in selection.members}
    moment = _utc_stamp(now)
    scheduled = moment.normalize() + pd.Timedelta(
        hours=DEFAULT_EXECUTION_UTC.hour, minutes=DEFAULT_EXECUTION_UTC.minute
    )
    return audit_derivatives_data(
        raw_dir,
        scoped_panel,
        scoped_symbol_map,
        now=moment.to_pydatetime(),
        required_through=max(moment, scheduled).to_pydatetime(),
        expected_panel_day=selection.as_of,
        min_panel_assets=len(selection.members),
        required_leverage_assets=assets,
        required_funding_assets=assets,
        required_leverage=4.0,
        require_all_funding_fresh=True,
    )


def audit_failures_by_member(
    report: DataAuditReport,
    selection: Top50Selection,
) -> dict[str, list[str]]:
    """Attribute audit failures to selected members or to the global inputs."""

    failures: dict[str, list[str]] = {
        member.coin_id: [] for member in selection.members
    }
    failures["global"] = []
    selected = set(failures).difference({"global"})
    for check in report.checks:
        if bool(check.get("passed")):
            continue
        name = str(check.get("name") or "")
        detail = str(check.get("detail") or "")
        rendered = f"{name}: {detail}"
        if rendered in report.warnings:
            continue
        parts = name.split(".", 2)
        asset = parts[1] if len(parts) == 3 and parts[0] in {
            "contracts",
            "funding",
            "marks",
        } else ""
        if asset in selected:
            failures[asset].append(rendered)
        else:
            failures["global"].append(rendered)
    if not report.passed and not report.checks:
        failures["global"].append("audit failed without detailed checks")
    return failures


def _coverage_payload(coverage: CoverageEvidence) -> dict[str, object]:
    return {
        "first": coverage.first,
        "last": coverage.last,
        "rows": coverage.rows,
        "missing_intervals": coverage.missing_intervals,
        "failures": list(coverage.failures),
        "warnings": list(coverage.warnings),
    }


def _contract_open_timestamp(
    map_row: pd.Series | dict[str, object],
) -> pd.Timestamp | None:
    raw = map_row.get("open_time")
    try:
        stamp = pd.Timestamp(raw)
    except (TypeError, ValueError):
        return None
    if pd.isna(stamp):
        return None
    return _utc_stamp(stamp)


def _hour_grid_start(value: pd.Timestamp) -> pd.Timestamp:
    stamp = _utc_stamp(value)
    if stamp.minute == 0 and stamp.second == 0 and stamp.microsecond == 0:
        return stamp
    return stamp.ceil("h")


def collect_member_evidence(
    *,
    member: SelectionMember,
    map_row: pd.Series | dict[str, object],
    panel: pd.DataFrame,
    warmup_mark_path: Path,
    warmup_market_path: Path,
    live_mark_path: Path,
    live_market_path: Path,
    funding_path: Path,
    warmup_start: pd.Timestamp,
    warmup_end: pd.Timestamp,
    oos_start: pd.Timestamp,
    latest_signal_day: date,
    now: pd.Timestamp,
    allowed_funding_intervals: Iterable[float] | None = None,
    price_ratio_bounds: tuple[float, float] = PRICE_RATIO_BOUNDS,
) -> dict[str, object]:
    """Collect JSON-safe evidence for one mapped Top50 member."""

    failures: list[str] = []
    ratio = None
    try:
        ratio = check_mark_to_cmc(panel, member.coin_id, member.bitget_symbol, live_mark_path,
                                  latest_signal_day, price_ratio_bounds)
    except ValueError as exc:
        failures.append(f"price_ratio: {exc}")
    declared_open = _contract_open_timestamp(map_row)
    first_warmup = _first_ohlc_timestamp(warmup_mark_path)
    first_live = _first_ohlc_timestamp(live_mark_path)
    first_funding = _first_funding_timestamp(funding_path)
    observed_first_candidates = [
        value
        for value in (first_warmup, first_live, first_funding)
        if value is not None
    ]
    observed_first = min(observed_first_candidates) if observed_first_candidates else None
    if declared_open is not None and (
        observed_first is None or declared_open <= observed_first
    ):
        open_timestamp = declared_open
        start_source = "contract_open_time"
    elif observed_first is not None:
        open_timestamp = observed_first
        start_source = "first_observed_bar"
    else:
        open_timestamp = None
        start_source = "unavailable"
        failures.append("no usable Bitget mark history to infer the data start")

    warmup_end_at: pd.Timestamp = _utc_stamp(warmup_end)
    warmup_end_day = warmup_end_at.date()
    warmup_floor: pd.Timestamp = _utc_stamp(warmup_start)
    oos_floor: pd.Timestamp = _utc_stamp(oos_start)
    warmup_expected_start: pd.Timestamp | None = None
    if open_timestamp is not None:
        warmup_expected_start = (
            open_timestamp if open_timestamp > warmup_floor else warmup_floor
        )
        warmup_expected_start = _hour_grid_start(warmup_expected_start)
    live_expected_start: pd.Timestamp = (
        oos_floor
        if open_timestamp is None
        else (open_timestamp if open_timestamp > oos_floor else oos_floor)
    )
    live_expected_start = _hour_grid_start(live_expected_start)
    live_expected_day = live_expected_start.date()
    required_last = required_last_mark_time(_utc_stamp(now).to_pydatetime())
    # Readiness is for the completed signal day.  The next day's execution
    # bar becomes the live executor's fill-price input, not a requirement for
    # publishing this signal; after 01:05Z required_last.date() already points
    # at that next day and would block every member on a not-yet-existing bar.
    market_checked_through = latest_signal_day
    live_end = required_last + pd.Timedelta(hours=1)

    cmc = check_panel_history(
        panel,
        coin_id=member.coin_id,
        latest_day=latest_signal_day,
    )
    if warmup_expected_start is not None and warmup_expected_start < warmup_end_at:
        warmup_mark = check_mark_coverage(
            warmup_mark_path,
            start=warmup_expected_start,
            required_end=warmup_end_at,
            now=_utc_stamp(now),
        )
        warmup_market_range = check_market_file_range(
            warmup_market_path,
            required_first_day=warmup_expected_start.date(),
            required_last_day=warmup_end_day,
            now=_utc_stamp(now),
        )
        warmup_market = _merge_coverage(
            warmup_market_range,
            check_market_continuity(
                warmup_market_path,
                required_last=warmup_end_at,
                now=_utc_stamp(now),
            ),
        )
        warmup_alignment = check_market_alignment(
            warmup_market_path, (warmup_mark_path,)
        )
    else:
        warmup_mark = CoverageEvidence(None, None, 0, 0, ())
        warmup_market = CoverageEvidence(None, None, 0, 0, ())
        warmup_alignment = CoverageEvidence(None, None, 0, 0, ())
    live_mark = check_mark_coverage(
        live_mark_path,
        start=live_expected_start,
        required_end=live_end,
        now=_utc_stamp(now),
    )
    live_market = _merge_coverage(
        check_market_execution_coverage(
            live_market_path,
            required_first_day=live_expected_day,
            # Do not require the still-future 01:00Z fill bar during the
            # 00:35/00:55Z prepare window.  Only completed execution days are a
            # readiness concern here; the executor rechecks the current fill bar
            # immediately before 01:05Z.
            end_day=market_checked_through,
            required_first_at=live_expected_start,
            now=_utc_stamp(now),
        ),
        check_market_continuity(
            live_market_path,
            required_last=required_last,
            now=_utc_stamp(now),
        ),
    )
    live_alignment = check_market_alignment(
        live_market_path,
        tuple(
            path
            for path in (warmup_mark_path, live_mark_path)
            if Path(path).is_file()
        ),
    )
    try:
        interval_hours = float(str(map_row.get("fund_interval")))
    except (TypeError, ValueError):
        interval_hours = float("nan")
    funding = check_funding_coverage(
        funding_path,
        required_start=live_expected_start,
        required_end=required_last,
        interval_hours=interval_hours,
        now=_utc_stamp(now),
        allowed_intervals_hours=allowed_funding_intervals,
    )

    evidence = {
        "cmc": cmc,
        "warmup_mark": warmup_mark,
        "warmup_market": warmup_market,
        "live_mark": live_mark,
        "live_market": live_market,
        "funding": funding,
    }
    for label, coverage in evidence.items():
        failures.extend(f"{label}: {item}" for item in coverage.failures)
    failures.extend(f"warmup_market_alignment: {item}" for item in warmup_alignment.failures)
    failures.extend(f"live_market_alignment: {item}" for item in live_alignment.failures)

    return {
        "final_rank": member.final_rank,
        "original_rank": member.original_rank,
        "coin_id": member.coin_id,
        "symbol": member.symbol,
        "bitget_symbol": member.bitget_symbol,
        "panel_symbol": member.panel_symbol,
        "contract_open_time": (
            None if open_timestamp is None else open_timestamp.date().isoformat()
        ),
        "data_start": None if open_timestamp is None else open_timestamp.isoformat(),
        "start_source": start_source,
        "cmc": _coverage_payload(cmc),
        "price_ratio": ratio,
        "warmup_mark": _coverage_payload(warmup_mark),
        "warmup_market": _coverage_payload(warmup_market),
        "live_mark": _coverage_payload(live_mark),
        "live_market": _coverage_payload(live_market),
        "market_execution_checked_through": market_checked_through.isoformat(),
        "funding": _coverage_payload(funding),
        "warmup_market_alignment": _coverage_payload(warmup_alignment),
        "live_market_alignment": _coverage_payload(live_alignment),
        "files": {
            "warmup_mark": _file_sha256(warmup_mark_path),
            "warmup_market": _file_sha256(warmup_market_path),
            "live_mark": _file_sha256(live_mark_path),
            "live_market": _file_sha256(live_market_path),
            "funding": _file_sha256(funding_path),
        },
        "audit_failures": [],
        "status": "READY" if not failures else "BLOCKED",
        "failures": failures,
        "failure_details": failures,
    }


def _payload_fingerprint(payload: dict[str, object]) -> str:
    canonical_payload = {
        key: value
        for key, value in payload.items()
        if key not in {"fingerprint", "generated_at"}
    }
    audit = canonical_payload.get("audit")
    if isinstance(audit, dict):
        audit_copy = dict(audit)
        summary = audit_copy.get("summary")
        if isinstance(summary, dict):
            audit_copy["summary"] = {
                key: value
                for key, value in summary.items()
                if key not in {"now", "publication_now"}
            }
        canonical_payload["audit"] = audit_copy
    canonical = json.dumps(
        canonical_payload,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def validate_ready_payload(payload: dict[str, object]) -> None:
    """Reject a READY payload with incomplete or inconsistent membership."""

    if payload.get("ready") is not True:
        raise ValueError("ready payload is not marked READY")
    if not str(payload.get("as_of") or ""):
        raise ValueError("ready payload has no as_of")
    members = payload.get("members")
    top20 = payload.get("top20")
    if not isinstance(members, list) or not isinstance(top20, list):
        raise ValueError("ready payload must contain members and top20 lists")
    if not (TOP20_SIZE <= len(members) <= TOP50_SIZE):
        raise ValueError(
            f"ready payload must contain between {TOP20_SIZE} and {TOP50_SIZE} members"
        )
    if len(top20) != TOP20_SIZE:
        raise ValueError("ready payload must contain exactly 20 top20 members")
    if not all(isinstance(item, dict) for item in (*members, *top20)):
        raise ValueError("ready payload member lists must contain objects")

    coin_ids = [_normalise_text(item.get("coin_id")) for item in members]
    if any(not coin_id for coin_id in coin_ids):
        raise ValueError("ready payload contains an empty ready member coin_id")
    if len({value.lower() for value in coin_ids}) != len(coin_ids):
        raise ValueError("ready payload contains a duplicate coin_id")
    symbols = [_normalise_text(item.get("bitget_symbol")).upper() for item in members]
    if any(not symbol for symbol in symbols):
        raise ValueError("ready payload contains an empty ready member Bitget contract")
    if len(set(symbols)) != len(symbols):
        raise ValueError("ready payload contains a duplicate Bitget contract")
    raw_ranks = [item.get("final_rank") for item in members]
    if any(
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or int(value) != value
        for value in raw_ranks
    ):
        raise ValueError("ready payload final ranks are not sequential")
    ranks = [int(value) for value in raw_ranks]
    if ranks != list(range(1, len(members) + 1)):
        raise ValueError("ready payload final ranks are not sequential")
    if any("original_rank" in item for item in members):
        previous = 0
        for item in members:
            original = item.get("original_rank")
            if (
                isinstance(original, bool) or not isinstance(original, (int, float))
                or not math.isfinite(original) or int(original) != original or original <= previous
            ):
                raise ValueError("ready payload original ranks must be increasing positive integers")
            previous = int(original)
    if any(item.get("status") != "READY" for item in (*members, *top20)):
        raise ValueError("ready payload contains a non-READY member")
    if [str(item.get("coin_id") or "") for item in top20] != coin_ids[:TOP20_SIZE]:
        raise ValueError("ready payload top20 is not the first twenty members")
    for index, (member, top20_member) in enumerate(
        zip(members[:TOP20_SIZE], top20, strict=True), start=1
    ):
        if top20_member != member:
            raise ValueError(
                f"ready payload top20 member does not match top50 at rank {index}"
            )
    audit = payload.get("audit")
    if not isinstance(audit, dict) or audit.get("passed") is not True or audit.get("hard_failures"):
        raise ValueError("ready payload audit did not pass")
    input_files = payload.get("input_files")
    if not isinstance(input_files, dict):
        raise ValueError("ready payload has no input file commitments")
    for name in ("panel", "metadata", "symbol_map"):
        digest = input_files.get(name)
        if (
            not isinstance(digest, str)
            or not digest.startswith("sha256:")
            or len(digest) != 71
            or any(character not in "0123456789abcdef" for character in digest[7:])
        ):
            raise ValueError(
                f"ready payload has an invalid {name} file commitment"
            )


def assess_selection(
    *,
    selection: Top50Selection,
    panel_path: Path,
    metadata_path: Path,
    symbol_map_path: Path,
    raw_dir: Path,
    warmup_mark_dir: Path,
    warmup_market_dir: Path,
    reports_dir: Path,
    warmup_start: pd.Timestamp,
    warmup_end: pd.Timestamp,
    oos_start: pd.Timestamp,
    latest_signal_day: date,
    now: pd.Timestamp,
) -> tuple[dict[str, object], set[str]]:
    """Collect member evidence, apply the existing audit and build Top20."""

    panel = pd.read_csv(panel_path)
    mapping = pd.read_csv(symbol_map_path)
    panel_digest = _file_sha256(panel_path)
    metadata_digest = _file_sha256(metadata_path)
    symbol_map_digest = _file_sha256(symbol_map_path)
    if not panel_digest or not metadata_digest or not symbol_map_digest:
        raise ValueError("cannot fingerprint missing readiness input files")
    input_files = {
        "panel": panel_digest,
        "metadata": metadata_digest,
        "symbol_map": symbol_map_digest,
    }
    wanted = {member.coin_id for member in selection.members}
    mapping = mapping.loc[mapping["coin_id"].astype(str).isin(wanted)].copy()
    if set(mapping["coin_id"].astype(str)) != wanted:
        raise ValueError("symbol map does not cover every selected member")
    mapping = mapping.set_index("coin_id", drop=False)
    scoped_panel, scoped_map = write_scoped_audit_inputs(
        output_dir=Path(reports_dir) / "audit_inputs",
        selection=selection,
        panel_path=panel_path,
        symbol_map_path=symbol_map_path,
    )
    audit_report = audit_selected_top50(
        raw_dir=raw_dir,
        scoped_panel=scoped_panel,
        scoped_symbol_map=scoped_map,
        selection=selection,
        now=now,
    )
    audit_failures = audit_failures_by_member(audit_report, selection)
    snapshot_funding_intervals = load_snapshot_funding_intervals(raw_dir)
    members: list[dict[str, object]] = []
    for member in selection.members:
        map_row = mapping.loc[member.coin_id]
        symbol = member.bitget_symbol
        evidence = collect_member_evidence(
            member=member,
            map_row=map_row,
            panel=panel,
            warmup_mark_path=Path(warmup_mark_dir) / "candles" / f"{symbol}_mark.csv",
            warmup_market_path=Path(warmup_market_dir)
            / "candles"
            / f"{symbol}_market.csv",
            live_mark_path=Path(raw_dir) / "candles" / f"{symbol}_mark.csv",
            live_market_path=Path(raw_dir) / "candles" / f"{symbol}_market.csv",
            funding_path=Path(raw_dir) / "funding" / f"{member.coin_id}.csv",
            warmup_start=warmup_start,
            warmup_end=warmup_end,
            oos_start=oos_start,
            latest_signal_day=latest_signal_day,
            now=now,
            allowed_funding_intervals=snapshot_funding_intervals.get(symbol.upper()),
        )
        member_audit_failures = list(audit_failures.get(member.coin_id, []))
        global_audit_failures = list(audit_failures.get("global", []))
        audit_detail = member_audit_failures + global_audit_failures
        # The signed READY schema stores these under failure_details only.
        evidence.pop("failures", None)
        evidence["audit_failures"] = audit_detail
        if audit_detail:
            raw_details = evidence.get("failure_details")
            details = list(raw_details) if isinstance(raw_details, list) else []
            details.extend(f"audit: {item}" for item in audit_detail)
            evidence["failure_details"] = details
            evidence["status"] = "BLOCKED"
        members.append(evidence)

    top20 = [dict(item) for item in members[:TOP20_SIZE]]
    ready = (
        TOP20_SIZE <= len(members) <= TOP50_SIZE
        and len(top20) == TOP20_SIZE
        and all(item["status"] == "READY" for item in members)
    )
    audit_payload = audit_report.as_dict()
    audit_summary = {
        "passed": audit_report.passed,
        "hard_failures": list(audit_report.hard_failures),
        "warnings": list(audit_report.warnings),
        "provenance": dict(audit_report.provenance),
        "summary": dict(audit_report.summary),
    }
    payload: dict[str, object] = {
        "as_of": selection.as_of.isoformat(),
        "generated_at": _utc_stamp(now).isoformat(),
        "ready": ready,
        "candidate_count": selection.candidate_count,
        "source_fingerprint": selection.source_fingerprint,
        "input_files": input_files,
        "latest_signal_day": latest_signal_day.isoformat(),
        "warmup_start": _utc_stamp(warmup_start).isoformat(),
        "warmup_end": _utc_stamp(warmup_end).isoformat(),
        "oos_start": _utc_stamp(oos_start).isoformat(),
        "members": members,
        "top20": top20,
        "skipped": [item.as_dict() for item in selection.skipped],
        "audit": audit_summary,
        "audit_detail": audit_payload,
    }
    blocked = {
        str(item["coin_id"])
        for item in members
        if item["status"] != "READY"
    }
    return payload, blocked


def publish_readiness_payload(
    *,
    reports_dir: Path,
    payload: dict[str, object],
    audit_payload: dict[str, object],
) -> dict[str, Path]:
    """Atomically publish current evidence and only current-day ready pointers."""

    body = dict(payload)
    members = body.get("members")
    top20 = body.get("top20")
    if not isinstance(members, list) or not isinstance(top20, list):
        raise ValueError("readiness payload must contain members and top20 lists")
    if bool(body.get("ready")):
        if audit_payload.get("passed") is not True:
            raise ValueError("ready payload audit did not pass")
        validate_ready_payload(body)
    body["fingerprint"] = _payload_fingerprint(body)
    text = json.dumps(body, indent=2, sort_keys=True, default=str) + "\n"
    reports_dir = Path(reports_dir)
    history = reports_dir / "history" / f"{body['as_of']}.json"
    latest = reports_dir / "latest.json"
    top50_path = reports_dir / "top50.csv"
    top20_path = reports_dir / "top20.csv"
    audit_path = reports_dir / "audit" / f"{body['as_of']}.json"
    atomic_write_text(history, text)
    atomic_write_text(latest, text)
    atomic_write_text(
        audit_path,
        json.dumps(audit_payload, indent=2, sort_keys=True, default=str) + "\n",
    )
    atomic_write_text(
        top50_path,
        pd.DataFrame(members).to_csv(index=False),
    )
    atomic_write_text(
        top20_path,
        pd.DataFrame(top20).to_csv(index=False),
    )
    paths = {
        "history": history,
        "latest": latest,
        "top50": top50_path,
        "top20": top20_path,
        "audit": audit_path,
        "latest_ready": reports_dir / "latest_ready.json",
    }
    if bool(body["ready"]):
        ready_history = reports_dir / "ready" / f"{body['as_of']}.json"
        atomic_write_text(ready_history, text)
        atomic_write_text(paths["latest_ready"], text)
        paths["ready_history"] = ready_history
    # A blocked report is evidence about the new date, not authority to
    # destroy the last valid READY pointer.  The manifest pins the exact
    # READY bytes it consumed, and `check_current_ready` separately rejects a
    # pointer whose as_of is stale.  Keeping the file makes that distinction
    # auditable and lets a later recovery preserve the prior commitment.
    return paths


EVENTS = (
    "TOP50_ENTER",
    "TOP50_DATA_READY",
    "TOP50_DATA_BLOCKED",
    "TOP20_ENTER",
)


def _default_state() -> dict[str, object]:
    return {
        "version": 1,
        "initialized": False,
        "last_as_of": None,
        "members": [],
        "top20": [],
        "member_status": {},
        "notifications": {"sent_keys": {}, "pending": {}},
    }


def load_state(path: Path) -> dict[str, object]:
    """Load the readiness state, returning a deterministic empty baseline."""

    path = Path(path)
    if not path.is_file():
        return _default_state()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"top50 state is unreadable: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("top50 state must be a JSON object")
    state = _default_state()
    state.update(payload)
    notifications = state.get("notifications")
    if not isinstance(notifications, dict):
        notifications = {}
    sent_keys = notifications.get("sent_keys")
    pending = notifications.get("pending")
    state["notifications"] = {
        "sent_keys": sent_keys if isinstance(sent_keys, dict) else {},
        "pending": pending if isinstance(pending, dict) else {},
    }
    return state


def write_state(path: Path, state: dict[str, object]) -> None:
    atomic_write_text(
        Path(path),
        json.dumps(state, indent=2, sort_keys=True, default=str) + "\n",
    )


def notification_key(event: str, coin_id: str, as_of: str) -> str:
    if event not in EVENTS:
        raise ValueError(f"unsupported event {event}")
    return f"{event}|{coin_id}|{as_of}"


def format_event_message(event: dict[str, str]) -> str:
    titles = {
        "TOP50_ENTER": "进入 Top50",
        "TOP50_DATA_READY": "数据就绪",
        "TOP50_DATA_BLOCKED": "数据阻断",
        "TOP20_ENTER": "进入 Top20",
    }
    title = titles.get(event["event"], event["event"])
    symbol = event.get("symbol") or event.get("coin_id") or "未知资产"
    status = {"READY": "就绪", "BLOCKED": "阻断"}.get(
        event["status"], event["status"]
    )
    lines = [
        f"Atlas20 池变动 · {event['as_of']}",
        f"{title}：{symbol}",
        f"状态：{status}",
    ]
    if (
        event.get("overall_status") not in (None, "", "READY")
        and event["status"] == "READY"
    ):
        lines.append("全局未就绪，暂不进入实盘")
    details = " ".join(str(event.get("details") or "").split())
    if details and event["status"] != "READY":
        if len(details) > 140:
            details = details[:137].rstrip() + "..."
        lines.append(f"原因：{details}")
    return "\n".join(lines)


def _render_failure_details(failure_details: object) -> str:
    details: list[str] = []
    if isinstance(failure_details, list):
        details = [str(item) for item in failure_details]
    rendered = "\n".join(details[:5])
    if len(details) > 5:
        rendered += f"\n... {len(details) - 5} more"
    return rendered


def _event(
    event_type: str,
    *,
    coin_id: str,
    symbol: str,
    as_of: str,
    status: str,
    failure_details: object,
    overall_status: str | None = None,
) -> dict[str, str]:
    return {
        "event": event_type,
        "coin_id": coin_id,
        "symbol": symbol,
        "as_of": as_of,
        "status": status,
        "overall_status": overall_status or status,
        "details": _render_failure_details(failure_details),
        "key": notification_key(event_type, coin_id, as_of),
    }


def build_notification_events(
    previous: dict[str, object],
    payload: dict[str, object],
    *,
    initialized: bool,
) -> tuple[dict[str, str], ...]:
    """Build membership and status-change events without a first-run flood.

    A new state file is a baseline rather than a set of newly observed coins,
    so its READY members do not emit history-entry messages.  A blocked
    baseline is different: those members must still alert, otherwise the first
    failed audit becomes the silent baseline and never produces a later status
    transition while the gap persists.
    """

    as_of = str(payload.get("as_of") or "")
    if not as_of:
        raise ValueError("readiness payload has no as_of")
    members = payload.get("members")
    top20 = payload.get("top20")
    if not isinstance(members, list) or not isinstance(top20, list):
        raise ValueError("readiness payload must contain member lists")
    overall_status = "READY" if payload.get("ready") is True else "BLOCKED"

    if not initialized:
        initial_events: list[dict[str, str]] = []
        for item in members:
            if not isinstance(item, dict):
                continue
            coin_id = str(item.get("coin_id") or "")
            status = str(item.get("status") or "BLOCKED")
            if not coin_id or status == "READY":
                continue
            initial_events.append(
                _event(
                    "TOP50_DATA_BLOCKED",
                    coin_id=coin_id,
                    symbol=str(item.get("symbol") or ""),
                    as_of=as_of,
                    status=status,
                    failure_details=item.get("failure_details"),
                    overall_status=overall_status,
                )
            )
        return tuple(initial_events)

    raw_previous_members = previous.get("members", [])
    raw_previous_top20 = previous.get("top20", [])
    if not isinstance(raw_previous_members, list) or not isinstance(
        raw_previous_top20, list
    ):
        raise ValueError("previous readiness state must contain member lists")
    previous_members = {str(item) for item in raw_previous_members}
    previous_top20 = {str(item) for item in raw_previous_top20}
    raw_status = previous.get("member_status")
    previous_status = raw_status if isinstance(raw_status, dict) else {}

    events: list[dict[str, str]] = []
    for item in members:
        if not isinstance(item, dict):
            continue
        coin_id = str(item.get("coin_id") or "")
        if not coin_id:
            continue
        status = str(item.get("status") or "BLOCKED")
        symbol = str(item.get("symbol") or "")
        is_new = coin_id not in previous_members
        if is_new:
            events.append(
                _event(
                    "TOP50_ENTER",
                    coin_id=coin_id,
                    symbol=symbol,
                    as_of=as_of,
                    status=status,
                    failure_details=item.get("failure_details"),
                    overall_status=overall_status,
                )
            )
        if is_new or str(previous_status.get(coin_id) or "") != status:
            event_type = (
                "TOP50_DATA_READY" if status == "READY" else "TOP50_DATA_BLOCKED"
            )
            events.append(
                _event(
                    event_type,
                    coin_id=coin_id,
                    symbol=symbol,
                    as_of=as_of,
                    status=status,
                    failure_details=item.get("failure_details"),
                    overall_status=overall_status,
                )
            )
    for item in top20:
        if not isinstance(item, dict):
            continue
        coin_id = str(item.get("coin_id") or "")
        if coin_id and coin_id not in previous_top20:
            events.append(
                _event(
                    "TOP20_ENTER",
                    coin_id=coin_id,
                    symbol=str(item.get("symbol") or ""),
                    as_of=as_of,
                    status=str(item.get("status") or "BLOCKED"),
                    failure_details=item.get("failure_details"),
                    overall_status=overall_status,
                )
            )
    return tuple(events)


def queue_notification_events(
    state: dict[str, object],
    events: Iterable[dict[str, str]],
) -> None:
    notifications = state.setdefault(
        "notifications", {"sent_keys": {}, "pending": {}}
    )
    if not isinstance(notifications, dict):
        raise ValueError("state notifications must be an object")
    sent_keys = notifications.setdefault("sent_keys", {})
    pending = notifications.setdefault("pending", {})
    if not isinstance(sent_keys, dict) or not isinstance(pending, dict):
        raise ValueError("state notification ledgers must be objects")
    status_events = {"TOP50_DATA_READY", "TOP50_DATA_BLOCKED"}
    for event in events:
        key = str(event["key"])
        if key in sent_keys:
            continue
        event_type = str(event.get("event") or "")
        coin_id = str(event.get("coin_id") or "")
        as_of = str(event.get("as_of") or "")
        if event_type in status_events:
            opposite = (
                "TOP50_DATA_BLOCKED"
                if event_type == "TOP50_DATA_READY"
                else "TOP50_DATA_READY"
            )
            for pending_key, pending_event in list(pending.items()):
                if not isinstance(pending_event, dict):
                    continue
                if (
                    pending_event.get("event") == opposite
                    and str(pending_event.get("coin_id") or "") == coin_id
                    and str(pending_event.get("as_of") or "") == as_of
                ):
                    pending.pop(pending_key, None)
            for related_type in ("TOP50_ENTER", "TOP20_ENTER"):
                related_key = notification_key(related_type, coin_id, as_of)
                related = pending.get(related_key)
                if isinstance(related, dict) and related_key not in sent_keys:
                    pending[related_key] = {
                        **related,
                        "symbol": str(event.get("symbol") or ""),
                        "status": str(event.get("status") or ""),
                        "overall_status": str(
                            event.get("overall_status") or event.get("status") or ""
                        ),
                        "details": str(event.get("details") or ""),
                    }
        queued = dict(event)
        existing = pending.get(key)
        if isinstance(existing, dict):
            for field in ("last_error", "attempted_at"):
                if field in existing:
                    queued[field] = existing[field]
        pending[key] = queued


def reconcile_notification_queue(
    state: dict[str, object],
    payload: dict[str, object],
) -> None:
    """Drop unsent opposite-status events and refresh the final day's text."""

    notifications = state.get("notifications")
    if not isinstance(notifications, dict):
        raise ValueError("state notifications must be an object")
    pending = notifications.get("pending")
    sent_keys = notifications.get("sent_keys")
    if not isinstance(pending, dict) or not isinstance(sent_keys, dict):
        raise ValueError("state notification ledgers must be objects")
    as_of = str(payload.get("as_of") or "")
    members = payload.get("members")
    top20 = payload.get("top20")
    if not as_of or not isinstance(members, list) or not isinstance(top20, list):
        raise ValueError("readiness payload must contain as_of and member lists")
    overall_status = "READY" if payload.get("ready") is True else "BLOCKED"
    member_by_coin = {
        str(item.get("coin_id") or ""): item
        for item in members
        if isinstance(item, dict) and str(item.get("coin_id") or "")
    }
    top20_ids = {
        str(item.get("coin_id") or "")
        for item in top20
        if isinstance(item, dict) and str(item.get("coin_id") or "")
    }
    for key, event in list(pending.items()):
        if key in sent_keys:
            pending.pop(key, None)
            continue
        if not isinstance(event, dict) or str(event.get("as_of") or "") != as_of:
            continue
        event_type = str(event.get("event") or "")
        coin_id = str(event.get("coin_id") or "")
        member = member_by_coin.get(coin_id)
        if member is None:
            if event_type in {
                "TOP50_ENTER",
                "TOP50_DATA_READY",
                "TOP50_DATA_BLOCKED",
                "TOP20_ENTER",
            }:
                pending.pop(key, None)
            continue
        if event_type in {"TOP50_DATA_READY", "TOP50_DATA_BLOCKED"}:
            final_status = str(member.get("status") or "BLOCKED")
            final_event = (
                "TOP50_DATA_READY"
                if final_status == "READY"
                else "TOP50_DATA_BLOCKED"
            )
            if event_type != final_event:
                pending.pop(key, None)
                continue
            pending[key] = {
                **event,
                "symbol": str(member.get("symbol") or ""),
                "status": final_status,
                "overall_status": overall_status,
                "details": _render_failure_details(member.get("failure_details")),
            }
        elif event_type in {"TOP50_ENTER", "TOP20_ENTER"}:
            if event_type == "TOP20_ENTER" and coin_id not in top20_ids:
                pending.pop(key, None)
                continue
            pending[key] = {
                **event,
                "symbol": str(member.get("symbol") or ""),
                "status": str(member.get("status") or "BLOCKED"),
                "overall_status": overall_status,
                "details": _render_failure_details(member.get("failure_details")),
            }


def record_notification_result(
    state: dict[str, object],
    event: dict[str, str],
    *,
    sent: bool,
    error: str | None,
    sent_at: str | None,
) -> None:
    notifications = state.setdefault(
        "notifications", {"sent_keys": {}, "pending": {}}
    )
    if not isinstance(notifications, dict):
        raise ValueError("state notifications must be an object")
    sent_keys = notifications.setdefault("sent_keys", {})
    pending = notifications.setdefault("pending", {})
    if not isinstance(sent_keys, dict) or not isinstance(pending, dict):
        raise ValueError("state notification ledgers must be objects")
    key = str(event["key"])
    if sent:
        pending.pop(key, None)
        sent_keys[key] = {"sent_at": sent_at}
    else:
        pending[key] = {
            **event,
            "last_error": error,
            "attempted_at": sent_at,
        }


def rank_current_candidates(
    *,
    config_path: Path,
    panel_path: Path,
    metadata_path: Path,
    as_of: date,
    limit: int,
) -> pd.DataFrame:
    """Rank the current CMC cohort with the production universe builder.

    ``limit`` is the candidate-pool width required by Top50 backfill.  It must
    not exceed the cached current-candidate width in ``base.yaml`` or a new
    Top50 could silently be built from a truncated catalog.
    """

    if limit <= 0:
        raise ValueError("limit must be positive")
    config = load_config(config_path).model_copy(deep=True)
    if limit > config.universe.current_top_n_candidates:
        raise ValueError(
            "requested ranking limit "
            f"{limit} exceeds current_top_n_candidates "
            f"{config.universe.current_top_n_candidates}"
        )
    config.universe.universe_size = int(limit)
    panel = pd.read_csv(panel_path)
    metadata = pd.read_csv(metadata_path).set_index("coin_id")
    market = prepare_market_data(panel, metadata, config)
    day = pd.Timestamp(as_of).normalize()
    if getattr(market.price.index, "tz", None) is not None:
        day = day.tz_localize("UTC")
    if day not in market.price.index:
        raise ValueError(f"panel has no ranking row for {as_of}")
    ranked = build_rebalance_universe(market, [day], config)
    if ranked.empty:
        raise ValueError(f"no eligible CMC candidates on {as_of}")
    return ranked.sort_values("universe_rank", kind="stable").reset_index(drop=True)


__all__ = [
    "CoverageEvidence",
    "DUPLICATE_CONTRACT",
    "EVENTS",
    "ReadyTop20",
    "TOP20_SIZE",
    "TOP50_SIZE",
    "VENUE_UNAVAILABLE",
    "SelectionMember",
    "SelectionSkip",
    "Top50Selection",
    "assess_selection",
    "audit_failures_by_member",
    "audit_selected_top50",
    "bind_executable_top20",
    "bind_executable_top20_history",
    "build_notification_events",
    "check_funding_coverage",
    "check_mark_coverage",
    "check_market_alignment",
    "check_market_continuity",
    "check_market_execution_coverage",
    "check_market_file_range",
    "check_panel_history",
    "collect_member_evidence",
    "format_event_message",
    "load_state",
    "load_ready_top20",
    "load_ready_top20_history",
    "notification_key",
    "publish_readiness_payload",
    "queue_notification_events",
    "rank_current_candidates",
    "reconcile_notification_queue",
    "record_notification_result",
    "select_executable_top50",
    "validate_ready_payload",
    "write_scoped_audit_inputs",
    "write_state",
]
