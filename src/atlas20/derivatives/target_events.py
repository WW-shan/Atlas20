"""Semantic equality for replayed targets. File and receipt hashes stay exact."""

from __future__ import annotations

from collections.abc import Mapping
import io
from pathlib import Path

import numpy as np
import pandas as pd

from atlas20.derivatives.live_chain import manifest_targets_hash_issue


TARGET_COLUMNS = [
    "signal_date", "execution_hint", "asset", "side", "target_weight",
    "target_notional_per_1k", "change_weight", "change_notional_per_1k", "action",
]

# A weight error of 1e-11 represents 1e-8 per 1,000. Compare differences
# directly: rounding both sides first creates a discontinuity at every tie.
_RTOL = 1e-12
_ATOL = {
    "target_weight": 1e-11,
    "change_weight": 1e-11,
    "target_notional_per_1k": 1e-8,
    "change_notional_per_1k": 1e-8,
}
_NOTIONALS = {"target_notional_per_1k", "change_notional_per_1k"}


def read_committed_targets(path: Path, manifest: Mapping[str, object]) -> tuple[bytes, pd.DataFrame]:
    """Hash, parse and retain the very same bytes, including CSV spelling."""

    content = path.read_bytes()
    if not manifest.get("targets_sha256"):
        raise ValueError("manifest is missing targets_sha256")
    issue = manifest_targets_hash_issue(manifest, path, content=content)
    if issue:
        raise ValueError(issue)
    frame = parse_target_csv(content)
    normalize_target_events(frame)
    return content, frame


def parse_target_csv(content: bytes) -> pd.DataFrame:
    """Round-trip decimal numbers with Python's binary64 parser."""

    frame = pd.read_csv(
        io.BytesIO(content), dtype={"asset": str}, keep_default_na=False,
        converters={name: float for name in _ATOL}, skip_blank_lines=False,
    )
    # A leading extra CSV field can otherwise silently become the index.
    if not isinstance(frame.index, pd.RangeIndex) or b"\x00" in content:
        raise ValueError("malformed target ledger CSV")
    return frame


def append_target_rows(prefix: bytes, appended: pd.DataFrame) -> str:
    """Serialize only new rows. Preserve CRLF, quoting and all original digits."""

    text = prefix.decode("utf-8")
    if appended.empty:
        return text
    newline = "\r\n" if "\r\n" in text else "\n"
    if not text.endswith(("\r", "\n")):
        text += newline
    tail: str = appended.to_csv(index=False, header=False, lineterminator=newline)
    return text + tail


def normalize_target_events(frame: pd.DataFrame, *, allow_weights_only: bool = False) -> pd.DataFrame:
    """Validate the signed schema without rounding or dropping any events."""

    required = set(TARGET_COLUMNS)
    if allow_weights_only and _NOTIONALS.isdisjoint(frame.columns):
        required -= _NOTIONALS
    if not frame.columns.is_unique or set(frame.columns) != required:
        raise ValueError(
            "target ledger columns are not the frozen schema: "
            f"missing={sorted(required.difference(frame.columns))}, "
            f"extra={sorted(set(frame.columns).difference(required))}"
        )
    normalized = frame.copy()
    for column in ("signal_date", "execution_hint"):
        times = pd.to_datetime(frame[column], utc=True, format="mixed", errors="coerce")
        if times.isna().any():
            raise ValueError(f"target ledger contains invalid {column}")
        # pandas can infer different time units from a CSV and a DatetimeIndex.
        normalized[column] = times.dt.as_unit("ns")
    days = normalized["signal_date"]
    if not days.eq(days.dt.normalize()).all():
        raise ValueError("target ledger signal_date must be midnight UTC")
    for column in ("asset", "side", "action"):
        if not frame[column].map(lambda v: isinstance(v, str) and bool(v.strip())).all():
            raise ValueError(f"target ledger contains invalid {column}")
        normalized[column] = frame[column].astype(str)
    # Detect aliases that would collide downstream, but preserve the exact
    # asset identifier when matching the independent replay to the CSV.
    asset_keys = normalized["asset"].str.strip().str.lower()
    if normalized.assign(asset=asset_keys).duplicated(["signal_date", "asset"]).any():
        raise ValueError("target ledger contains duplicate signal_date/asset rows")
    if not normalized["side"].isin(["long", "short", "flat"]).all():
        raise ValueError("target ledger contains invalid side")
    if not normalized["action"].isin(["OPEN", "CLOSE", "INCREASE", "DECREASE", "HOLD"]).all():
        raise ValueError("target ledger contains invalid action")
    for column in _ATOL:
        if column not in required:
            continue
        values = pd.to_numeric(frame[column], errors="raise")
        if (frame[column].map(lambda v: isinstance(v, (bool, np.bool_))).any()
                or not np.isfinite(values.to_numpy(dtype=float)).all()):
            raise ValueError(f"target ledger contains a non-finite {column} or boolean")
        normalized[column] = values.astype(float)
    return normalized


def join_target_events(frozen: pd.DataFrame, replay: pd.DataFrame) -> pd.DataFrame:
    """Match validated rows one-to-one, with the frozen values as reference."""

    if set(frozen.columns) != set(replay.columns):
        raise ValueError("target ledger columns differ between frozen and replay")
    joined = frozen.merge(
        replay, on=["signal_date", "execution_hint", "asset"], how="outer",
        suffixes=("_frozen", "_replay"), indicator=True, validate="one_to_one",
    )
    checks = pd.DataFrame(index=joined.index)
    for name in ("side", "action"):
        checks[name] = joined[f"{name}_frozen"].eq(joined[f"{name}_replay"])
    for name, atol in _ATOL.items():
        if name in frozen:
            checks[name] = np.isclose(
                joined[f"{name}_replay"], joined[f"{name}_frozen"], rtol=_RTOL, atol=atol,
            )
    # An OPEN into even a tiny short is not the same event as a long or cash.
    checks["target_weight"] &= np.sign(joined["target_weight_frozen"]).eq(
        np.sign(joined["target_weight_replay"])
    )
    both = joined["_merge"].eq("both")
    joined["matches"] = both & checks.all(axis=1)
    joined["mismatched_fields"] = [
        list(checks.columns[~values]) if matched else []
        for matched, values in zip(both, checks.fillna(False).to_numpy(dtype=bool), strict=True)
    ]
    return joined
