"""Resolve the newest fully evaluable signal day for the active derivatives ledger.

The live signal needs both the point-in-time panel and the execution-hour mark
for D+1 01:05.  When the UTC day has just rolled over, the panel may still be
D-2 while the mark tree already carries D-1; pinning the ledger to D-1 would
make the data audit fail and, worse, could hide the last evaluated date.  This
helper returns the newest day for which both inputs are actually present so a
manual/audit rebuild stays reproducible without ``--allow-stale``.

Performance note: ``Makefile`` invokes this script via ``$(shell ...)``.  The
CLI path deliberately uses only Python's standard library (zero ``pandas`` /
``numpy`` import overhead) and reads the trailing 256 KB chunk of
``panel_daily.csv`` (plus 16 KB tail chunks of ``*_mark.csv``) with interior
monotonicity probes and automatic full-scan fallback when any file is unsorted.
"""

from __future__ import annotations

import argparse
import csv
from datetime import date, datetime, time, timedelta, timezone
import io
import os
from pathlib import Path
import sys
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_ROOT / "src"
for _entry in (PROJECT_ROOT, SRC_DIR):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

PANEL_TAIL_BYTES = 262_144
MARK_TAIL_BYTES = 2_048


def _parse_utc_timestamp(raw: str) -> datetime | None:
    text = raw.strip()
    if not text:
        return None
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        try:
            return datetime(
                int(text[0:4]),
                int(text[5:7]),
                int(text[8:10]),
                tzinfo=timezone.utc,
            )
        except ValueError:
            return None
    iso_text = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        parsed = datetime.fromisoformat(iso_text)
    except ValueError:
        try:
            import pandas as pd_mod

            coerced = pd_mod.to_datetime(text, utc=True, errors="coerce")
            if pd_mod.isna(coerced):
                return None
            return cast(datetime, pd_mod.Timestamp(coerced).to_pydatetime())
        except Exception:  # noqa: BLE001
            return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _normalize_utc_midnight(moment: datetime) -> datetime:
    utc_dt = moment.astimezone(timezone.utc)
    return datetime(utc_dt.year, utc_dt.month, utc_dt.day, tzinfo=timezone.utc)


def _probe_timestamp_at_offset(
    handle: io.BufferedReader,
    *,
    offset: int,
    header_end: int,
    col_idx: int,
    normalize_day: bool,
) -> datetime | None:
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
    if col_idx >= len(row):
        return None
    parsed = _parse_utc_timestamp(row[col_idx])
    if parsed is None:
        return None
    return _normalize_utc_midnight(parsed) if normalize_day else parsed


def _full_scan_csv_max_timestamp(
    path: Path,
    *,
    col_name: str,
    normalize_day: bool,
) -> tuple[int, datetime | None]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        header = next(reader, None)
        if not header or col_name not in header:
            raise ValueError(f"missing column {col_name!r} in {path}")
        col_idx = header.index(col_name)
        row_count = 0
        best: datetime | None = None
        for row in reader:
            if not row:
                continue
            row_count += 1
            if col_idx >= len(row):
                continue
            parsed = _parse_utc_timestamp(row[col_idx])
            if parsed is None:
                continue
            candidate = _normalize_utc_midnight(parsed) if normalize_day else parsed
            if best is None or candidate > best:
                best = candidate
        return row_count, best


def _tail_or_full_max_timestamp(
    path: Path,
    *,
    col_name: str,
    tail_bytes: int,
    normalize_day: bool,
    probe_fractions: tuple[float, ...],
) -> tuple[int, datetime | None]:
    with path.open("rb") as handle:
        header_bytes = handle.readline()
        if not header_bytes:
            return 0, None
        try:
            header = next(csv.reader([header_bytes.decode("utf-8-sig", errors="strict")]))
        except (UnicodeDecodeError, csv.Error, StopIteration) as exc:
            raise ValueError(f"invalid CSV header in {path}: {exc}") from exc
        if col_name not in header:
            raise ValueError(f"missing column {col_name!r} in {path}")
        col_idx = header.index(col_name)
        header_end = handle.tell()
        file_size = handle.seek(0, os.SEEK_END)
        data_bytes = file_size - header_end
        if data_bytes <= 0:
            return 0, None

        if data_bytes > tail_bytes:
            probes: list[datetime] = []
            probes_ok = True
            for frac in probe_fractions:
                probe_ts = _probe_timestamp_at_offset(
                    handle,
                    offset=header_end + int(data_bytes * frac),
                    header_end=header_end,
                    col_idx=col_idx,
                    normalize_day=normalize_day,
                )
                if probe_ts is None or (probes and probe_ts < probes[-1]):
                    probes_ok = False
                    break
                probes.append(probe_ts)

            if probes_ok:
                tail_offset = max(header_end, file_size - tail_bytes)
                handle.seek(tail_offset)
                if tail_offset > header_end:
                    handle.readline()
                try:
                    tail_text = handle.read().decode("utf-8", errors="strict")
                    tail_stamps: list[datetime] = []
                    tail_ok = True
                    if col_idx == 0 and '"' not in tail_text:
                        for line in tail_text.splitlines():
                            if not line:
                                continue
                            cell = line.partition(",")[0]
                            parsed = _parse_utc_timestamp(cell)
                            if parsed is None:
                                tail_ok = False
                                break
                            candidate = (
                                _normalize_utc_midnight(parsed)
                                if normalize_day
                                else parsed
                            )
                            if tail_stamps and candidate < tail_stamps[-1]:
                                tail_ok = False
                                break
                            tail_stamps.append(candidate)
                    else:
                        for row in csv.reader(io.StringIO(tail_text)):
                            if not row:
                                continue
                            if col_idx >= len(row):
                                tail_ok = False
                                break
                            parsed = _parse_utc_timestamp(row[col_idx])
                            if parsed is None:
                                tail_ok = False
                                break
                            candidate = (
                                _normalize_utc_midnight(parsed)
                                if normalize_day
                                else parsed
                            )
                            if tail_stamps and candidate < tail_stamps[-1]:
                                tail_ok = False
                                break
                            tail_stamps.append(candidate)
                except (UnicodeDecodeError, csv.Error):
                    tail_ok = False
                    tail_stamps = []

                if (
                    tail_ok
                    and tail_stamps
                    and (not probes or probes[-1] <= tail_stamps[0])
                ):
                    return len(tail_stamps), tail_stamps[-1]

    return _full_scan_csv_max_timestamp(
        path,
        col_name=col_name,
        normalize_day=normalize_day,
    )


