"""A "go to cash" book must still be able to close the held leg.

Venue specs used to be resolved from today's target set alone.  When the
frozen book said "exit everything" the target set was empty, so the held leg
had no contract and ``build_execution_plan`` raised ``KeyError: 'near'``.  The
2026-10-13 live run died exactly that way and the position stayed open, which
is the one case where the exit matters most.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from atlas20.derivatives.execution import (
    AccountState,
    PositionState,
    build_execution_plan,
)
from scripts.plan_live_execution import spec_symbol_universe, specs_from_instruments

PROJECT_ROOT = Path(__file__).resolve().parents[1]

INSTRUMENTS = [
    {
        "symbol": "NEARUSDT",
        "status": "online",
        "type": "perpetual",
        "minOrderQty": "1",
        "quantityMultiplier": "1",
        "minOrderAmount": "5",
        "quantityPrecision": "0",
        "priceMultiplier": "0.01",
        "pricePrecision": "2",
    }
]
SYMBOL_MAP = {"near": "NEARUSDT"}


def _held_account() -> AccountState:
    return AccountState(
        equity=100.0,
        available_margin=50.0,
        positions={
            "near": PositionState(
                asset="near",
                symbol="NEARUSDT",
                side="long",
                size=14.0,
                entry_price=5.27,
                mark_price=5.30,
                margin=37.0,
            )
        },
    )


def test_spec_universe_covers_the_map_even_with_an_empty_target_book() -> None:
    assert spec_symbol_universe(SYMBOL_MAP, [])["near"] == "NEARUSDT"


def test_spec_universe_falls_back_for_unmapped_targets() -> None:
    assert spec_symbol_universe(SYMBOL_MAP, ["bitway"])["bitway"] == "BITWAYUSDT"


def test_spec_universe_does_not_mutate_the_caller_map() -> None:
    source = {"near": "NEARUSDT"}
    spec_symbol_universe(source, ["bitway"])
    assert source == {"near": "NEARUSDT"}


def test_empty_target_book_closes_the_held_leg() -> None:
    specs = specs_from_instruments(INSTRUMENTS, spec_symbol_universe(SYMBOL_MAP, []))
    plan = build_execution_plan(_held_account(), {}, specs, {"near": 5.30})

    assert [order.action for order in plan.orders] == ["CLOSE"]
    assert plan.orders[0].asset == "near"


def test_target_only_specs_still_crash_the_close() -> None:
    """The 2026-10-13 failure, pinned: no contract for the held leg."""

    with pytest.raises(KeyError):
        build_execution_plan(_held_account(), {}, {}, {"near": 5.30})


@pytest.mark.parametrize(
    "script",
    [
        "execute_live_plan.py",
        "plan_live_execution.py",
        "audit_live_track.py",
        "monitor_live_track.py",
    ],
)
def test_every_live_script_resolves_the_full_spec_universe(script: str) -> None:
    source = (PROJECT_ROOT / "scripts" / script).read_text(encoding="utf-8")

    assert "spec_symbol_universe" in source, f"{script} must resolve specs for held legs too"


def test_offline_contract_is_not_accepted_as_tradeable() -> None:
    rows = [{**INSTRUMENTS[0], "status": "offline"}]

    assert specs_from_instruments(rows, {"near": "NEARUSDT"}) == {}


def test_contract_without_a_quantity_step_is_not_accepted() -> None:
    rows = [{**INSTRUMENTS[0], "quantityMultiplier": "0"}]

    assert specs_from_instruments(rows, {"near": "NEARUSDT"}) == {}


def test_missing_contract_spec_is_a_hard_live_error_not_a_dropped_target() -> None:
    from scripts.plan_live_execution import missing_contract_specs

    specs = specs_from_instruments(INSTRUMENTS, {"near": "NEARUSDT"})

    assert missing_contract_specs(specs, {"near", "tron"}) == ["tron"]


def test_rwa_instrument_can_only_close_legacy_exposure() -> None:
    rows = [{**INSTRUMENTS[0], "isRwa": "YES", "maxMktSz": "5", "maxSz": "7"}]
    specs = specs_from_instruments(rows, SYMBOL_MAP)
    spec = specs["near"]
    assert spec.max_market_order_qty == 5 and spec.max_order_qty == 7
    assert [order.action for order in build_execution_plan(_held_account(), {}, specs, {"near": 5.30}).orders] == ["CLOSE"]
    for side in (-1, 1):
        with pytest.raises(ValueError, match="RWA"):
            build_execution_plan(_held_account(), {"near": side}, specs, {"near": 5.30})
