"""Cross-check executable weights and original quantities across the live gates."""

from __future__ import annotations

from datetime import datetime, timezone
import math
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from atlas20.derivatives.capital_handoff import (
    _Leg, _Positions, _execution_committed, _target_legs, _target_matches,
)
from atlas20.derivatives.live_chain import (
    L106_PURELONG_G125_M090_SPEC as SPEC, LIVE_TRACK_PROFILES, execution_state_track_issue,
)
from atlas20.derivatives.live_targets import float_mapping_close
from atlas20.derivatives.mapping import LiveSymbolMap
from scripts.audit_live_track import (
    _active_event_state_issues, _event_quantity_history_issues, _restated_target_event_issues,
)
from scripts.plan_live_execution import (
    _active_event_plan_quantities, _signed_event_target_quantities, target_weights_from_book,
)


DAY = "2026-09-25"
DIGEST = "a" * 64
STARTED = "2026-09-26T01:05:10+00:00"
COMMITTED = "2026-09-26T01:05:12+00:00"
WHEN = datetime(2026, 9, 26, 1, 5, 10, tzinfo=timezone.utc)
WEIGHT = 0.1350638319120704
QUANTITY = 12.5
POSITIONS = _Positions(62.5, 32.1875, (_Leg("NEARUSDT", "near", "long", QUANTITY, 62.5, 32.1875, 32.1875),), True)


def _state(spec: str = SPEC) -> dict[str, Any]:
    key = f"{spec}|{DAY}|{DIGEST}|2026-09-26"
    return {
        "last_key": key, "last_status": "ok", "last_run_mode": "execution",
        "stop_reconciliation_through": STARTED, "last_run_at": COMMITTED,
        "active_event": {
            "track_spec": spec, "signal_date": DAY, "targets_sha256": DIGEST,
            "position_status": "ok", "applied_at": STARTED, "stopped_symbols": {},
            "target_weights": {"near": WEIGHT}, "target_quantities": {"NEARUSDT": QUANTITY},
        },
        "runs": [{
            "key": key, "status": "ok", "mode": "execution", "ran_at": COMMITTED,
            "run_at_utc": STARTED, "failures": [], "target_weights": {"near": WEIGHT},
            "target_quantities": {"NEARUSDT": QUANTITY},
        }],
    }


def _audit(state: dict[str, Any], weight: float = WEIGHT) -> list[str]:
    return _active_event_state_issues(
        state, signal_date=pd.Timestamp(DAY, tz="UTC"), journal=pd.DataFrame(),
        expected_targets_sha256=DIGEST, expected_weights={"near": weight},
    )


def _committed(state: dict[str, Any]) -> bool:
    latest = {"mode": "execution", "signal_date": DAY, "status": "ok", "run_at_utc": STARTED}
    return _execution_committed(
        state, latest, now=datetime.fromisoformat(COMMITTED), execution_at=WHEN,
        spec=state["active_event"]["track_spec"], event=DAY, targets_sha256=DIGEST,
    )


@pytest.mark.parametrize(("left", "right"), [
    (True, 1.0), (False, 0.0), (1e-14, -1e-14), (1e-14, 0.0), (0.0, -1e-14),
    (math.inf, math.inf), ("nan", "nan"), ("", 0), (None, None), (10**400, 1.0),
])
def test_mapping_tolerance_never_invents_a_finite_leg_or_changes_its_direction(
    left: object, right: object,
) -> None:
    assert not float_mapping_close({"near": left}, {"near": right})
    assert not float_mapping_close({"near": right}, {"near": left})


def test_mapping_tolerances_are_symmetric_and_keep_exact_key_sets() -> None:
    assert float_mapping_close({}, {})
    assert not float_mapping_close({"near": 0.0}, {})
    assert not float_mapping_close({"near": 0.5}, {"NEAR": 0.5})
    for reference, difference in [(0.125, 9e-12), (100_000.0, 9e-7)]:
        original = {"near": str(reference), "cash": 0}
        close = {"cash": -0.0, "near": reference + difference}
        assert float_mapping_close(original, close) and float_mapping_close(close, original)
        assert not float_mapping_close(original, {**close, "near": reference + 2 * difference})


@pytest.mark.parametrize("key", ["track_spec", "run_key"])
def test_whitespace_cannot_hide_a_changed_quantity_anchor(key: str) -> None:
    state = _state()
    row = state["runs"][0]
    row["target_quantities"]["NEARUSDT"] += 0.01
    if key == "track_spec":
        state["active_event"]["track_spec"] = " " + SPEC
    else:
        row["key"] = state["last_key"] = " " + row["key"]
    assert execution_state_track_issue(state, SPEC)


