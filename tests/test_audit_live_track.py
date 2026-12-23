from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from atlas20.derivatives.execution import ContractSpec
from atlas20.derivatives.live_journal import (
    JournalEntry,
    is_venue_quote_quantization,
    latest_short_quantities,
    protected_short_stops,
    protected_short_symbols,
)
from scripts.audit_live_track import (
    _active_event_is_delayed,
    _active_event_state_issues,
    _child_notional_matches_venue,
    _event_quantity_history_issues,
    _event_quantity_issues,
    _execution_floor_issue,
    _latest_report_state_issues,
    _ledger_expected_equity,
    _minimum_tradeable_qty,
    _orphan_strategy_order_issues,
    _pnl_chain_errors,
    _position_data_issues,
    _position_signed_notional,
    _position_side_issues,
    _position_short_stop_expectations,
    _short_stop_duplicate_issues,
    _short_stop_liquidation_issues,
    _position_target_issues,
    _load_acknowledged_restatements,
    _restated_target_event_issues,
    _short_stop_gaps,
    _strategy_stop_history_issues,
    _short_stop_expectation_gaps,
    _state_track_issue,
    _target_hash_audit,
    _trade_mismatch,
    _unfilled_order_issues,
    _venue_order_reconciliation,
)


def test_state_track_guard_rejects_missing_and_cross_track_keys() -> None:
    spec = "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090"

    assert _state_track_issue({}, spec) is not None
    assert "last_key" in str(_state_track_issue({"last_status": "ok"}, spec))
    cross_track = {
        "last_key": "PR2026-11-LS45-H5-LS23-PROFITLOCK-STRONGER21|old"
    }
    issue = _state_track_issue(cross_track, spec)
    assert issue is not None
    assert "other track" in issue or "其他 track" in issue
    valid_key = f"{spec}|2026-11-13|target|2026-11-15"
    assert _state_track_issue(
        {"last_key": valid_key, "runs": [{"key": valid_key}]},
        spec,
    ) is None


def test_state_track_guard_rejects_cross_track_run_history() -> None:
    spec = "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090"
    current = f"{spec}|2026-11-13|target-a|2026-11-15"

    issue = _state_track_issue(
        {
            "last_key": current,
            "runs": [
                {"key": current},
                {
                    "key": (
                        "PR2026-11-LS45-H5-LS23-PROFITLOCK-STRONGER21"
                        "|2026-11-13|target-b|2026-11-15"
                    )
                },
            ],
        },
        spec,
    )

    assert issue is not None
    assert "runs[1]" in issue


def test_target_hash_audit_is_hard_when_the_manifest_omits_the_hash(tmp_path) -> None:
    targets = tmp_path / "oos_targets.csv"
    targets.write_text("asset,target_weight\nnear,-0.1\n", encoding="utf-8")

    ok, detail, hard = _target_hash_audit(
        {"targets_file": targets.name},
        targets,
    )

    assert ok is False
    assert hard is True
    assert "targets_sha256" in detail


def test_execution_floor_issue_rejects_equity_below_the_live_minimum() -> None:
    assert _execution_floor_issue(20.0, floor_usdt=20.0) is None
    assert "执行下限" in str(_execution_floor_issue(19.99, floor_usdt=20.0))


def _hyperliquid_spec() -> ContractSpec:
    return ContractSpec(
        symbol="HYPEUSDT",
        min_order_qty=0.01,
        quantity_multiplier=0.01,
        min_order_usdt=5.0,
        quantity_precision=2,
        price_multiplier=0.001,
        price_precision=3,
    )


def test_target_drift_is_allowed_when_the_minimum_order_would_move_further_away() -> None:
    equity = 503.59357169
    price = 66.089
    issues = _position_target_issues(
        targets={"hyperliquid": -31.47 / equity},
        signed_notional_by_asset={"hyperliquid": -30.37},
        equity=equity,
        lot_notional_by_asset={"hyperliquid": 0.01 * price},
        prices_by_asset={"hyperliquid": price},
        contract_specs_by_asset={"hyperliquid": _hyperliquid_spec()},
    )

    assert issues == []


def test_target_drift_still_fails_when_a_tradeable_order_would_reduce_the_gap() -> None:
    equity = 503.59357169
    price = 66.089
    issues = _position_target_issues(
        targets={"hyperliquid": -31.47 / equity},
        signed_notional_by_asset={"hyperliquid": -20.0},
        equity=equity,
        lot_notional_by_asset={"hyperliquid": 0.01 * price},
        prices_by_asset={"hyperliquid": price},
        contract_specs_by_asset={"hyperliquid": _hyperliquid_spec()},
    )

    assert issues
    assert "HYPERLIQUID" in issues[0]


def test_short_stop_expectation_is_independent_of_the_journal_value() -> None:
    expectations = _position_short_stop_expectations(
        [
            {
                "symbol": "HYPEUSDT",
                "total": "0.46",
                "posSide": "short",
                "avgPrice": "67.308",
            }
        ],
        specs_by_symbol={"HYPEUSDT": _hyperliquid_spec()},
        short_stop_loss_pct=0.20,
    )

    assert expectations == {"HYPEUSDT": pytest.approx(80.77)}


def test_position_audit_requires_entry_price_for_short_stop_recomputation() -> None:
    issues = _position_data_issues(
        [
            {
                "symbol": "HYPEUSDT",
                "total": "0.46",
                "posSide": "short",
                "markPrice": "66.04",
            }
        ]
    )

    assert issues
    assert "avgPrice" in issues[0]


def test_short_stop_audit_rejects_a_missing_live_contract_spec() -> None:
    gaps = _short_stop_expectation_gaps(
        [
            {
                "symbol": "HYPEUSDT",
                "total": "0.46",
                "posSide": "short",
                "avgPrice": "67.308",
            }
        ],
        expected_stops={},
    )

    assert gaps == ["HYPEUSDT"]


def _entry(
    *,
    date: str,
    equity: float,
    capital_flow: float,
    day_pnl: float,
) -> JournalEntry:
    return JournalEntry(
        date=date,
        run_at_utc=f"{date}T03:06:00+00:00",
        signal_date=date,
        equity=equity,
        position_value=0.0,
        cash=equity,
        day_pnl=day_pnl,
        day_return=0.0,
        fees_today=0.0,
        funding_total=0.0,
        unrealised_pnl=0.0,
        capital_flow=capital_flow,
    )


def test_ledger_expected_equity_includes_flow_after_the_latest_snapshot() -> None:
    last = {
        "equity": 99.68,
        "positions": json.dumps([]),
    }

    expected, mismatches = _ledger_expected_equity(
        last,
        current_positions=[],
        capital_flow=400.0,
    )

    assert expected == pytest.approx(499.68)
    assert mismatches == []


def test_pnl_chain_excludes_capital_flow_from_strategy_performance() -> None:
    journal = pd.DataFrame(
        [
            _entry(date="2026-11-03", equity=99.68, capital_flow=0.0, day_pnl=0.0).as_row(),
            _entry(date="2026-11-04", equity=499.68, capital_flow=400.0, day_pnl=0.0).as_row(),
        ]
    )

    assert _pnl_chain_errors(journal) == []


def test_ledger_expected_equity_marks_a_short_in_the_adverse_direction() -> None:
    last = {
        "equity": 100.0,
        "positions": json.dumps(
            [
                {
                    "symbol": "NEARUSDT",
                    "side": "short",
                    "mark_price": 5.0,
                    "avg_price": 5.0,
                    "funding_cumulative": 0.10,
                }
            ]
        ),
    }

    expected, mismatches = _ledger_expected_equity(
        last,
        current_positions=[
            {
                "symbol": "NEARUSDT",
                "total": "20",
                "posSide": "short",
                "markPrice": "5.5",
                "avgPrice": "5.0",
                "totalFunding": "0.15",
            }
        ],
        capital_flow=0.0,
    )

    assert expected == pytest.approx(90.05)
    assert mismatches == []


def test_ledger_expected_equity_includes_funding_since_the_snapshot() -> None:
    last = {
        "equity": 100.0,
        "positions": json.dumps(
            [
                {
                    "symbol": "NEARUSDT",
                    "side": "short",
                    "qty": 20.0,
                    "mark_price": 5.0,
                    "avg_price": 5.0,
                    "funding_cumulative": 0.10,
                }
            ]
        ),
    }

    expected, mismatches = _ledger_expected_equity(
        last,
        current_positions=[
            {
                "symbol": "NEARUSDT",
                "total": "20",
                "posSide": "short",
                "markPrice": "5.0",
                "totalFunding": "0.13",
            }
        ],
        capital_flow=0.0,
    )

    assert expected == pytest.approx(100.03)
    assert mismatches == []


def test_ledger_expected_equity_rejects_a_missing_funding_baseline() -> None:
    last = {
        "equity": 100.0,
        "positions": json.dumps(
            [{"symbol": "NEARUSDT", "side": "short", "qty": 20.0, "mark_price": 5.0}]
        ),
    }

    _, mismatches = _ledger_expected_equity(
        last,
        current_positions=[
            {
                "symbol": "NEARUSDT",
                "total": "20",
                "posSide": "short",
                "markPrice": "5.0",
                "totalFunding": "0.13",
            }
        ],
        capital_flow=0.0,
    )

    assert any("资金费累计基线" in item for item in mismatches)


def test_ledger_expected_equity_rejects_a_side_flip_since_the_snapshot() -> None:
    last = {
        "equity": 100.0,
        "positions": json.dumps(
            [
                {
                    "symbol": "NEARUSDT",
                    "side": "long",
                    "mark_price": 5.0,
                    "avg_price": 5.0,
                    "funding_cumulative": 0.0,
                }
            ]
        ),
    }

    _, mismatches = _ledger_expected_equity(
        last,
        current_positions=[
            {
                "symbol": "NEARUSDT",
                "total": "20",
                "posSide": "short",
                "markPrice": "5.0",
                "totalFunding": "0.0",
            }
        ],
        capital_flow=0.0,
    )

    assert any("方向" in item for item in mismatches)


def test_ledger_expected_equity_rejects_a_quantity_change_since_the_snapshot() -> None:
    last = {
        "equity": 100.0,
        "positions": json.dumps(
            [
                {
                    "symbol": "NEARUSDT",
                    "side": "short",
                    "qty": 20.0,
                    "mark_price": 5.0,
                    "avg_price": 5.0,
                    "funding_cumulative": 0.0,
                }
            ]
        ),
    }

    _, mismatches = _ledger_expected_equity(
        last,
        current_positions=[
            {
                "symbol": "NEARUSDT",
                "total": "25",
                "posSide": "short",
                "markPrice": "5.0",
                "totalFunding": "0.0",
            }
        ],
        capital_flow=0.0,
    )

    assert any("数量" in item for item in mismatches)


def test_ledger_expected_equity_reports_malformed_position_json() -> None:
    expected, mismatches = _ledger_expected_equity(
        {"equity": 100.0, "positions": "not-json"},
        current_positions=[],
        capital_flow=0.0,
    )

    assert expected == pytest.approx(100.0)
    assert any("positions" in item for item in mismatches)


def test_latest_report_must_match_state_status_and_mode(tmp_path: Path) -> None:
    latest = tmp_path / "latest.json"
    latest.write_text(
        json.dumps(
            {
                "spec": "SPEC",
                "status": "error",
                "mode": "execution",
                "signal_date": "2026-11-13",
            }
        ),
        encoding="utf-8",
    )
    issues = _latest_report_state_issues(
        latest,
        state={
            "last_status": "ok",
            "last_run_mode": "protect_only",
            "active_event": {"signal_date": "2026-11-13"},
        },
        expected_spec="SPEC",
    )

    assert any("status" in issue for issue in issues)
    assert any("mode" in issue for issue in issues)


def test_latest_report_missing_is_an_explicit_issue(tmp_path: Path) -> None:
    issues = _latest_report_state_issues(
        tmp_path / "latest.json",
        state={"last_status": "ok"},
        expected_spec="SPEC",
    )

    assert issues and "missing" in issues[0]


def test_latest_fatal_report_is_not_called_inconsistent_after_a_completed_fallback(
    tmp_path: Path,
) -> None:
    """A later completed retry supersedes an older fatal report for that key."""

    latest = tmp_path / "latest.json"
    latest.write_text(
        json.dumps(
            {
                "spec": "SPEC",
                "status": "error",
                "mode": "execution",
                "signal_date": "2026-11-20",
                "occurred_at": "2026-11-21T01:05:00+00:00",
            }
        ),
        encoding="utf-8",
    )

    issues = _latest_report_state_issues(
        latest,
        state={
            "last_status": "ok",
            "last_run_mode": "protect_only",
            "last_run_at": "2026-11-21T01:35:00+00:00",
            "active_event": {"signal_date": "2026-11-20"},
        },
        expected_spec="SPEC",
    )

    assert issues == []


