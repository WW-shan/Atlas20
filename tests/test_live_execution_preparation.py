from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from atlas20.derivatives.live_chain import LS45_G125_SPEC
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
        "tracked_spec": LS45_G125_SPEC,
        "data_audit_passed": True,
        "data_fingerprint": "sha256:" + "d" * 64,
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
        track="ls45-g125",
        spec=LS45_G125_SPEC,
        prepared_at="2026-12-10T00:20:00+00:00",
    )
    return targets, manifest, receipt


def test_valid_receipt_binds_exact_prepared_inputs(tmp_path: Path) -> None:
    targets, manifest, receipt = _publish(tmp_path)
    payload = require_preparation(
        receipt_path=receipt,
        targets_file=targets,
        manifest_file=manifest,
        track="ls45-g125",
        spec=LS45_G125_SPEC,
        execution_day="2026-12-10",
    )
    assert payload["execution_day"] == "2026-12-10"
    assert payload["data_fingerprint"] == "sha256:" + "d" * 64


def test_receipt_rejects_changed_targets(tmp_path: Path) -> None:
    targets, manifest, receipt = _publish(tmp_path)
    targets.write_text(targets.read_text() + "2026-12-09,ripple,-0.1\n")
    with pytest.raises(ValueError, match="targets_sha256"):
        require_preparation(
            receipt_path=receipt,
            targets_file=targets,
            manifest_file=manifest,
            track="ls45-g125",
            spec=LS45_G125_SPEC,
            execution_day="2026-12-10",
        )


def test_receipt_rejects_another_execution_day(tmp_path: Path) -> None:
    targets, manifest, receipt = _publish(tmp_path)
    with pytest.raises(ValueError, match="execution_day"):
        require_preparation(
            receipt_path=receipt,
            targets_file=targets,
            manifest_file=manifest,
            track="ls45-g125",
            spec=LS45_G125_SPEC,
            execution_day="2026-12-11",
        )


def test_receipt_rejects_changed_manifest(tmp_path: Path) -> None:
    targets, manifest, receipt = _publish(tmp_path)
    payload = json.loads(manifest.read_text())
    payload["data_fingerprint"] = "sha256:" + "c" * 64
    manifest.write_text(json.dumps(payload))
    with pytest.raises(ValueError, match="manifest_sha256"):
        require_preparation(
            receipt_path=receipt,
            targets_file=targets,
            manifest_file=manifest,
            track="ls45-g125",
            spec=LS45_G125_SPEC,
            execution_day="2026-12-10",
        )


def test_late_same_day_preparation_keeps_todays_execution_day(tmp_path: Path) -> None:
    targets, manifest, receipt, _ = _inputs(tmp_path)
    payload = publish_preparation(
        receipt_path=receipt,
        targets_file=targets,
        manifest_file=manifest,
        track="ls45-g125",
        spec=LS45_G125_SPEC,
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
            track="ls45-g125",
            spec=LS45_G125_SPEC,
            execution_day="2026-12-10",
        )


def test_receipt_binds_and_verifies_warmup_and_market_fill_fingerprints(
    tmp_path: Path,
) -> None:
    from scripts.live_execution_preparation import _fingerprint_from_file_map

    root = tmp_path / "h9a"
    warmup_candles = root / "warmup" / "candles"
    live_candles = root / "live" / "candles"
    warmup_candles.mkdir(parents=True)
    live_candles.mkdir(parents=True)

    warmup_mark = warmup_candles / "BTCUSDT_mark.csv"
    warmup_mark.write_text("open_time,close\n2026-12-09T23:00:00Z,100.0\n", encoding="utf-8")
    warmup_sha = hashlib.sha256(warmup_mark.read_bytes()).hexdigest()
    warmup_files = {"candles/BTCUSDT_mark.csv": warmup_sha}
    warmup_fp = _fingerprint_from_file_map(warmup_files)

    live_market = live_candles / "BTCUSDT_market.csv"
    live_market.write_text("open_time,open\n2026-12-10T01:00:00Z,101.0\n", encoding="utf-8")
    market_sha = hashlib.sha256(live_market.read_bytes()).hexdigest()
    market_files = {"execution/candles/BTCUSDT_market.csv": market_sha}
    market_fp = _fingerprint_from_file_map(market_files)

    targets = root / "targets.csv"
    targets.write_text("signal_date,asset,target_weight\n2026-12-09,bitcoin,-0.1\n", encoding="utf-8")
    targets_hash = hashlib.sha256(targets.read_bytes()).hexdigest()

    manifest = root / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "signal_end_date": "2026-12-09",
                "index_end_date": "2026-12-09",
                "targets_sha256": targets_hash,
                "tracked_spec": LS45_G125_SPEC,
                "data_audit_passed": True,
                "data_fingerprint": "sha256:" + "d" * 64,
                "warmup_raw_dir": str(root / "warmup"),
                "warmup_data_fingerprint": warmup_fp,
                "warmup_mark_files": warmup_files,
                "raw_dir": str(root / "live"),
                "market_fill_fingerprint": market_fp,
                "market_fill_files": market_files,
            }
        ),
        encoding="utf-8",
    )
    receipt = root / "prepared.json"
    published = publish_preparation(
        receipt_path=receipt,
        targets_file=targets,
        manifest_file=manifest,
        track="ls45-g125",
        spec=LS45_G125_SPEC,
        prepared_at="2026-12-10T00:25:00+00:00",
    )
    assert published["warmup_data_fingerprint"] == warmup_fp
    assert published["market_fill_fingerprint"] == market_fp

    verified = require_preparation(
        receipt_path=receipt,
        targets_file=targets,
        manifest_file=manifest,
        track="ls45-g125",
        spec=LS45_G125_SPEC,
        execution_day="2026-12-10",
    )
    assert verified["market_fill_fingerprint"] == market_fp

    # Tamper with on-disk *_market.csv without touching manifest.json or prepared.json.
    live_market.write_text("open_time,open\n2026-12-10T01:00:00Z,999.0\n", encoding="utf-8")
    with pytest.raises(ValueError, match="market_fill_fingerprint file hash mismatch"):
        require_preparation(
            receipt_path=receipt,
            targets_file=targets,
            manifest_file=manifest,
            track="ls45-g125",
            spec=LS45_G125_SPEC,
            execution_day="2026-12-10",
        )


