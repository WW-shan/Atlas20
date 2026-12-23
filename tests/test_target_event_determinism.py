"""Cross-architecture replay checks for the frozen derivatives ledger."""

from __future__ import annotations

import math
from pathlib import Path
import hashlib

import pandas as pd
import pytest

from atlas20.derivatives.execution import ContractSpec
from atlas20.derivatives.l107_shadow import _evaluate_arm_backtests
from atlas20.derivatives.live_executor import _positions_funding_signature
from atlas20.derivatives.target_events import read_committed_targets
from scripts.audit_live_track import _active_event_state_issues
from scripts.audit_signal_equivalence import _compare_target_ledgers
from scripts.plan_live_execution import _signed_event_target_quantities, specs_from_instruments
from scripts.run_derivatives_shadow import _preserve_existing_target_events, _shadow_targets


def _near() -> pd.DataFrame:
    return pd.DataFrame([{
        "signal_date": "2026-09-25 00:00:00+00:00",
        "execution_hint": "2026-09-26 01:05:00+00:00",
        "asset": "near",
        "side": "long",
        "target_weight": 0.5053773742068743,
        "target_notional_per_1k": 505.3773742068743,
        "change_weight": 0.1350638319120704,
        "change_notional_per_1k": 135.06383191207038,
        "action": "INCREASE",
    }])


@pytest.mark.parametrize("notional", [135.0638319120705, math.nextafter(135.0638319120705, math.inf)])
def test_tokyo_near_midpoint_keeps_the_frozen_values(notional: float) -> None:
    # The literal midpoint ties to even on some builds. Its next neighbour
    # exercises the high side of the 12-place boundary on those builds too.
    frozen = _near()
    replay = frozen.assign(
        target_weight=0.5053773742068747, target_notional_per_1k=505.3773742068747,
        change_weight=0.1350638319120705, change_notional_per_1k=notional,
    )
    kept, changed = _preserve_existing_target_events(frozen, replay)
    assert not changed
    pd.testing.assert_frame_equal(kept, _near(), check_exact=True)
    assert _compare_target_ledgers(frozen, replay)["passed"] is True


@pytest.mark.parametrize("column", [
    "target_weight", "change_weight", "target_notional_per_1k", "change_notional_per_1k",
])
def test_both_gates_apply_the_same_unit_specific_tolerance(column: str) -> None:
    frozen = _near()
    unit = 1e-8 if "notional" in column else 1e-11
    replay = frozen.copy()
    replay[column] += 0.75 * unit
    assert not _preserve_existing_target_events(frozen, replay)[1]
    assert _compare_target_ledgers(frozen, replay)["passed"] is True
    replay[column] += unit
    with pytest.raises(ValueError, match=f"restated.*{column}"):
        _preserve_existing_target_events(frozen, replay)
    comparison = _compare_target_ledgers(frozen, replay)
    assert comparison["passed"] is False
    differences = comparison["differences"]
    assert isinstance(differences, list)
    assert differences[0]["mismatched_fields"] == [column]
    if "notional" in column:
        assert differences[0]["max_weight_delta"] == 0.0
        assert differences[0]["max_notional_per_1k_delta"] > unit


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf"), True, "bad"])
def test_non_finite_or_invalid_notional_cannot_compare_equal(bad: object) -> None:
    ledger = _near().assign(change_notional_per_1k=bad)
    with pytest.raises(ValueError):
        _preserve_existing_target_events(ledger, ledger)
    with pytest.raises(ValueError):
        _compare_target_ledgers(ledger, ledger)


def test_audit_never_ignores_a_missing_notional_column() -> None:
    with pytest.raises(ValueError, match="columns|schema"):
        _compare_target_ledgers(_near(), _near().drop(columns="target_notional_per_1k"))


@pytest.mark.parametrize("damage", ["extra_field", "blank_row", "nul", "invalid_action", "bad_side"])
def test_matching_digest_does_not_excuse_a_malformed_csv(tmp_path: Path, damage: str) -> None:
    path = tmp_path / "oos_targets.csv"
    content = _near().to_csv(index=False).encode()
    if damage == "extra_field":
        content = content.replace(b"\n2026", b"\nunused,2026")
    elif damage == "blank_row":
        content += b"\n"
    elif damage == "nul":
        content = content.replace(b"near", b"near\x00hidden")
    elif damage == "invalid_action":
        content = content.replace(b"INCREASE", b"INC")
    else:
        content = content.replace(b"long", b"LONGG")
    path.write_bytes(content)
    with pytest.raises(ValueError):
        read_committed_targets(path, {"targets_sha256": hashlib.sha256(content).hexdigest()})


def test_asset_matching_preserves_spelling_and_rejects_alias_collisions() -> None:
    frozen = pd.concat([_near(), _near().assign(asset="zcash")], ignore_index=True)
    assert _compare_target_ledgers(frozen, frozen.iloc[::-1])["passed"]
    assert _compare_target_ledgers(_near(), _near().assign(asset="NEAR"))["passed"] is False
    duplicated = pd.concat([_near(), _near().assign(asset=" NEAR ")], ignore_index=True)
    with pytest.raises(ValueError, match="duplicate"):
        _compare_target_ledgers(duplicated, duplicated)
    with pytest.raises(ValueError, match="duplicate"):
        _preserve_existing_target_events(duplicated, duplicated)


def test_tiny_opposite_side_and_close_to_open_remain_different() -> None:
    tiny = _near().assign(target_weight=2e-13, target_notional_per_1k=2e-10)
    for weight in (0.0, -1e-13):
        replay = tiny.assign(target_weight=weight, target_notional_per_1k=weight * 1000)
        with pytest.raises(ValueError, match="target_weight"):
            _preserve_existing_target_events(tiny, replay)
        assert _compare_target_ledgers(tiny, replay)["passed"] is False


