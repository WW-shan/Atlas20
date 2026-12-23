"""Validate the frozen target ledger shared by execution, monitoring and reporting."""

from __future__ import annotations

from collections.abc import Mapping
import io
import json
from math import isclose, isfinite
from pathlib import Path
from typing import Any

import pandas as pd

from atlas20.derivatives.live_chain import live_execution_hint_for_signal, live_track_profile


def float_mapping_close(
    left: Mapping[str, Any], right: Mapping[str, Any], *,
    abs_tol: float = 1e-11, rel_tol: float = 1e-11,
) -> bool:
    """Compare live target values without moving, reversing or closing a leg.

    Both JSON and CSV can supply numeric strings. A boolean, an invalid
    number or a non-finite value is never evidence of a matching target.
    """

    if not isinstance(left, Mapping) or not isinstance(right, Mapping) or left.keys() != right.keys():
        return False
    for key, raw in left.items():
        if not isinstance(key, str) or not key or key != key.strip():
            return False
        other = right[key]
        if any(isinstance(x, bool) or not isinstance(x, (int, float, str)) for x in (raw, other)):
            return False
        try:
            a, b = float(raw), float(other)
        except (TypeError, ValueError, OverflowError):
            return False
        if not isfinite(a) or not isfinite(b) or (a > 0) != (b > 0) or (a < 0) != (b < 0):
            return False
        if not isclose(a, b, abs_tol=abs_tol, rel_tol=rel_tol):
            return False
    return True


def read_target_ledger(
    path: Path, *, content: bytes | None = None, require_execution: bool = True,
) -> pd.DataFrame:
    """Validate every event before selecting the newest one for live use."""

    try:
        frame = pd.read_csv(io.BytesIO(content) if content is not None else path)
    except FileNotFoundError as exc:
        raise SystemExit(f"targets file not found: {path}") from exc
    except (OSError, ValueError) as exc:
        raise SystemExit(f"targets file {path} is unreadable: {exc}") from exc
    required = {"signal_date", "asset", "target_weight"}
    if require_execution:
        required.update({"execution_hint", "change_weight", "action"})
    missing = sorted(required.difference(frame.columns))
    if missing:
        raise SystemExit(f"targets file {path} is missing columns: {missing}")
    if frame.empty:
        return frame
    for column in ("signal_date", "execution_hint"):
        if column not in frame:
            continue
        dates = pd.to_datetime(frame[column].astype(str), utc=True, format="ISO8601", errors="coerce")
        if dates.isna().any():
            raise SystemExit(f"targets file {path} contains an invalid {column}")
        frame[column] = dates
    if not frame["signal_date"].eq(frame["signal_date"].dt.normalize()).all():
        raise SystemExit(f"targets file {path} must use midnight UTC for signal_date")
    if "execution_hint" in frame:
        expected = frame["signal_date"].map(live_execution_hint_for_signal)
        mismatched = frame["execution_hint"] != expected
        if mismatched.any():
            row = mismatched.idxmax()
            raise SystemExit(
                f"targets file {path} must use the single T+1 01:05 UTC execution_hint "
                f"{expected[row].isoformat()}, got {frame.at[row, 'execution_hint'].isoformat()}"
            )
    assets = frame["asset"].astype(str).str.strip().str.lower()
    if frame["asset"].isna().any() or (assets == "").any():
        raise SystemExit(f"targets file {path} contains an empty asset")
    frame["asset"] = assets
    if frame.duplicated(["signal_date", "asset"]).any():
        raise SystemExit(f"targets file {path} has a duplicate asset on the same signal_date")
    for column in ("target_weight", "change_weight"):
        if column not in frame:
            continue
        parsed = pd.to_numeric(frame[column], errors="coerce")
        invalid = parsed.isna() | ~parsed.map(isfinite) | frame[column].map(lambda v: isinstance(v, bool))
        if invalid.any():
            rows = ", ".join(frame.loc[invalid, "asset"].astype(str).tolist())
            raise SystemExit(f"targets file {path} has a non-finite {column} for: {rows}")
        frame[column] = parsed.astype(float)
    if "side" in frame:
        sides = frame["side"].astype(str).str.strip().str.lower()
        expected_sides = frame["target_weight"].map(
            lambda weight: "long" if weight > 0 else "short" if weight < 0 else "flat"
        )
        if not sides.eq(expected_sides).all():
            raise SystemExit(f"targets file {path} has a side inconsistent with target_weight")
    return frame


def load_latest_targets(
    path: Path,
    *,
    content: bytes | None = None,
    fallback_signal_date: object | None = None,
) -> tuple[pd.Timestamp, pd.Timestamp, pd.DataFrame]:
    """Latest signal row-set from the OOS target ledger."""

    frame = read_target_ledger(path, content=content)
    if frame.empty:
        raw_fallback = fallback_signal_date
        if raw_fallback in (None, ""):
            sibling_manifest = Path(path).with_name("manifest.json")
            if sibling_manifest.is_file():
                try:
                    manifest_payload = json.loads(
                        sibling_manifest.read_text(encoding="utf-8")
                    )
                except (OSError, json.JSONDecodeError) as exc:
                    raise SystemExit(
                        f"manifest {sibling_manifest} could not be read: {exc}"
                    ) from exc
                if isinstance(manifest_payload, dict):
                    raw_fallback = manifest_payload.get("signal_end_date")
        if raw_fallback in (None, ""):
            latest = (pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=1)).normalize()
        else:
            try:
                parsed_fallback = pd.Timestamp(raw_fallback)
            except (TypeError, ValueError) as exc:
                raise SystemExit(
                    f"targets file {path} has invalid fallback signal date: {raw_fallback!r}"
                ) from exc
            if pd.isna(parsed_fallback):
                raise SystemExit(
                    f"targets file {path} has invalid fallback signal date: {raw_fallback!r}"
                )
            latest = (
                parsed_fallback.tz_localize("UTC")
                if parsed_fallback.tzinfo is None
                else parsed_fallback.tz_convert("UTC")
            ).normalize()
        expected_hint = pd.Timestamp(live_execution_hint_for_signal(latest))
        empty_book = frame.copy()
        empty_book["asset"] = empty_book["asset"].astype(str)
        empty_book["target_weight"] = empty_book["target_weight"].astype(float)
        empty_book["change_weight"] = empty_book["change_weight"].astype(float)
        return latest, expected_hint, empty_book
    latest = frame["signal_date"].max()
    book = frame.loc[frame["signal_date"] == latest].copy()
    return latest, pd.Timestamp(book["execution_hint"].iloc[0]), book


def require_target_direction(book: pd.DataFrame, spec: str) -> None:
    """Check signed legs before contract aliases can offset one another."""

    if live_track_profile(spec).long_only:
        if (book["target_weight"] < 0).any():
            raise SystemExit(f"long-only profile {spec} cannot take a negative target weight")
