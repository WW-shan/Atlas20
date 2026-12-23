"""One directory listing per refresh and an optional, disposable per-series merge cache.

Raw files remain authoritative. Only an unchanged prefix of the *fetch-ordered*
manifest is reusable. Rewrites, deletions and backdated insertions replay that
one series from scratch. No panel, eligibility or cross-check decision is cached.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import date
from functools import lru_cache
import hashlib
import json
import logging
import os
from pathlib import Path
import tempfile
from typing import Any, NamedTuple

import numpy as np
import pandas as pd

from atlas20.config import latest_completed_utc_day
from atlas20.data.cache_merge import DayEvidence, FetchOrderAccumulator, FetchOrderMerge
from atlas20.logging_utils import atomic_write_text

_LOG = logging.getLogger(__name__)
_SCHEMA = 3  # CMC cap outages and all Binance volumes now survive projection.
EPOCH_ORDINAL = date(1970, 1, 1).toordinal()
Observation = tuple[int, tuple[float, ...]]  # UTC days since 1970, projected numeric fields


def cached_daily_rows(
    path: Path, end: pd.Timestamp | None, *, units_per_day: int | None = None,
) -> list[Any] | None:
    """Read a secondary window unless an active venue has yet to publish its last day.

    Candle arrays use epoch seconds or milliseconds. CoinPaprika uses ISO UTC
    timestamps. Active venues need a usable target-day price for current windows.
    """
    try:
        rows = json.loads(path.read_bytes())
    except (ValueError, OSError):
        return None
    if not isinstance(rows, list) or not rows:
        return None
    if end is None:
        return rows
    if end.tzinfo is not None:
        end = end.tz_convert("UTC").tz_localize(None)
    if end < latest_completed_utc_day():
        return rows
    target = end.toordinal() - EPOCH_ORDINAL
    has_valid_target = False
    latest_valid_day: int | None = None
    has_recent_or_future_row = False
    for row in rows:
        try:
            if units_per_day is None:
                if not isinstance(row, dict):
                    continue
                stamp = pd.to_datetime(row.get("timestamp"), utc=True, errors="coerce")
                if pd.isna(stamp):
                    continue
                day = stamp.toordinal() - EPOCH_ORDINAL
                raw_close = row.get("price", row.get("close"))
            else:
                if not isinstance(row, list) or not row:
                    continue
                day = int(row[0]) // units_per_day
                # Gate.io and KuCoin use epoch seconds and put the close at index 2.
                if units_per_day == 86_400 and (len(row) == 3 or len(row) >= 7):
                    raw_close = row[2]
                else:
                    raw_close = row[4] if len(row) >= 5 else None
            if day >= target - 7:
                has_recent_or_future_row = True
            if raw_close is None or isinstance(raw_close, bool):
                continue
            close = float(raw_close)
        except (ValueError, TypeError, OverflowError):
            continue
        if np.isfinite(close) and close > 0 and 1 <= day + EPOCH_ORDINAL <= date.max.toordinal():
            if day == target:
                has_valid_target = True
            if latest_valid_day is None or day > latest_valid_day:
                latest_valid_day = day

    # Keep historical windows for delisted pairs, but retry recently lagging venues.
    if has_valid_target or (
        latest_valid_day is not None
        and latest_valid_day < target - 7
        and not has_recent_or_future_row
    ):
        return rows
    return None


class Window(NamedTuple):
    # The first two fields reproduce fetch_ordered exactly, including ties.
    mtime_ns: int
    name: str
    size: int
    ctime_ns: int
    inode: int
    device: int

    @classmethod
    def from_path(cls, path: Path) -> Window:
        st = path.stat()
        return cls(st.st_mtime_ns, path.name, st.st_size, st.st_ctime_ns, st.st_ino, st.st_dev)


class WindowIndex:
    """Index names once. Stat just the requested series, including in-place edits."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self._names: dict[str, set[str]] = {}
        self._stamp: tuple[int, int, int] | None = None

    def _directory_stamp(self) -> tuple[int, int, int] | None:
        try:
            st = self.directory.stat()
        except FileNotFoundError:
            return None
        return st.st_ino, st.st_mtime_ns, st.st_ctime_ns

    def _add(self, name: str) -> None:
        # Pairs such as BTC_USDT and configured aliases may contain underscores.
        self._names.setdefault(name.partition("_")[0], set()).add(name)

    def write(self, path: Path, text: str) -> None:
        """Publish one download. Don't mask external additions since the last scan."""
        current = self._stamp is not None and self._stamp == self._directory_stamp()
        atomic_write_text(path, text)
        if current:
            self._add(path.name)
            self._stamp = self._directory_stamp()

    def _refresh(self) -> None:
        stamp = self._directory_stamp()
        if stamp != self._stamp:
            self._names.clear()
            if stamp is not None:
                with os.scandir(self.directory) as entries:
                    for entry in entries:
                        if entry.name.endswith(".json") and entry.is_file():
                            self._add(entry.name)
            self._stamp = stamp

    def all_paths(self) -> list[Path]:
        self._refresh()
        return [self.directory / name for group in self._names.values() for name in group]

    def paths(self, key: str) -> list[Path]:
        self._refresh()
        return [
            self.directory / name for name in self._names.get(key.partition("_")[0], ())
            if name.startswith(key + "_")
        ]

    def manifest(self, key: str) -> list[Window]:
        return sorted(Window.from_path(path) for path in self.paths(key))


