"""Small local fixtures for Schema 1.0 and its immutable preparation inputs."""

from datetime import date, timedelta
import csv
import hashlib
import json
from pathlib import Path
from typing import Any

from atlas20.derivatives.live_chain import LIVE_TRACK_PROFILES
from scripts.live_execution_preparation import publish_preparation
from tests.live_receipt_inputs import candle_commitments

TRACK = "l106-purelong-g125-m090"
SPEC = LIVE_TRACK_PROFILES[TRACK].spec
HEADER = "signal_date,execution_hint,asset,side,target_weight,change_weight,action\n"
OPEN = "2026-12-20,2026-12-21T01:05:00Z,bitcoin,long,1,1,OPEN\n"


def commit_execution(
    root: Path,
    *,
    event: str = "2026-12-20",
    ran_at: str = "2026-12-21T01:05:30Z",
    state_file: Path | None = None,
    targets_sha256: str | None = None,
    quantities: dict[str, float] | None = None,
    weights: dict[str, float] | None = None,
) -> Path:
    """Simulate the state committed after the journal and latest report."""
    profile = LIVE_TRACK_PROFILES[TRACK]
    manifest = json.loads((root / profile.signal_dir / "manifest.json").read_text())
    digest = targets_sha256 or manifest["targets_sha256"]
    key = f"{SPEC}|{event}|{digest}|{ran_at[:10]}"
    if weights is None:
        with (root / profile.signal_dir / "oos_targets.csv").open() as stream:
            weights = {
                row["asset"].strip().lower(): float(row["target_weight"])
                for row in csv.DictReader(stream)
                if row["signal_date"][:10] == event and float(row["target_weight"])
            }
    if quantities is None:
        symbols = {"bitcoin": "BTCUSDT", "ethereum": "ETHUSDT", **manifest.get("target_symbols", {})}
        quantities = {symbols.get(asset, asset.upper() + "USDT"): 1.0 for asset in weights}
    started = f"{ran_at[:10]}T01:05:01Z"
    run = {
        "key": key, "status": "ok", "mode": "execution", "ran_at": ran_at,
        "run_at_utc": started, "failures": [], "target_quantities": quantities,
    }
    state = {
        "last_key": key,
        "last_status": "ok",
        "last_run_mode": "execution",
        "last_run_at": ran_at,
        "stop_reconciliation_through": started,
        "active_event": {
            "track_spec": SPEC,
            "signal_date": event,
            "targets_sha256": digest,
            "position_status": "ok",
            "position_failures": [],
            "applied_at": f"{ran_at[:10]}T01:05:00Z",
            "target_weights": weights,
            "target_quantities": quantities,
            "stopped_symbols": {},
        },
        "runs": [run],
    }
    path = state_file or root / profile.state_path("execution_state.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state))
    return path


def prepare(
    root: Path, *, day: str = "2026-12-20", track: str = TRACK, target_symbols: dict[str, str] | None = None
) -> dict[str, Any]:
    profile = LIVE_TRACK_PROFILES[track]
    signal = root / profile.signal_dir
    live = root / profile.live_dir
    targets = signal / "oos_targets.csv"
    manifest = signal / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "tracked_spec": profile.spec,
                "signal_end_date": day,
                "index_end_date": day,
                "data_audit_passed": True,
                "targets_sha256": hashlib.sha256(targets.read_bytes()).hexdigest(),
                **({"target_symbols": target_symbols} if target_symbols is not None else {}),
                "data_fingerprint": "sha256:" + "a" * 64,
                **candle_commitments(root),
            }
        )
    )
    args: dict[str, Any] = dict(
        targets_file=targets,
        manifest_file=manifest,
        track=track,
        spec=profile.spec,
    )
    execution_day = date.fromisoformat(day) + timedelta(days=1)
    publish_preparation(
        receipt_path=live / "prepared.json",
        prepared_at=f"{execution_day}T00:18:00Z",
        **args,
    )
    return {
        **args,
        "live_dir": live,
        "panel_path": root / "data" / "processed" / "panel_daily.csv",
        "as_of_utc": f"{execution_day}T01:06:00Z",
    }
