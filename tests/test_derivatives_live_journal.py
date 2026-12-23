from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import Path

import pandas as pd
import pytest

from atlas20.derivatives.live_journal import (
    JOURNAL_COLUMNS,
    JournalEntry,
    append_capital_flow,
    check_child_notional,
    is_venue_quote_quantization,
    latest_position_quantities,
    latest_row,
    load_capital_flows,
    load_journal,
    net_capital_flow,
    previous_row,
    upsert_entry,
)


def _entry(date: str, equity: float, day_pnl: float | None, **kwargs) -> JournalEntry:
    return JournalEntry(
        date=date,
        run_at_utc=f"{date}T03:05:00+00:00",
        signal_date="2026-10-08",
        equity=equity,
        position_value=75.0,
        cash=equity,
        day_pnl=day_pnl,
        day_return=None if day_pnl is None else day_pnl / 100.0,
        fees_today=0.045,
        funding_total=0.0,
        unrealised_pnl=0.23,
        capital_flow=kwargs.get("capital_flow", 0.0),
        positions=kwargs.get("positions", [{
            "asset": "near", "symbol": "NEARUSDT", "side": "long", "qty": 15.0,
            "mark_price": 5.0, "notional": 75.0,
        }]),
        trades=kwargs.get("trades", [{
            "order_id": f"buy-{date}", "symbol": "NEARUSDT", "side": "buy", "action": "OPEN",
            "qty": 15.0, "status": "filled", "fee": 0.045,
        }]),
        notes=kwargs.get("notes", []),
    )


@pytest.mark.parametrize(
    "exact,quantized",
    [
        ("55.8526857", "55.85"),
        ("55.8526857", "55.852"),
        ("55.8526857", "55.853"),
        ("55.8526857", "55.8526"),
        ("55.8526857", "55.8527"),
        ("55.8526857", "55.85268"),
        ("55.8526857", "55.85269"),
        ("55.8526857", "55.852685"),
        ("55.8526857", "55.852686"),
    ],
)
def test_check_child_notional_accepts_venue_quote_decimals(exact: str, quantized: str) -> None:
    child = {"qty": "1", "avg_price": exact, "notional": quantized}

    assert check_child_notional(child) == float(quantized)


@pytest.mark.parametrize(
    "qty,price,notional",
    [
        ("1", "55.85228", "55.851"),
        ("1", "55.85228", "55.86"),
        ("1", "55.85228", "55.84"),
        ("1", "55.85228", "55.8"),
        ("1", "8.0", "8.01"),
        ("1", "8.0", "99999"),
    ],
)
def test_check_child_notional_rejects_non_quantized_values(
    qty: str, price: str, notional: str,
) -> None:
    child = {"qty": qty, "avg_price": price, "notional": notional}

    with pytest.raises(ValueError, match="notional conflicts"):
        check_child_notional(child)


def test_check_child_notional_keeps_single_price_tick_vwap_bound() -> None:
    child = {"qty": "0.092", "avg_price": "607.09", "notional": "55.85225"}

    assert check_child_notional(child, price_tick=0.01) == 55.85225


@pytest.mark.parametrize(
    "left,right,accepted",
    [
        ("55.85228", "55.8522", True),
        ("55.85228", "55.8523", True),
        ("55.85228", "55.852", True),
        ("55.85228", "55.85", True),
        ("55.8526", "55.853", True),
        ("55.856", "55.86", True),
        ("55.85", "55.851", True),
        ("55.85228", "55.851", False),
        ("55.85228", "55.86", False),
        ("55.85228", "55.84", False),
        ("55.85228", "55.8", False),
        ("8.0", "8.01", False),
        ("8.0", "99999.0", False),
        (True, "8.0", False),
        ("Infinity", "8.0", False),
        ("0", "8.0", False),
    ],
)
def test_is_venue_quote_quantization_is_symmetric_and_bounded(left, right, accepted) -> None:
    assert is_venue_quote_quantization(left, right) is accepted


def test_is_venue_quote_quantization_does_not_allow_widened_relative_limit() -> None:
    assert not is_venue_quote_quantization("1.0", "1.009", max_rel_diff=1.0)


def test_missing_journal_is_an_empty_frame(tmp_path: Path) -> None:
    frame = load_journal(tmp_path / "journal.csv")

    assert frame.empty
    assert list(frame.columns) == JOURNAL_COLUMNS