@pytest.mark.parametrize("track", list(LIVE_TRACK_PROFILES))
@pytest.mark.parametrize(("weight", "quantity"), [
    (0.1350638319120705, math.nextafter(QUANTITY, math.inf)),
    (WEIGHT + 9e-12, QUANTITY + 1e-10),
])
def test_run_and_book_representations_preserve_the_actual_quantity(
    tmp_path: Path, track: str, weight: float, quantity: float,
) -> None:
    spec = LIVE_TRACK_PROFILES[track].spec
    state = _state(spec)
    event = state["active_event"]
    run = state["runs"][0]
    run["target_weights"]["near"] = weight
    run["target_quantities"]["NEARUSDT"] = quantity
    assert execution_state_track_issue(state, spec) is None
    assert _audit(state, weight) == []
    assert _committed(state)
    assert _active_event_plan_quantities(
        tmp_path / "unused.json", spec=spec, signal_date=pd.Timestamp(DAY), target_identity=DIGEST,
        targets={"near": weight}, symbols_by_asset={"near": "NEARUSDT"}, state=state,
    ) == ({"near": QUANTITY}, False)
    assert _target_matches(POSITIONS, {"near": weight}, False, event, WHEN)
    assert _target_matches(POSITIONS, {"NEARUSDT": weight}, True, event, WHEN)
    assert event["target_quantities"] == {"NEARUSDT": QUANTITY}
    assert event["target_weights"] == {"near": WEIGHT}


@pytest.mark.parametrize("field,key,value", [
    ("target_weights", "near", WEIGHT), ("target_quantities", "NEARUSDT", QUANTITY),
])
@pytest.mark.parametrize("bad", ["drift", "missing", "extra", True, math.nan, math.inf, -math.inf, "bad", None])
def test_audit_chain_and_handoff_reject_corrupt_or_rewritten_run_maps(
    field: str, key: str, value: float, bad: object,
) -> None:
    state = _state()
    row = state["runs"][0]
    if bad == "drift":
        row[field][key] = value + 0.01
    elif bad == "missing":
        row[field] = {}
    elif bad == "extra":
        row[field]["rogue"] = 1e-13
    else:
        row[field][key] = bad
    assert field in str(execution_state_track_issue(state, SPEC))
    assert any(field in issue for issue in _audit(state))
    assert not _committed(state)


def test_real_weight_drift_blocks_execution_audit_and_both_handoff_paths(tmp_path: Path) -> None:
    state = _state()
    event = state["active_event"]
    wrong = WEIGHT + 0.01
    with pytest.raises(SystemExit, match="target_weights"):
        _active_event_plan_quantities(
            tmp_path / "unused.json", spec=SPEC, signal_date=pd.Timestamp(DAY), target_identity=DIGEST,
            targets={"near": wrong}, symbols_by_asset={"near": "NEARUSDT"}, state=state,
        )
    assert _audit(state, wrong)
    assert not _target_matches(POSITIONS, {"near": wrong}, False, event, WHEN)
    assert not _target_matches(POSITIONS, {"NEARUSDT": wrong}, True, event, WHEN)


def test_quantity_history_checks_the_first_anchor_and_keeps_exact_hash_identity() -> None:
    state = _state()
    runs = state["runs"]
    first = runs[0]
    runs.append({**first, "status": "partial", "target_quantities": {"NEARUSDT": QUANTITY + 1e-10}})
    assert _event_quantity_history_issues(state, SPEC, None) == ([], [])
    # Adjacent comparisons alone would allow the anchor to creep forward.
    runs.append({**first, "target_quantities": {"NEARUSDT": QUANTITY + 2e-10}})
    assert _event_quantity_history_issues(state, SPEC, None)[0]
    runs.pop()
    runs[-1]["key"] = first["key"].replace(DIGEST, "b" * 64)
    assert _event_quantity_history_issues(state, SPEC, None) == ([], [])
    assert _restated_target_event_issues(state, SPEC)[0]


def test_alias_sums_and_symbol_handoff_check_each_contract_even_with_equal_totals() -> None:
    aliases = LiveSymbolMap({"old": "NEARUSDT", "near": "NEARUSDT"}, {"NEARUSDT": "near"})
    book = pd.DataFrame({"asset": ["old", "near"], "target_weight": [0.1, 0.2]})
    weights = target_weights_from_book(book, aliases)
    assert weights["near"] != 0.3
    event = _state()["active_event"]
    event["target_weights"] = {"near": 0.3}
    assert _signed_event_target_quantities(event, aliases, {}, expected_weights=weights) == {"near": QUANTITY}
    targets, by_symbol = _target_legs({"old": 0.1, "near": 0.2}, {"target_symbols": aliases})
    assert _target_matches(POSITIONS, targets, by_symbol, event, WHEN)
    event["target_quantities"]["BTCUSDT"] = 1.0
    event["target_weights"]["bitcoin"] = 0.5
    event["risk_overlay"] = {
        "reason": "risk_cap_scaled", "applied_at": STARTED,
        "target_quantities": {"NEARUSDT": QUANTITY, "BTCUSDT": 0.0},
    }
    targets["BTCUSDT"] = math.nextafter(0.5, 1.0)
    assert _target_matches(POSITIONS, targets, True, event, WHEN)
    assert not _target_matches(POSITIONS, {"BTCUSDT": 0.3, "NEARUSDT": 0.5}, True, event, WHEN)
    assert not _target_matches(POSITIONS, {"BTCUSDT": 0.51, "NEARUSDT": 0.3}, True, event, WHEN)
