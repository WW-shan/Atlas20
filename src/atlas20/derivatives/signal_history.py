"""Freeze the 23:00 UTC eligibility input separately from execution candles."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
import hashlib
import json
import re
from typing import Any

import numpy as np
import pandas as pd


def _digest(payload: object) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return "sha256:" + hashlib.sha256(encoded.encode()).hexdigest()


def _ready_pin(row: object) -> dict[str, Any]:
    if not isinstance(row, dict) or not row.get("source_sha256") or not row.get("fingerprint"):
        raise ValueError("invalid historical READY snapshot")
    # An archive and latest_ready.json can name the same authenticated bytes.
    return {key: value for key, value in row.items() if key != "source"}


def _ready_pins(history: object) -> dict[str, dict[str, Any]]:
    if history is None:
        return {}
    if not isinstance(history, dict) or not isinstance(history.get("snapshots"), list):
        raise ValueError("invalid historical READY evidence")
    pins: dict[str, dict[str, Any]] = {}
    for row in history["snapshots"]:
        pin = _ready_pin(row)
        day = str(pin.get("as_of") or "")
        if not day or day in pins or date.fromisoformat(day).isoformat() != day:
            raise ValueError(f"invalid or duplicate historical READY snapshot for {day}")
        pins[day] = pin
    if not pins or history.get("coverage_start") != min(pins) or history.get("coverage_end") != max(pins):
        raise ValueError("invalid historical READY coverage")
    return pins


def check_history_window(
    manifest: Mapping[str, Any], *, spec: str, trial: str, start: pd.Timestamp,
    warmup_start: pd.Timestamp, end: pd.Timestamp, ready_history: object,
) -> pd.Timestamp:
    """The last event can precede the last committed signal by many weeks."""

    through = str(manifest.get("signal_end_date") or "")
    cutoff = pd.to_datetime(through, utc=True, errors="coerce")
    if (
        manifest.get("tracked_spec") != spec or manifest.get("signal_trial_id", spec) != trial
        or pd.isna(cutoff) or through != str(cutoff.date())
        or manifest.get("index_end_date") != through
        or pd.to_datetime(manifest.get("end_date"), utc=True) != cutoff
        or pd.to_datetime(manifest.get("start"), utc=True) != start
        or pd.to_datetime(manifest.get("warmup_start"), utc=True) != warmup_start
        or not start <= cutoff <= end
    ):
        raise ValueError("historical target manifest has an inconsistent track or signal window")
    previous = _ready_pins(manifest.get("executable_universe_history"))
    current = _ready_pins(ready_history)
    if previous or manifest.get("executable_universe") is not None:
        if previous.get(through) != _ready_pin(manifest.get("executable_universe")):
            raise ValueError("historical READY end snapshot is inconsistent")
    if previous != {day: pin for day, pin in current.items() if day <= through}:
        raise ValueError("historical READY membership or coverage was restated")
    return cutoff


def _inventory_symbols(files: object, fingerprint: object, *, kind: str) -> set[str]:
    if not files or not isinstance(files, dict):
        raise ValueError(f"invalid historical {kind} inventory")
    pattern = (
        r"candles/([^/]+)_mark[.]csv" if kind == "warmup mark"
        else r"(?:execution|warmup)/candles/([^/]+)_market[.]csv"
    )
    symbols = set()
    for name, digest in files.items():
        match = re.fullmatch(pattern, name)
        if not match or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError(f"invalid historical {kind} file entry")
        symbols.add(match.group(1))
    payload = "\n".join(f"{name}\0{value}" for name, value in sorted(files.items()))
    if "sha256:" + hashlib.sha256(payload.encode()).hexdigest() != fingerprint:
        raise ValueError(f"invalid historical {kind} fingerprint")
    return symbols


def _legacy_unmapped_symbols(manifest: Mapping[str, Any], symbols: set[str]) -> set[str]:
    """Only infer absence from a complete, previously committed map inventory.

    The warmup loader records every mapped symbol, including those without a
    file. A known symbol with unknown daily coverage gets a strict replay.
    Neither absence from the target CSV nor a later READY promotion is proof.
    """

    files = manifest.get("warmup_mark_files")
    missing = manifest.get("warmup_missing_symbols")
    if not manifest.get("warmup_raw_dir") or not files or not isinstance(missing, list):
        return set()
    count = manifest.get("warmup_mark_file_count")
    if not isinstance(files, dict) or type(count) is not int or len(files) != count:
        raise ValueError("invalid historical warmup mark inventory")
    known = _inventory_symbols(files, manifest.get("warmup_data_fingerprint"), kind="warmup mark")
    if (any(not isinstance(symbol, str) or not symbol for symbol in missing)
            or len(set(missing)) != len(missing) or known.intersection(missing)):
        raise ValueError("invalid historical warmup missing symbols")
    known.update(missing)
    # Both inventories used the same symbol map. Market files can disprove
    # absence from that map, but cannot establish any day's mark availability.
    market = manifest.get("market_fill_files")
    market_fp = manifest.get("market_fill_fingerprint")
    if market or market_fp:
        if not _inventory_symbols(market, market_fp, kind="market fill").issubset(known):
            raise ValueError("historical market fill inventory contradicts the warmup symbol map")
    return symbols - known


def signal_mark_inputs(
    marks: Mapping[str, pd.DataFrame], symbol_map: pd.DataFrame, *,
    warmup_start: pd.Timestamp, end: pd.Timestamp, previous: Mapping[str, Any] | None,
    cutoff: pd.Timestamp | None,
) -> tuple[dict[str, pd.DataFrame], dict[str, dict[str, str]], str | None]:
    """Apply a prior eligibility mask before selecting longs or shorts.

    Each asset uses one bit per UTC day in chronological order, starting at
    warmup_start. No bit in the frozen interval may change. In particular, a
    newly mapped coin has zero past bits even if its CSV now spans years.
    Execution, gap checks and fill accounting still use the full raw trees.
    """

    calendar = pd.date_range(warmup_start, end, freq="D") + pd.Timedelta(hours=23)
    mapped = symbol_map.dropna(subset=["bitget_symbol"])
    symbols = {str(row.coin_id): str(row.bitget_symbol) for row in mapped.itertuples(index=False)}
    if len(symbols) != len(mapped) or not set(marks).issubset(symbols):
        raise ValueError("duplicate or missing historical signal symbol mapping")
    count = 0
    frozen: dict[str, dict[str, str]] = {}
    legacy_new: set[str] = set()
    placeholder = None
    if previous is not None:
        if cutoff is None:
            raise ValueError("missing historical signal cutoff")
        count = (cutoff - warmup_start).days + 1
        if "signal_mark_history" in previous:
            history = previous["signal_mark_history"]
            if (not isinstance(history, dict) or type(history.get("version")) is not int
                    or history.get("version") != 1
                    or history.get("first_day") != str(warmup_start.date())
                    or history.get("through") != str(cutoff.date())
                    or history.get("targets_sha256") != previous.get("targets_sha256")
                    or not isinstance(history.get("assets"), dict)
                    or _digest(history) != previous.get("signal_mark_history_fingerprint")):
                raise ValueError("invalid signal_mark_history commitment")
            frozen = history["assets"]
            placeholder = history.get("cash_placeholder_date")
            if placeholder is not None and (
                not isinstance(placeholder, str)
                or date.fromisoformat(placeholder).isoformat() != placeholder
                or not history["first_day"] <= placeholder <= history["through"]
            ):
                raise ValueError("invalid historical cash placeholder date")
            if not frozen or not set(frozen).issubset(marks):
                raise ValueError("historical signal mark asset is missing")
        elif "signal_mark_history_fingerprint" in previous:
            raise ValueError("missing signal_mark_history")
        else:
            legacy_new = _legacy_unmapped_symbols(previous, set(symbols.values()))

    inputs: dict[str, pd.DataFrame] = {}
    availability: dict[str, dict[str, str]] = {}
    for asset, frame in marks.items():
        present = calendar.isin(frame.index)
        # LS45/LS104 also use the set of loaded mark files to rank exit
        # funding. An asset can be a peer without a 23:00 bar of its own.
        peer_from = warmup_start
        if asset in frozen:
            evidence = frozen[asset]
            if not isinstance(evidence, dict) or evidence.get("bitget_symbol") != symbols[asset]:
                raise ValueError(f"historical signal symbol changed for {asset}")
            raw = evidence.get("available_23h_utc")
            if not isinstance(raw, str) or len(raw) != ((count + 7) // 8) * 2:
                raise ValueError(f"invalid historical mark mask for {asset}")
            bits = np.unpackbits(np.frombuffer(bytes.fromhex(raw), dtype=np.uint8))
            if len(bits) < count or bits[count:].any():
                raise ValueError(f"invalid historical mark padding for {asset}")
            expected = bits[:count].astype(bool)
            peer_day = evidence.get("funding_peer_from")
            if not isinstance(peer_day, str) or date.fromisoformat(peer_day).isoformat() != peer_day:
                raise ValueError(f"invalid historical funding peer date for {asset}")
            peer_from = pd.Timestamp(peer_day, tz="UTC")
            offset = (peer_from - warmup_start).days
            if not 0 <= offset <= count or expected[:offset].any():
                raise ValueError(f"inconsistent historical funding peer date for {asset}")
            lost = expected & ~present[:count]
            if lost.any():
                raise ValueError(f"lost historical signal mark for {asset} on {calendar[lost.argmax()].date()}")
            present[:count] = expected
        elif frozen or symbols[asset] in legacy_new:
            present[:count] = False
            peer_from = warmup_start + pd.Timedelta(days=count)
        availability[asset] = {
            "bitget_symbol": symbols[asset],
            "available_23h_utc": np.packbits(present).tobytes().hex(),
            "funding_peer_from": str(peer_from.date()),
        }
        inputs[asset] = frame.loc[calendar[present]]
    return inputs, availability, placeholder


def mark_history_commitment(
    availability: Mapping[str, Mapping[str, str]], *, warmup_start: pd.Timestamp, end: pd.Timestamp,
    targets_sha256: str, cash_placeholder_date: str | None,
) -> dict[str, Any]:
    history = {
        "version": 1,
        "first_day": str(warmup_start.date()),
        "through": str(end.date()),
        "targets_sha256": targets_sha256,
        "cash_placeholder_date": cash_placeholder_date,
        "assets": availability,
    }
    return {"signal_mark_history": history, "signal_mark_history_fingerprint": _digest(history)}
