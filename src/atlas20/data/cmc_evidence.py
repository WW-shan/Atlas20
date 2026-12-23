"""Fetch-ordered CMC evidence shared by the chain, gap and native OHLCV audits.

An audit needs the original zero supply, the source filename, and sometimes a
complete candle. None can be inferred from the rankable market cap in the panel.
Keep one projection per UTC day and a small integrity record per input file.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field
import json
from math import isfinite
import os
from pathlib import Path
from typing import Any, NamedTuple

from atlas20.data.cache_merge import fetch_ordered
from atlas20.data.coinmarketcap import cmc_number, cmc_utc_day
from atlas20.data.raw_windows import Window, window_slot


def audit_cache_path() -> Path:
    """Keep the CLI cache across systemd PrivateTmp runs and outside data/."""
    override = os.environ.get("ATLAS20_CMC_AUDIT_CACHE_PATH")
    if override:
        return Path(override)
    root = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return root / "atlas20" / "cmc-audit"


class RawCap(NamedTuple):
    source: str
    close: float
    cap: float
    supply: float


@dataclass
class CmcEvidence:
    corrupt: list[str] = field(default_factory=list)
    empty: list[str] = field(default_factory=list)
    # Latest actual open date per nonempty file, independent of the request bounds.
    windows: dict[str, int | None] = field(default_factory=dict)
    caps: dict[int, RawCap] = field(default_factory=dict)
    candles: dict[int, tuple[float, ...]] = field(default_factory=dict)

    def extend(self, paths: list[Path]) -> None:
        # Only project numeric columns for winners of this suffix. No daily
        # timestamp objects, DataFrames, or duplicate histories are retained.
        caps: dict[int, tuple[str, dict[str, Any]]] = {}
        candles: dict[int, dict[str, Any]] = {}
        for path in paths:
            try:
                payload = json.loads(path.read_bytes())
            except (ValueError, OSError):
                self.corrupt.append(path.name)
                continue
            if not payload:
                self.empty.append(path.name)
                continue
            # Some historical diagnostic captures wrap their quotes in a dict.
            rows = payload.get("quotes") if isinstance(payload, dict) else payload
            if not isinstance(rows, list):
                self.corrupt.append(path.name)
                continue
            latest = None
            for row in rows:
                if not isinstance(row, dict):
                    continue
                opened = row.get("timeOpen")
                stamp = opened or row.get("timeClose")
                day = cmc_utc_day(stamp) if isinstance(stamp, str) else None
                if day is None:
                    continue
                if opened and (latest is None or day > latest):
                    latest = day
                quote = row.get("quote")
                if not isinstance(quote, dict):
                    continue
                # Assignment replaces even a larger prior cap with zero/null.
                caps[day] = path.name, quote
                if opened and isinstance(payload, list):
                    close = cmc_number(quote.get("close"))
                    if isfinite(close) and close > 0:
                        candles[day] = quote
            self.windows[path.name] = latest
            del rows, payload
        for day, (name, quote) in caps.items():
            self.caps[day] = RawCap(
                name, cmc_number(quote.get("close")), cmc_number(quote.get("marketCap")),
                cmc_number(quote.get("circulatingSupply")),
            )
        for day, quote in candles.items():
            self.candles[day] = tuple(cmc_number(quote.get(k)) for k in ("open", "high", "low", "close", "volume"))


def load_cmc_evidence(paths: Collection[Path], *, cache_path: Path | None = None) -> CmcEvidence:
    """Read one id's exact file set. Only an unchanged ordered prefix is reusable.

    A configured cache path names a namespace of per-coin slots beside the
    old monolithic JSON. Library calls without a path use bounded memory only.
    """
    if not paths:
        return CmcEvidence()
    ordered = fetch_ordered(paths)
    manifest = [Window.from_path(path) for path in ordered]
    directory = ordered[0].parent
    key = ordered[0].stem.partition("_")[0]
    cache_dir = cache_path.with_name(cache_path.name + ".d") if cache_path is not None else None
    slot = window_slot(directory, key, "cmc-audit-v1", cache_dir)
    offset, saved = slot.read_prefix(manifest) if slot else (0, None)
    evidence = CmcEvidence()
    if saved is not None:
        evidence.empty, evidence.windows, caps, candles = saved
        evidence.caps = {int(k): RawCap(*v) for k, v in caps.items()}
        evidence.candles = {int(k): tuple(v) for k, v in candles.items()}
    if offset < len(ordered):
        evidence.extend(ordered[offset:])
        if manifest != sorted(Window.from_path(path) for path in ordered):
            raise RuntimeError(f"CMC windows changed while auditing {directory} for {key}")
        if slot and not evidence.corrupt:
            slot.save(manifest, (evidence.empty, evidence.windows, evidence.caps, evidence.candles))
    return evidence