def test_position_signed_notional_preserves_hedge_and_one_way_shorts() -> None:
    assert _position_signed_notional(
        {"total": "20", "posSide": "short", "markPrice": "5"}
    ) == pytest.approx(-100.0)
    assert _position_signed_notional(
        {"total": "-20", "posSide": "net", "markPrice": "5"}
    ) == pytest.approx(-100.0)
    assert _position_signed_notional(
        {"total": "20", "posSide": "long", "markPrice": "5"}
    ) == pytest.approx(100.0)


def test_protected_short_symbols_requires_a_recorded_stop() -> None:
    journal = pd.DataFrame(
        [
            {
                "trades": json.dumps(
                    [
                        {"symbol": "NEARUSDT", "side": "sell", "stop_loss": 6.0},
                        {"symbol": "SOLUSDT", "side": "sell", "stop_loss": None},
                    ]
                )
            }
        ]
    )

    assert protected_short_symbols(journal) == {"NEARUSDT"}
    assert protected_short_stops(journal) == {"NEARUSDT": 6.0}


def test_protected_short_stops_prefers_the_normalized_venue_stop() -> None:
    journal = pd.DataFrame(
        [
            {
                "trades": json.dumps(
                    [
                        {
                            "symbol": "NEARUSDT",
                            "position_side": "short",
                            "action": "OPEN",
                            "side": "sell",
                            "qty": 10.0,
                            "stop_loss": 6.0,
                            "requested_stop_loss": 6.0,
                            "normalized_stop_loss": 6.6,
                            "stop_trigger_by": "mark",
                            "stop_order_type": "market",
                        }
                    ]
                )
            }
        ]
    )

    assert protected_short_stops(journal) == {"NEARUSDT": 6.6}


def test_protected_short_stops_refreshes_from_a_quiet_position_snapshot() -> None:
    journal = pd.DataFrame(
        [
            {
                "trades": json.dumps(
                    [
                        {
                            "symbol": "NEARUSDT",
                            "position_side": "short",
                            "action": "OPEN",
                            "side": "sell",
                            "qty": 10.0,
                            "stop_loss": 6.0,
                            "requested_stop_loss": 6.0,
                            "normalized_stop_loss": 6.6,
                            "stop_trigger_by": "mark",
                            "stop_order_type": "market",
                        }
                    ]
                ),
                "positions": json.dumps(
                    [
                        {
                            "symbol": "NEARUSDT",
                            "side": "short",
                            "qty": 10.0,
                            "normalized_stop_loss": 6.6,
                        }
                    ]
                ),
            },
            {
                "trades": json.dumps([]),
                "positions": json.dumps(
                    [
                        {
                            "symbol": "NEARUSDT",
                            "side": "short",
                            "qty": 10.0,
                            "normalized_stop_loss": 6.7,
                        }
                    ]
                ),
            },
        ]
    )

    assert protected_short_stops(journal) == {"NEARUSDT": 6.7}


def test_external_close_ends_the_old_short_cycle_before_a_reopen() -> None:
    journal = pd.DataFrame(
        [
            {
                "trades": json.dumps(
                    [
                        {
                            "symbol": "NEARUSDT",
                            "position_side": "short",
                            "action": "OPEN",
                            "side": "sell",
                            "qty": 10.0,
                            "stop_loss": 6.0,
                            "requested_stop_loss": 6.0,
                            "stop_trigger_by": "mark",
                            "stop_order_type": "market",
                        },
                        {
                            "symbol": "NEARUSDT",
                            "position_side": "short",
                            "action": "EXTERNAL_CLOSE",
                            "side": "buy",
                            "qty": 10.0,
                        },
                    ]
                )
            },
            {
                "trades": json.dumps(
                    [
                        {
                            "symbol": "NEARUSDT",
                            "position_side": "short",
                            "action": "OPEN",
                            "side": "sell",
                            "qty": 10.0,
                            "stop_loss": 7.0,
                            "requested_stop_loss": 7.0,
                            "stop_trigger_by": "mark",
                            "stop_order_type": "market",
                        }
                    ]
                )
            },
        ]
    )

    assert protected_short_stops(journal) == {"NEARUSDT": 7.0}


def test_protected_short_symbols_survives_a_quiet_hold_day() -> None:
    journal = pd.DataFrame(
        [
            {
                "date": "2026-11-13",
                "trades": json.dumps(
                    [
                        {
                            "symbol": "NEARUSDT",
                            "position_side": "short",
                            "action": "OPEN",
                            "side": "sell",
                            "qty": 10.0,
                            "stop_loss": 6.0,
                            "stop_trigger_by": "mark",
                            "stop_order_type": "market",
                        }
                    ]
                ),
                "positions": json.dumps(
                    [{"symbol": "NEARUSDT", "side": "short"}]
                ),
            },
            {
                "date": "2026-11-14",
                "trades": "[]",
                "positions": json.dumps(
                    [{"symbol": "NEARUSDT", "side": "short"}]
                ),
            },
        ]
    )

    assert protected_short_symbols(journal) == {"NEARUSDT"}


def test_old_stop_does_not_mask_an_unprotected_reopened_short() -> None:
    journal = pd.DataFrame(
        [
            {
                "date": "2026-11-10",
                "trades": json.dumps(
                    [
                        {
                            "symbol": "NEARUSDT",
                            "position_side": "short",
                            "action": "OPEN",
                            "side": "sell",
                            "qty": 10.0,
                            "stop_loss": 6.0,
                            "stop_trigger_by": "mark",
                            "stop_order_type": "market",
                        }
                    ]
                ),
                "positions": json.dumps(
                    [{"symbol": "NEARUSDT", "side": "short"}]
                ),
            },
            {
                "date": "2026-11-11",
                "trades": json.dumps(
                    [
                        {
                            "symbol": "NEARUSDT",
                            "position_side": "short",
                            "action": "CLOSE",
                            "side": "buy",
                            "qty": 10.0,
                            "stop_loss": None,
                        }
                    ]
                ),
                "positions": "[]",
            },
            {
                "date": "2026-11-12",
                "trades": "[]",
                "positions": json.dumps(
                    [{"symbol": "NEARUSDT", "side": "short"}]
                ),
            },
        ]
    )

    assert protected_short_symbols(journal) == set()


def test_reopened_short_with_a_bad_new_stop_metadata_is_not_protected() -> None:
    journal = pd.DataFrame(
        [
            {
                "date": "2026-11-13",
                "trades": json.dumps(
                    [
                        {
                            "symbol": "NEARUSDT",
                            "position_side": "short",
                            "action": "OPEN",
                            "side": "sell",
                            "qty": 10.0,
                            "stop_loss": 6.0,
                            "stop_trigger_by": "last_price",
                            "stop_order_type": "market",
                        }
                    ]
                ),
                "positions": json.dumps(
                    [{"symbol": "NEARUSDT", "side": "short"}]
                ),
            }
        ]
    )

    assert protected_short_symbols(journal) == set()


def test_short_stop_must_match_the_requested_stop_price() -> None:
    journal = pd.DataFrame(
        [
            {
                "date": "2026-11-13",
                "trades": json.dumps(
                    [
                        {
                            "symbol": "NEARUSDT",
                            "position_side": "short",
                            "action": "OPEN",
                            "side": "sell",
                            "qty": 10.0,
                            "requested_stop_loss": 5.5,
                            "stop_loss": 6.0,
                            "stop_trigger_by": "mark",
                            "stop_order_type": "market",
                        }
                    ]
                ),
                "positions": json.dumps(
                    [{"symbol": "NEARUSDT", "side": "short"}]
                ),
            }
        ]
    )

    assert protected_short_symbols(journal) == set()


def test_unfilled_short_order_does_not_create_stop_protection() -> None:
    journal = pd.DataFrame(
        [
            {
                "date": "2026-11-13",
                "trades": json.dumps(
                    [
                        {
                            "symbol": "NEARUSDT",
                            "position_side": "short",
                            "action": "OPEN",
                            "side": "sell",
                            "qty": 0.0,
                            "status": "live",
                            "stop_loss": 6.0,
                            "stop_trigger_by": "mark",
                            "stop_order_type": "market",
                        }
                    ]
                ),
            }
        ]
    )

    assert protected_short_symbols(journal) == set()


def test_trade_mismatch_checks_the_attached_short_stop() -> None:
    trade = {
        "qty": 10.0,
        "avg_price": 5.0,
        "fee": 0.03,
        "stop_loss": 6.0,
    }
    venue = {
        "cumExecQty": "10",
        "avgPrice": "5",
        "feeDetail": [{"fee": "0.03", "feeCoin": "USDT"}],
        "stopLoss": "6",
        "slTriggerBy": "mark",
        "slOrderType": "market",
    }
    assert _trade_mismatch(trade, venue) is None

    venue["stopLoss"] = "5.8"
    mismatch = _trade_mismatch(trade, venue)
    assert mismatch is not None
    assert "止损" in mismatch


def test_trade_mismatch_allows_order_info_price_truncated_by_one_tick() -> None:
    # Bitget order-info and order-history returned these two values for the same
    # AVAX fill (order 1513308886042525696).  The notional and fees are equal;
    # only the grid-truncated representation of the average differs.
    trade = {
        "qty": 9.9,
        "avg_price": 5.477,
        "fee": 0.03253776,
    }
    venue = {
        "cumExecQty": "9.9",
        "avgPrice": "5.4777373737373739",
        "feeDetail": [{"fee": "0.03253776", "feeCoin": "USDT"}],
    }

    assert _trade_mismatch(trade, venue, price_multiplier=0.001) is None
    # More than one full tick must remain a hard accounting mismatch.
    assert _trade_mismatch(
        {**trade, "avg_price": 5.476},
        venue,
        price_multiplier=0.001,
    ) is not None


def test_trade_mismatch_uses_strict_top_level_fee_fallback() -> None:
    trade = {"qty": 1.0, "avg_price": 5.0, "fee": 0.04}
    venue = {
        "cumExecQty": "1",
        "avgPrice": "5",
        "fee": "0.04",
        "feeCoin": "USDT",
    }

    assert _trade_mismatch(trade, venue) is None


def test_trade_mismatch_rejects_conflicting_fee_sources() -> None:
    trade = {"qty": 1.0, "avg_price": 5.0, "fee": 0.01}
    venue = {
        "cumExecQty": "1",
        "avgPrice": "5",
        "feeDetail": [{"fee": "0.01", "feeCoin": "USDT"}],
        "fee": "0.02",
        "feeCoin": "USDT",
    }

    mismatch = _trade_mismatch(trade, venue)

    assert mismatch is not None
    assert "feeDetail 非法" in mismatch


def test_trade_mismatch_rejects_a_filled_order_without_fee_evidence() -> None:
    trade = {"qty": 1.0, "avg_price": 5.0, "fee": 0.0}
    venue = {"cumExecQty": "1", "avgPrice": "5", "feeDetail": []}

    mismatch = _trade_mismatch(trade, venue)

    assert mismatch is not None
    assert "feeDetail 非法" in mismatch
    assert "no fee evidence" in mismatch


@pytest.mark.parametrize(
    ("trade", "venue"),
    [
        (
            {"qty": None, "avg_price": None, "fee": 0.0},
            {"cumExecQty": None, "avgPrice": None, "feeDetail": []},
        ),
        (
            {"qty": "oops", "avg_price": 5.0, "fee": 0.0},
            {"cumExecQty": "1", "avgPrice": "5", "fee": "0", "feeCoin": "USDT"},
        ),
        (
            {"qty": 1.0, "avg_price": 5.0, "fee": 0.0},
            {"cumExecQty": "oops", "avgPrice": "5", "fee": "0", "feeCoin": "USDT"},
        ),
        (
            {"qty": 1.0, "avg_price": 5.0, "fee": 0.0},
            {"cumExecQty": "1", "avgPrice": "oops", "fee": "0", "feeCoin": "USDT"},
        ),
        (
            {"qty": 1.0, "avg_price": 5.0, "fee": "oops"},
            {"cumExecQty": "1", "avgPrice": "5", "fee": "0", "feeCoin": "USDT"},
        ),
    ],
)
def test_trade_mismatch_rejects_invalid_qty_or_price_on_either_side(
    trade: dict,
    venue: dict,
) -> None:
    mismatch = _trade_mismatch(trade, venue)

    assert mismatch is not None
    assert "非法" in mismatch or "missing" in mismatch