def _live_inputs(tmp_path: Path):
    from atlas20.derivatives.live_chain import L106_PURELONG_G125_M090_SPEC
    from tests.live_receipt_inputs import candle_commitments

    targets, manifest, receipt, _ = _inputs(tmp_path)
    targets.write_text(
        "signal_date,execution_hint,asset,target_weight,change_weight,action\n"
        "2026-12-09,2026-12-10T01:05:00Z,bitcoin,0.3,0.3,OPEN\n"
    )
    payload = {
        **json.loads(manifest.read_text()),
        **candle_commitments(tmp_path),
        "tracked_spec": L106_PURELONG_G125_M090_SPEC,
        "data_fingerprint": "sha256:" + "a" * 64,
        "data_audit_passed": True,
        "targets_sha256": hashlib.sha256(targets.read_bytes()).hexdigest(),
    }
    manifest.write_text(json.dumps(payload))
    return {
        "receipt_path": receipt,
        "targets_file": targets,
        "manifest_file": manifest,
        "spec": L106_PURELONG_G125_M090_SPEC,
        "track": "l106-purelong-g125-m090",
    }, payload


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("warmup_mark_files", {}), ("warmup_mark_files", None),
        ("market_fill_files", {}), ("market_fill_files", None),
        ("warmup_mark_file_count", 2), ("warmup_raw_dir", "missing/warmup"),
        ("market_raw_dir", "missing/execution"), ("warmup_market_raw_dir", "missing/market"),
        ("tracked_spec", "other"), ("index_end_date", "2026-12-08"),
        ("data_fingerprint", "sha256:"), ("data_audit_passed", False),
    ],
)
def test_prepare_refuses_incomplete_live_evidence(tmp_path: Path, field: str, bad: object) -> None:
    args, payload = _live_inputs(tmp_path)
    payload[field] = bad
    args["manifest_file"].write_text(json.dumps(payload))
    with pytest.raises(ValueError):
        publish_preparation(**args, prepared_at="2026-12-10T00:18:00Z")
    assert not args["receipt_path"].exists()


def test_prepare_checks_the_profile_even_when_execution_uses_the_same_wrong_pin(tmp_path: Path) -> None:
    args, _ = _live_inputs(tmp_path)
    args["track"] = "ls104-g175-m090"
    with pytest.raises(ValueError, match="track"):
        publish_preparation(**args, prepared_at="2026-12-10T00:18:00Z")


def test_execution_rejects_a_removed_warmup_tree(tmp_path: Path) -> None:
    args, _ = _live_inputs(tmp_path)
    publish_preparation(**args, prepared_at="2026-12-10T00:18:00Z")
    (tmp_path / "warmup").rename(tmp_path / "old")
    with pytest.raises(ValueError, match="warmup"):
        require_preparation(**args, execution_day="2026-12-10")


@pytest.mark.parametrize(('directory', 'kind'), [
    ('warmup', 'mark'), ('warmup-market', 'market'), ('execution', 'market'),
])
def test_preparation_refuses_mapped_candles_missing_from_a_consistent_manifest(tmp_path, directory, kind):
    args, payload = _live_inputs(tmp_path)
    payload['raw_dir'] = str(tmp_path / 'execution')
    mapping = tmp_path / 'execution' / 'symbol_map.csv'
    mapping.write_text('coin_id,bitget_symbol\nbitcoin,BTCUSDT\nnear,NEARUSDT\n')
    args['manifest_file'].write_text(json.dumps(payload))
    candles = tmp_path / directory / 'candles'
    (candles / f'UNMAPPED_{kind}.csv').write_text('legacy')
    publish_preparation(**args, prepared_at='2026-12-10T00:18:00Z')
    (candles / f'NEARUSDT_{kind}.csv').write_text('another mapped candle')
    with pytest.raises(ValueError, match='NEARUSDT'):
        require_preparation(**args, execution_day='2026-12-10')
    with pytest.raises(ValueError, match='NEARUSDT'):
        publish_preparation(**args, prepared_at='2026-12-10T00:18:00Z')


def test_l106_receipt_rejects_boolean_version(tmp_path: Path) -> None:
    args, _ = _live_inputs(tmp_path)
    payload = publish_preparation(**args, prepared_at='2026-12-10T00:18:00Z')
    payload.pop('receipt_sha256')
    payload['version'] = True
    payload['receipt_sha256'] = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()
    ).hexdigest()
    args['receipt_path'].write_text(json.dumps(payload))
    with pytest.raises(ValueError, match='version'):
        require_preparation(**args, execution_day='2026-12-10')


def test_preparation_does_not_accept_a_manifest_with_only_warmup_market_files(tmp_path: Path) -> None:
    from scripts.live_execution_preparation import _fingerprint_from_file_map

    args, payload = _live_inputs(tmp_path)
    del payload["market_fill_files"]["execution/candles/BTCUSDT_market.csv"]
    payload["market_fill_fingerprint"] = _fingerprint_from_file_map(payload["market_fill_files"])
    args["manifest_file"].write_text(json.dumps(payload))
    with pytest.raises(ValueError, match="execution"):
        publish_preparation(**args, prepared_at="2026-12-10T00:18:00Z")
