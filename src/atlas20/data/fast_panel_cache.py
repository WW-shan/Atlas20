"""Gate-safe, instant-invalidation binary cache and tail reader for ``panel_daily.csv``.

During the 08:18 Beijing (00:18 UTC) pre-fill preparation pipeline, multiple
independent scripts and sub-steps inspect ``data/processed/panel_daily.csv``
(~28 MB, ~224k rows):

* ``refresh_daily_data.py`` checks panel freshness and last-day completeness;
* ``resolve_signal_end_date.py`` extracts the latest panel date;
* ``run_top50_readiness.py`` checks panel lag and ranks candidates;
* ``audit_market_cap_gaps.py`` audits ``(date, coin_id, symbol, market_cap)``.

Re-parsing the full CSV from line 1 across every step burns CPU cycles and peak
RSS on 1-2 vCPU Linux cloud servers.  This module provides:

1. :func:`fast_panel_last_day` reads the last 256 KB of a date-sorted CSV
   and falls back to a full scan if the tail or interior probes show disorder.
   Sparse probes cannot detect every out-of-order record. The daily refresh
   also checks the actual maximum during its chunked completeness scan.
2. :func:`read_panel_cached` — an opt-in, gate-safe binary protocol-5 pickle
   cache keyed on path, inode, ctime, mtime, size, a head/tail hash and
   requested ``usecols``. The inode and ctime also detect replacements and
   in-place edits to the middle of a file whose mtime was restored.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Sequence
from contextlib import suppress
import csv
from dataclasses import dataclass
from datetime import date, datetime, timezone
import hashlib
import io
import os
from pathlib import Path
import pickle
import tempfile
import threading
from typing import Any, cast

import numpy as np
import pandas as pd

CACHE_SCHEMA_VERSION = 2
HEAD_TAIL_HASH_BYTES = 65_536
DEFAULT_TAIL_SCAN_BYTES = 262_144
_MAX_MEMORY_ENTRIES = 6


@dataclass(frozen=True)
class PanelFileIdentity:
    """Exact file-state fingerprint used to gate cached DataFrame reuse."""

    resolved_path: str
    inode: int
    ctime_ns: int
    mtime_ns: int
    byte_size: int
    sha_head_tail: str


_MEMORY_LOCK = threading.Lock()
_MEMORY_CACHE: OrderedDict[tuple[PanelFileIdentity, tuple[str, ...] | None], pd.DataFrame] = (
    OrderedDict()
)


def default_panel_cache_dir(panel_path: Path) -> Path:
    """Return a gitignored cache directory colocated with ``panel_path``.

    For ``data/processed/panel_daily.csv`` this resolves to
    ``data/processed/.panel_cache`` (already covered by ``data/processed/`` in
    ``.gitignore``), and for ``tmp_path`` unit tests it stays isolated inside
    ``tmp_path``.  Operators may override via ``ATLAS20_PANEL_CACHE_DIR``.
    """

    env_override = os.environ.get("ATLAS20_PANEL_CACHE_DIR", "").strip()
    if env_override:
        return Path(env_override)
    return Path(panel_path).resolve().parent / ".panel_cache"


def _head_tail_sha256(path: Path, *, byte_size: int, chunk_bytes: int = HEAD_TAIL_HASH_BYTES) -> str:
    digest = hashlib.sha256()
    digest.update(str(byte_size).encode("ascii"))
    with path.open("rb") as handle:
        head = handle.read(chunk_bytes)
        digest.update(head)
        if byte_size > chunk_bytes:
            handle.seek(max(0, byte_size - chunk_bytes))
            digest.update(handle.read(chunk_bytes))
    return digest.hexdigest()


def compute_panel_identity(path: Path) -> PanelFileIdentity:
    """Stat and hash the head+tail of ``path`` in ~0.2 ms."""

    target = Path(path)
    st = target.stat()
    resolved = str(target.resolve())
    sha = _head_tail_sha256(target, byte_size=int(st.st_size))
    return PanelFileIdentity(
        resolved_path=resolved,
        inode=st.st_ino,
        ctime_ns=st.st_ctime_ns,
        mtime_ns=int(st.st_mtime_ns),
        byte_size=int(st.st_size),
        sha_head_tail=sha,
    )


def clear_memory_panel_cache() -> None:
    """Clear in-process cached DataFrames (for deterministic testing)."""

    with _MEMORY_LOCK:
        _MEMORY_CACHE.clear()


def _normalise_usecols(usecols: Sequence[str] | None) -> tuple[str, ...] | None:
    if usecols is None:
        return None
    return tuple(str(col) for col in usecols)


def _slot_path(cache_dir: Path, resolved_path: str, usecols_key: tuple[str, ...] | None) -> Path:
    cols_repr = "*" if usecols_key is None else ",".join(usecols_key)
    raw_key = f"v{CACHE_SCHEMA_VERSION}|{resolved_path}|{cols_repr}"
    slot_hash = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:20]
    return cache_dir / f"panel_{slot_hash}.pkl"


def _memory_get(
    identity: PanelFileIdentity,
    usecols_key: tuple[str, ...] | None,
) -> pd.DataFrame | None:
    key = (identity, usecols_key)
    with _MEMORY_LOCK:
        cached = _MEMORY_CACHE.get(key)
        if cached is not None:
            _MEMORY_CACHE.move_to_end(key)
            return cached
        _evict_old_projections(identity)
    return None


def _evict_old_projections(identity: PanelFileIdentity) -> None:
    """Drop every stale projection of a replaced file while holding _MEMORY_LOCK."""
    for key in list(_MEMORY_CACHE):
        if key[0].resolved_path == identity.resolved_path and key[0] != identity:
            del _MEMORY_CACHE[key]


def _memory_put(
    identity: PanelFileIdentity,
    usecols_key: tuple[str, ...] | None,
    frame: pd.DataFrame,
) -> None:
    key = (identity, usecols_key)
    # Never expose the cache owner. Freeze the backing buffers as well as
    # the column views so NumPy callers cannot re-enable writes on a view.
    frozen = frame.copy(deep=True)
    for _, column in frozen.items():
        values = column.to_numpy(copy=False)
        while isinstance(values, np.ndarray):
            values.flags.writeable = False
            values = values.base
    with _MEMORY_LOCK:
        _evict_old_projections(identity)
        _MEMORY_CACHE[key] = frozen
        _MEMORY_CACHE.move_to_end(key)
        while len(_MEMORY_CACHE) > _MAX_MEMORY_ENTRIES:
            _MEMORY_CACHE.popitem(last=False)


def _load_disk_slot(
    slot_file: Path,
    *,
    expected_identity: PanelFileIdentity,
    expected_usecols: tuple[str, ...] | None,
) -> pd.DataFrame | None:
    try:
        with slot_file.open("rb") as handle:
            payload: Any = pickle.load(handle)  # noqa: S301 - trusted local cache written by this uid
    except Exception:  # noqa: BLE001 - corrupt/truncated cache falls back to CSV
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("version") != CACHE_SCHEMA_VERSION:
        return None
    if payload.get("identity") != expected_identity:
        return None
    if payload.get("usecols") != expected_usecols:
        return None
    frame = payload.get("frame")
    if not isinstance(frame, pd.DataFrame):
        return None
    return frame


def _write_disk_slot(
    slot_file: Path,
    *,
    identity: PanelFileIdentity,
    usecols_key: tuple[str, ...] | None,
    frame: pd.DataFrame,
) -> None:
    tmp_file: Path | None = None
    try:
        parent = slot_file.parent
        ancestor = parent
        while not ancestor.exists() and ancestor != ancestor.parent:
            ancestor = ancestor.parent
        if not ancestor.stat().st_mode & 0o222:
            return
        parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": CACHE_SCHEMA_VERSION,
            "identity": identity,
            "usecols": usecols_key,
            "frame": frame,
        }
        with tempfile.NamedTemporaryFile(dir=parent, delete=False) as handle:
            tmp_file = Path(handle.name)
            pickle.dump(payload, handle, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp_file, slot_file)
        tmp_file = None
    except OSError:
        # Read-only filesystem or permission issue: operate cleanly without disk persistence.
        pass
    finally:
        if tmp_file is not None:
            with suppress(OSError):
                tmp_file.unlink(missing_ok=True)


def read_panel_cached(
    path: Path | str,
    *,
    usecols: Sequence[str] | None = None,
    cache_dir: Path | None = None,
    copy: bool = True,
) -> pd.DataFrame:
    """Read ``panel_daily.csv`` with a cache keyed by ``PanelFileIdentity``.

    Returns an exact ``pd.DataFrame`` matching ``pd.read_csv(path, usecols=...)``.
    When ``ATLAS20_DISABLE_PANEL_CACHE=1`` is set, delegates directly to
    ``pd.read_csv``.
    """

    target = Path(path)
    usecols_key = _normalise_usecols(usecols)
    csv_usecols = list(usecols_key) if usecols_key is not None else None

    if os.environ.get("ATLAS20_DISABLE_PANEL_CACHE") == "1" or not target.is_file():
        return pd.read_csv(target, usecols=csv_usecols)

    try:
        identity = compute_panel_identity(target)
    except OSError:
        return pd.read_csv(target, usecols=csv_usecols)

    mem_hit = _memory_get(identity, usecols_key)
    if mem_hit is not None:
        return mem_hit.copy(deep=copy)

    resolved_cache_dir = Path(cache_dir) if cache_dir is not None else default_panel_cache_dir(target)
    slot_file = _slot_path(resolved_cache_dir, identity.resolved_path, usecols_key)

    disk_hit = _load_disk_slot(
        slot_file,
        expected_identity=identity,
        expected_usecols=usecols_key,
    )
    if disk_hit is not None:
        # Re-verify identity after load so a concurrent writer mid-read cannot poison memory.
        try:
            post_identity = compute_panel_identity(target)
        except OSError:
            post_identity = None
        if post_identity == identity:
            _memory_put(identity, usecols_key, disk_hit)
            return disk_hit.copy() if copy else disk_hit

    frame = pd.read_csv(target, usecols=csv_usecols)
    try:
        after_read_identity = compute_panel_identity(target)
    except OSError:
        after_read_identity = None
    if after_read_identity == identity:
        _write_disk_slot(
            slot_file,
            identity=identity,
            usecols_key=usecols_key,
            frame=frame,
        )
        _memory_put(identity, usecols_key, frame)
    return frame.copy() if copy else frame


def _parse_utc_date_cell(raw: str) -> date | None:
    text = raw.strip()
    if not text:
        return None
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        try:
            return date(int(text[0:4]), int(text[5:7]), int(text[8:10]))
        except ValueError:
            return None
    iso_text = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(iso_text)
    except ValueError:
        ts = pd.to_datetime(text, utc=True, errors="coerce")
        if pd.isna(ts):
            return None
        return cast(date, pd.Timestamp(ts).date())
    if dt.tzinfo is None:
        return dt.date()
    return dt.astimezone(timezone.utc).date()


def _probe_date_at_offset(
    handle: io.BufferedReader,
    *,
    offset: int,
    header_end: int,
    date_idx: int,
) -> date | None:
    handle.seek(max(header_end, offset))
    if offset > header_end:
        handle.readline()
    raw_line = handle.readline()
    if not raw_line:
        return None
    try:
        row = next(csv.reader([raw_line.decode("utf-8", errors="strict")]))
    except (UnicodeDecodeError, csv.Error, StopIteration):
        return None
    if date_idx >= len(row):
        return None
    return _parse_utc_date_cell(row[date_idx])


def _full_scan_max_date(path: Path, *, date_idx: int) -> tuple[int, date | None]:
    total_rows = 0
    best: date | None = None
    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.reader(handle)
        next(reader, None)  # skip header
        for row in reader:
            if not row:
                continue
            total_rows += 1
            if date_idx >= len(row):
                continue
            parsed = _parse_utc_date_cell(row[date_idx])
            if parsed is not None and (best is None or parsed > best):
                best = parsed
    return total_rows, best


def fast_panel_last_day(
    panel_path: Path | str,
    *,
    tail_bytes: int = DEFAULT_TAIL_SCAN_BYTES,
) -> date | None:
    """Return the latest UTC date in ``panel_path`` via 256 KB tail seek + fallback.

    Returns ``None`` when the file is missing, unreadable, empty, or lacks a
    ``date`` column (matching ``live_chain.panel_end_date``).
    """

    target = Path(panel_path)
    if not target.is_file():
        return None
    try:
        with target.open("rb") as handle:
            header_bytes = handle.readline()
            if not header_bytes:
                return None
            header_line = header_bytes.decode("utf-8-sig", errors="strict")
            header = next(csv.reader([header_line]))
            if "date" not in header:
                return None
            date_idx = header.index("date")
            header_end = handle.tell()
            file_size = handle.seek(0, os.SEEK_END)
            data_bytes = file_size - header_end
            if data_bytes <= 0:
                return None

            if data_bytes > tail_bytes:
                # Probe 0%, 25%, 50%, 75% offsets to confirm file-wide date ordering.
                probes: list[date] = []
                monotonic_probes = True
                for frac in (0.0, 0.25, 0.50, 0.75):
                    probe_offset = header_end + int(data_bytes * frac)
                    probe_date = _probe_date_at_offset(
                        handle,
                        offset=probe_offset,
                        header_end=header_end,
                        date_idx=date_idx,
                    )
                    if probe_date is None or (probes and probe_date < probes[-1]):
                        monotonic_probes = False
                        break
                    probes.append(probe_date)

                if monotonic_probes:
                    tail_offset = max(header_end, file_size - tail_bytes)
                    handle.seek(tail_offset)
                    if tail_offset > header_end:
                        handle.readline()
                    tail_text = handle.read().decode("utf-8", errors="strict")
                    tail_dates: list[date] = []
                    tail_monotonic = True
                    coin_idx = header.index("coin_id") if "coin_id" in header else None
                    last_coins: set[str] = set()
                    if coin_idx is None and date_idx == 0 and '"' not in tail_text:
                        for line in tail_text.splitlines():
                            if not line:
                                continue
                            parsed = _parse_utc_date_cell(line.partition(",")[0])
                            if parsed is None:
                                tail_monotonic = False
                                break
                            if tail_dates and parsed < tail_dates[-1]:
                                tail_monotonic = False
                                break
                            tail_dates.append(parsed)
                    else:
                        for row in csv.reader(io.StringIO(tail_text)):
                            if not row:
                                continue
                            if date_idx >= len(row):
                                tail_monotonic = False
                                break
                            parsed = _parse_utc_date_cell(row[date_idx])
                            if parsed is None:
                                tail_monotonic = False
                                break
                            if tail_dates and parsed < tail_dates[-1]:
                                tail_monotonic = False
                                break
                            if coin_idx is not None:
                                if not tail_dates or parsed != tail_dates[-1]:
                                    last_coins.clear()
                                if len(row) > coin_idx and row[coin_idx].strip():
                                    last_coins.add(row[coin_idx].strip())
                            tail_dates.append(parsed)
                    if (
                        tail_monotonic
                        and tail_dates
                        and (coin_idx is None or len(last_coins) >= 2)
                        and (not probes or probes[-1] <= tail_dates[0])
                    ):
                        return tail_dates[-1]

        _, best = _full_scan_max_date(target, date_idx=date_idx)
        return best
    except (OSError, UnicodeDecodeError, csv.Error, ValueError, StopIteration):
        return None


__all__ = [
    "CACHE_SCHEMA_VERSION",
    "DEFAULT_TAIL_SCAN_BYTES",
    "PanelFileIdentity",
    "clear_memory_panel_cache",
    "compute_panel_identity",
    "default_panel_cache_dir",
    "fast_panel_last_day",
    "read_panel_cached",
]