@pytest.mark.parametrize(
    "fee_detail",
    [
        "oops",
        ["oops"],
        [{"fee": "oops", "feeCoin": "USDT"}],
        [{"fee": "inf", "feeCoin": "USDT"}],
        [{"fee": "0.01"}],
        [{"fee": "0.01", "feeCoin": ""}],
        [{"fee": "0.01", "feeCoin": "BGB"}],
        [
            {"fee": "0.01", "feeCoin": "USDT"},
            {"fee": "0.02", "feeCoin": "BGB"},
        ],
    ],
)
def test_trade_mismatch_rejects_malformed_exchange_fee_detail(
    fee_detail: object,
) -> None:
    trade = {"qty": 1.0, "avg_price": 5.0, "fee": 0.0}
    venue = {
        "cumExecQty": "1",
        "avgPrice": "5",
        "feeDetail": fee_detail,
    }

    mismatch = _trade_mismatch(trade, venue)

    assert mismatch is not None
    assert "feeDetail 非法" in mismatch


def test_open_short_requires_a_recorded_stop_trade() -> None:
    journal = pd.DataFrame(
        [
            {
                "date": "2026-11-13",
                "trades": json.dumps(
                    [
                        {
                            "symbol": "NEARUSDT",
                            "side": "sell",
                            "stop_loss": 6.0,
                        }
                    ]
                ),
            }
        ]
    )
    positions = [
        {"symbol": "NEARUSDT", "total": "10", "posSide": "short", "markPrice": "5"}
    ]

    assert _short_stop_gaps(journal, positions) == []

    journal.loc[0, "trades"] = json.dumps(
        [{"symbol": "NEARUSDT", "side": "sell", "stop_loss": None}]
    )
    assert _short_stop_gaps(journal, positions) == ["NEARUSDT"]


def test_journal_trade_rows_must_be_valid_objects() -> None:
    from scripts.audit_live_track import _journal_trade_rows

    assert _journal_trade_rows('[{"order_id": "1"}]') == [{"order_id": "1"}]
    with pytest.raises(ValueError, match="invalid JSON"):
        _journal_trade_rows("not-json")
    with pytest.raises(ValueError, match="array of objects"):
        _journal_trade_rows('["not-an-object"]')


def test_position_risk_checks_require_isolated_two_x_and_the_margin_buffer() -> None:
    from scripts.audit_live_track import _position_risk_issues

    positions = [
        {
            "symbol": "NEARUSDT",
            "total": "20",
            "posSide": "long",
            "markPrice": "5",
            "marginMode": "isolated",
            "leverage": "2",
            "positionBalance": "51.5",
        }
    ]
    assert _position_risk_issues(positions) == []

    positions[0]["marginMode"] = "crossed"
    positions[0]["leverage"] = "3"
    positions[0]["positionBalance"] = "40"
    issues = _position_risk_issues(positions)
    assert any("marginMode" in issue for issue in issues)
    assert any("leverage" in issue for issue in issues)
    assert any("margin" in issue for issue in issues)


def test_unknown_position_symbols_cannot_be_silently_dropped() -> None:
    from scripts.audit_live_track import _unknown_position_symbols

    assert _unknown_position_symbols(
        [{"symbol": "NEARUSDT"}, {"symbol": "MYSTERYUSDT"}],
        {"near": "NEARUSDT"},
    ) == ["MYSTERYUSDT"]


def test_account_audit_rejects_missing_or_non_numeric_core_fields() -> None:
    from scripts.audit_live_track import _account_data_issues

    issues = _account_data_issues(
        {
            "usdtEquity": "bad",
            "assets": [{"coin": "USDT", "balance": None}],
        }
    )

    assert any("usdtEquity" in issue for issue in issues)
    assert any("balance" in issue for issue in issues)


def test_account_audit_rejects_invalid_non_usdt_asset_value() -> None:
    from scripts.audit_live_track import _account_data_issues

    issues = _account_data_issues(
        {
            "usdtEquity": "100",
            "usdtUnrealisedPnl": "0",
            "positionValue": "0",
            "assets": [
                {"coin": "USDT", "balance": "100", "available": "100"},
                {"coin": "BGB", "balance": "1", "usdValue": "bad"},
            ],
        }
    )

    assert any("BGB" in issue and "usdValue" in issue for issue in issues)


def test_usdt_equivalent_balance_includes_non_usdt_collateral() -> None:
    from scripts.audit_live_track import _usdt_equivalent_balance

    balance = _usdt_equivalent_balance(
        {
            "assets": [
                {"coin": "USDT", "equity": "499.45972246", "usdValue": "498.97250755"},
                {"coin": "BGB", "equity": "0.10349572", "usdValue": "0.16973777"},
            ]
        }
    )

    assert balance == pytest.approx(499.62946023)


def test_account_identity_includes_isolated_position_margin() -> None:
    from scripts.audit_live_track import _account_identity_components

    assets = {
        "usdtEquity": "499.59468426",
        "usdtUnrealisedPnl": "0.0413",
        "assets": [
            {"coin": "USDT", "equity": "436.54408782"},
            {"coin": "BGB", "usdValue": "0.16642705"},
        ],
    }
    positions = [
        {
            "symbol": "ZECUSDT",
            "total": "0.035",
            "posSide": "short",
            "positionBalance": "16.00555047",
        },
        {
            "symbol": "HYPEUSDT",
            "total": "0.46",
            "posSide": "short",
            "positionBalance": "16.02101533",
        },
        {
            "symbol": "NEARUSDT",
            "total": "9",
            "posSide": "short",
            "positionBalance": "15.23275542",
        },
        {
            "symbol": "BCHUSDT",
            "total": "0.14",
            "posSide": "short",
            "positionBalance": "15.58343122",
        },
    ]

    equity, collateral, isolated, unrealised = _account_identity_components(
        assets, positions
    )

    assert equity == pytest.approx(499.59468426)
    assert collateral == pytest.approx(436.71051487)
    assert isolated == pytest.approx(62.84275244)
    assert unrealised == pytest.approx(0.0413)
    assert collateral + isolated + unrealised == pytest.approx(equity, abs=0.001)


def test_position_value_accepts_zero_assets_field_for_isolated_legs() -> None:
    from scripts.audit_live_track import _position_value_reconciliation

    positions = [
        {
            "symbol": "NEARUSDT",
            "total": "9",
            "posSide": "short",
            "markPrice": "3.2706",
            "marginMode": "isolated",
            "positionBalance": "15.23275542",
        }
    ]

    ok, detail = _position_value_reconciliation(0.0, 29.4354, positions)

    assert ok
    assert "positionValue=0" in detail
    assert "current-position" in detail


def test_ledger_equity_tolerance_allows_snapshot_noise_but_stays_bounded() -> None:
    from scripts.audit_live_track import _ledger_equity_tolerance

    assert _ledger_equity_tolerance(499.6) == pytest.approx(0.25)
    assert _ledger_equity_tolerance(1_000_000.0) == pytest.approx(200.0)


def test_position_audit_rejects_an_invalid_total_and_mark_price() -> None:
    from scripts.audit_live_track import _position_data_issues

    issues = _position_data_issues(
        [
            {"symbol": "NEARUSDT", "total": "bad", "markPrice": "5"},
            {"symbol": "TRXUSDT", "total": "10", "markPrice": "nan"},
            {"symbol": "SOLUSDT", "total": "10", "posSide": "side_typo", "markPrice": "5"},
        ]
    )

    assert any("NEARUSDT" in issue and "total" in issue for issue in issues)
    assert any("TRXUSDT" in issue and "markPrice" in issue for issue in issues)
    assert any("SOLUSDT" in issue and "posSide" in issue for issue in issues)


def test_position_audit_rejects_a_non_positive_mark_price() -> None:
    from scripts.audit_live_track import _position_data_issues

    issues = _position_data_issues(
        [{"symbol": "NEARUSDT", "total": "10", "markPrice": "0"}]
    )

    assert any("NEARUSDT" in issue and "positive" in issue for issue in issues)


@pytest.mark.parametrize("field", ["unrealisedPnl", "totalFunding"])
def test_position_audit_requires_finite_pnl_and_funding(field: str) -> None:
    row = {
        "symbol": "NEARUSDT",
        "total": "-9",
        "posSide": "short",
        "avgPrice": "5",
        "markPrice": "4.8",
        "unrealisedPnl": "1.8",
        "totalFunding": "0.02",
    }
    row[field] = "nan"

    issues = _position_data_issues([row])

    assert any(field in issue for issue in issues)


def test_position_audit_rejects_duplicate_or_opposite_hedge_legs() -> None:
    issues = _position_side_issues(
        [
            {"symbol": "NEARUSDT", "total": "10", "posSide": "long", "markPrice": "5"},
            {"symbol": "NEARUSDT", "total": "2", "posSide": "short", "markPrice": "5"},
            {"symbol": "SOLUSDT", "total": "3", "posSide": "long", "markPrice": "100"},
            {"symbol": "SOLUSDT", "total": "4", "posSide": "long", "markPrice": "100"},
        ]
    )

    assert "NEARUSDT:long+short" in issues
    assert "SOLUSDT:duplicate-long" in issues


def test_venue_stop_coverage_requires_a_live_mark_market_stop_per_short() -> None:
    from scripts.audit_live_track import _venue_short_stop_gaps

    positions = [
        {"symbol": "NEARUSDT", "total": "10", "posSide": "short", "markPrice": "5"},
        {"symbol": "SOLUSDT", "total": "10", "posSide": "short", "markPrice": "5"},
    ]
    strategy_orders = [
        {
            "symbol": "NEARUSDT",
            "posSide": "short",
            "side": "buy",
            "qty": "10",
            "stopLoss": "6",
            "slTriggerBy": "mark",
            "slOrderType": "market",
        }
    ]

    assert _venue_short_stop_gaps(positions, strategy_orders) == ["SOLUSDT"]

    strategy_orders.append(
        {
            "symbol": "SOLUSDT",
            "posSide": "short",
            "side": "buy",
            "qty": "10",
            "stopLoss": "6",
            "slTriggerBy": "last_price",
            "slOrderType": "market",
        }
    )
    assert _venue_short_stop_gaps(positions, strategy_orders) == ["SOLUSDT"]


def test_venue_stop_coverage_rejects_a_modified_stop_price() -> None:
    from scripts.audit_live_track import _venue_short_stop_gaps

    positions = [
        {"symbol": "NEARUSDT", "total": "10", "posSide": "short", "markPrice": "5"}
    ]
    strategy_orders = [
        {
            "symbol": "NEARUSDT",
            "posSide": "short",
            "side": "buy",
            "qty": "10",
            "stopLoss": "5.5",
            "slTriggerBy": "mark",
            "slOrderType": "market",
            "status": "pending",
        }
    ]

    assert _venue_short_stop_gaps(
        positions,
        strategy_orders,
        expected_stops={"NEARUSDT": 6.0},
    ) == ["NEARUSDT"]


def test_venue_stop_coverage_rejects_a_stop_that_is_too_wide() -> None:
    from scripts.audit_live_track import _venue_short_stop_gaps

    positions = [
        {"symbol": "NEARUSDT", "total": "10", "posSide": "short", "markPrice": "5"}
    ]
    strategy_orders = [
        {
            "symbol": "NEARUSDT",
            "posSide": "short",
            "side": "buy",
            "qty": "10",
            "stopLoss": "8",
            "slTriggerBy": "mark",
            "slOrderType": "market",
            "status": "pending",
        }
    ]

    assert _venue_short_stop_gaps(
        positions,
        strategy_orders,
        expected_stops={"NEARUSDT": 6.0},
    ) == ["NEARUSDT"]


def test_venue_stop_coverage_accepts_one_way_net_position_side() -> None:
    from scripts.audit_live_track import _venue_short_stop_gaps

    positions = [
        {"symbol": "NEARUSDT", "total": "-10", "posSide": "net", "markPrice": "5"}
    ]
    strategy_orders = [
        {
            "symbol": "NEARUSDT",
            "posSide": "net",
            "side": "buy",
            "qty": "10",
            "stopLoss": "6",
            "slTriggerBy": "mark",
            "slOrderType": "market",
            "status": "pending",
        }
    ]

    assert _venue_short_stop_gaps(
        positions,
        strategy_orders,
        expected_stops={"NEARUSDT": 6.0},
    ) == []


def test_multiple_exchange_stops_must_collectively_cover_the_short() -> None:
    from scripts.audit_live_track import _venue_short_stop_gaps

    positions = [
        {"symbol": "NEARUSDT", "total": "4", "posSide": "short", "markPrice": "3.545"}
    ]
    full = [
        {
            "symbol": "NEARUSDT",
            "posSide": "short",
            "side": "buy",
            "qty": "2",
            "stopLoss": "4.2538",
            "slTriggerBy": "mark",
            "slOrderType": "market",
            "status": "pending",
        },
        {
            "symbol": "NEARUSDT",
            "posSide": "short",
            "side": "buy",
            "qty": "2",
            "stopLoss": "4.2542",
            "slTriggerBy": "mark",
            "slOrderType": "market",
            "status": "pending",
        },
    ]

    assert _venue_short_stop_gaps(
        positions,
        full,
        expected_stops={"NEARUSDT": 4.2542},
    ) == []
    assert _venue_short_stop_gaps(
        positions,
        full[:1],
        expected_stops={"NEARUSDT": 4.2542},
    ) == ["NEARUSDT"]
    assert _venue_short_stop_gaps(
        positions,
        [{**full[0], "stopLoss": "4.2542"}],
        expected_stops={"NEARUSDT": 4.2542},
    ) == ["NEARUSDT"]


