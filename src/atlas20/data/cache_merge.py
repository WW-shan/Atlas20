"""Merge overlapping provider cache windows so the newest fetch wins.

Every provider client caches one JSON file per requested window, and the daily
refresh re-requests overlapping windows: a CoinMarketCap tail refresh returns
~400 rows whatever its start, and the venue clients cache a fresh 400-day
window every day. Almost every date therefore sits in several files (43,939
overlapping CMC rows on 2026-09-24), and which copy survives the merge decides
the value the panel and the cross-check see.

The loaders used to concatenate the files in filename order and then call
``sort_values("date")``. pandas' default quicksort is not stable, so
``drop_duplicates(keep="last")`` kept whichever copy the sort left last - on a
synthetic revised tail the new value survived on 209 of 398 dates and the stale
one on the other 189. Filename order was not fetch order either: a forced full
re-download is the newest fetch, but its name (the earliest start epoch) sorts
before every tail window.

The merge consumes windows in fetch order. For each day, keeping the first
and last numeric observations, a copy count and the fields that ever changed
is sufficient to reproduce the original audit, even for A -> B -> A revisions.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from itertools import repeat
from math import isnan
from pathlib import Path
from typing import Any

import pandas as pd

_MAX_EXAMPLES = 3


def fetch_ordered(paths: Iterable[Path]) -> list[Path]:
    """Return cache files oldest fetch first.

    A cache file is written exactly when its window is fetched (a forced
    refresh rewrites it in place), so its modification time *is* the fetch
    time; the name only breaks ties on coarse-grained filesystems. Copying the
    cache without preserving timestamps (``cp -r`` rather than ``cp -p`` or
    ``rsync -a``) scrambles this order - the conflict report then names every
    date whose value depends on it.
    """
    return sorted(paths, key=lambda path: (path.stat().st_mtime_ns, path.name))


@dataclass(frozen=True)
class FetchOrderMerge:
    """A merged cache plus the evidence about its duplicated dates."""

    frame: pd.DataFrame
    duplicate_dates: int
    conflicting_dates: int
    examples: tuple[str, ...]


@dataclass(slots=True)
class DayEvidence:
    first: tuple[float, ...]
    latest: tuple[float, ...]
    copies: int = 1
    changed: int = 0  # bit i is set if column i ever differed


class FetchOrderAccumulator:
    """Consume already filtered observations in file order, then in payload order."""

    def __init__(self) -> None:
        self.days: dict[Any, DayEvidence] = {}

    def extend(self, observations: Iterable[tuple[Any, tuple[float, ...]]]) -> None:
        days = self.days
        for key, values in observations:
            day = days.get(key)
            if day is None:
                days[key] = DayEvidence(values, values)
                continue
            day.copies += 1
            if values != day.first:
                for i, (a, b) in enumerate(zip(day.first, values, strict=True)):
                    if a != b and not (isnan(a) and isnan(b)):
                        day.changed |= 1 << i
            # Always replace the whole row, including missing values and signed zeros.
            day.latest = values

    def result(
        self,
        frame: pd.DataFrame,
        value_columns: Sequence[str],
        label: Callable[[Any], str],
    ) -> FetchOrderMerge:
        duplicates = sum(day.copies > 1 for day in self.days.values())
        conflicts = sorted(key for key, day in self.days.items() if day.changed)
        examples = []
        for key in conflicts[:_MAX_EXAMPLES]:
            day = self.days[key]
            changed = [
                f"{column} {day.first[i]:.6g}->{day.latest[i]:.6g}"
                for i, column in enumerate(value_columns) if day.changed & (1 << i)
            ]
            examples.append(f"{label(key)}: " + ", ".join(changed) + f" ({day.copies} copies, oldest->newest)")
        return FetchOrderMerge(frame, duplicates, len(conflicts), tuple(examples))


def merge_by_fetch_order(
    frames: Iterable[pd.DataFrame],
    *,
    value_columns: Sequence[str],
    date_column: str = "date",
    columns: Sequence[str] | None = None,
) -> FetchOrderMerge:
    """Merge cleaned windows, oldest first, keeping the last row even on a tie.

    Keep original dtypes and non-audited columns in the winning rows. Only
    the evidence uses numeric coercion. Provider loaders feed their projected
    numeric rows straight to the same accumulator before creating any frame.
    """
    evidence = FetchOrderAccumulator()
    winners: pd.DataFrame | None = None
    for frame in frames:
        if frame.empty:
            continue
        numeric = [
            pd.to_numeric(frame[col], errors="coerce").astype(float).tolist()
            if col in frame else [float("nan")] * len(frame)
            for col in value_columns
        ]
        values = zip(*numeric, strict=True) if numeric else repeat((), len(frame))
        evidence.extend(
            (key, row) for key, row in zip(frame[date_column], values, strict=True) if pd.notna(key)
        )
        combined = frame if winners is None else pd.concat([winners, frame], ignore_index=True)
        winners = combined.drop_duplicates(date_column, keep="last")
        del combined
    if winners is None:
        winners = pd.DataFrame(columns=list(columns) if columns is not None else [date_column, *value_columns])
    else:
        winners = winners.sort_values(date_column, kind="stable", ignore_index=True)
        if columns is not None:
            winners = winners[list(columns)]
    return evidence.result(winners, value_columns, lambda day: pd.Timestamp(day).date().isoformat())


def describe_conflicts(result: FetchOrderMerge) -> str:
    """One log-ready line describing the conflicting duplicates of a merge."""
    return (
        f"{result.conflicting_dates} of {result.duplicate_dates} duplicated date(s) conflict "
        f"between cached fetches; the newest fetch was kept"
        + (f" (e.g. {'; '.join(result.examples)})" if result.examples else "")
    )


__all__ = ["FetchOrderAccumulator", "FetchOrderMerge", "describe_conflicts", "fetch_ordered", "merge_by_fetch_order"]