def test_entries_accumulate_and_previous_row_walks_back(tmp_path: Path) -> None:
    path = tmp_path / "journal.csv"

    upsert_entry(path, _entry("2026-10-10", 100.0, None))
    upsert_entry(path, _entry("2026-10-11", 101.5, 1.5))

    frame = load_journal(path)
    assert list(frame["date"]) == ["2026-10-10", "2026-10-11"]
    previous = previous_row(frame, "2026-10-11")
    assert previous is not None
    assert previous["equity"] == 100.0
    assert previous_row(frame, "2026-10-10") is None
    assert previous_row(frame, "2026-10-12")["equity"] == 101.5


def test_rerunning_a_day_replaces_its_row_instead_of_double_counting(tmp_path: Path) -> None:
    path = tmp_path / "journal.csv"

    upsert_entry(path, _entry("2026-10-11", 101.5, 1.5))
    upsert_entry(path, _entry("2026-10-11", 101.7, 1.7))

    frame = load_journal(path)
    assert len(frame) == 1
    assert float(frame.iloc[0]["equity"]) == 101.7


def test_positions_and_trades_round_trip_as_json(tmp_path: Path) -> None:
    path = tmp_path / "journal.csv"
    entry = _entry("2026-10-11", 100.0, None, notes=["全仓：跳过 1 笔逐仓保证金调整"])

    upsert_entry(path, entry)

    frame = load_journal(path)
    positions = json.loads(frame.iloc[0]["positions"])
    trades = json.loads(frame.iloc[0]["trades"])
    notes = json.loads(frame.iloc[0]["notes"])
    assert positions[0]["asset"] == "near"
    assert trades[0]["side"] == "buy"
    assert notes == ["全仓：跳过 1 笔逐仓保证金调整"]


def test_net_capital_flow_is_scoped_to_the_ledger_period(tmp_path: Path) -> None:
    path = tmp_path / "capital_flows.csv"
    append_capital_flow(
        path,
        timestamp_utc="2026-11-03T04:00:00+00:00",
        amount_usdt=100.0,
        note="deposit",
    )
    append_capital_flow(
        path,
        timestamp_utc="2026-11-04T11:15:00+00:00",
        amount_usdt=400.0,
        note="deposit",
    )
    append_capital_flow(
        path,
        timestamp_utc="2026-11-04T12:00:00+00:00",
        amount_usdt=-25.0,
        note="withdrawal",
    )

    flow = net_capital_flow(
        path,
        after="2026-11-04T03:06:00+00:00",
        through="2026-11-04T11:30:00+00:00",
    )

    assert flow == 400.0


def test_latest_row_returns_the_most_recent_ledger_row(tmp_path: Path) -> None:
    path = tmp_path / "journal.csv"
    upsert_entry(path, _entry("2026-11-03", 100.0, 0.0))
    upsert_entry(path, _entry("2026-11-04", 101.0, 1.0))

    latest = latest_row(load_journal(path))

    assert latest is not None
    assert latest["date"] == "2026-11-04"
    assert latest["equity"] == 101.0


def test_old_journal_rows_default_missing_capital_flow_to_zero(tmp_path: Path) -> None:
    path = tmp_path / "journal.csv"
    path.write_text(
        "date,run_at_utc,signal_date,equity,position_value,cash,day_pnl,day_return,"
        "fees_today,funding_total,unrealised_pnl,positions,trades,notes\n"
        "2026-10-31,2026-10-31T03:06:00+00:00,2026-10-30,99.68,0,99.68,0,0,"
        "0,0,0,[],[],[]\n",
        encoding="utf-8",
    )

    frame = load_journal(path)

    assert float(frame.iloc[0]["capital_flow"]) == 0.0


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize(
    ("timestamp", "amount"),
    [
        ("2026-11-04", float("nan")),
        ("2026-11-04", float("inf")),
        ("2026-11-04", float("-inf")),
        ("NaT", 100.0),
    ],
)
def test_invalid_capital_flow_does_not_change_the_file(
    tmp_path: Path,
    existing: bool,
    timestamp: str,
    amount: float,
) -> None:
    path = tmp_path / "capital_flows.csv"
    if existing:
        append_capital_flow(path, timestamp_utc="2026-11-03", amount_usdt=25.0)
    before = path.read_bytes() if existing else None

    with pytest.raises(ValueError):
        append_capital_flow(path, timestamp_utc=timestamp, amount_usdt=amount)

    assert (path.read_bytes() if path.exists() else None) == before