@pytest.mark.parametrize(("field", "replacement"), [
    ("execution_hint", "2026-09-26 01:05:00.000001+00:00"),
    ("asset", "other"), ("side", "short"), ("action", "DECREASE"),
])
def test_tolerant_numbers_do_not_relax_identity(field: str, replacement: str) -> None:
    altered = _near().assign(**{field: replacement})
    with pytest.raises(ValueError, match="restated"):
        _preserve_existing_target_events(_near(), altered)
    assert _compare_target_ledgers(_near(), altered)["passed"] is False


def test_event_identity_uses_utc_instants_independent_of_datetime_unit() -> None:
    replay = _near()
    replay["execution_hint"] = pd.to_datetime(["2026-09-26 09:05:00+08:00"]).as_unit("ns")
    assert not _preserve_existing_target_events(_near(), replay)[1]
    assert _compare_target_ledgers(_near(), replay)["passed"] is True
    for field, bad in [("signal_date", "2026-09-25 09:00Z"), ("execution_hint", None), ("asset", " ")]:
        corrupt = _near().assign(**{field: bad})
        with pytest.raises(ValueError):
            _preserve_existing_target_events(corrupt, corrupt)
        with pytest.raises(ValueError):
            _compare_target_ledgers(corrupt, corrupt)


def test_active_event_weight_tolerance_does_not_change_size_or_hash_binding() -> None:
    event = {
        "signal_date": "2026-09-25", "position_status": "ok", "targets_sha256": "committed",
        "target_quantities": {"NEARUSDT": 123.0}, "target_weights": {"near": 0.5053773742068747},
        "stopped_symbols": {},
    }
    expected = {"near": 0.5053773742068743}

    def issues(sha: str = "committed") -> list[str]:
        return _active_event_state_issues(
            {"last_status": "ok", "active_event": event}, signal_date=pd.Timestamp("2026-09-25"),
            journal=pd.DataFrame(), expected_targets_sha256=sha, expected_weights=expected,
        )

    assert issues() == []
    assert any("targets_sha256" in issue for issue in issues("other"))
    symbols = {"near": "NEARUSDT"}
    assert _signed_event_target_quantities(event, symbols, {}, expected_weights=expected) == {"near": 123.0}
    for bad in ({"near": 0.50538}, {"other": expected["near"]}, {"near": True}, {"near": math.nan}):
        event["target_weights"] = bad
        assert any("target_weights" in issue for issue in issues())
        with pytest.raises(ValueError):
            _signed_event_target_quantities(event, symbols, {}, expected_weights=expected)
    event["target_weights"] = {"near": -1e-13}
    expected["near"] = 1e-13
    assert issues()
    with pytest.raises(ValueError):
        _signed_event_target_quantities(event, symbols, {}, expected_weights=expected)


def test_cash_placeholder_cannot_authorize_backdated_risk() -> None:
    day = pd.Timestamp("2026-09-25", tz="UTC")
    cash = _shadow_targets({day: pd.Series(dtype=float)})
    for when in (day, day - pd.Timedelta(days=1)):
        with pytest.raises(ValueError, match="historical"):
            _preserve_existing_target_events(cash, _shadow_targets({when: pd.Series({"near": 0.5})}))


def test_venue_position_snapshot_does_not_round_away_a_real_change() -> None:
    row = {"symbol": "NEARUSDT", "posSide": "long", "total": "0.5030000000001"}
    assert _positions_funding_signature([row]) != _positions_funding_signature(
        [{**row, "total": "0.5030000000002"}]
    )
    assert _positions_funding_signature([row]) == _positions_funding_signature(
        [{**row, "total": "0.503000000000100"}]
    )


def test_venue_grid_uses_declared_decimal_precision_before_float_conversion() -> None:
    row = {
        "symbol": "NEARUSDT", "status": "online", "type": "perpetual",
        "quantityMultiplier": "1.00e-2", "minOrderQty": "0.01", "minOrderAmount": "5",
        "quantityPrecision": "2", "pricePlace": "4", "priceEndStep": "1.00",
    }
    symbols = {"near": "NEARUSDT"}
    assert "near" in specs_from_instruments([row], symbols)
    assert "near" in specs_from_instruments([{**row, "priceEndStep": "", "priceMultiplier": "0.00010"}], symbols)
    for invalid in (
        {"quantityMultiplier": "0.01000000000000000001"},
        {"priceEndStep": "1.00000000000000001"},
        {"priceEndStep": "", "priceMultiplier": "0.0001000000000000000001"},
    ):
        assert not specs_from_instruments([{**row, **invalid}], symbols)


def test_l107_historical_sign_check_receives_the_unrounded_multiple() -> None:
    # A 10% allocation charged 3.5 bp loses 0.000035. Rounding to 4 places
    # would hide this loss in the historical wick sign test.
    index = pd.date_range("2026-09-22", "2026-09-24 23:00", freq="h", tz="UTC")
    bars = {"bitcoin": pd.DataFrame(100.0, index=index, columns=["open", "high", "low", "close"])}
    metrics, _ = _evaluate_arm_backtests(
        {index[0]: pd.Series({"bitcoin": 0.1})},
        marks_full=bars, fills_full=bars, marks_oos=bars, fills_oos=bars,
        funding_spliced=pd.DataFrame(), funding_bitget=pd.DataFrame(),
        funding_intervals={}, contract_specs={"bitcoin": ContractSpec("BTCUSDT")},
        last_mark=index[-1], end_ts=index[-1].normalize(), cost_tiers_bps=(3.5,),
    )
    assert metrics["oos_500_2026"]["3.5bp"]["multiple"] == pytest.approx(0.999965, abs=1e-14)
