from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from scripts.live_execution_preparation import publish_preparation, require_preparation


def _inputs(tmp_path: Path) -> tuple[Path, Path, Path, dict[str, object]]:
    root = tmp_path / "inputs"
    root.mkdir()
    targets = root / "targets.csv"
    targets.write_text("signal_date,asset,target_weight\n2026-12-09,bitcoin,-0.1\n")
    manifest = root / "manifest.json"
    targets_hash = hashlib.sha256(targets.read_bytes()).hexdigest()
    manifest.write_text(json.dumps({
        "signal_end_date": "2026-12-09",
        "index_end_date": "2026-12-09",
        "targets_sha256": targets_hash,
        "data_fingerprint": "sha256:data",
        "last_mark": "2026-12-10T00:00:00+00:00",
    }))
    receipt = root / "prepared.json"
    return targets, manifest, receipt, {"targets_sha256": targets_hash}


def _publish(tmp_path: Path) -> tuple[Path, Path, Path]:
    targets, manifest, receipt, _ = _inputs(tmp_path)
    publish_preparation(
        receipt_path=receipt,
        targets_file=targets,
        manifest_file=manifest,
        track="ls104-g175-m090",
        spec="spec",
        prepared_at="2026-12-10T00:20:00+00:00",
    )
    return targets, manifest, receipt


def test_valid_receipt_binds_exact_prepared_inputs(tmp_path: Path) -> None:
    targets, manifest, receipt = _publish(tmp_path)
    payload = require_preparation(
        receipt_path=receipt,
        targets_file=targets,
        manifest_file=manifest,
        track="ls104-g175-m090",
        spec="spec",
        execution_day="2026-12-10",
    )
    assert payload["execution_day"] == "2026-12-10"
    assert payload["data_fingerprint"] == "sha256:data"


def test_receipt_rejects_changed_targets(tmp_path: Path) -> None:
    targets, manifest, receipt = _publish(tmp_path)
    targets.write_text(targets.read_text() + "2026-12-09,ripple,-0.1\n")
    with pytest.raises(ValueError, match="targets_sha256"):
        require_preparation(
            receipt_path=receipt,
            targets_file=targets,
            manifest_file=manifest,
            track="ls104-g175-m090",
            spec="spec",
            execution_day="2026-12-10",
        )


def test_receipt_rejects_another_execution_day(tmp_path: Path) -> None:
    targets, manifest, receipt = _publish(tmp_path)
    with pytest.raises(ValueError, match="execution_day"):
        require_preparation(
            receipt_path=receipt,
            targets_file=targets,
            manifest_file=manifest,
            track="ls104-g175-m090",
            spec="spec",
            execution_day="2026-12-11",
        )


def test_receipt_rejects_changed_manifest(tmp_path: Path) -> None:
    targets, manifest, receipt = _publish(tmp_path)
    payload = json.loads(manifest.read_text())
    payload["data_fingerprint"] = "sha256:changed"
    manifest.write_text(json.dumps(payload))
    with pytest.raises(ValueError, match="manifest_sha256"):
        require_preparation(
            receipt_path=receipt,
            targets_file=targets,
            manifest_file=manifest,
            track="ls104-g175-m090",
            spec="spec",
            execution_day="2026-12-10",
        )


def test_late_same_day_preparation_keeps_todays_execution_day(tmp_path: Path) -> None:
    targets, manifest, receipt, _ = _inputs(tmp_path)
    payload = publish_preparation(
        receipt_path=receipt,
        targets_file=targets,
        manifest_file=manifest,
        track="ls104-g175-m090",
        spec="spec",
        prepared_at="2026-12-10T12:00:00+00:00",
    )
    assert payload["execution_day"] == "2026-12-10"


def test_receipt_rejects_a_future_preparation_timestamp(tmp_path: Path) -> None:
    targets, manifest, receipt = _publish(tmp_path)
    payload = json.loads(receipt.read_text())
    payload["prepared_at"] = "2026-12-10T01:06:00+00:00"
    import hashlib
    unsigned = {key: value for key, value in payload.items() if key != "receipt_sha256"}
    payload["receipt_sha256"] = hashlib.sha256(
        json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    receipt.write_text(json.dumps(payload))
    with pytest.raises(ValueError, match="after the execution"):
        require_preparation(
            receipt_path=receipt,
            targets_file=targets,
            manifest_file=manifest,
            track="ls104-g175-m090",
            spec="spec",
            execution_day="2026-12-10",
        )