@pytest.mark.parametrize("amount", ["inf", "-inf"])
def test_loading_non_finite_capital_flow_rejects_the_ledger(tmp_path: Path, amount: str) -> None:
    path = tmp_path / "capital_flows.csv"
    path.write_text(
        f"timestamp_utc,amount_usdt,note\n2026-11-04T11:17:00Z,{amount},deposit\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="invalid timestamp or amount"):
        load_capital_flows(path)


def test_capital_flows_accept_mixed_timestamp_precision(tmp_path: Path) -> None:
    path = tmp_path / "capital_flows.csv"
    path.write_text(
        "timestamp_utc,amount_usdt,note\n"
        "2026-11-04 11:00:00+00:00,400.0,deposit\n"
        "2026-11-13 19:56:16.525604+00:00,-0.18,drill fees\n",
        encoding="utf-8",
    )

    frame = load_capital_flows(path)

    assert len(frame) == 2
    assert frame["timestamp_utc"].notna().all()
    assert frame["amount_usdt"].tolist() == pytest.approx([400.0, -0.18])


def test_journal_rejects_a_non_numeric_capital_flow_instead_of_zeroing_it(tmp_path: Path) -> None:
    path = tmp_path / "journal.csv"
    path.write_text(
        "date,run_at_utc,signal_date,equity,position_value,cash,capital_flow,"
        "day_pnl,day_return,fees_today,funding_total,unrealised_pnl,positions,trades,notes\n"
        "2026-10-31,2026-10-31T03:06:00+00:00,2026-10-30,99.68,0,99.68,oops,"
        "0,0,0,0,0,[],[],[]\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="capital_flow"):
        load_journal(path)


@pytest.mark.parametrize(
    "column",
    [
        "equity",
        "position_value",
        "cash",
        "fees_today",
        "funding_total",
        "unrealised_pnl",
    ],
)
def test_journal_rejects_non_numeric_required_values(
    tmp_path: Path, column: str
) -> None:
    path = tmp_path / "journal.csv"
    row = _entry("2026-10-31", 100.0, 0.0).as_row()
    row[column] = "oops"
    pd.DataFrame([row], columns=JOURNAL_COLUMNS).to_csv(path, index=False)

    with pytest.raises(ValueError, match=column):
        load_journal(path)


def test_journal_rejects_duplicate_dates(tmp_path: Path) -> None:
    path = tmp_path / "journal.csv"
    upsert_entry(path, _entry("2026-10-31", 100.0, 0.0))
    frame = load_journal(path)
    duplicate = frame.copy()
    duplicate.to_csv(path, index=False)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(duplicate.to_csv(index=False, header=False))

    with pytest.raises(ValueError, match="duplicate date"):
        load_journal(path)


@pytest.mark.parametrize(("column", "value"), [
    ("date", "2026-02-30"), ("date", "2026-10-31 "), ("signal_date", "today"),
    ("run_at_utc", "2026-10-30T03:05:00+00:00"), ("run_at_utc", "NaT"),
    ("run_at_utc", "2026-10-31"), ("run_at_utc", "2026-10-31T03:05:00"),
    ("run_at_utc", "2026-10-31T03:05:01+00:67"),
    ("day_return", "NaN"), ("day_pnl", "null"), ("equity", "True"),
    ("positions", "[]"), ("positions", "null"), ("positions", ""),
    ("positions", "[{}]"), ("positions", "{}"), ("positions", "[null]"),
    ("trades", "[{}]"), ("trades", "not JSON"), ("trades", "{}"), ("trades", ""),
    ("notes", "[1]"), ("notes", "{}"), ("position_value", "-1"),
])
def test_broken_journal_row_is_never_an_empty_book_or_valid_ledger(
    tmp_path: Path, column: str, value: str,
) -> None:
    row = _entry("2026-10-31", 100.0, None).as_row()
    row[column] = value
    path = tmp_path / "journal.csv"
    pd.DataFrame([row]).to_csv(path, index=False)
    with pytest.raises(ValueError):
        load_journal(path)


@pytest.mark.parametrize("damage", ["missing_column", "duplicate_column", "shifted", "no_rows"])
def test_damaged_csv_shape_must_not_be_interpreted_as_a_flat_account(
    tmp_path: Path, damage: str,
) -> None:
    path = tmp_path / "journal.csv"
    row = _entry("2026-10-31", 100.0, None).as_row()
    frame = pd.DataFrame([row])
    if damage == "missing_column":
        frame = frame.drop(columns="positions")
    elif damage == "duplicate_column":
        frame = frame[[*frame.columns, "positions"]]
    elif damage == "no_rows":
        frame = frame.iloc[:0]
    data = frame.to_csv(index=False)
    if damage == "shifted":
        data = data.replace("\n2026-10-31,", "\nextra,2026-10-31,")
    path.write_text(data, encoding="utf-8")
    with pytest.raises(ValueError):
        load_journal(path)


@pytest.mark.parametrize("positions", [
    "[]", "", "[null]", "{", "NaN", "{}", '[{"symbol":"X","side":"long","qty":1,"qty":2}]',
    *[json.dumps([{"symbol": "X", "side": "long", "qty": value}])
      for value in (0, -1, float("nan"), float("inf"), "NaN", True, "", None)],
    '[{"symbol":"X","side":"long","qty":1},{"symbol":"x","side":"short","qty":2}]',
    '[{"symbol":"X","side":"net","qty":1}]', '[{"symbol":" ","side":"long","qty":1}]',
    '[{"symbol":"X","side":"long","qty":1,"mark_price":1e400}]',
])
def test_corrupt_position_data_is_rejected_even_for_already_loaded_frames(positions: str) -> None:
    row = _entry("2026-10-31", 100.0, None).as_row()
    row["positions"] = positions
    frame = pd.DataFrame([row])
    with pytest.raises(ValueError):
        latest_position_quantities(frame)


@pytest.mark.parametrize("bad", [
    {"qty": "nan"}, {"qty": -1}, {"qty": True}, {"qty": 0}, {"qty": None},
    {"qty": 1, "filled_size": 2}, {"side": "invalid"}, {"symbol": " "},
    {"position_side": "short"}, {"status": "bogus"}, {"action": "exploit"},
    {"fee": "-inf"}, {"fee": float("nan")}, {"avg_price": -1}, {"notional": "nan"},
    {"triggered_at": "NaT"}, {"order_id": ""}, {"child_order_ids": "x"},
    {"child_fills": [None]}, {"child_fills": [{"qty": "nan"}]},
])
def test_invalid_trades_are_rejected_before_changing_the_journal(
    tmp_path: Path, bad: dict[str, object],
) -> None:
    path = tmp_path / "journal.csv"
    entry = _entry("2026-10-31", 100.0, None)
    upsert_entry(path, entry)
    before = path.read_bytes()
    bad_entry = replace(entry, trades=[{**entry.trades[0], **bad}])
    with pytest.raises(ValueError):
        upsert_entry(path, bad_entry)
    assert path.read_bytes() == before
    pd.DataFrame([bad_entry.as_row()]).to_csv(path, index=False)
    with pytest.raises(ValueError):
        load_journal(path)


def test_journal_rejects_duplicate_fills_and_a_stale_same_day_retry(tmp_path: Path) -> None:
    path = tmp_path / "journal.csv"
    entry = _entry("2026-10-31", 100.0, None)
    upsert_entry(path, entry)
    before = path.read_bytes()
    for bad in (replace(entry, trades=2 * entry.trades),
                replace(entry, run_at_utc="2026-10-31T01:00:00Z"),
                replace(entry, day_return=float("nan")), replace(entry, equity=float("inf"))):
        with pytest.raises(ValueError):
            upsert_entry(path, bad)
        assert path.read_bytes() == before


def test_manual_long_open_round_trips_from_venue_history(tmp_path: Path) -> None:
    from atlas20.derivatives.live_executor import ExecutionReport
    from scripts.execute_live_plan import _external_order_fills, _journal_entry

    errors: list[dict] = []
    fills = _external_order_fills(
        [{"orderId": "manual-open", "symbol": "NEARUSDT", "side": "buy", "posSide": "long",
          "orderStatus": "filled", "cumExecQty": "15", "avgPrice": "5", "fee": "0.045",
          "feeCoin": "USDT"}],
        known_order_ids=set(), matched_order_ids=set(), symbol_assets={"NEARUSDT": "near"},
        errors=errors,
    )
    assert not errors and [fill.action for fill in fills] == ["EXTERNAL_OPEN"]
    report = ExecutionReport(
        signal_date="2026-10-30", equity_after=100, balance_after=100, fills=fills,
        positions_after=[{"symbol": "NEARUSDT", "posSide": "long", "total": "15",
                          "markPrice": "5", "avgPrice": "5", "totalFunding": "0"}],
    )
    entry = _journal_entry(
        report, signal_date=report.signal_date, run_at=datetime(2026, 10, 31, tzinfo=timezone.utc),
        prev_equity=None, capital_flow=0, warnings=[],
    )
    path = tmp_path / "journal.csv"
    upsert_entry(path, entry)
    frame = load_journal(path)
    assert json.loads(frame.iloc[0]["trades"]) == entry.trades
    assert latest_position_quantities(frame) == {"NEARUSDT": ("long", 15)}
    wrong = {**entry.trades[0], "position_side": "short"}
    with pytest.raises(ValueError, match="direction"):
        upsert_entry(path, replace(entry, trades=[wrong]))


def test_capital_flow_retry_does_not_duplicate_transfers_or_drop_a_literal_note(tmp_path: Path) -> None:
    path = tmp_path / "flows.csv"
    append_capital_flow(path, timestamp_utc="2026-10-31T00:00:00Z", amount_usdt=20, note="NA")
    before = path.read_bytes()
    append_capital_flow(path, timestamp_utc="2026-10-31T08:00:00+08:00", amount_usdt=20, note="NA")
    assert path.read_bytes() == before
    assert load_capital_flows(path)["note"].tolist() == ["NA"]
    with path.open("a", encoding="utf-8") as stream:
        stream.write("2026-10-31T08:00:00+08:00,20,NA\n")
    with pytest.raises(ValueError, match="duplicate"):
        net_capital_flow(path)


@pytest.mark.parametrize("stamp,amount", [("now", "10"), ("2026-10-31", "0"), ("2026-10-31", "True")])
def test_invalid_capital_flow_text_rejected(tmp_path: Path, stamp: str, amount: str) -> None:
    path = tmp_path / "flows.csv"
    path.write_text(f"timestamp_utc,amount_usdt,note\n{stamp},{amount},deposit\n", encoding="utf-8")
    with pytest.raises(ValueError):
        net_capital_flow(path)


def test_invalid_interval_does_not_silently_return_zero_for_empty_cash_ledger(tmp_path: Path) -> None:
    path = tmp_path / "flows.csv"
    with pytest.raises(ValueError):
        net_capital_flow(path, after="NaT")
    with pytest.raises(ValueError):
        net_capital_flow(path, after="2026-11-02", through="2026-11-01")


def test_duplicate_venue_fill_across_two_days_is_rejected_before_publication(tmp_path: Path) -> None:
    path = tmp_path / 'journal.csv'
    first = _entry('2026-12-21', 100, None)
    second = _entry('2026-12-22', 101, 1, trades=first.trades)
    upsert_entry(path, first)
    before = path.read_bytes()
    with pytest.raises(ValueError, match='duplicate.*order_id'):
        upsert_entry(path, second)
    assert path.read_bytes() == before
    pd.DataFrame([first.as_row(), second.as_row()]).to_csv(path, index=False)
    with pytest.raises(ValueError, match='duplicate.*order_id'):
        load_journal(path)


def test_last_known_long_cannot_disappear_without_a_recorded_sale() -> None:
    from atlas20.derivatives.live_journal import long_position_shortfalls

    first = _entry('2026-12-21', 100, None)
    history = pd.DataFrame([first.as_row()])
    assert long_position_shortfalls(history, {}, []) == {'NEARUSDT': (15, 0)}
    assert not long_position_shortfalls(history, {'NEARUSDT': 15}, [])
    sold = {'symbol': 'NEARUSDT', 'order_id': 'sale', 'qty': 7, 'side': 'sell', 'action': 'EXTERNAL_CLOSE'}
    assert not long_position_shortfalls(history, {'NEARUSDT': 8}, [sold])
    assert long_position_shortfalls(history, {}, [sold]) == {'NEARUSDT': (8, 0)}
    stale = replace(_entry('2026-12-22', 101, 1), position_value=0, positions=[], trades=[sold])
    later = pd.DataFrame([first.as_row(), stale.as_row()])
    assert long_position_shortfalls(later, {}, []) == {'NEARUSDT': (8, 0)}
    # A cumulative correction replaces the partial fill, instead of adding 10 to 7.
    assert not long_position_shortfalls(later, {'NEARUSDT': 5}, [{**sold, 'qty': 10}])
    assert long_position_shortfalls(later, {}, [{**sold, 'qty': 10}]) == {'NEARUSDT': (5, 0)}


def test_a_delayed_purchase_already_in_the_position_snapshot_is_not_counted_twice() -> None:
    from atlas20.derivatives.live_journal import long_position_shortfalls

    before = pd.DataFrame([_entry('2026-12-21', 100, None, trades=[]).as_row()])
    buy = {'symbol': 'NEARUSDT', 'order_id': 'purchase', 'filled_size': 15, 'side': 'buy', 'action': 'OPEN'}
    assert not long_position_shortfalls(before, {'NEARUSDT': 15}, [buy])
    assert long_position_shortfalls(pd.DataFrame(), {}, [buy]) == {'NEARUSDT': (15, 0)}
