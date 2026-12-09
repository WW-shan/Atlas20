"""Rebuild a missing historical READY snapshot from immutable historical rows.

This is an explicit, bounded recovery tool, not a daily stale-data bypass.
It never refreshes or overwrites the production panel/raw tree, and never
places an order. Bitget historical funding is fetched again solely to prove
that the retained settlement bytes still match the venue's history.
"""

# ruff: noqa: E402

from __future__ import annotations

import argparse
from datetime import date, datetime
import hashlib
import json
import math
from pathlib import Path
import shutil
import sys
from typing import Any

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_ROOT / "src"
for path in (PROJECT_ROOT, SRC_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from atlas20.derivatives.bitget import BitgetClient
from atlas20.derivatives.top50_readiness import (
    assess_selection,
    load_ready_top20_history,
    publish_readiness_payload,
    rank_current_candidates,
    select_executable_top50,
)
from scripts.run_top50_readiness import ReadinessSession, _assessment_kwargs


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _timestamp(value: object) -> pd.Timestamp:
    result = pd.Timestamp(value)
    if result.tzinfo is None:
        return result.tz_localize("UTC")
    return result.tz_convert("UTC")


def reverify_funding(
    *,
    client: Any,
    path: Path,
    coin_id: str,
    symbol: str,
    cutoff: pd.Timestamp,
    observed_at: pd.Timestamp,
    declared_interval_hours: float,
) -> tuple[pd.DataFrame, dict[str, Any], dict[str, Any]]:
    """Return cached funding through cutoff, with a new venue-history proof."""

    cached = pd.read_csv(path)
    required = {"symbol", "funding_time", "funding_rate"}
    if not required.issubset(cached.columns):
        raise ValueError(f"{coin_id} funding lacks {sorted(required)}")
    cached = cached.copy()
    cached["funding_time"] = pd.to_datetime(cached["funding_time"], utc=True, errors="raise")
    cached["funding_rate"] = pd.to_numeric(cached["funding_rate"], errors="raise")
    if not cached["funding_rate"].map(math.isfinite).all():
        raise ValueError(f"{coin_id} funding has a non-finite rate")
    if not cached["funding_time"].is_unique:
        raise ValueError(f"{coin_id} funding contains duplicate settlements")
    if cached["symbol"].astype(str).str.upper().nunique() != 1 or cached["symbol"].iloc[0].upper() != symbol:
        raise ValueError(f"{coin_id} funding symbol does not match {symbol}")
    cached = cached.loc[cached["funding_time"] <= cutoff].sort_values("funding_time")
    if cached.empty:
        raise ValueError(f"{coin_id} has no funding at the historical cutoff")
    venue = client.fetch_funding_history(symbol).copy()
    venue["funding_time"] = pd.to_datetime(venue["funding_time"], utc=True, errors="raise")
    venue["funding_rate"] = pd.to_numeric(venue["funding_rate"], errors="raise")
    venue = venue.loc[venue["funding_time"] <= cutoff]
    if venue.empty:
        raise ValueError(f"Bitget no longer returns {symbol} historical funding at cutoff")
    expected = cached.set_index("funding_time")["funding_rate"]
    actual = venue.set_index("funding_time")["funding_rate"]
    provider_first = pd.Timestamp(actual.index.min())
    overlap = expected.loc[expected.index >= provider_first]
    missing_tail = overlap.index.difference(actual.index)
    if not missing_tail.empty or overlap.empty:
        raise ValueError(
            f"Bitget history does not cover the cached tail for {coin_id}: "
            f"missing={list(missing_tail)}"
        )
    if len(overlap) == 1 and len(expected) > 1 and expected.index[0] < provider_first:
        raise ValueError(f"Bitget history has only one overlapping settlement for {coin_id}")
    actual = actual.loc[overlap.index]
    expected = overlap
    mismatch = [
        stamp for stamp, value in expected.items()
        if not math.isclose(float(value), float(actual.loc[stamp]), rel_tol=1e-12, abs_tol=1e-12)
    ]
    if mismatch:
        raise ValueError(f"Bitget history conflicts with cached settlement(s): {mismatch}")
    interval_row = client.fetch_funding_time(symbol)
    try:
        api_interval = float(interval_row["ratePeriod"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"Bitget returned no valid funding interval for {symbol}") from exc
    interval_matches = math.isclose(api_interval, declared_interval_hours, abs_tol=1e-9)
    if not interval_matches:
        raise ValueError(
            f"{symbol} venue funding interval {api_interval}h does not match "
            f"contract {declared_interval_hours}h"
        )
    request_time = getattr(client, "last_request_time_ms", None)
    verified_at = (
        pd.Timestamp(request_time, unit="ms", tz="UTC")
        if request_time is not None
        else observed_at
    )
    if verified_at > observed_at + pd.Timedelta(minutes=5):
        raise ValueError(f"{coin_id} venue response timestamp is after the recovery observation")
    cached.to_csv(path, index=False)
    last = pd.Timestamp(cached["funding_time"].max())
    rate = float(cached["funding_rate"].iloc[-1])
    publication = {
        "symbol": symbol,
        "funding_sha256": _sha256(path),
        "funding_last": str(last),
        "funding_rate": rate,
        "history_last": str(last),
        "history_request_time": verified_at.isoformat(),
        "history_rate_at_current_settlement": rate,
        "current_settlement_time": None,
        "current_funding_rate": None,
        "current_request_time": None,
        "latest_source": "history_reverification",
        "rate_relation": "match",
        "verified_at": verified_at.isoformat(),
        "publication_lag_seconds": (verified_at - last).total_seconds(),
        "observation_kind": "historical_reverification",
        "api_interval_hours": api_interval,
        "contract_interval_hours": declared_interval_hours,
        "interval_matches_contract": interval_matches,
        "reverified_overlap_rows": int(len(expected)),
        "reverified_first": str(expected.index.min()),
        "reverified_last": str(expected.index.max()),
        "older_cached_rows_outside_provider_window": int(
            (cached["funding_time"] < provider_first).sum()
        ),
        "current_funding_error": None,
    }
    manifest = {
        "symbol": symbol,
        "rows": int(len(cached)),
        "first": str(cached["funding_time"].min()),
        "last": str(last),
        "cached": False,
        "reverified_at": verified_at.isoformat(),
    }
    return cached, publication, manifest


def _copy_metadata(raw_dir: Path, output: Path) -> None:
    for name in ("contracts.json", "symbol_map.csv", "coverage.json"):
        source = raw_dir / name
        if not source.is_file():
            raise ValueError(f"missing immutable source input: {source}")
        shutil.copy2(source, output / name)


def recover(
    *,
    as_of: date,
    cutoff: pd.Timestamp,
    observed_at: pd.Timestamp,
    panel_path: Path,
    metadata_path: Path,
    raw_dir: Path,
    warmup_mark_dir: Path,
    warmup_market_dir: Path,
    output_dir: Path,
    previous_ready_dir: Path,
    config_path: Path = Path("config/base.yaml"),
    client: Any = None,
) -> dict[str, object]:
    """Build and publish one authenticated historical READY payload."""

    cutoff = _timestamp(cutoff)
    observed_at = _timestamp(observed_at)
    if as_of < date(2022, 1, 1):
        raise ValueError("recovery before the live research window is unsupported")
    if cutoff > observed_at:
        raise ValueError("historical cutoff is after the recovery observation")
    expected_cutoff = pd.Timestamp(as_of, tz="UTC") + pd.Timedelta(days=1, hours=1, minutes=5)
    if cutoff != expected_cutoff:
        raise ValueError(f"cutoff must be {expected_cutoff.isoformat()} for {as_of}")
    if output_dir.exists() and any(output_dir.iterdir()):
        raise ValueError(f"recovery output directory must be empty: {output_dir}")
    output_dir.mkdir(parents=True, exist_ok=True)
    frozen_raw = output_dir / "raw"
    (frozen_raw / "candles").mkdir(parents=True)
    (frozen_raw / "funding").mkdir()
    _copy_metadata(raw_dir, frozen_raw)
    client = client or BitgetClient()
    publication: dict[str, Any] = {}
    manifest: dict[str, Any] = {}
    symbol_map = pd.read_csv(frozen_raw / "symbol_map.csv")
    frozen_panel = output_dir / "panel_daily.csv"
    panel = pd.read_csv(panel_path)
    panel["date"] = pd.to_datetime(panel["date"], utc=True, errors="raise")
    panel = panel.loc[panel["date"] <= pd.Timestamp(as_of, tz="UTC")]
    if panel["date"].max() != pd.Timestamp(as_of, tz="UTC"):
        raise ValueError(f"panel does not reach {as_of}")
    panel.to_csv(frozen_panel, index=False)
    shutil.copy2(metadata_path, output_dir / "metadata.csv")
    ranked = rank_current_candidates(
        config_path=config_path,
        panel_path=frozen_panel,
        metadata_path=output_dir / "metadata.csv",
        as_of=as_of,
        limit=120,
    )
    selection = select_executable_top50(ranked, symbol_map, as_of=as_of)
    selected_ids = {member.coin_id for member in selection.members}
    for row in symbol_map.loc[symbol_map["coin_id"].isin(selected_ids)].to_dict("records"):
        coin_id = str(row["coin_id"])
        symbol = str(row["bitget_symbol"])
        for kind in ("mark", "market"):
            source = raw_dir / "candles" / f"{symbol}_{kind}.csv"
            if not source.is_file():
                raise ValueError(f"missing historical candle source: {source}")
            frame = pd.read_csv(source)
            frame["open_time"] = pd.to_datetime(frame["open_time"], utc=True, errors="raise")
            frame = frame.loc[frame["open_time"] <= cutoff.floor("h")]
            if frame.empty:
                raise ValueError(f"{symbol} has no {kind} candles at the historical cutoff")
            frame.to_csv(frozen_raw / "candles" / source.name, index=False)
        funding_path = frozen_raw / "funding" / f"{coin_id}.csv"
        shutil.copy2(raw_dir / "funding" / f"{coin_id}.csv", funding_path)
        _, publication[coin_id], manifest[coin_id] = reverify_funding(
            client=client,
            path=funding_path,
            coin_id=coin_id,
            symbol=symbol,
            cutoff=cutoff,
            observed_at=observed_at,
            declared_interval_hours=float(row["fund_interval"]),
        )
    (frozen_raw / "funding_publication.json").write_text(
        json.dumps({"version": 1, "observation_kind": "historical_reverification", "assets": publication}, indent=2, sort_keys=True) + "\n"
    )
    (frozen_raw / "funding_manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")

    reports_dir = output_dir / "reports"
    reports_dir.mkdir()
    session = ReadinessSession(
        project_root=PROJECT_ROOT,
        config_path=config_path,
        panel_path=frozen_panel,
        metadata_path=output_dir / "metadata.csv",
        raw_dir=frozen_raw,
        warmup_mark_dir=warmup_mark_dir,
        warmup_market_dir=warmup_market_dir,
        symbol_map_path=frozen_raw / "symbol_map.csv",
        state_path=output_dir / "state.json",
        reports_dir=reports_dir,
        lock_path=output_dir / "execution.lock",
        oos_start=pd.Timestamp("2026-09-01", tz="UTC"),
        warmup_start=pd.Timestamp("2022-01-01", tz="UTC"),
        warmup_end=pd.Timestamp("2026-09-21", tz="UTC"),
    )
    payload, blocked = assess_selection(
        **_assessment_kwargs(session, selection=selection, now=cutoff)
    )
    if blocked or not payload.get("ready"):
        raise ValueError(f"historical Top50 is not READY: {sorted(blocked)}")
    payload["generated_at"] = observed_at.isoformat()
    payload["recovery"] = {
        "kind": "historical_snapshot_reconstruction",
        "signal_as_of": as_of.isoformat(),
        "information_cutoff": cutoff.isoformat(),
        "recovered_at": observed_at.isoformat(),
        "contemporaneous_ready_published": False,
        "funding_observation": "bitget_history_reverified_at_recovery",
        "inputs": {
            "panel_daily.csv": _sha256(frozen_panel),
            "metadata.csv": _sha256(output_dir / "metadata.csv"),
            "symbol_map.csv": _sha256(frozen_raw / "symbol_map.csv"),
        },
    }
    audit_payload = payload.get("audit_detail")
    if not isinstance(audit_payload, dict):
        raise ValueError("recovery has no full data audit")
    publish_payload = {key: value for key, value in payload.items() if key != "audit_detail"}
    paths = publish_readiness_payload(
        reports_dir=reports_dir,
        payload=publish_payload,
        audit_payload=audit_payload,
    )
    archived = paths["ready_history"]
    archived_payload = json.loads(archived.read_text(encoding="utf-8"))
    fingerprint = archived_payload.get("fingerprint")
    if not isinstance(fingerprint, str) or not fingerprint.startswith("sha256:"):
        raise ValueError("published historical READY has no valid fingerprint")
    current = reports_dir / "latest_ready.json"
    # Keep all authenticated earlier snapshots so the normal binder can replay
    # every event leading up to the recovery day. Do not overwrite any of them.
    destination_ready = previous_ready_dir
    for path in sorted(destination_ready.glob("*.json")):
        shutil.copy2(path, reports_dir / "ready" / path.name)
    if (destination_ready / archived.name).exists():
        raise ValueError(f"refusing to replace an existing historical READY: {archived.name}")
    shutil.copy2(archived, destination_ready / archived.name)
    # Never leave a recovered historical date as the current executable pointer.
    shutil.copy2(previous_ready_dir.parent / "latest_ready.json", current)
    shutil.copy2(previous_ready_dir.parent / "latest.json", reports_dir / "latest.json")
    ready, history = load_ready_top20_history(current)
    if ready.as_of <= as_of:
        raise ValueError("current READY pointer must stay newer than the recovered day")
    if as_of not in history:
        raise ValueError("recovered READY is not visible to the historical binder")
    return {
        "as_of": as_of.isoformat(),
        "ready_path": str(destination_ready / archived.name),
        "fingerprint": fingerprint,
        "recovery": payload["recovery"],
        "top20": [member.coin_id for member in selection.members[:20]],
        "audit_checks": payload["audit"]["summary"]["checks"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--as-of", required=True)
    parser.add_argument("--panel", type=Path, required=True)
    parser.add_argument("--metadata", type=Path, required=True)
    parser.add_argument("--raw-dir", type=Path, required=True)
    parser.add_argument("--warmup-mark-dir", type=Path, required=True)
    parser.add_argument("--warmup-market-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--previous-ready-dir", type=Path, required=True)
    parser.add_argument("--observed-at", default=None)
    args = parser.parse_args(argv)
    as_of = date.fromisoformat(args.as_of)
    observed_at = (
        _timestamp(datetime.fromisoformat(args.observed_at.replace("Z", "+00:00")))
        if args.observed_at
        else pd.Timestamp.now(tz="UTC")
    )
    result = recover(
        as_of=as_of,
        cutoff=pd.Timestamp(as_of, tz="UTC") + pd.Timedelta(days=1, hours=1, minutes=5),
        observed_at=observed_at,
        panel_path=args.panel,
        metadata_path=args.metadata,
        raw_dir=args.raw_dir,
        warmup_mark_dir=args.warmup_mark_dir,
        warmup_market_dir=args.warmup_market_dir,
        output_dir=args.output_dir,
        previous_ready_dir=args.previous_ready_dir,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
