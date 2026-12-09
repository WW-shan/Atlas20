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


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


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
    return {
        "targets_sha256": targets_hash,
        "manifest_sha256": _sha256(manifest_bytes),
        "data_fingerprint": fingerprint,
        "signal_end_date": signal_end,
        "execution_day": execution_day,
    }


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
    for key in ("targets_sha256", "manifest_sha256", "data_fingerprint", "signal_end_date", "execution_day"):
        if payload.get(key) != actual[key]:
            raise ValueError(f"prepared receipt {key} does not match the current frozen inputs")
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
