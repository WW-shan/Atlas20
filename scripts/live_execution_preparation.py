"""Bind a successful pre-fill audit to the exact files used at execution time."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import argparse
import hashlib
import json
from pathlib import Path
import sys
from typing import Any, Mapping

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_ROOT / "src"
for _candidate_path in (PROJECT_ROOT, SRC_DIR):
    if str(_candidate_path) not in sys.path:
        sys.path.insert(0, str(_candidate_path))

from atlas20.derivatives.venues_public import SUPPORTED_VENUES  # noqa: E402
from atlas20.logging_utils import atomic_write_text, ensure_dir  # noqa: E402

VERSION = 1
_DEFAULT_WARMUP_MARK_DIR = Path("data/raw/bitget_derivatives/merged_20261009")
_DEFAULT_WARMUP_MARKET_DIR = Path("data/raw/bitget_derivatives/merged_market_20261009")


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def target_identity_sha256(
    manifest: Mapping[str, Any] | None, content: bytes | None, *, paper: bool
) -> str:
    """Bind both paper CLIs to exactly the same bytes, even without a manifest."""
    digest = str((manifest or {}).get("targets_sha256") or "")
    return digest or (_sha256(content) if paper and content is not None else "")


def _file_sha256_fast(path: Path) -> str:
    try:
        from atlas20.derivatives.data_audit import default_audit_cache

        return default_audit_cache().sha256(path)
    except Exception:  # noqa: BLE001
        h = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()


def _fingerprint_from_file_map(files: dict[str, Any]) -> str:
    payload = "\n".join(
        f"{name}\0{digest}" for name, digest in sorted(files.items())
    ).encode()
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def _verify_manifest_tree_files(
    *,
    files_map: dict[str, Any],
    root_by_prefix: dict[str, Path | None],
    label: str,
    symbol_map: pd.DataFrame | None = None,
) -> None:
    candle_type = "mark" if label == "warmup_data_fingerprint" else "market"
    if symbol_map is not None:
        from atlas20.derivatives.data import mapped_candle_files

        expected: set[str] = set()
        for tree_prefix, root in root_by_prefix.items():
            if root is None or not root.is_dir():
                raise ValueError(
                    f"{label} missing candle root for {tree_prefix}: {root}"
                )
            paths, _ = mapped_candle_files(root, symbol_map, candle_type=candle_type)
            expected.update(tree_prefix + str(path.relative_to(root)) for path in paths)
        if expected != files_map.keys():
            raise ValueError(
                f"{label} file set differs from mapped candles: "
                f"missing={sorted(expected - files_map.keys())}, extra={sorted(files_map.keys() - expected)}"
            )
    for rel_key, expected_digest in sorted(files_map.items()):
        prefix = next((p for p in root_by_prefix if rel_key.startswith(p)), None)
        root_dir = root_by_prefix.get(prefix) if prefix is not None else None
        if prefix is None or root_dir is None or not root_dir.is_dir():
            raise ValueError(f"{label} missing candle root for {rel_key}: {root_dir}")
        rel_path = Path(rel_key[len(prefix) :])
        if rel_path.parent != Path("candles") or not rel_path.name.endswith(
            f"_{candle_type}.csv"
        ):
            raise ValueError(f"{label} unexpected candle file: {rel_key}")
        resolved_file = root_dir / rel_path
        if not resolved_file.is_file():
            raise ValueError(
                f"{label} missing file referenced by manifest: {resolved_file}"
            )
        actual_digest = _file_sha256_fast(resolved_file)
        if actual_digest != str(expected_digest):
            raise ValueError(
                f"{label} file hash mismatch for {rel_key}: "
                f"manifest={expected_digest}, current={actual_digest}"
            )


def _timestamp(value: object, *, field: str) -> datetime:
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"prepared receipt has invalid {field}: {value!r}") from exc
    if moment.tzinfo is None:
        raise ValueError(f"prepared receipt {field} must include a timezone")
    return moment.astimezone(timezone.utc)


def _execution_day(prepared_at: datetime) -> str:
    # Explicit same-day recovery still belongs to today's completed UTC close.
    return prepared_at.date().isoformat()


def _commitments(
    targets_file: Path, manifest_file: Path, *, track: str, spec: str
) -> dict[str, str]:
    from atlas20.derivatives.live_chain import LIVE_TRACK_PROFILES

    targets = targets_file.read_bytes()
    manifest_bytes = manifest_file.read_bytes()
    manifest = json.loads(manifest_bytes)
    if not isinstance(manifest, dict):
        raise ValueError(f"manifest {manifest_file} is not a JSON object")
    profile = LIVE_TRACK_PROFILES.get(track)
    if profile is None or profile.spec != spec or manifest.get("tracked_spec") != spec:
        raise ValueError("prepared track/spec does not match the selected manifest")
    requires_market = (
        profile.manifest_top_level.get("fill_price_source") == "bitget_market_1h_open"
    )
    if manifest.get("data_audit_passed") is not True:
        raise ValueError("cannot prepare without a passed data audit")
    signal_end = str(manifest.get("signal_end_date") or "")
    if not signal_end or manifest.get("index_end_date") != signal_end:
        raise ValueError(
            "cannot prepare without matching manifest signal_end_date and index_end_date"
        )
    execution_day = (date.fromisoformat(signal_end) + timedelta(days=1)).isoformat()
    targets_hash = _sha256(targets)
    if manifest.get("targets_sha256") != targets_hash:
        raise ValueError("manifest targets_sha256 does not match the prepared targets")
    fingerprint = str(manifest.get("data_fingerprint") or "")
    if (
        not fingerprint.startswith("sha256:")
        or len(fingerprint) != 71
        or any(c not in "0123456789abcdef" for c in fingerprint[7:])
    ):
        raise ValueError("cannot prepare without manifest data_fingerprint")
    commitments: dict[str, str] = {
        "targets_sha256": targets_hash,
        "manifest_sha256": _sha256(manifest_bytes),
        "data_fingerprint": fingerprint,
        "signal_end_date": signal_end,
        "execution_day": execution_day,
    }

    symbol_map = None
    if profile.long_only:
        raw_root = manifest.get("raw_dir")
        if not isinstance(raw_root, str) or not raw_root:
            raise ValueError("manifest raw_dir is missing for the candle mapping")
        map_path = Path(raw_root) / "symbol_map.csv"
        try:
            symbol_map = pd.read_csv(map_path)
        except (OSError, ValueError) as exc:
            raise ValueError(
                f"cannot verify mapped candles without {map_path}"
            ) from exc

    warmup_fp = manifest.get("warmup_data_fingerprint")
    warmup_files = manifest.get("warmup_mark_files")
    count = manifest.get("warmup_mark_file_count")
    if requires_market or warmup_fp or warmup_files or count:
        if not isinstance(warmup_files, dict) or not warmup_files:
            raise ValueError("manifest warmup_mark_files is missing or empty")
        if count is not None and (type(count) is not int or count != len(warmup_files)):
            raise ValueError(
                "manifest warmup_mark_file_count does not match warmup_mark_files"
            )
        if _fingerprint_from_file_map(warmup_files) != warmup_fp:
            raise ValueError(
                "manifest warmup_data_fingerprint does not match warmup_mark_files"
            )
        _verify_manifest_tree_files(
            files_map=warmup_files,
            root_by_prefix={
                "": Path(manifest.get("warmup_raw_dir") or _DEFAULT_WARMUP_MARK_DIR)
            },
            label="warmup_data_fingerprint",
            symbol_map=symbol_map,
        )
        commitments["warmup_data_fingerprint"] = str(warmup_fp)

    market_fp = manifest.get("market_fill_fingerprint")
    raw_prov = manifest.get("market_fill_provenance")
    prov = raw_prov if isinstance(raw_prov, dict) else {}
    market_files = manifest.get("market_fill_files", prov.get("files"))
    if (
        requires_market
        or market_fp
        or market_files
        or manifest.get("fill_price_source") == "bitget_market_1h_open"
    ):
        if not isinstance(market_files, dict) or not market_files:
            raise ValueError("manifest market_fill_files is missing or empty")
        if _fingerprint_from_file_map(market_files) != market_fp:
            raise ValueError(
                "manifest market_fill_fingerprint does not match market_fill_files"
            )
        if requires_market:
            for tree in ("execution/", "warmup/"):
                if not any(key.startswith(tree) for key in market_files):
                    raise ValueError(
                        f"manifest market_fill_files has no {tree} candles"
                    )
        execution = (
            manifest.get("market_raw_dir")
            or prov.get("execution_dir")
            or manifest.get("raw_dir")
        )
        warmup = manifest.get("warmup_market_raw_dir") or prov.get("warmup_dir")
        roots: dict[str, Path | None] = {
            "execution/": Path(execution) if execution else None,
            "warmup/": Path(warmup or _DEFAULT_WARMUP_MARKET_DIR),
        }
        if not requires_market:
            roots[""] = roots["execution/"]
        _verify_manifest_tree_files(
            files_map=market_files,
            root_by_prefix=roots,
            label="market_fill_fingerprint",
            symbol_map=symbol_map,
        )
        commitments["market_fill_fingerprint"] = str(market_fp)

    return commitments


def publish_preparation(
    *,
    receipt_path: Path,
    targets_file: Path,
    manifest_file: Path,
    track: str,
    spec: str,
    prepared_at: str | datetime,
    venue: str = "bitget",
) -> dict[str, Any]:
    if venue not in SUPPORTED_VENUES:
        raise ValueError(f"unsupported preparation venue: {venue}")
    # This command accepts a destination independently of the trading CLI.
    # Check the receipt and Bitget's adjacent publication against the same roles.
    from atlas20.derivatives.live_chain import live_track_profile
    from scripts.plan_live_execution import check_artifact_paths, venue_paths

    try:
        profile = live_track_profile(spec)
    except ValueError:
        # An ad-hoc preparation may not claim a registered live directory.
        report_dir = Path()
    else:
        _, report_dir = venue_paths(
            profile,
            argparse.Namespace(venue=venue, paper_sim=False, output_dir=None),
        )
    destinations = {
        "prepared_receipt": receipt_path,
        "targets_file": targets_file,
        "manifest_file": manifest_file,
    }
    if venue == "bitget":
        destinations["handoff"] = receipt_path.with_name("capital_handoff.json")
    check_artifact_paths(destinations, selected_venue=venue, report=report_dir)
    moment = _timestamp(prepared_at, field="prepared_at")
    commitments = _commitments(targets_file, manifest_file, track=track, spec=spec)
    if commitments["execution_day"] != _execution_day(moment):
        raise ValueError(
            "prepared signal does not belong to the next scheduled execution day: "
            f"signal={commitments['execution_day']}, clock={_execution_day(moment)}"
        )
    payload: dict[str, Any] = {
        "version": VERSION,
        "status": "prepared",
        "track": track,
        "spec": spec,
        "prepared_at": moment.isoformat(),
        **commitments,
    }
    if venue != "bitget":
        payload["venue"] = venue
    payload["receipt_sha256"] = _sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )
    ensure_dir(receipt_path.parent)
    atomic_write_text(
        receipt_path, json.dumps(payload, indent=2, sort_keys=True) + "\n"
    )
    if venue != "bitget":
        return payload
    publish_capital_handoff(
        handoff_path=receipt_path.with_name("capital_handoff.json"),
        track=track,
        spec=spec,
        as_of_utc=moment.isoformat(),
        targets_file=targets_file,
        manifest_file=manifest_file,
        prepared_receipt_path=receipt_path,
        prepared_doc=payload,
    )
    return payload


def build_capital_handoff_payload(
    *,
    live_dir: Path,
    track: str | None = None,
    spec: str | None = None,
    as_of_utc: str | None = None,
    targets_file: Path | None = None,
    manifest_file: Path | None = None,
    panel_path: Path | None = None,
    prepared_receipt_path: Path | None = None,
    state_file: Path | None = None,
    prepared_doc: Mapping[str, Any] | None = None,
    active_latest_doc: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Assemble Schema 1.0 Idle-Cash Arbitrage Handoff payload at 08:18 or 09:05."""

    from atlas20.api.data_access.live_dashboard import handoff_funnel
    from atlas20.derivatives.capital_handoff import read_handoff_state, resolve_profile

    profile_name, profile = resolve_profile(track, spec)
    signal_dir = live_dir.parent / profile.signal_dir.name
    now = (
        _timestamp(as_of_utc, field="as_of_utc")
        if as_of_utc
        else datetime.now(timezone.utc)
    )
    manifest = manifest_file or signal_dir / "manifest.json"
    targets = targets_file or signal_dir / "oos_targets.csv"
    state = read_handoff_state(
        now=now,
        track=profile_name,
        live_dir=live_dir,
        manifest_path=manifest,
        targets_path=targets,
        prepared_path=prepared_receipt_path,
        state_file=state_file,
        prepared_doc=prepared_doc,
        active_latest_doc=active_latest_doc,
    )
    root = live_dir.resolve().parent.parent
    panel = panel_path or root / "data" / "processed" / "panel_daily.csv"
    funnel = handoff_funnel(
        state,
        project_root=root,
        panel_path=panel,
        metadata_path=panel.with_name("metadata.csv"),
        manifest_path=manifest,
        targets_path=targets,
    )
    return state.payload(funnel)


