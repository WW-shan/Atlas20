"""Bind a successful pre-fill audit to the exact files used at execution time."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

from atlas20.logging_utils import atomic_write_text

VERSION = 1
_DEFAULT_WARMUP_MARK_DIR = Path("data/raw/bitget_derivatives/merged_20261009")
_DEFAULT_WARMUP_MARKET_DIR = Path("data/raw/bitget_derivatives/merged_market_20261009")


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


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
) -> None:
    for rel_key, expected_digest in sorted(files_map.items()):
        resolved_file: Path | None = None
        for prefix, root_dir in root_by_prefix.items():
            if root_dir is None:
                continue
            if prefix == "":
                resolved_file = root_dir / rel_key
                break
            if rel_key.startswith(prefix):
                resolved_file = root_dir / rel_key[len(prefix) :]
                break
        if resolved_file is None:
            continue
        root_check = resolved_file.parents[1] if len(resolved_file.parents) >= 2 else resolved_file.parent
        if not root_check.is_dir():
            continue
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
    # The preparation begins after the UTC close and before the 01:05 UTC fill.
    # A preparation after the fill is explicitly assigned to the next UTC day.
    # After the fill the latest completed UTC day still belongs to today's
    # recovery run. The next day's data cannot exist before the next UTC close.
    return prepared_at.date().isoformat()


def _read_manifest(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"manifest {path} is not a JSON object")
    return payload


def _commitments(targets_file: Path, manifest_file: Path) -> dict[str, str]:
    targets = targets_file.read_bytes()
    manifest_bytes = manifest_file.read_bytes()
    manifest = _read_manifest(manifest_file)
    signal_end = str(manifest.get("signal_end_date") or "")
    if not signal_end:
        raise ValueError("cannot prepare without manifest signal_end_date")
    execution_day = (date.fromisoformat(signal_end) + timedelta(days=1)).isoformat()
    targets_hash = _sha256(targets)
    if manifest.get("targets_sha256") != targets_hash:
        raise ValueError("manifest targets_sha256 does not match the prepared targets")
    fingerprint = str(manifest.get("data_fingerprint") or "")
    if not fingerprint.startswith("sha256:"):
        raise ValueError("cannot prepare without manifest data_fingerprint")
    commitments: dict[str, str] = {
        "targets_sha256": targets_hash,
        "manifest_sha256": _sha256(manifest_bytes),
        "data_fingerprint": fingerprint,
        "signal_end_date": signal_end,
        "execution_day": execution_day,
    }

    raw_warmup_fp = manifest.get("warmup_data_fingerprint")
    has_warmup = (
        raw_warmup_fp is not None and str(raw_warmup_fp).strip() != ""
    ) or int(manifest.get("warmup_mark_file_count") or 0) > 0
    if has_warmup:
        warmup_fp = str(raw_warmup_fp or "")
        if not warmup_fp.startswith("sha256:"):
            raise ValueError(
                "cannot prepare without valid manifest warmup_data_fingerprint"
            )
        warmup_files = manifest.get("warmup_mark_files")
        if isinstance(warmup_files, dict) and warmup_files:
            if _fingerprint_from_file_map(warmup_files) != warmup_fp:
                raise ValueError(
                    "manifest warmup_data_fingerprint does not match warmup_mark_files"
                )
            raw_warmup_dir = manifest.get("warmup_raw_dir")
            warmup_dir = (
                Path(str(raw_warmup_dir))
                if raw_warmup_dir
                else (_DEFAULT_WARMUP_MARK_DIR if _DEFAULT_WARMUP_MARK_DIR.is_dir() else None)
            )
            _verify_manifest_tree_files(
                files_map=warmup_files,
                root_by_prefix={"": warmup_dir},
                label="warmup_data_fingerprint",
            )
        commitments["warmup_data_fingerprint"] = warmup_fp

    raw_market_fp = manifest.get("market_fill_fingerprint")
    requires_market_fp = (
        str(manifest.get("fill_price_source") or "") == "bitget_market_1h_open"
    )
    if (
        raw_market_fp is not None and str(raw_market_fp).strip() != ""
    ) or requires_market_fp:
        market_fp = str(raw_market_fp or "")
        if not market_fp.startswith("sha256:"):
            raise ValueError(
                "cannot prepare without valid manifest market_fill_fingerprint"
            )
        market_prov = manifest.get("market_fill_provenance")
        market_files = manifest.get("market_fill_files")
        if not isinstance(market_files, dict) and isinstance(market_prov, dict):
            cand_files = market_prov.get("files")
            if isinstance(cand_files, dict):
                market_files = cand_files
        if isinstance(market_files, dict) and market_files:
            if _fingerprint_from_file_map(market_files) != market_fp:
                raise ValueError(
                    "manifest market_fill_fingerprint does not match market_fill_files"
                )
            exec_dir_raw = (
                (market_prov.get("execution_dir") if isinstance(market_prov, dict) else None)
                or manifest.get("market_raw_dir")
                or manifest.get("raw_dir")
            )
            warm_mkt_raw = (
                (market_prov.get("warmup_dir") if isinstance(market_prov, dict) else None)
                or manifest.get("warmup_market_raw_dir")
            )
            exec_dir = Path(str(exec_dir_raw)) if exec_dir_raw else None
            warm_mkt_dir = (
                Path(str(warm_mkt_raw))
                if warm_mkt_raw
                else (_DEFAULT_WARMUP_MARKET_DIR if _DEFAULT_WARMUP_MARKET_DIR.is_dir() else None)
            )
            _verify_manifest_tree_files(
                files_map=market_files,
                root_by_prefix={
                    "execution/": exec_dir,
                    "warmup/": warm_mkt_dir,
                    "": exec_dir,
                },
                label="market_fill_fingerprint",
            )
        commitments["market_fill_fingerprint"] = market_fp

    return commitments


def publish_preparation(
    *,
    receipt_path: Path,
    targets_file: Path,
    manifest_file: Path,
    track: str,
    spec: str,
    prepared_at: str | datetime,
) -> dict[str, Any]:
    moment = _timestamp(prepared_at, field="prepared_at")
    commitments = _commitments(targets_file, manifest_file)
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
    payload["receipt_sha256"] = _sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )
    atomic_write_text(receipt_path, json.dumps(payload, indent=2, sort_keys=True) + "\n")
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receipt", required=True, type=Path)
    parser.add_argument("--targets-file", required=True, type=Path)
    parser.add_argument("--manifest-file", required=True, type=Path)
    parser.add_argument("--track", required=True)
    parser.add_argument("--spec", required=True)
    parser.add_argument("--prepared-at", default=None)
    args = parser.parse_args(argv)
    payload = publish_preparation(
        receipt_path=args.receipt,
        targets_file=args.targets_file,
        manifest_file=args.manifest_file,
        track=args.track,
        spec=args.spec,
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
) -> dict[str, Any]:
    """Require exact pre-fill inputs; only explicit manual runs may prepare late."""

    try:
        payload = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"prepared receipt is unavailable or invalid: {receipt_path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("prepared receipt is not a JSON object")
    expected_day = execution_day.isoformat() if isinstance(execution_day, date) else str(execution_day)
    if payload.get("version") != VERSION or payload.get("status") != "prepared":
        raise ValueError("prepared receipt has the wrong version or status")
    if payload.get("track") != track or payload.get("spec") != spec:
        raise ValueError("prepared receipt track/spec does not match the live executor")
    if payload.get("execution_day") != expected_day:
        raise ValueError(
            f"prepared receipt execution_day={payload.get('execution_day')} != {expected_day}"
        )
    actual = _commitments(targets_file, manifest_file)
    for key, expected_value in actual.items():
        if payload.get(key) != expected_value:
            raise ValueError(f"prepared receipt {key} does not match the current frozen inputs")
    for extra_key in ("warmup_data_fingerprint", "market_fill_fingerprint"):
        if extra_key in payload and extra_key not in actual:
            raise ValueError(
                f"prepared receipt {extra_key} does not match the current frozen inputs"
            )
    unsigned = {key: value for key, value in payload.items() if key != "receipt_sha256"}
    expected_hash = _sha256(json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    if payload.get("receipt_sha256") != expected_hash:
        raise ValueError("prepared receipt receipt_sha256 is invalid")
    prepared_at = _timestamp(payload.get("prepared_at"), field="prepared_at")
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
