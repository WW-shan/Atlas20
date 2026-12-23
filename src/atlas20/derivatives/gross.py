"""Gross exposure limits for scheduled executions and subsequent observations."""

from collections.abc import Mapping
import math

from atlas20.derivatives.live_chain import frozen_event_quantities
from atlas20.derivatives.live_journal import effective_event_target_quantities


def passive_drift_cap(max_gross: float) -> float:
    """Emergency mark ceiling, 1.50x for a 1.25x execution limit."""
    return 1.20 * max_gross


def _number(raw: object) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        raise ValueError("missing or invalid number")
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError("non-finite number")
    return value


def execution_gross_ok(report: object, *, max_gross: float) -> bool:
    """Check every available observation of post-execution gross at the strict cap."""
    if not isinstance(report, Mapping):
        return False
    try:
        equity = _number(report.get("equity_after"))
        values = [_number(report[k]) for k in ("position_value", "gross_after") if k in report]
        if "positions_after" in report:
            rows = report["positions_after"]
            if not isinstance(rows, list):
                return False
            marks = []
            for row in rows:
                if not isinstance(row, Mapping):
                    return False
                qty = abs(_number(row.get("total", row.get("qty"))))
                if qty:
                    mark = _number(row.get("markPrice", row.get("mark_price")))
                    if mark <= 0:
                        return False
                    marks.append(mark * qty)
            values.append(math.fsum(marks))
        return bool(values) and equity > 0 and all(
            math.isfinite(value) and 0 <= value <= equity * (max_gross + 1e-9)
            and math.isclose(value, values[0], abs_tol=1e-6) for value in values
        )
    except (ValueError, OverflowError):
        return False


def _long_book(rows: object) -> dict[str, tuple[float, float, float]]:
    """Return quantity, entry and mark for each distinct live long."""
    if not isinstance(rows, list):
        raise ValueError("missing positions")
    book = {}
    for row in rows:
        if not isinstance(row, Mapping):
            raise ValueError("invalid position")
        qty = _number(row.get("total", row.get("qty")))
        if qty == 0:
            continue
        symbol = row.get("symbol")
        side = str(row.get("posSide") or row.get("side") or "").lower()
        entry = _number(row.get("avgPrice", row.get("avg_price")))
        mark = _number(row.get("markPrice", row.get("mark_price")))
        if (not isinstance(symbol, str) or not symbol or symbol.upper() in book
                or side not in ("", "net", "long") or min(qty, entry, mark) <= 0):
            raise ValueError("invalid or duplicate long position")
        if "unrealisedPnl" in row and not math.isclose(
            _number(row["unrealisedPnl"]), qty * (mark - entry), abs_tol=1e-6,
        ):
            raise ValueError("position PnL differs from its prices")
        book[symbol.upper()] = (qty, entry, mark)
    return book


def passive_mark_drift_ok(
    positions: object, event: object, *, gross: float, equity: float, max_gross: float,
    reference_positions: object = None,
) -> bool:
    """Allow a bounded loss on an unchanged, fully applied pure-long event.

    Funding and costs stay in the denominator. Only the unrealised move on
    these exact contracts is unwound to reconstruct entry-basis exposure.
    """
    if (not isinstance(event, Mapping) or event.get("position_status") != "ok"
            or event.get("position_failures")):
        return False
    try:
        if (min(_number(gross), _number(equity), _number(max_gross)) <= 0
                or gross > equity * (passive_drift_cap(max_gross) + 1e-12)):
            return False
        targets = frozen_event_quantities(effective_event_target_quantities(event))
        book = _long_book(positions)
        if not book or book.keys() != {s for s, q in targets.items() if q > 0}:
            return False
        if any(abs(q - targets[s]) > 1e-9 for s, (q, _, _) in book.items()):
            return False
        marked = math.fsum(q * mark for q, _, mark in book.values())
        if reference_positions is not None:
            reference = _long_book(reference_positions)
            if reference.keys() != book.keys() or any(
                abs(q - reference[s][0]) > 1e-9
                or not math.isclose(entry, reference[s][1], abs_tol=1e-9, rel_tol=1e-8)
                for s, (q, entry, _) in book.items()
            ):
                return False
            # The monitor reads marks again after the audit. Reprice equity
            # with the same contracts so a sharp second drop cannot slip by.
            other_gross = math.fsum(q * mark for q, _, mark in reference.values())
            other_equity = equity + (other_gross - marked)
            if (not math.isfinite(other_gross) or not math.isfinite(other_equity) or other_equity <= 0
                    or other_gross > other_equity * (passive_drift_cap(max_gross) + 1e-12)):
                return False
        entry_gross = math.fsum(q * entry for q, entry, _ in book.values())
        pnl = math.fsum(q * (mark - entry) for q, entry, mark in book.values())
        basis = equity - pnl
        return (
            math.isclose(gross, marked, abs_tol=1e-6)
            and pnl < 0 and math.isfinite(basis) and math.isfinite(entry_gross)
            and entry_gross <= (max_gross + 0.02 + 1e-12) * basis
        )
    except (ValueError, TypeError, OverflowError):
        return False