def publish_capital_handoff(
    *,
    handoff_path: Path,
    track: str | None = None,
    spec: str | None = None,
    as_of_utc: str | None = None,
    targets_file: Path | None = None,
    manifest_file: Path | None = None,
    panel_path: Path | None = None,
    prepared_receipt_path: Path | None = None,
    state_file: Path | None = None,
    prepared_doc: Mapping[str, Any] | None = None,
    active_latest_doc: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build and atomically write capital_handoff.json alongside prepared/latest."""

    from atlas20.derivatives.capital_handoff import (
        publication_generation,
        publication_inputs,
        publish_handoff_documents,
        resolve_profile,
    )

    selected_track, _ = resolve_profile(track, spec)
    root = handoff_path.parent.resolve().parent.parent
    inputs = publication_inputs(
        selected_track,
        handoff_path.parent,
        root,
        root / "data",
        manifest=manifest_file,
        targets=targets_file,
        prepared=prepared_receipt_path,
        state_file=state_file,
        panel=panel_path,
    )
    if handoff_path.resolve() in {path.resolve() for path in inputs}:
        raise ValueError("handoff output overlaps a source receipt")
    generation = publication_generation(*inputs, handoff_path)
    handoff = build_capital_handoff_payload(
        live_dir=handoff_path.parent,
        track=track,
        spec=spec,
        as_of_utc=as_of_utc,
        targets_file=targets_file,
        manifest_file=manifest_file,
        panel_path=panel_path,
        prepared_receipt_path=prepared_receipt_path,
        state_file=state_file,
        prepared_doc=prepared_doc,
        active_latest_doc=active_latest_doc,
    )
    publish_handoff_documents(generation, handoff_path, handoff)
    return handoff


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receipt", required=True, type=Path)
    parser.add_argument("--targets-file", required=True, type=Path)
    parser.add_argument("--manifest-file", required=True, type=Path)
    parser.add_argument("--track", required=True)
    parser.add_argument("--spec", required=True)
    parser.add_argument("--venue", choices=SUPPORTED_VENUES, default="bitget")
    parser.add_argument("--prepared-at", default=None)
    args = parser.parse_args(argv)
    payload = publish_preparation(
        receipt_path=args.receipt,
        targets_file=args.targets_file,
        manifest_file=args.manifest_file,
        track=args.track,
        spec=args.spec,
        venue=args.venue,
        prepared_at=args.prepared_at or datetime.now(timezone.utc),
    )
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0


def require_preparation(
    *,
    receipt_path: Path,
    targets_file: Path,
    manifest_file: Path,
    track: str,
    spec: str,
    execution_day: str | date,
    allow_manual_catchup: bool = False,
    venue: str = "bitget",
) -> dict[str, Any]:
    """Require exact pre-fill inputs; only explicit manual runs may prepare late."""

    try:
        payload = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(
            f"prepared receipt is unavailable or invalid: {receipt_path}: {exc}"
        ) from exc
    if not isinstance(payload, dict):
        raise ValueError("prepared receipt is not a JSON object")
    expected_day = (
        execution_day.isoformat()
        if isinstance(execution_day, date)
        else str(execution_day)
    )
    if (
        type(payload.get("version")) is not int
        or payload["version"] != VERSION
        or payload.get("status") != "prepared"
    ):
        raise ValueError("prepared receipt has the wrong version or status")
    if venue not in SUPPORTED_VENUES or payload.get("venue", "bitget") != venue:
        raise ValueError("prepared receipt venue does not match the live executor")
    if payload.get("track") != track or payload.get("spec") != spec:
        raise ValueError("prepared receipt track/spec does not match the live executor")
    if payload.get("execution_day") != expected_day:
        raise ValueError(
            f"prepared receipt execution_day={payload.get('execution_day')} != {expected_day}"
        )
    actual = _commitments(targets_file, manifest_file, track=track, spec=spec)
    for key, expected_value in actual.items():
        if payload.get(key) != expected_value:
            raise ValueError(
                f"prepared receipt {key} does not match the current frozen inputs"
            )
    for extra_key in ("warmup_data_fingerprint", "market_fill_fingerprint"):
        if extra_key in payload and extra_key not in actual:
            raise ValueError(
                f"prepared receipt {extra_key} does not match the current frozen inputs"
            )
    unsigned = {key: value for key, value in payload.items() if key != "receipt_sha256"}
    expected_hash = _sha256(
        json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )
    if payload.get("receipt_sha256") != expected_hash:
        raise ValueError("prepared receipt receipt_sha256 is invalid")
    prepared_at = _timestamp(payload.get("prepared_at"), field="prepared_at")
    if prepared_at.date().isoformat() != expected_day:
        raise ValueError(
            "prepared receipt prepared_at is outside its UTC execution day"
        )
    execution_at = datetime.combine(
        date.fromisoformat(expected_day), datetime.min.time(), tzinfo=timezone.utc
    ) + timedelta(hours=1, minutes=5)
    if prepared_at > execution_at and not allow_manual_catchup:
        raise ValueError(
            f"prepared receipt prepared_at={prepared_at.isoformat()} is after the execution "
            f"clock {execution_at.isoformat()}; rerun preparation for an explicit manual catch-up"
        )
    return payload


if __name__ == "__main__":
    raise SystemExit(main())