def test_short_stop_audit_rejects_multiple_active_stops_for_one_short() -> None:
    positions = [
        {"symbol": "NEARUSDT", "total": "4", "posSide": "short", "markPrice": "3.545"}
    ]
    strategy_orders = [
        {
            "symbol": "NEARUSDT",
            "posSide": "short",
            "side": "buy",
            "qty": "2",
            "stopLoss": "4.2538",
            "slTriggerBy": "mark",
            "slOrderType": "market",
            "status": "pending",
        },
        {
            "symbol": "NEARUSDT",
            "posSide": "short",
            "side": "buy",
            "qty": "2",
            "stopLoss": "4.2542",
            "slTriggerBy": "mark",
            "slOrderType": "market",
            "status": "pending",
        },
    ]

    assert _short_stop_duplicate_issues(positions, strategy_orders) == ["NEARUSDT"]


def test_short_stop_must_fire_before_the_isolated_liquidation_price() -> None:
    positions = [
        {
            "symbol": "NEARUSDT",
            "total": "4",
            "posSide": "short",
            "avgPrice": "3.545",
            "liquidationPrice": "5.5",
        }
    ]

    assert _short_stop_liquidation_issues(
        positions,
        expected_stops={"NEARUSDT": 6.0},
    ) == ["NEARUSDT"]


def test_orphan_strategy_orders_are_not_silently_accepted() -> None:
    positions = [
        {"symbol": "NEARUSDT", "total": "10", "posSide": "short", "markPrice": "5"}
    ]
    strategy_orders = [
        {
            "orderId": "expected",
            "symbol": "NEARUSDT",
            "posSide": "short",
            "side": "buy",
            "qty": "10",
            "stopLoss": "6",
            "slTriggerBy": "mark",
            "slOrderType": "market",
            "status": "pending",
        },
        {
            "orderId": "orphan",
            "symbol": "SOLUSDT",
            "posSide": "short",
            "side": "buy",
            "qty": "10",
            "stopLoss": "100",
            "slTriggerBy": "mark",
            "slOrderType": "market",
            "status": "pending",
        },
    ]

    issues = _orphan_strategy_order_issues(
        positions,
        strategy_orders,
    )

    assert issues == ["SOLUSDT:orphan"]


def test_any_pending_regular_order_fails_the_full_chain_audit() -> None:
    assert _unfilled_order_issues([]) == []
    assert _unfilled_order_issues(
        [
            {
                "symbol": "NEARUSDT",
                "orderId": "123",
                "clientOid": "manual",
                "side": "buy",
                "qty": "2",
                "cumExecQty": "0",
            }
        ]
    ) == ["NEARUSDT:123:manual:buy:0/2"]

def test_funding_delta_check_rejects_repeating_a_cumulative_snapshot() -> None:
    from scripts.audit_live_track import _funding_delta_errors

    positions_before = [
        {
            "symbol": "NEARUSDT",
            "side": "long",
            "qty": 20.0,
            "funding_cumulative": -0.10,
        }
    ]
    positions_after = [
        {
            "symbol": "NEARUSDT",
            "side": "long",
            "qty": 20.0,
            "funding_cumulative": -0.13,
        }
    ]
    journal = pd.DataFrame(
        [
            {"date": "2026-11-03", "positions": json.dumps(positions_before), "funding_total": 0.0},
            {"date": "2026-11-04", "positions": json.dumps(positions_after), "funding_total": -0.13},
        ]
    )

    errors = _funding_delta_errors(journal)

    assert len(errors) == 1
    assert "资金费" in errors[0]

    journal.loc[1, "funding_total"] = -0.03
    assert _funding_delta_errors(journal) == []


def test_funding_delta_check_skips_a_close_and_reopen_cycle() -> None:
    from scripts.audit_live_track import _funding_delta_errors

    previous = [
        {
            "symbol": "NEARUSDT",
            "side": "short",
            "qty": 20.0,
            "avg_price": 3.10,
            "funding_cumulative": 0.10,
        }
    ]
    current = [
        {
            "symbol": "NEARUSDT",
            "side": "short",
            "qty": 18.0,
            "avg_price": 3.20,
            "funding_cumulative": 0.02,
        }
    ]
    journal = pd.DataFrame(
        [
            {"date": "2026-11-03", "positions": json.dumps(previous), "funding_total": 0.0},
            {"date": "2026-11-04", "positions": json.dumps(current), "funding_total": 0.12},
        ]
    )

    assert _funding_delta_errors(journal) == []