# The CLI still runs download, anchor check and build through their standalone
# entry points. Share names only for this attempt, never across retries or jobs.
_INDEXES: ContextVar[dict[Path, WindowIndex] | None] = ContextVar("raw_window_indexes", default=None)


@contextmanager
def raw_window_session() -> Iterator[None]:
    token = _INDEXES.set({})
    try:
        yield
    finally:
        _INDEXES.reset(token)


def window_index(directory: Path) -> WindowIndex:
    indexes = _INDEXES.get()
    if indexes is None:
        return WindowIndex(directory)
    if directory not in indexes:
        indexes[directory] = WindowIndex(directory)
    return indexes[directory]


@dataclass
class WindowRows:
    rows: list[Observation]


@dataclass
class _Snapshot:
    evidence: FetchOrderAccumulator = field(default_factory=FetchOrderAccumulator)
    covered: list[str] = field(default_factory=list)
    thin_windows: list[tuple[int, int]] = field(default_factory=list)

    def add(self, name: str, batch: WindowRows, audit_volume_floor: float) -> None:
        if batch.rows:
            self.covered.append(name)
            self.evidence.extend(batch.rows)
            if audit_volume_floor > 0:
                # Audit the input windows separately. This count never filters
                # an observation out of the fetch-ordered evidence above.
                thin = sum(not values[1] >= audit_volume_floor for _, values in batch.rows)
                if thin:
                    self.thin_windows.append((thin, len(batch.rows)))


@dataclass
class WindowMerge:
    result: FetchOrderMerge
    covered: list[str]
    thin_windows: list[tuple[int, int]]
    unchanged_thin_duplicates: int


@dataclass(frozen=True)
class ReadOnlyCache:
    directory: Path


CacheDir = Path | ReadOnlyCache | None


@dataclass
class WindowSlot:
    path: Path
    writable: bool
    memory: bytes | None = None

    def read_prefix(self, manifest: list[Window]) -> tuple[int, Any]:
        """Check the slot and its full prefix before accepting saved state."""
        try:
            data = self.path.read_bytes() if self.memory is None else self.memory
            digest, body = data[:32], data[32:]
            if digest != hashlib.sha256(self.path.name.encode() + body).digest():
                return 0, None
            files, state = json.loads(body)
            if len(files) > len(manifest) or any(Window(*f) != manifest[i] for i, f in enumerate(files)):
                return 0, None
            return len(files), state
        except (OSError, ValueError, TypeError, IndexError):
            return 0, None

    def save(self, manifest: list[Window], state: object) -> None:
        if not self.writable:
            return
        temporary: Path | None = None
        try:
            # JSON round-trips binary64 including signed zero, with no pickle.
            body = json.dumps((manifest, state), separators=(",", ":")).encode()
            digest = hashlib.sha256(self.path.name.encode() + body).digest()
            if self.memory is not None:
                self.memory = digest + body if len(body) <= 512 * 1024 else b""
                return
            parent = self.path.parent
            while not parent.exists() and parent != parent.parent:
                parent = parent.parent
            if not parent.stat().st_mode & 0o222:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(digest)
                handle.write(body)
            temporary.replace(self.path)
        except OSError:
            # A read-only or full cache must never prevent a raw rebuild.
            if temporary is not None:
                with suppress(OSError):
                    temporary.unlink(missing_ok=True)


@lru_cache(maxsize=48)
def _memory_slot(name: str) -> WindowSlot:
    # Standalone reads do not write anywhere. Bound retained serialized data
    # to 24 MiB and never keep mutable provider rows or frames alive.
    return WindowSlot(Path(name), writable=True, memory=b"")


def window_slot(directory: Path, key: str, projection: str, cache_dir: CacheDir) -> WindowSlot | None:
    try:
        identity = (_SCHEMA, pd.__version__, str(directory.resolve()), key, projection)
        name = hashlib.sha256(json.dumps(identity).encode()).hexdigest() + ".cache"
        if cache_dir is None:
            return _memory_slot(name)
        base = cache_dir.directory if isinstance(cache_dir, ReadOnlyCache) else cache_dir
        return WindowSlot(base / name, not isinstance(cache_dir, ReadOnlyCache))
    except OSError:
        return None