def _panel_last_day_utc(path: Path) -> datetime:
    row_count, latest = _tail_or_full_max_timestamp(
        Path(path),
        col_name="date",
        tail_bytes=PANEL_TAIL_BYTES,
        normalize_day=True,
        probe_fractions=(0.0, 0.25, 0.50, 0.75),
    )
    if row_count == 0:
        raise ValueError(f"panel has no rows: {path}")
    if latest is None:
        raise ValueError(f"panel has no valid dates: {path}")
    return latest


def _last_mark_utc(raw_dir: Path) -> datetime:
    candle_dir = Path(raw_dir) / "candles"
    latest: datetime | None = None
    for path in sorted(candle_dir.glob("*_mark.csv")):
        try:
            row_count, candidate = _tail_or_full_max_timestamp(
                path,
                col_name="open_time",
                tail_bytes=MARK_TAIL_BYTES,
                normalize_day=False,
                probe_fractions=(0.0, 0.50),
            )
        except (OSError, ValueError, csv.Error):
            continue
        if row_count == 0 or candidate is None:
            continue
        if latest is None or candidate > latest:
            latest = candidate
    if latest is None:
        raise ValueError(f"no mark candles under {candle_dir}")
    return latest


def _panel_last_day(path: Path) -> pd.Timestamp:
    import pandas as pd_mod

    return pd_mod.Timestamp(_panel_last_day_utc(path))


def _last_mark(raw_dir: Path) -> pd.Timestamp:
    import pandas as pd_mod

    return pd_mod.Timestamp(_last_mark_utc(raw_dir))


def _resolve_signal_end_date_utc(
    *,
    panel: Path,
    raw_dir: Path,
    execution_utc: time = time(1, 5),
    now: datetime | None = None,
) -> date:
    panel_last = _panel_last_day_utc(panel)
    last_mark = _last_mark_utc(raw_dir)
    if now is None:
        moment = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        moment = now.replace(tzinfo=timezone.utc)
    else:
        moment = now.astimezone(timezone.utc)
    last_completed = _normalize_utc_midnight(moment) - timedelta(days=1)
    # Before the 01:05 fill, the panel can already carry the last completed
    # day while only the 00:00 mark exists.  In that one case the target
    # ledger is final and only the newest signal's execution price is
    # provisional; the signal script records that explicitly.
    if panel_last >= last_completed and last_mark >= last_completed:
        return panel_last.date()
    required_clock = datetime.combine(
        last_mark.date(), execution_utc, tzinfo=timezone.utc
    )
    if last_mark >= required_clock:
        mark_signal_day = _normalize_utc_midnight(last_mark) - timedelta(days=1)
    else:
        mark_signal_day = _normalize_utc_midnight(last_mark) - timedelta(days=2)
    return min(panel_last, mark_signal_day).date()


def resolve_signal_end_date(
    *,
    panel: Path,
    raw_dir: Path,
    execution_utc: time = time(1, 5),
    now: datetime | None = None,
) -> pd.Timestamp:
    import pandas as pd_mod

    resolved = _resolve_signal_end_date_utc(
        panel=panel,
        raw_dir=raw_dir,
        execution_utc=execution_utc,
        now=now,
    )
    return pd_mod.Timestamp(resolved, tz="UTC")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--panel",
        type=Path,
        default=PROJECT_ROOT / "data/processed/panel_daily.csv",
    )
    parser.add_argument(
        "--raw-dir",
        type=Path,
        default=PROJECT_ROOT / "data/raw/bitget_derivatives/merged_oos_20261112",
    )
    parser.add_argument("--execution-utc", default="01:05")
    parser.add_argument("--now", default=None)
    args = parser.parse_args(argv)
    try:
        hour, minute = (int(part) for part in str(args.execution_utc).split(":", 1))
        execution_utc = time(hour, minute)
    except ValueError as exc:
        parser.error(f"--execution-utc must be HH:MM: {exc}")
    try:
        now = (
            datetime.fromisoformat(str(args.now).replace("Z", "+00:00"))
            if args.now
            else None
        )
        resolved = _resolve_signal_end_date_utc(
            panel=args.panel,
            raw_dir=args.raw_dir,
            execution_utc=execution_utc,
            now=now,
        )
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(resolved.isoformat())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