def test_registered_venue_drill_orders_are_not_reported_as_missing_journal(tmp_path) -> None:
    from scripts.audit_live_track import _load_drill_order_ids, _unjournaled_order_ids

    registry = tmp_path / "drill.json"
    registry.write_text(
        json.dumps(
            {
                "orders": [
                    {
                        "order_id": "2",
                        "client_oid": "a20fixeddrill",
                        "purpose": "venue capability drill",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    history = [
        {"orderId": "2", "clientOid": "a20fixeddrill", "orderStatus": "filled", "cumExecQty": "3"},
    ]

    assert _load_drill_order_ids(registry) == {"2"}
    assert (
        _unjournaled_order_ids(history, pd.DataFrame(), ignored_order_ids={"2"})
        == []
    )


def test_prior_track_order_registry_must_exist_when_configured(tmp_path) -> None:
    from scripts.audit_live_track import _load_prior_track_order_ids

    missing = tmp_path / "missing-prior-orders.json"
    with pytest.raises(ValueError, match="prior-track order registry"):
        _load_prior_track_order_ids(missing)

    registry = tmp_path / "prior-orders.json"
    registry.write_text(
        json.dumps(
            {
                "orders": [
                    {
                        "order_id": "pre-migration-1",
                        "client_oid": "a20ls45",
                        "purpose": "LS45 production position carried into LS104 baseline",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    assert _load_prior_track_order_ids(registry) == {"pre-migration-1"}


def test_every_filled_strategy_order_must_appear_in_the_journal() -> None:
    from scripts.audit_live_track import _unjournaled_order_ids

    journal = pd.DataFrame(
        [
            {
                "date": "2026-11-13",
                "trades": json.dumps(
                    [
                        {
                            "order_id": "1",
                            "qty": 2.0,
                            "status": "filled",
                        }
                    ]
                ),
            }
        ]
    )
    history = [
        {"orderId": "1", "clientOid": "a20one", "symbol": "NEARUSDT", "orderStatus": "filled", "cumExecQty": "2"},
        {"orderId": "2", "clientOid": "a20two", "symbol": "NEARUSDT", "orderStatus": "filled", "cumExecQty": "3"},
        {"orderId": "3", "clientOid": "manual", "symbol": "NEARUSDT", "orderStatus": "filled", "cumExecQty": "4"},
        {"orderId": "4", "clientOid": "a20zero", "symbol": "NEARUSDT", "orderStatus": "cancelled", "cumExecQty": "0"},
        {"orderId": "5", "clientOid": "outside", "symbol": "BTCUSDT", "orderStatus": "filled", "cumExecQty": "1"},
    ]

    assert _unjournaled_order_ids(
        history,
        journal,
        tracked_symbols={"NEARUSDT"},
    ) == ["2", "3"]


def test_latest_journal_short_quantities_ignore_other_sides() -> None:
    entry = JournalEntry(
        date="2026-11-14",
        run_at_utc="2026-11-14T16:38:00+00:00",
        signal_date="2026-11-13",
        equity=500.0,
        position_value=50.0,
        cash=450.0,
        day_pnl=0.0,
        day_return=0.0,
        fees_today=0.0,
        funding_total=0.0,
        unrealised_pnl=0.0,
        positions=[
            {"symbol": "NEARUSDT", "side": "short", "qty": 9.0},
            {"symbol": "LINKUSDT", "side": "long", "qty": 2.0},
        ],
    )
    frame = pd.DataFrame([entry.as_row()])

    assert latest_short_quantities(frame) == {"NEARUSDT": pytest.approx(9.0)}


def test_event_quantity_target_allows_price_drift_without_daily_rebalance() -> None:
    issues = _event_quantity_issues(
        target_quantities={"NEARUSDT": 9.0},
        target_weights={"near": -0.0625},
        symbol_assets={"NEARUSDT": "near"},
        positions=[
            {
                "symbol": "NEARUSDT",
                "posSide": "short",
                "total": "9",
                "markPrice": "4.0",
            }
        ],
        specs_by_symbol={"NEARUSDT": ContractSpec("NEARUSDT", min_order_qty=1.0)},
        event_prices={"near": 5.0},
        stopped_symbols={},
    )

    assert issues == []


def test_event_quantity_target_fails_a_partial_leg() -> None:
    issues = _event_quantity_issues(
        target_quantities={"NEARUSDT": 9.0},
        target_weights={"near": -0.0625},
        symbol_assets={"NEARUSDT": "near"},
        positions=[
            {
                "symbol": "NEARUSDT",
                "posSide": "short",
                "total": "4",
                "markPrice": "5.0",
            }
        ],
        specs_by_symbol={"NEARUSDT": ContractSpec("NEARUSDT", min_order_qty=1.0)},
        event_prices={"near": 5.0},
        stopped_symbols={},
    )

    assert issues == ["NEARUSDT 目标数量 9 vs 实际 -4"]


def test_event_quantity_target_rejects_an_invalid_frozen_quantity() -> None:
    issues = _event_quantity_issues(
        target_quantities={"NEARUSDT": "oops"},
        target_weights={"near": -0.0625},
        symbol_assets={"NEARUSDT": "near"},
        positions=[],
        specs_by_symbol={"NEARUSDT": ContractSpec("NEARUSDT", min_order_qty=1.0)},
        event_prices={"near": 5.0},
        stopped_symbols={},
    )

    assert issues
    assert "目标数量" in issues[0]


def test_event_quantity_target_requires_a_positive_event_price() -> None:
    issues = _event_quantity_issues(
        target_quantities={"NEARUSDT": 9.0},
        target_weights={"near": -0.0625},
        symbol_assets={"NEARUSDT": "near"},
        positions=[],
        specs_by_symbol={"NEARUSDT": ContractSpec("NEARUSDT", min_order_qty=1.0)},
        event_prices={},
        stopped_symbols={},
    )

    assert issues
    assert "事件价格" in issues[0]


def test_event_quantity_target_rejects_a_missing_quantity_anchor() -> None:
    issues = _event_quantity_issues(
        target_quantities={},
        target_weights={"near": -0.0625},
        symbol_assets={"NEARUSDT": "near"},
        positions=[],
        specs_by_symbol={"NEARUSDT": ContractSpec("NEARUSDT", min_order_qty=1.0)},
        event_prices={"near": 5.0},
        stopped_symbols={},
    )

    assert issues == ["事件缺少冻结目标数量"]


def test_event_quantity_target_accepts_a_journaled_stop_closure() -> None:
    issues = _event_quantity_issues(
        target_quantities={"NEARUSDT": 9.0},
        target_weights={"near": -0.0625},
        symbol_assets={"NEARUSDT": "near"},
        positions=[],
        specs_by_symbol={"NEARUSDT": ContractSpec("NEARUSDT", min_order_qty=1.0)},
        event_prices={"near": 5.0},
        stopped_symbols={
            "NEARUSDT": {
                "order_id": "executed-stop-1",
                "strategy_order_id": "strategy-stop-1",
                "triggered_at": "2026-11-15T00:00:00+00:00",
                "quantity": 9.0,
            }
        },
    )

    assert issues == []


def test_event_quantity_target_accepts_a_zero_for_a_journaled_stop() -> None:
    issues = _event_quantity_issues(
        target_quantities={"NEARUSDT": 0.0},
        target_weights={"near": -0.0625},
        symbol_assets={"NEARUSDT": "near"},
        positions=[],
        specs_by_symbol={"NEARUSDT": ContractSpec("NEARUSDT", min_order_qty=1.0)},
        event_prices={"near": 5.0},
        stopped_symbols={
            "NEARUSDT": {
                "order_id": "executed-stop-1",
                "strategy_order_id": "strategy-stop-1",
                "triggered_at": "2026-11-15T00:00:00+00:00",
                "quantity": 9.0,
            }
        },
    )

    assert issues == []


def test_event_quantity_target_rejects_a_zero_without_a_stop_record() -> None:
    issues = _event_quantity_issues(
        target_quantities={"NEARUSDT": 0.0},
        target_weights={"near": -0.0625},
        symbol_assets={"NEARUSDT": "near"},
        positions=[],
        specs_by_symbol={"NEARUSDT": ContractSpec("NEARUSDT", min_order_qty=1.0)},
        event_prices={"near": 5.0},
        stopped_symbols={},
    )

    assert issues == ["NEARUSDT 目标数量为零但没有止损授权"]


def _stop_journal() -> pd.DataFrame:
    entry = JournalEntry(
        date="2026-11-15",
        run_at_utc="2026-11-15T01:05:00+00:00",
        signal_date="2026-11-13",
        equity=500.0,
        position_value=0.0,
        cash=500.0,
        day_pnl=0.0,
        day_return=0.0,
        fees_today=0.0,
        funding_total=0.0,
        unrealised_pnl=0.0,
        trades=[
            {
                "order_id": "executed-stop-1",
                "symbol": "NEARUSDT",
                "action": "CLOSE",
                "side": "buy",
                "qty": 9.0,
                "status": "filled",
                "reason": "venue_strategy_stop",
                "strategy_order_id": "strategy-stop-1",
                "triggered_at": "2026-11-15T00:00:00+00:00",
            }
        ],
    )
    return pd.DataFrame([entry.as_row()])


def test_active_event_state_accepts_a_journaled_stop_closure() -> None:
    state = {
        "last_status": "ok",
        "active_event": {
            "signal_date": "2026-11-13",
            "targets_sha256": "sha256:target",
            "position_status": "ok",
            "stopped_symbols": {
                "NEARUSDT": {
                    "order_id": "executed-stop-1",
                    "strategy_order_id": "strategy-stop-1",
                    "triggered_at": "2026-11-15T00:00:00+00:00",
                    "quantity": 9.0,
                }
            },
        },
    }

    assert _active_event_state_issues(
        state,
        signal_date=pd.Timestamp("2026-11-13T00:00:00Z"),
        journal=_stop_journal(),
        expected_targets_sha256="sha256:target",
    ) == []


def test_active_event_state_rejects_an_incomplete_position_application() -> None:
    state = {
        "last_status": "partial",
        "active_event": {
            "signal_date": "2026-11-13",
            "targets_sha256": "sha256:target",
            "position_status": "partial",
            "stopped_symbols": {},
        },
    }

    issues = _active_event_state_issues(
        state,
        signal_date=pd.Timestamp("2026-11-13T00:00:00Z"),
        journal=_stop_journal(),
        expected_targets_sha256="sha256:target",
    )

    assert any("last_status" in issue for issue in issues)
    assert any("position application" in issue for issue in issues)


def test_active_event_state_allows_an_unapplied_latest_event_to_remain_visible() -> None:
    """An audit reports the delayed event, but does not call the state corrupt."""

    state = {
        "last_status": "ok",
        "active_event": {
            "signal_date": "2026-11-13",
            "targets_sha256": "old-target",
            "position_status": "ok",
            "stopped_symbols": {},
        },
    }

    issues = _active_event_state_issues(
        state,
        signal_date=pd.Timestamp("2026-11-20T00:00:00Z"),
        journal=_stop_journal(),
        expected_targets_sha256="new-target",
    )

    assert issues == []


def test_active_event_delay_requires_a_valid_event_date() -> None:
    target = pd.Timestamp("2026-11-20T00:00:00Z")

    assert _active_event_is_delayed({"signal_date": "2026-11-13"}, target) is True
    assert _active_event_is_delayed({"signal_date": "not-a-date"}, target) is False
    assert _active_event_is_delayed({"signal_date": "2026-11-21"}, target) is False


def test_active_event_state_requires_a_stopped_symbols_object() -> None:
    state = {
        "last_status": "ok",
        "active_event": {
            "signal_date": "2026-11-13",
            "targets_sha256": "sha256:target",
            "position_status": "ok",
            "stopped_symbols": [],
        },
    }

    issues = _active_event_state_issues(
        state,
        signal_date=pd.Timestamp("2026-11-13T00:00:00Z"),
        journal=_stop_journal(),
        expected_targets_sha256="sha256:target",
    )

    assert any("stopped_symbols" in issue for issue in issues)


def test_active_event_state_rejects_a_zero_quantity_stop_record() -> None:
    state = {
        "last_status": "ok",
        "active_event": {
            "signal_date": "2026-11-13",
            "targets_sha256": "sha256:target",
            "position_status": "ok",
            "stopped_symbols": {
                "NEARUSDT": {
                    "order_id": "executed-stop-1",
                    "strategy_order_id": "strategy-stop-1",
                    "quantity": 0.0,
                }
            },
        },
    }
    journal = _stop_journal()
    trades = json.loads(journal.iloc[0]["trades"])
    trades[0]["qty"] = 0.0
    journal.loc[journal.index[0], "trades"] = json.dumps(trades)

    issues = _active_event_state_issues(
        state,
        signal_date=pd.Timestamp("2026-11-13T00:00:00Z"),
        journal=journal,
        expected_targets_sha256="sha256:target",
    )

    assert any("quantity" in issue for issue in issues)


def test_strategy_stop_history_verifies_the_journaled_stop_trigger() -> None:
    stopped = {
        "NEARUSDT": {
            "order_id": "executed-stop-1",
            "strategy_order_id": "strategy-stop-1",
            "triggered_at": "2026-11-15T00:00:00+00:00",
            "quantity": 9.0,
            "stop_loss": 3.9248,
            "stop_trigger_by": "mark",
            "stop_order_type": "market",
        }
    }
    rows = [
        {
            "orderId": "strategy-stop-1",
            "symbol": "NEARUSDT",
            "posSide": "short",
            "side": "buy",
            "status": "success",
            "qty": "9",
            "stopLoss": "3.9248",
            "slTriggerBy": "mark",
            "slOrderType": "market",
            "updatedTime": "1794700800000",
        }
    ]

    assert _strategy_stop_history_issues(stopped, rows) == []


def test_event_quantity_target_allows_an_untradeable_minimum_order_residual() -> None:
    issues = _event_quantity_issues(
        target_quantities={"HYPEUSDT": 0.47637},
        target_weights={"hyperliquid": -0.0625},
        symbol_assets={"HYPEUSDT": "hyperliquid"},
        positions=[
            {
                "symbol": "HYPEUSDT",
                "posSide": "short",
                "total": "0.46",
                "markPrice": "66.0",
            }
        ],
        specs_by_symbol={
            "HYPEUSDT": ContractSpec(
                "HYPEUSDT",
                min_order_qty=0.01,
                quantity_multiplier=0.01,
                min_order_usdt=5.0,
            )
        },
        event_prices={"hyperliquid": 66.055},
        stopped_symbols={},
    )

    assert issues == []


def test_event_quantity_target_rejects_reopening_a_stopped_leg_before_a_new_event() -> None:
    issues = _event_quantity_issues(
        target_quantities={"NEARUSDT": 9.0},
        target_weights={"near": -0.0625},
        symbol_assets={"NEARUSDT": "near"},
        positions=[
            {
                "symbol": "NEARUSDT",
                "posSide": "short",
                "total": "9",
                "markPrice": "5.0",
            }
        ],
        specs_by_symbol={"NEARUSDT": ContractSpec("NEARUSDT", min_order_qty=1.0)},
        event_prices={"near": 5.0},
        stopped_symbols={
            "NEARUSDT": {
                "order_id": "executed-stop-1",
                "strategy_order_id": "strategy-stop-1",
                "triggered_at": "2026-11-15T00:00:00+00:00",
                "quantity": 9.0,
            }
        },
    )

    assert issues == ["NEARUSDT 已在旧事件中止损，下一目标事件前不得重开"]


def test_active_event_state_requires_stop_history_high_water_coverage() -> None:
    state = {
        "last_status": "ok",
        "active_event": {
            "signal_date": "2026-11-13",
            "targets_sha256": "sha256:target",
            "position_status": "ok",
            "applied_at": "2026-11-14T16:38:00+00:00",
            "stopped_symbols": {},
        },
        "stop_reconciliation_through": "2026-11-14T01:00:00+00:00",
    }

    issues = _active_event_state_issues(
        state,
        signal_date=pd.Timestamp("2026-11-13T00:00:00Z"),
        journal=_stop_journal(),
        expected_targets_sha256="sha256:target",
    )

    assert any("stop history high-water" in issue for issue in issues)


def test_generated_stop_close_is_matched_to_its_execution_order_without_attached_stop() -> None:
    trade = {
        "qty": 9.0,
        "avg_price": 3.95,
        "fee": 0.02,
        "stop_loss": 3.9248,
        "reason": "venue_strategy_stop",
        "strategy_order_id": "strategy-stop-1",
    }
    venue = {
        "cumExecQty": "9",
        "avgPrice": "3.95",
        "feeDetail": [{"fee": "0.02", "feeCoin": "USDT"}],
        "stopLoss": "",
        "slTriggerBy": "",
        "slOrderType": "",
    }

    assert _trade_mismatch(trade, venue) is None


def test_active_event_state_rejects_a_malformed_risk_overlay() -> None:
    state = {
        "last_status": "ok",
        "active_event": {
            "signal_date": "2026-11-13",
            "targets_sha256": "sha256:target",
            "position_status": "ok",
            "stopped_symbols": {},
            "risk_overlay": {
                "reason": "not-a-risk-cap",
                "applied_at": "invalid",
                "target_quantities": {"NEARUSDT": -4.0},
            },
        },
    }

    issues = _active_event_state_issues(
        state,
        signal_date=pd.Timestamp("2026-11-13T00:00:00Z"),
        journal=_stop_journal(),
        expected_targets_sha256="sha256:target",
    )

    assert any("risk_overlay" in issue for issue in issues)


def test_active_event_state_rejects_a_stop_trade_with_wrong_action() -> None:
    journal = _stop_journal()
    trades = json.loads(journal.iloc[0]["trades"])
    trades[0]["action"] = "OPEN"
    journal.loc[journal.index[0], "trades"] = json.dumps(trades)
    state = {
        "last_status": "ok",
        "active_event": {
            "signal_date": "2026-11-13",
            "targets_sha256": "sha256:target",
            "position_status": "ok",
            "stopped_symbols": {
                "NEARUSDT": {
                    "order_id": "executed-stop-1",
                    "strategy_order_id": "strategy-stop-1",
                    "triggered_at": "2026-11-15T00:00:00+00:00",
                    "quantity": 9.0,
                }
            },
        },
    }

    issues = _active_event_state_issues(
        state,
        signal_date=pd.Timestamp("2026-11-13T00:00:00Z"),
        journal=journal,
        expected_targets_sha256="sha256:target",
    )

    assert any("journal stop trade" in issue for issue in issues)


def test_strategy_stop_history_accepts_a_partial_execution_of_the_requested_stop() -> None:
    stopped = {
        "NEARUSDT": {
            "order_id": "executed-stop-1",
            "strategy_order_id": "strategy-stop-1",
            "triggered_at": "2026-11-15T00:00:00+00:00",
            "quantity": 4.0,
            "requested_quantity": 10.0,
            "stop_loss": 3.9248,
            "stop_trigger_by": "mark",
            "stop_order_type": "market",
        }
    }
    rows = [
        {
            "orderId": "strategy-stop-1",
            "symbol": "NEARUSDT",
            "posSide": "short",
            "side": "buy",
            "status": "success",
            "qty": "10",
            "stopLoss": "3.9248",
            "slTriggerBy": "mark",
            "slOrderType": "market",
            "updatedTime": "1794700800000",
        }
    ]

    assert _strategy_stop_history_issues(stopped, rows) == []


def test_strategy_stop_history_rejects_zero_quantities_and_prices() -> None:
    stopped = {
        "NEARUSDT": {
            "order_id": "executed-stop-1",
            "strategy_order_id": "strategy-stop-1",
            "triggered_at": "2026-11-15T00:00:00+00:00",
            "quantity": 0.0,
            "requested_quantity": 0.0,
            "stop_loss": 0.0,
        }
    }
    rows = [
        {
            "orderId": "strategy-stop-1",
            "symbol": "NEARUSDT",
            "posSide": "short",
            "side": "buy",
            "status": "success",
            "qty": "0",
            "stopLoss": "0",
            "slTriggerBy": "mark",
            "slOrderType": "market",
            "updatedTime": "1794700800000",
        }
    ]

    issues = _strategy_stop_history_issues(stopped, rows)

    assert issues
    assert "invalid" in issues[0]


def test_strategy_stop_history_accepts_one_way_net_position_side() -> None:
    stopped = {
        "NEARUSDT": {
            "order_id": "executed-stop-1",
            "strategy_order_id": "strategy-stop-1",
            "triggered_at": "2026-11-15T00:00:00+00:00",
            "quantity": 9.0,
            "stop_loss": 3.9248,
            "stop_trigger_by": "mark",
            "stop_order_type": "market",
        }
    }
    rows = [
        {
            "orderId": "strategy-stop-1",
            "symbol": "NEARUSDT",
            "posSide": "net",
            "side": "buy",
            "status": "success",
            "qty": "9",
            "stopLoss": "3.9248",
            "slTriggerBy": "mark",
            "slOrderType": "market",
            "updatedTime": "1794700800000",
        }
    ]

    assert _strategy_stop_history_issues(stopped, rows) == []


def test_position_risk_checks_accept_the_ls104_four_x_profile() -> None:
    from scripts.audit_live_track import _position_risk_issues

    positions = [
        {
            "symbol": "NEARUSDT",
            "total": "-20",
            "posSide": "short",
            "markPrice": "5",
            "marginMode": "isolated",
            "leverage": "4",
            "positionBalance": "51.5",
        }
    ]

    assert _position_risk_issues(positions, expected_leverage=4.0) == []


def test_emergency_close_ends_the_old_short_cycle_before_a_reopen() -> None:
    journal = pd.DataFrame(
        [
            {
                "date": "2026-11-13",
                "trades": json.dumps(
                    [
                        {
                            "symbol": "NEARUSDT",
                            "position_side": "short",
                            "action": "OPEN",
                            "side": "sell",
                            "qty": 10.0,
                            "stop_loss": 6.0,
                            "requested_stop_loss": 6.0,
                            "stop_trigger_by": "mark",
                            "stop_order_type": "market",
                        },
                        {
                            "symbol": "NEARUSDT",
                            "position_side": "short",
                            "action": "EMERGENCY_CLOSE",
                            "side": "buy",
                            "qty": 10.0,
                        },
                    ]
                ),
                "positions": "[]",
            },
            {
                "date": "2026-11-14",
                "trades": json.dumps(
                    [
                        {
                            "symbol": "NEARUSDT",
                            "position_side": "short",
                            "action": "OPEN",
                            "side": "sell",
                            "qty": 10.0,
                            "stop_loss": None,
                            "stop_trigger_by": "mark",
                            "stop_order_type": "market",
                        }
                    ]
                ),
                "positions": json.dumps(
                    [{"symbol": "NEARUSDT", "side": "short"}]
                ),
            },
        ]
    )

    assert protected_short_symbols(journal) == set()


def test_data_audit_boundary_uses_manifest_last_mark() -> None:
    """A 19:00 monitor must stop at the frozen data snapshot, not wall clock."""

    from scripts import audit_live_track

    boundary = audit_live_track._data_audit_required_through(
        {"last_mark": "2026-11-23 04:00:00+00:00"}
    )

    assert boundary == pd.Timestamp("2026-11-23T03:59:59.999999Z")


def test_data_audit_boundary_rejects_a_manifest_without_last_mark() -> None:
    from scripts import audit_live_track

    with pytest.raises(ValueError, match="last_mark"):
        audit_live_track._data_audit_required_through({})


def test_audit_rejects_same_signal_date_with_multiple_successful_target_hashes() -> None:
    spec = "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090"
    state = {
        "last_key": f"{spec}|2026-11-27|new-hash|2026-11-29",
        "last_status": "ok",
        "runs": [
            {
                "key": f"{spec}|2026-11-27|old-hash|2026-11-28",
                "status": "ok",
            },
            {
                "key": f"{spec}|2026-11-27|new-hash|2026-11-29",
                "status": "ok",
            },
        ],
    }

    issues, acknowledged = _restated_target_event_issues(state, spec)

    assert any("2026-11-27" in issue for issue in issues)
    assert any("old-hash" in issue and "new-hash" in issue for issue in issues)
    assert acknowledged == []


def test_acknowledged_restatement_is_not_a_hard_failure() -> None:
    """A registered historical restatement must be reported, not hard-failed.

    The 2026-11-27 event was first built by code that flattened the book, then
    rebuilt correctly as "keep holding + open two shorts".  That single
    historical restatement is registered with an exact signal date and both
    target hashes; the audit must surface it as an acknowledged note instead of
    a permanent hard failure, while any *other* restatement still fails.
    """
    spec = "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090"
    state = {
        "last_key": f"{spec}|2026-11-27|new-hash|2026-11-29",
        "last_status": "ok",
        "runs": [
            {"key": f"{spec}|2026-11-27|old-hash|2026-11-28", "status": "ok"},
            {"key": f"{spec}|2026-11-27|new-hash|2026-11-29", "status": "ok"},
        ],
    }
    registry = {
        "restatements": [
            {
                "signal_date": "2026-11-27",
                "superseded_targets_sha256": "old-hash",
                "authoritative_targets_sha256": "new-hash",
                "reason": "known historical restatement",
            }
        ]
    }

    issues, acknowledged = _restated_target_event_issues(
        state, spec, acknowledged_restatements=registry
    )

    assert issues == []
    assert len(acknowledged) == 1
    assert "2026-11-27" in acknowledged[0]


def test_unregistered_restatement_still_hard_fails() -> None:
    """A restatement absent from the registry must remain a hard failure."""
    spec = "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090"
    state = {
        "last_key": f"{spec}|2026-11-27|new-hash|2026-11-29",
        "last_status": "ok",
        "runs": [
            {"key": f"{spec}|2026-11-27|old-hash|2026-11-28", "status": "ok"},
            {"key": f"{spec}|2026-11-27|new-hash|2026-11-29", "status": "ok"},
        ],
    }

    issues, acknowledged = _restated_target_event_issues(
        state, spec, acknowledged_restatements={"restatements": []}
    )

    assert any("2026-11-27" in issue for issue in issues)
    assert acknowledged == []


def test_registry_entry_for_a_different_hash_pair_does_not_acknowledge() -> None:
    """An acknowledgement must bind the exact observed hash pair.

    A registry that names the right date but the wrong hashes must not silence
    the audit; otherwise the registry becomes a blanket suppression switch.
    """
    spec = "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090"
    state = {
        "last_key": f"{spec}|2026-11-27|new-hash|2026-11-29",
        "last_status": "ok",
        "runs": [
            {"key": f"{spec}|2026-11-27|old-hash|2026-11-28", "status": "ok"},
            {"key": f"{spec}|2026-11-27|new-hash|2026-11-29", "status": "ok"},
        ],
    }
    registry = {
        "restatements": [
            {
                "signal_date": "2026-11-27",
                "superseded_targets_sha256": "some-other-old-hash",
                "authoritative_targets_sha256": "new-hash",
                "reason": "wrong pair",
            }
        ]
    }

    issues, acknowledged = _restated_target_event_issues(
        state, spec, acknowledged_restatements=registry
    )

    assert any("2026-11-27" in issue for issue in issues)
    assert acknowledged == []


def test_acknowledged_restatement_does_not_hide_a_third_hash() -> None:
    """A third identity on an acknowledged date must still fail closed."""
    spec = "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090"
    state = {
        "last_key": f"{spec}|2026-11-27|third-hash|2026-11-30",
        "last_status": "ok",
        "runs": [
            {"key": f"{spec}|2026-11-27|old-hash|2026-11-28", "status": "ok"},
            {"key": f"{spec}|2026-11-27|new-hash|2026-11-29", "status": "ok"},
            {"key": f"{spec}|2026-11-27|third-hash|2026-11-30", "status": "ok"},
        ],
    }
    registry = {
        "restatements": [
            {
                "signal_date": "2026-11-27",
                "superseded_targets_sha256": "old-hash",
                "authoritative_targets_sha256": "new-hash",
                "reason": "known historical restatement",
            }
        ]
    }

    issues, acknowledged = _restated_target_event_issues(
        state, spec, acknowledged_restatements=registry
    )

    assert any("third-hash" in issue for issue in issues)
    assert acknowledged == []


def test_acknowledged_restatement_requires_a_reason() -> None:
    """An acknowledgement without a documented reason must not be honoured.

    The registry is validated as a whole, so a reasonless entry must fail the
    audit closed rather than being silently ignored.
    """
    spec = "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090"
    state = {
        "last_key": f"{spec}|2026-11-27|new-hash|2026-11-29",
        "last_status": "ok",
        "runs": [
            {"key": f"{spec}|2026-11-27|old-hash|2026-11-28", "status": "ok"},
            {"key": f"{spec}|2026-11-27|new-hash|2026-11-29", "status": "ok"},
        ],
    }
    registry = {
        "restatements": [
            {
                "signal_date": "2026-11-27",
                "superseded_targets_sha256": "old-hash",
                "authoritative_targets_sha256": "new-hash",
            }
        ]
    }

    with pytest.raises(ValueError, match="reason"):
        _restated_target_event_issues(
            state, spec, acknowledged_restatements=registry
        )


def test_restatement_registry_rejects_malformed_payloads() -> None:
    """A registry that is not a well-formed object must fail closed."""
    for payload in (
        [],
        {"restatements": {}},
        {"restatements": ["2026-11-27"]},
        {"restatements": [{"signal_date": "2026-11-27"}]},
    ):
        with pytest.raises(ValueError):
            _load_acknowledged_restatements(payload)


def test_event_quantity_history_rejects_a_rewritten_quantity_anchor() -> None:
    """target_quantities must be immutable for a signal date, like its hash.

    The 2026-11-27 event was first frozen with an empty quantity anchor and
    later rewritten to four legs.  A rewritten anchor silently changes what
    "the position is complete" means for an already-applied event, so it must
    fail the audit unless it is an explicitly registered restatement.
    """
    spec = "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090"
    state = {
        "last_key": f"{spec}|2026-11-27|new-hash|2026-11-29",
        "last_status": "ok",
        "runs": [
            {
                "key": f"{spec}|2026-11-27|old-hash|2026-11-28",
                "status": "ok",
                "target_quantities": {},
            },
            {
                "key": f"{spec}|2026-11-27|new-hash|2026-11-29",
                "status": "ok",
                "target_quantities": {"AVAXUSDT": 9.9, "XMRUSDT": 0.15},
            },
        ],
    }

    issues, notes = _event_quantity_history_issues(state, spec, None)

    assert any("2026-11-27" in issue for issue in issues)
    assert notes == []


def test_event_quantity_history_accepts_a_registered_restatement() -> None:
    """The acknowledged 11-27 restatement must not double-fail on quantities."""
    spec = "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090"
    state = {
        "last_key": f"{spec}|2026-11-27|new-hash|2026-11-29",
        "last_status": "ok",
        "runs": [
            {
                "key": f"{spec}|2026-11-27|old-hash|2026-11-28",
                "status": "ok",
                "target_quantities": {},
            },
            {
                "key": f"{spec}|2026-11-27|new-hash|2026-11-29",
                "status": "ok",
                "target_quantities": {"AVAXUSDT": 9.9, "XMRUSDT": 0.15},
            },
        ],
    }
    registry = {
        "restatements": [
            {
                "signal_date": "2026-11-27",
                "superseded_targets_sha256": "old-hash",
                "authoritative_targets_sha256": "new-hash",
                "reason": "known historical restatement",
            }
        ]
    }

    issues, notes = _event_quantity_history_issues(state, spec, registry)

    assert issues == []
    assert len(notes) == 1


def test_event_quantity_history_accepts_unchanged_quantities() -> None:
    """Re-running the same event must not look like a rewritten anchor."""
    spec = "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090"
    quantities = {"AVAXUSDT": 9.9, "XMRUSDT": 0.15}
    state = {
        "last_key": f"{spec}|2026-11-27|same-hash|2026-11-30",
        "last_status": "ok",
        "runs": [
            {
                "key": f"{spec}|2026-11-27|same-hash|2026-11-29",
                "status": "ok",
                "target_quantities": quantities,
            },
            {
                "key": f"{spec}|2026-11-27|same-hash|2026-11-30",
                "status": "ok",
                "target_quantities": dict(quantities),
            },
        ],
    }

    issues, notes = _event_quantity_history_issues(state, spec, None)

    assert issues == []
    assert notes == []


def test_event_quantity_history_ignores_runs_without_a_quantity_anchor() -> None:
    """Older run rows that never recorded quantities must not false-positive."""
    spec = "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090"
    state = {
        "last_key": f"{spec}|2026-11-27|new-hash|2026-11-29",
        "last_status": "ok",
        "runs": [
            {"key": f"{spec}|2026-11-27|old-hash|2026-11-28", "status": "ok"},
            {
                "key": f"{spec}|2026-11-27|new-hash|2026-11-29",
                "status": "ok",
                "target_quantities": {"AVAXUSDT": 9.9},
            },
        ],
    }

    issues, notes = _event_quantity_history_issues(state, spec, None)

    assert issues == []
    assert notes == []


def test_audit_uses_the_quantity_increment_independently_of_minimum_size() -> None:
    spec = ContractSpec("XUSDT", min_order_qty=3, quantity_multiplier=1, min_order_usdt=5)
    assert _minimum_tradeable_qty(spec, 1.0) == 5


def test_audit_requires_one_unambiguous_finite_usdt_available_balance() -> None:
    from scripts import audit_live_track as audit

    usdt = {"coin": "usdt", "available": "81.7", "balance": "100"}
    assets = {"usdtEquity": 110, "usdtUnrealisedPnl": 0, "positionValue": 18,
              "assets": [usdt]}
    assert audit._account_data_issues(assets) == []
    assert audit._available_usdt(assets) == pytest.approx(81.7)
    for rows in ([usdt, usdt], [{**usdt, "available": True}], [{**usdt, "available": "NaN"}]):
        ambiguous = {**assets, "assets": rows}
        assert audit._account_data_issues(ambiguous)
        assert audit._available_usdt(ambiguous) is None


@pytest.mark.parametrize(
    ("weights", "quantities", "legs", "stopped"),
    [
        ({"near": .1, "eth": .1}, {"NEARUSDT": 1}, [("long", 1)], {}),
        ({"near": .1}, {"NEARUSDT": -1}, [("long", 1)], {}),
        ({"near": .1}, {"NEARUSDT": True}, [("long", 1)], {}),
        ({"near": .1}, {"NEARUSDT": 1}, [], {}),
        ({"near": .1}, {"NEARUSDT": 1}, [("short", .1)], {}),
        ({}, {}, [("long", .1)], {}),
        ({}, {}, [("long", "nan")], {}),
        ({}, {}, [("long", 1), ("short", 1)], {}),
        ({"near": .1}, {"NEARUSDT": 1}, [("invalid", 1)], {}),
        ({"near": .1}, {"NEARUSDT": 1, "nearusdt": 1}, [("long", 1)], {}),
    ],
)
def test_small_or_invalid_positions_must_not_be_hidden_by_lot_tolerance(
    weights, quantities, legs, stopped
) -> None:
    assert _event_quantity_issues(
        target_weights=weights, target_quantities=quantities,
        positions=[{"symbol": "NEARUSDT", "posSide": side, "total": total, "markPrice": 5}
                   for side, total in legs],
        symbol_assets={"NEARUSDT": "near", "ETHUSDT": "eth"},
        specs_by_symbol={"NEARUSDT": ContractSpec("NEARUSDT", min_order_qty=1.0, quantity_multiplier=.1)},
        event_prices={"near": 5}, stopped_symbols=stopped,
    )


def test_audit_rejects_invalid_active_event_time() -> None:
    state = {
        "last_status": "ok",
        "active_event": {"signal_date": "2026-11-13", "applied_at": "NaT",
                         "position_status": "ok", "stopped_symbols": {}},
    }
    issues = _active_event_state_issues(
        state, signal_date=pd.Timestamp("2026-11-13T00:00:00Z"), journal=pd.DataFrame()
    )
    assert "active event applied_at is invalid" in issues


def test_audit_includes_floating_losses_on_underwater_long() -> None:
    from scripts.audit_live_track import _position_risk_issues

    leg = {"symbol": "NEARUSDT", "posSide": "long", "total": 10, "avgPrice": 7,
           "markPrice": 5, "marginMode": "isolated", "leverage": 4, "positionBalance": 25.75}
    assert _position_risk_issues([leg], expected_leverage=4.0)


def test_same_identity_cannot_hide_rewrites_of_the_original_quantities() -> None:
    rows = [{'key': f'SPEC|2026-12-21|sha|2026-12-{day}', 'status': 'ok',
             'target_quantities': {'NEARUSDT': qty}} for day, qty in [(22, 1), (23, 2)]]
    issues, _ = _event_quantity_history_issues({'runs': rows}, 'SPEC', None)
    assert issues


@pytest.mark.parametrize('raw', [None, [], {'BTCUSDT': 'bad'}, {'BTCUSDT': True},
                                  {'BTCUSDT': -2}, {'BTCUSDT': float('nan')},
                                  {'BTCUSDT': 1, 'btcusdt': 2}])
def test_audit_reports_malformed_historical_quantities(raw) -> None:
    row = {'key': 'SPEC|2026-12-21|sha|2026-12-22', 'status': 'partial', 'target_quantities': raw}
    issues, _ = _event_quantity_history_issues({'runs': [row]}, 'SPEC', None)
    assert issues


def test_audit_only_compares_active_weights_to_the_matching_frozen_book() -> None:
    event = {'signal_date': '2026-12-20', 'position_status': 'ok', 'stopped_symbols': {},
             'target_weights': {}, 'target_quantities': {}}
    state = {'last_status': 'ok', 'active_event': event}

    def check(day, targets):
        return _active_event_state_issues(
            state, signal_date=pd.Timestamp(day), journal=pd.DataFrame(), expected_weights=targets,
        )

    assert check('2026-12-20', {}) == []
    assert check('2026-12-20', {'bitcoin': .25})
    assert check('2026-12-21', {'bitcoin': .25}) == []
    del event['target_quantities']
    assert check('2026-12-20', {})
    event['target_quantities'] = {}
    del event['target_weights']
    assert check('2026-12-20', {})


def _maintenance_audit_case(tmp_path: Path, mode: str = "reconcile_only"):
    from atlas20.derivatives.live_chain import L106_PURELONG_G125_M090_SPEC as spec

    signal = "2026-12-19"
    key = f"{spec}|{signal}|digest|2026-12-20"
    earlier = "2026-12-20T01:05:50+00:00"
    started = "2026-12-20T02:00:00+00:00"
    committed = "2026-12-20T02:00:02+00:00"
    state = {
        "last_key": key, "last_run_mode": mode, "last_status": "ok", "last_run_at": committed,
        "active_event": {"signal_date": signal, "track_spec": spec, "targets_sha256": "digest",
                         "target_quantities": {}, "target_weights": {}},
        "stop_reconciliation_through": started,
        "runs": [
            {"key": key, "mode": "execution", "status": "ok", "ran_at": earlier},
            {"key": key, "mode": mode, "status": "ok", "ran_at": committed},
        ],
    }
    current = {"spec": spec, "mode": mode, "signal_date": signal, "status": "ok", "run_at_utc": started}
    latest = tmp_path / "latest.json"
    latest.write_text(json.dumps({**current, "mode": "execution", "run_at_utc": "2026-12-20T01:05:01Z"}))
    return latest, state, current


def test_audit_explicit_reconciliation_and_duplicate_run_select_the_committed_report(tmp_path: Path) -> None:
    latest, state, current = _maintenance_audit_case(tmp_path)
    sibling = tmp_path / "reconcile.json"
    sibling.write_text(json.dumps(current))
    assert _latest_report_state_issues(latest, state=state, expected_spec=current["spec"]) == []
    assert _latest_report_state_issues(
        latest, state=state, expected_spec=current["spec"], allow_reconcile_report=False,
    )
    # An earlier same-day duplicate may also have put reconciliation in latest.json.
    latest.write_text(json.dumps({**current, "run_at_utc": "2026-12-20T01:05:01Z"}))
    assert _latest_report_state_issues(latest, state=state, expected_spec=current["spec"]) == []
    # A duplicate execution writes its reconciliation into latest.json directly.
    latest.write_text(json.dumps(current))
    sibling.write_text("unrelated previous reconciliation")
    assert _latest_report_state_issues(latest, state=state, expected_spec=current["spec"]) == []


@pytest.mark.parametrize(("field", "bad_value"), [
    ("spec", "another-track"), ("status", "partial"), ("status", None),
    ("signal_date", "2026-12-18"), ("signal_date", None), ("mode", "protect_only"), ("mode", None),
    ("run_at_utc", None), ("run_at_utc", "NaT"), ("run_at_utc", "2026-12-20T02:00:00"),
    ("run_at_utc", "2026-12-20T01:59:59Z"), ("run_at_utc", "2026-12-20T02:00:03Z"),
])
def test_audit_explicit_reconciliation_rejects_foreign_or_stale_snapshot(tmp_path, field, bad_value):
    latest, state, current = _maintenance_audit_case(tmp_path)
    (tmp_path / "reconcile.json").write_text(json.dumps({**current, field: bad_value}))
    assert _latest_report_state_issues(latest, state=state, expected_spec=current["spec"])


@pytest.mark.parametrize("mode", ["protect_only", "reconcile_only"])
def test_audit_maintenance_requires_matching_run_identity_and_ordered_times(tmp_path, mode):
    latest, state, current = _maintenance_audit_case(tmp_path, mode)
    latest.write_text(json.dumps(current))
    assert _latest_report_state_issues(latest, state=state, expected_spec=current["spec"]) == []
    for field in ("key", "status", "mode", "ran_at"):
        altered = {**state, "runs": [*state["runs"][:-1], {**state["runs"][-1], field: "different"}]}
        assert _latest_report_state_issues(latest, state=altered, expected_spec=current["spec"])
    for field in ("last_run_at", "stop_reconciliation_through"):
        assert _latest_report_state_issues(
            latest, state={**state, field: "NaT"}, expected_spec=current["spec"],
        )
    state["runs"][0]["ran_at"] = current["run_at_utc"]
    assert _latest_report_state_issues(latest, state=state, expected_spec=current["spec"])


def test_audit_reconciliation_cannot_cover_a_newer_error_or_wrong_track(tmp_path: Path) -> None:
    latest, state, current = _maintenance_audit_case(tmp_path)
    assert _latest_report_state_issues(latest, state=state, expected_spec=current["spec"])
    sibling = tmp_path / "reconcile.json"
    sibling.write_text("invalid")
    assert _latest_report_state_issues(latest, state=state, expected_spec=current["spec"])
    sibling.write_text(json.dumps(current))
    for payload in (
        {"spec": current["spec"], "status": "error", "occurred_at": "2026-12-20T02:01:00Z"},
        {**current, "mode": "execution", "run_at_utc": "2026-12-20T02:02:00Z"},
        {**current, "spec": "other-track", "run_at_utc": "2026-12-20T01:05:01Z"},
    ):
        latest.write_text(json.dumps(payload))
        assert _latest_report_state_issues(latest, state=state, expected_spec=current["spec"])


@pytest.mark.parametrize('bad', ['markPrice', 'positionBalance', 'leverage'])
def test_long_position_audit_cannot_infer_missing_mark_or_ignore_invalid_collateral(bad) -> None:
    from scripts.audit_live_track import _position_risk_issues

    row = {'symbol': 'NEARUSDT', 'total': '10', 'posSide': 'long', 'avgPrice': 5,
           'markPrice': 5, 'positionBalance': 26, 'marginMode': 'isolated',
           'leverage': 4, 'unrealisedPnl': 0, 'totalFunding': 0}
    if bad == 'markPrice':
        del row[bad]
    else:
        row[bad] = 'nan'
    issues = _position_data_issues([row]) + _position_risk_issues([row], expected_leverage=4)
    assert any(bad in item for item in issues)


def test_l106_order_history_cannot_be_covered_by_nat_or_empty_checkpoint() -> None:
    from atlas20.derivatives.live_chain import L106_PURELONG_G125_M090_SPEC as spec

    event = {"track_spec": spec, "signal_date": "2026-12-21", "position_status": "ok",
             "applied_at": "2026-12-22T01:05:00Z", "stopped_symbols": {}}
    for value in (None, "NaT", "", "2026-12-21T01:05:00Z"):
        issues = _active_event_state_issues(
            {"last_status": "ok", "active_event": event, "stop_reconciliation_through": value},
            signal_date=pd.Timestamp("2026-12-21T00:00:00Z"), journal=pd.DataFrame(),
        )
        assert any("order history high-water" in issue for issue in issues)


@pytest.mark.parametrize("field,bad", [
    ("symbol", "BTCUSDT"), ("side", "sell"), ("clientOid", "another"), ("orderId", "different"),
    ("posSide", "short"),
])
def test_venue_trade_must_match_order_identity_even_if_numbers_coincide(field, bad) -> None:
    trade = {"order_id": "1", "client_oid": "original", "symbol": "NEARUSDT", "qty": 2.0,
             "avg_price": 5, "fee": -0.003, "position_side": "long", "side": "buy"}
    venue = {"orderId": "1", "clientOid": "original", "symbol": "NEARUSDT", "cumExecQty": "2",
             "avgPrice": "5", "fee": "-0.003", "feeCoin": "USDT", "posSide": "net", "side": "buy"}
    assert _trade_mismatch(trade, venue) is None
    assert _trade_mismatch(trade, {**venue, field: bad})


@pytest.mark.parametrize(
    "decimals,truncated,rounded",
    [
        (2, "55.85", "55.85"),
        (3, "55.852", "55.853"),
        (4, "55.8526", "55.8527"),
        (5, "55.85268", "55.85269"),
        (6, "55.852685", "55.852686"),
    ],
)
@pytest.mark.parametrize("recorded_first", [True, False])
@pytest.mark.parametrize("quantized_value", ["truncated", "rounded"])
def test_child_notional_reconciles_venue_quantization_in_both_directions(
    decimals: int,
    truncated: str,
    rounded: str,
    recorded_first: bool,
    quantized_value: str,
) -> None:
    exact = "55.8526857"
    quantized = truncated if quantized_value == "truncated" else rounded
    assert len(quantized.partition(".")[2]) == decimals
    recorded, history = (quantized, exact) if recorded_first else (exact, quantized)
    child = {"notional": recorded}
    venue = {"cumExecQty": "1", "avgPrice": exact, "cumExecValue": history}

    assert _child_notional_matches_venue(child, venue)


@pytest.mark.parametrize(
    "left,right,accepted",
    [
        ("55.85228", "55.8522", True),
        ("55.85228", "55.8523", True),
        ("55.85228", "55.852", True),
        ("55.85228", "55.85", True),
        ("55.8526", "55.853", True),
        ("55.856", "55.86", True),
        ("55.85", "55.85228", True),
        ("55.852", "55.85228", True),
        ("55.85", "55.851", True),
        (8, "8.0", True),
        ("55.85228", "55.851", False),
        ("55.85228", "55.86", False),
        ("55.85228", "55.84", False),
        ("55.85228", "55.8", False),
        ("8.0", "8.01", False),
        ("8.0", "99999", False),
        (True, "8.0", False),
        ("NaN", "8.0", False),
    ],
)
def test_shared_quote_quantization_helper_is_symmetric_and_bounded(left, right, accepted) -> None:
    assert is_venue_quote_quantization(left, right) is accepted


@pytest.mark.parametrize(
    "qty,price,recorded,history,accepted",
    [
        ("0.092", "607.09", "55.8522", "55.85228", True),
        ("0.092", "607.09", "55.8523", "55.85228", True),
        ("0.092", "607.09", "55.852", "55.85228", True),
        ("0.092", "607.09", "55.85", "55.85228", True),
        ("1", "55.85228", "55.851", "55.85", False),
        ("1", "55.85228", "55.85228", "55.86", False),
        ("1", "55.85228", "55.85228", "55.84", False),
        ("1", "55.85228", "55.85228", "55.8", False),
        ("1", "8.0", "8.0", "8.01", False),
        ("1", "8.0", "8.0", "99999", False),
    ],
)
def test_child_notional_is_anchored_to_exact_venue_quantity_price(
    qty: str, price: str, recorded: str, history: str, accepted: bool,
) -> None:
    child = {"notional": recorded}
    venue = {"cumExecQty": qty, "avgPrice": price, "cumExecValue": history}

    assert _child_notional_matches_venue(child, venue) is accepted


def test_child_notional_allows_multi_fill_vwap_price_tick_bound() -> None:
    child = {"notional": "55.85225"}
    venue = {"cumExecQty": "0.092", "avgPrice": "607.09", "cumExecValue": "55.8523"}

    assert _child_notional_matches_venue(child, venue, price_tick=0.01)


@pytest.mark.parametrize("qty,price,recorded,history,accepted", [
    pytest.param(0.092, 607.09, 55.8522, "55.85228", True, id="zec-cutover"),
    (0.01, 501.239, 5.0123, "5.01239", True),
    (0.01, 1.239, 0.0123, "0.01239", False),
    (0.092, 607.09, 55.85228, "55.85228", True),
    (8, 1, 99999.0, "8.0", False),
    (8, 1, 8.0, "8.00005", True),
    (0.092, 607.09, 55.8520, "55.85228", True),
    (0.092, 607.09, 55.85233, "55.85228", False),
    (0.092, 607.09, 55.85225, "55.85228", False),
    (1, 1, 0.0, "0", False),
    (1, 1, -1.0, "-1", False),
    (1, 1, float("nan"), "1", False),
    (1, 1, 1.0, "inf", False),
])
def test_child_notional_reconciliation_checks_quantization_and_exact_venue_product(
    qty, price, recorded, history, accepted,
) -> None:
    order_id = "1519074757356666880"
    child = {"order_id": order_id, "qty": qty, "avg_price": price, "notional": recorded,
             "fee": 0.0, "price_tick": 0.01}
    trade = {**child, "symbol": "ZECUSDT", "side": "sell", "child_fills": [child],
             "child_order_ids": [order_id]}
    venue = {"orderId": order_id, "symbol": "ZECUSDT", "side": "sell", "cumExecQty": str(qty),
             "avgPrice": str(price), "cumExecValue": history, "fee": "0", "feeCoin": "USDT"}
    issues, mismatches, _ = _venue_order_reconciliation(
        trade, {order_id: venue}, specs_by_symbol={}, flag_missing_recent=True,
    )
    if accepted:
        assert issues == []
    else:
        assert any("cumExecValue" in issue for issue in mismatches)


def test_child_order_inherits_symbol_and_side_from_the_parent_in_venue_audit() -> None:
    child = {"order_id": "x", "client_oid": "cx", "qty": 2, "avg_price": 5, "fee": -0.003}
    trade = {**child, "symbol": "NEARUSDT", "side": "buy", "position_side": "long",
             "child_order_ids": ["x"], "child_fills": [child]}
    venue = {"orderId": "x", "clientOid": "cx", "symbol": "NEARUSDT", "side": "sell",
             "cumExecQty": "2", "avgPrice": "5", "fee": "-0.003", "feeCoin": "USDT"}
    _, mismatches, _ = _venue_order_reconciliation(
        trade, {"x": venue}, specs_by_symbol={}, flag_missing_recent=True,
    )
    assert mismatches


def test_zero_fill_and_reused_client_id_cannot_conceal_an_unrecorded_venue_fill() -> None:
    from scripts.audit_live_track import _unjournaled_order_ids

    journal = pd.DataFrame([{"trades": json.dumps([
        {"order_id": "zero", "client_oid": "cz", "qty": 0, "status": "canceled"},
        {"order_id": "old", "client_oid": "reused", "qty": 1, "status": "filled"},
    ])}])
    history = [{"orderId": "zero", "clientOid": "cz", "cumExecQty": "3"},
               {"orderId": "new", "clientOid": "reused", "cumExecQty": "4"},
               {"orderId": "old", "clientOid": "reused", "cumExecQty": "1"}]
    assert _unjournaled_order_ids(history, journal) == ["new", "zero"]


def test_daily_execution_report_timestamp_must_match_the_recorded_attempt(tmp_path) -> None:
    latest, state, report = _maintenance_audit_case(tmp_path, mode="execution")
    latest.write_text(json.dumps(report))
    assert _latest_report_state_issues(latest, state=state, expected_spec=report["spec"]) == []
    for start in ("2026-12-20T01:05:10Z", "2026-12-20T02:00:03Z", "NaT", None):
        latest.write_text(json.dumps({**report, "run_at_utc": start}))
        assert _latest_report_state_issues(latest, state=state, expected_spec=report["spec"])


@pytest.mark.parametrize("track", ["ls104-g175-m090", "l106-purelong-g125-m090"])
def test_offline_receipt_audit_does_not_touch_the_venue(tmp_path, monkeypatch, track):
    from atlas20.derivatives.live_chain import live_track_profile
    from scripts import audit_live_track as audit

    def forbidden(*args, **kwargs):
        pytest.fail("offline audit attempted to construct a network client")

    monkeypatch.setattr(audit.BitgetCredentials, "from_env", forbidden)
    monkeypatch.setattr(audit.requests, "Session", forbidden)
    monkeypatch.setenv("ATLAS20_TRACK_PROFILE", track)
    profile = live_track_profile(track)
    destination = tmp_path / "offline.json"
    args = ["--offline", "--json-out", str(destination)]
    # Even a corrupt ledger gets a machine-readable, fail-closed verdict.
    damaged = tmp_path / "damaged.csv"
    damaged.write_text("not,the,journal\n")
    assert audit.main([*args, "--journal-file", str(damaged)]) == 1
    result = json.loads(destination.read_text())
    assert result["hard_failures"] and result["mode"] == "offline" and result["spec"] == profile.spec
    if not (profile.live_dir / "latest.json").exists():
        return
    assert audit.main(args) == 0
    result = json.loads(destination.read_text())
    assert result["hard_failures"] == 0 and not result["venue_checked"]
    assert result["prior_track_registry"] == str(profile.live_dir / "prior_track_order_registry.json")
    assert result["acknowledged_restatements"] == str(profile.live_dir / "acknowledged_restatements.json")
    latest = json.loads((profile.live_dir / "latest.json").read_text())
    latest["report"]["equity_after"] = 0.0
    changed = tmp_path / "wrong-account.json"
    changed.write_text(json.dumps(latest))
    assert audit.main([*args, "--latest-report", str(changed)]) == 1
    assert json.loads(destination.read_text())["hard_failures"] > 0


def test_offline_audit_cannot_overwrite_the_operational_audit(monkeypatch):
    from scripts import audit_live_track as audit

    monkeypatch.setenv("ATLAS20_TRACK_PROFILE", "l106-purelong-g125-m090")
    with pytest.raises(SystemExit, match="separate"):
        audit.main(["--offline"])


@pytest.mark.parametrize("field", ["gross_after", "position_value"])
def test_execution_snapshot_cannot_use_passive_drift_exception(tmp_path, field):
    latest, state, report = _maintenance_audit_case(tmp_path, mode="execution")
    for gross, ok in ((625.0, True), (625.00001, False), (700.0, False), (float("nan"), False)):
        report["report"] = {"equity_after": 500, field: gross}
        latest.write_text(json.dumps(report))
        issues = _latest_report_state_issues(
            latest, state=state, expected_spec=report["spec"], max_gross=1.25,
        )
        assert (not issues) == ok


@pytest.mark.parametrize("qty,mark,ok", [
    (6.25, 99.5, True), (6.25, 98, True), (6.25, 60, True),
    (6.25, 59.99, False), (7.0, 99, False), (6.351, 99, False), (6.35, 99, True),
    (6.3, 100, False),
])
def test_only_bounded_passive_gross_drift_is_allowed(qty, mark, ok):
    from atlas20.derivatives.gross import passive_mark_drift_ok

    position = {"symbol": "A", "posSide": "long", "total": qty, "avgPrice": 100, "markPrice": mark}
    event = {"target_quantities": {"A": qty}, "position_status": "ok"}
    assert passive_mark_drift_ok([position], event, gross=qty * mark,
                                 equity=500 + qty * (mark - 100), max_gross=1.25) == ok


@pytest.mark.parametrize("change", [
    {"total": 6.250000002}, {"total": True}, {"symbol": "B"}, {"posSide": "short"},
    {"posSide": "net", "total": -6.25}, {"markPrice": "NaN"}, {"avgPrice": "inf"},
    {"avgPrice": None}, {"unrealisedPnl": -100.0},
])
def test_passive_drift_rejects_changed_leg_or_bad_evidence(change):
    from atlas20.derivatives.gross import passive_mark_drift_ok

    row = {"symbol": "A", "posSide": "long", "total": 6.25, "avgPrice": 100, "markPrice": 98}
    event = {"target_quantities": {"A": 6.25}, "position_status": "ok"}
    kwargs = {"gross": 612.5, "equity": 487.5, "max_gross": 1.25}
    assert not passive_mark_drift_ok([{**row, **change}], event, **kwargs)


def test_passive_drift_requires_every_leg_and_reconciles_portfolio_pnl():
    from atlas20.derivatives.gross import passive_mark_drift_ok

    a = {"symbol": "A", "posSide": "long", "total": 2, "avgPrice": 100, "markPrice": 101}
    b = {"symbol": "B", "posSide": "net", "total": 4.25, "avgPrice": 100, "markPrice": 96}
    event = {"target_quantities": {"A": 2.0000000005, "B": 4.25}, "position_status": "ok"}
    kwargs = {"gross": 610, "equity": 485, "max_gross": 1.25}
    assert passive_mark_drift_ok([a, b], event, **kwargs)
    assert not passive_mark_drift_ok([a, b, b], event, **kwargs)
    for invalid in (None, {}, {"A": 2}, {"A": 2, "B": 4.25, "C": 1}, {"A": 2, "B": True}):
        assert not passive_mark_drift_ok([a, b], {**event, "target_quantities": invalid}, **kwargs)


@pytest.mark.parametrize("change", [
    {"equity_after": False}, {"equity_after": "inf"}, {"position_value": -1},
    {"gross_after": 700}, {"positions_after": [{"total": 7, "markPrice": 100}]},
    {"positions_after": None}, {"positions_after": [{"total": 6.25, "markPrice": "nan"}]},
])
def test_execution_snapshot_reconciles_all_gross_fields(change):
    from atlas20.derivatives.gross import execution_gross_ok

    report = {"equity_after": 500, "position_value": 625, "positions_after": [{"total": 6.25, "markPrice": 100}]}
    assert execution_gross_ok(report, max_gross=1.25)
    assert not execution_gross_ok({**report, **change}, max_gross=1.25)
    assert not execution_gross_ok({"equity_after": 500}, max_gross=1.25)