def daily_frame(rows: list[Observation], columns: Sequence[str]) -> pd.DataFrame:
    if not rows:
        return pd.DataFrame(columns=list(columns))
    days, values = zip(*rows, strict=True)
    frame = pd.DataFrame(values, columns=list(columns[1:]), dtype=float)
    frame.insert(0, columns[0], np.asarray(days, dtype="datetime64[D]").astype("datetime64[us]"))
    return frame


def merge_windows(
    index: WindowIndex,
    key: str,
    columns: Sequence[str],
    parse: Callable[[list[Any]], WindowRows],
    *,
    cache_dir: CacheDir = None,
    audit_volume_floor: float = 0.0,
) -> WindowMerge:
    """Project one file at a time and release it before opening the next one."""
    manifest = index.manifest(key)
    # The projection defines the numeric fields. Presentation labels such as
    # CMC close (download) vs. price (panel) do not change their values.
    projection = f"{parse.__module__}.{parse.__qualname__}:{audit_volume_floor}"
    slot = window_slot(index.directory, key, projection, cache_dir) if manifest else None
    offset, saved = slot.read_prefix(manifest) if slot else (0, None)
    snapshot = _Snapshot()
    if saved is not None:
        snapshot.covered, snapshot.thin_windows, days = saved
        snapshot.evidence.days = {
            day: DayEvidence(tuple(first), tuple(last), copies, changed)
            for day, first, last, copies, changed in days
        }
    readable = True
    for window in manifest[offset:]:
        path = index.directory / window.name
        try:
            payload = json.loads(path.read_bytes())
        except (OSError, ValueError) as exc:
            _LOG.warning("Unreadable provider window %s: %s", path, exc)
            readable = False  # Never turn transient read errors into persistent missing data.
            continue
        if isinstance(payload, list) and payload:
            snapshot.add(window.name, parse(payload), audit_volume_floor)
        del payload
    # Recheck files after parsing before publishing a new snapshot. A full hit
    # already checked every file's metadata and read no raw payloads.
    if offset < len(manifest) and manifest != index.manifest(key):
        raise RuntimeError(f"Provider windows changed while reading {index.directory} for {key}")
    if readable and offset < len(manifest) and slot is not None and slot.writable:
        days = [(k, d.first, d.latest, d.copies, d.changed) for k, d in snapshot.evidence.days.items()]
        slot.save(manifest, (snapshot.covered, snapshot.thin_windows, days))
    rows = [(day, evidence.latest) for day, evidence in sorted(snapshot.evidence.days.items())]
    result = snapshot.evidence.result(
        daily_frame(rows, columns), columns[1:], lambda day: date.fromordinal(day + EPOCH_ORDINAL).isoformat()
    )
    # The venue audit counts duplicate votes and all revisions. Identical
    # repeats of a non-voting thin candle contribute to neither category.
    thin_duplicates = 0
    if snapshot.thin_windows:
        thin_duplicates = sum(
            d.copies > 1 and not d.changed and not d.latest[1] >= audit_volume_floor
            for d in snapshot.evidence.days.values()
        )
    return WindowMerge(result, snapshot.covered, snapshot.thin_windows, thin_duplicates)


def candle_rows(
    payload: list[Any], *, price: int, volume: int, units_per_day: int,
) -> WindowRows:
    """Project venue JSON once. Integer division labels the UTC day, including before 1970."""
    days: list[int] = []
    prices: list[Any] = []
    volumes: list[Any] = []
    last_column = max(price, volume)
    for row in payload:
        if not isinstance(row, (list, tuple)) or len(row) <= last_column:
            continue
        try:
            day = int(row[0]) // units_per_day
        except (ValueError, TypeError, OverflowError):
            continue
        if 1 <= day + EPOCH_ORDINAL <= date.max.toordinal():
            days.append(day)
            prices.append(row[price])
            volumes.append(row[volume])
    if not days:
        return WindowRows([])
    # Using float(text) here would change some last bits vs. pandas' decimal
    # parser. Convert the two projected columns in bulk, per original payload.
    close = pd.to_numeric(np.asarray(prices, dtype=object), errors="coerce").astype(float)
    usd = pd.to_numeric(np.asarray(volumes, dtype=object), errors="coerce").astype(float)
    keep = np.isfinite(close) & (close > 0)
    # Within each window, keep the last valid close including thin prints.
    by_day = {day: (p, v) for day, p, v, valid in zip(
        days, close.tolist(), usd.tolist(), keep.tolist(), strict=True
    ) if valid}
    return WindowRows(list(by_day.items()))
