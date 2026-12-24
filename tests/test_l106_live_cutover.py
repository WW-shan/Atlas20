"""End-to-end verification of the LS104 -> L106 Pure-Long live cutover & rollback."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any

import pandas as pd
import pytest

from atlas20.derivatives.account import BitgetCredentials
from atlas20.derivatives.data_audit import DataAuditReport
from atlas20.derivatives.execution import isolated_target_margin
from atlas20.derivatives.live_chain import LIVE_TRACK_PROFILES, live_track_profile
from atlas20.derivatives.live_journal import load_journal
from atlas20.derivatives.quotes import ExecutionQuote
from scripts import (
    audit_live_track,
    execute_live_plan,
    monitor_live_track,
    plan_live_execution,
    send_derivatives_signal,
)
from scripts.live_execution_preparation import publish_preparation
from tests.live_receipt_inputs import candle_commitments

PROJECT_ROOT = Path(__file__).resolve().parents[1]
L106_PROFILE_NAME = "l106-purelong-g125-m090"
L106_SPEC_ID = "PR2026-12-L106-PURELONG-SMOOTH-G125-M090"
L106_MINDOF_SPEC_ID = "PR2026-12-L106-PURELONG-MINDOF-G125-M090"
LS104_PROFILE_NAME = "ls104-g175-m090"
LS104_SPEC_ID = "PR2026-11-LS104-H5-LS23-PROFITLOCK-STRONGER21-S050-G175-M090"


class _ClockController:
    """Deterministic UTC clock controller compatible with datetime & pd.Timestamp."""

    def __init__(self, initial: datetime) -> None:
        self.current = initial.astimezone(timezone.utc)

    def set(self, value: str | datetime) -> None:
        if isinstance(value, str):
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        else:
            parsed = value
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        self.current = parsed.astimezone(timezone.utc)


def _install_frozen_clock(
    monkeypatch: pytest.MonkeyPatch, controller: _ClockController
) -> None:
    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> Any:
            if tz is None:
                return controller.current.replace(tzinfo=None)
            return controller.current.astimezone(tz)

    for module in (
        execute_live_plan,
        audit_live_track,
        monitor_live_track,
        plan_live_execution,
    ):
        monkeypatch.setattr(module, "datetime", _FrozenDatetime)

    import atlas20.derivatives.live_executor as live_executor_mod

    import atlas20.derivatives.quotes as quotes_mod

    monkeypatch.setattr(live_executor_mod, "datetime", _FrozenDatetime)
    monkeypatch.setattr(quotes_mod, "datetime", _FrozenDatetime)

    def _ts_now(cls: Any, tz: Any = None) -> pd.Timestamp:
        ts = pd.Timestamp(controller.current)
        if tz is None:
            return ts.tz_localize(None)
        return ts.tz_convert(tz)

    monkeypatch.setattr(pd.Timestamp, "now", classmethod(_ts_now))


def _load_instrument_rows() -> list[dict[str, Any]]:
    """Build Bitget v3 instrument payloads from the checked-in contract snapshot."""
    contracts_path = (
        PROJECT_ROOT
        / "data"
        / "raw"
        / "bitget_derivatives"
        / "merged_oos_20261112"
        / "contracts.json"
    )
    raw_contracts = json.loads(contracts_path.read_text(encoding="utf-8"))
    rows: list[dict[str, Any]] = []
    for row in raw_contracts:
        if str(row.get("symbolStatus") or "").lower() != "normal":
            continue
        if str(row.get("symbolType") or "").lower() != "perpetual":
            continue
        rows.append(
            {
                "symbol": str(row["symbol"]).upper(),
                "category": "USDT-FUTURES",
                "type": "perpetual",
                "status": "online",
                "minOrderQty": str(row.get("minTradeNum") or "0.001"),
                "quantityMultiplier": str(row.get("sizeMultiplier") or "0.001"),
                "minOrderAmount": str(row.get("minTradeUSDT") or "5"),
                "quantityPrecision": str(row.get("volumePlace") or "3"),
                "pricePlace": str(row.get("pricePlace") or "2"),
                "priceEndStep": str(row.get("priceEndStep") or "1"),
            }
        )
    return rows


class _SimulatedBitgetVenue:
    """Stateful UTA simulator seeded from the 2026-12-21 LS104 live snapshot."""

    def __init__(
        self,
        *,
        clock: _ClockController,
        seed_latest: dict[str, Any],
        prior_orders: list[dict[str, Any]],
        include_pre_cutover_ls104_stop: bool = False,
    ) -> None:
        self.clock = clock
        report = seed_latest["report"]
        self.positions: list[dict[str, Any]] = [
            dict(pos) for pos in report["positions_after"]
        ]
        self.balance = float(report["balance_after"])
        self.prices: dict[str, float] = {
            str(pos["symbol"]).upper(): float(pos["markPrice"])
            for pos in self.positions
        }
        # Seed active strategy stop orders matching the 4 open LS104 short legs.
        self.strategy_orders: list[dict[str, Any]] = []
        self.strategy_history: list[dict[str, Any]] = []
        for idx, pos in enumerate(self.positions, start=1):
            sym = str(pos["symbol"]).upper()
            stop_price = float(report["normalized_short_stops"][sym])
            self.strategy_orders.append(
                {
                    "orderId": f"151900000000000000{idx}",
                    "clientOid": f"ls104stop{idx}",
                    "symbol": sym,
                    "posSide": "short",
                    "side": "buy",
                    "qty": str(pos["total"]),
                    "stopLoss": str(stop_price),
                    "slTriggerBy": "mark",
                    "slOrderType": "market",
                    "status": "normal",
                    "createdTime": str(pos.get("createdTime") or "1797642311000"),
                    "updatedTime": str(pos.get("updatedTime") or "1797815188000"),
                }
            )
        # Seed historical venue orders with all prior LS45 + LS104 orders so
        # audit_live_track proves prior_track_order_registry.json covers 100%.
        self.order_history_rows: list[dict[str, Any]] = []
        base_ms = int(
            datetime(2026, 12, 19, 1, 5, 8, tzinfo=timezone.utc).timestamp() * 1000
        )
        for idx, entry in enumerate(prior_orders):
            self.order_history_rows.append(
                {
                    "orderId": str(entry["order_id"]),
                    "clientOid": str(entry.get("client_oid") or ""),
                    "symbol": "BTCUSDT",
                    "side": "sell",
                    "posSide": "short",
                    "orderStatus": "filled",
                    "qty": "0.0015",
                    "cumExecQty": "0.0015",
                    "avgPrice": "44367.9",
                    "cumExecValue": "66.55185",
                    "fee": "0.03993111",
                    "feeCoin": "USDT",
                    "createdTime": str(base_ms - idx * 60_000),
                    "updatedTime": str(base_ms - idx * 60_000),
                }
            )
        if include_pre_cutover_ls104_stop:
            stop_ms = int(
                datetime(2026, 12, 21, 14, 0, 0, tzinfo=timezone.utc).timestamp()
                * 1000
            )
            prior_stop_oid = str(prior_orders[-1]["order_id"])
            self.strategy_history.append(
                {
                    "orderId": "1518888888888888888",
                    "symbol": "XMRUSDT",
                    "posSide": "short",
                    "side": "buy",
                    "qty": "0.15",
                    "stopLoss": "512.14",
                    "slTriggerBy": "mark",
                    "slOrderType": "market",
                    "status": "success",
                    "updatedTime": str(stop_ms),
                }
            )
            self.order_history_rows.append(
                {
                    "orderId": prior_stop_oid,
                    "clientOid": "1518888888888888889",
                    "symbol": "XMRUSDT",
                    "side": "buy",
                    "posSide": "short",
                    "orderStatus": "filled",
                    "qty": "0.15",
                    "cumExecQty": "0.15",
                    "avgPrice": "512.14",
                    "cumExecValue": "76.821",
                    "fee": "0.0460926",
                    "feeCoin": "USDT",
                    "createdTime": str(stop_ms),
                    "updatedTime": str(stop_ms),
                }
            )

        self.position_history_rows: list[dict[str, Any]] = []
        self.symbol_configs: list[dict[str, Any]] = [
            {
                "symbol": sym,
                "marginMode": "isolated",
                "leverage": "4",
                "longLeverage": "4",
                "shortLeverage": "4",
            }
            for sym in ("BTCUSDT", "NEARUSDT", "SOLUSDT", "ZECUSDT")
        ]
        self.order_infos: dict[str, dict[str, Any]] = {}
        self.cancelled_strategy_ids: list[str] = []
        self.placed_orders: list[dict[str, Any]] = []
        self.margin_calls: list[dict[str, Any]] = []
        self._next_oid = 1520000000000000000

    def _recompute_marks(self) -> tuple[float, float, float]:
        isolated_margin = 0.0
        total_upnl = 0.0
        mark_notional = 0.0
        for pos in self.positions:
            sym = str(pos["symbol"]).upper()
            qty = abs(float(pos["total"]))
            if qty <= 1e-12:
                continue
            mark = float(self.prices.get(sym, float(pos["markPrice"])))
            entry = float(pos["avgPrice"])
            side = str(pos.get("posSide") or "long").lower()
            sign = -1.0 if side == "short" else 1.0
            upnl = sign * qty * (mark - entry)
            pos["markPrice"] = f"{mark:.8g}"
            pos["unrealisedPnl"] = f"{upnl:.8f}"
            margin_bal = float(pos["positionBalance"])
            isolated_margin += margin_bal
            total_upnl += upnl
            mark_notional += qty * mark
            # Update liquidationPrice consistently with 1% MMR.
            if side == "long":
                liq = max(0.01, entry - (margin_bal / qty) + 0.01 * mark)
            else:
                liq = entry + (margin_bal / qty) - 0.01 * mark
            pos["liquidationPrice"] = f"{liq:.6g}"
        return isolated_margin, total_upnl, mark_notional

    def set_price(self, symbol: str, price: float) -> None:
        self.prices[symbol.upper()] = float(price)
        self._recompute_marks()

    def accrue_funding(self, symbol: str, amount_usdt: float) -> None:
        for pos in self.positions:
            if str(pos["symbol"]).upper() == symbol.upper():
                pos["positionBalance"] = f"{float(pos['positionBalance']) + amount_usdt:.8f}"
                pos["totalFunding"] = f"{float(pos.get('totalFunding') or 0.0) + amount_usdt:.8f}"
        self._recompute_marks()

    def account_info(self) -> dict[str, Any]:
        return {
            "userId": "bitget-prod-cutover-sim",
            "permissions": ["uta_trade", "uta_mgt"],
            "permType": "read_and_write",
        }

    def account_assets(self) -> dict[str, Any]:
        isolated_margin, total_upnl, _ = self._recompute_marks()
        equity = self.balance + isolated_margin + total_upnl
        return {
            "usdtEquity": f"{equity:.8f}",
            "usdtUnrealisedPnl": f"{total_upnl:.8f}",
            "positionValue": "0",
            "assets": [
                {
                    "coin": "USDT",
                    "equity": f"{self.balance:.8f}",
                    "balance": f"{self.balance:.8f}",
                    "available": f"{self.balance:.8f}",
                }
            ],
        }

    def current_positions(self, **_: Any) -> list[dict[str, Any]]:
        self._recompute_marks()
        return [dict(pos) for pos in self.positions if abs(float(pos["total"])) > 1e-12]

    def hold_mode(self) -> str:
        return "hedge_mode"

    def account_settings(self) -> dict[str, Any]:
        return {
            "holdMode": "hedge_mode",
            "symbolConfigList": [dict(c) for c in self.symbol_configs],
        }

    def set_leverage(self, symbol: str, leverage: float, **kwargs: Any) -> dict[str, Any]:
        sym = symbol.upper()
        mode = str(kwargs.get("margin_mode") or "isolated")
        self.symbol_configs = [
            c
            for c in self.symbol_configs
            if not (c.get("symbol") == sym and c.get("marginMode") == mode)
        ]
        self.symbol_configs.append(
            {
                "symbol": sym,
                "marginMode": mode,
                "leverage": f"{leverage:g}",
                "longLeverage": f"{leverage:g}",
                "shortLeverage": f"{leverage:g}",
            }
        )
        return {}

    def set_margin(self, symbol: str, amount: float, **kwargs: Any) -> dict[str, Any]:
        sym = symbol.upper()
        op = str(kwargs.get("operation") or "add").lower()
        side = str(kwargs.get("pos_side") or "").lower()
        amt = float(amount)
        self.margin_calls.append(
            {"symbol": sym, "amount": amt, "operation": op, "pos_side": side}
        )
        for pos in self.positions:
            if str(pos["symbol"]).upper() != sym:
                continue
            if side and str(pos.get("posSide") or "").lower() != side:
                continue
            cur = float(pos["positionBalance"])
            if op == "add":
                pos["positionBalance"] = f"{cur + amt:.8f}"
                self.balance -= amt
            else:
                pos["positionBalance"] = f"{cur - amt:.8f}"
                self.balance += amt
            break
        self._recompute_marks()
        return {}

    def place_order(self, **kwargs: Any) -> dict[str, Any]:
        self._next_oid += 1
        oid = str(self._next_oid)
        sym = str(kwargs["symbol"]).upper()
        qty = float(kwargs["qty"])
        side = str(kwargs["side"]).lower()
        pos_side = str(kwargs.get("pos_side") or ("long" if side == "buy" else "short")).lower()
        fill_price = float(self.prices[sym])
        notional = qty * fill_price
        fee = round(notional * 0.0006, 8)
        now_ms = int(self.clock.current.timestamp() * 1000)

        is_close = (pos_side == "short" and side == "buy") or (
            pos_side == "long" and side == "sell"
        )
        if is_close:
            target_idx = next(
                i
                for i, p in enumerate(self.positions)
                if str(p["symbol"]).upper() == sym
                and str(p.get("posSide") or "").lower() == pos_side
            )
            pos = self.positions[target_idx]
            old_qty = float(pos["total"])
            entry = float(pos["avgPrice"])
            sign = -1.0 if pos_side == "short" else 1.0
            realised_pnl = sign * qty * (fill_price - entry)
            released_margin = float(pos["positionBalance"]) * (qty / old_qty)
            self.balance += released_margin + realised_pnl - fee
            rem_qty = old_qty - qty
            if rem_qty <= 1e-12:
                self.position_history_rows.append(
                    {
                        "positionId": f"pos-{oid}",
                        "symbol": sym,
                        "posSide": pos_side,
                        "createdTime": str(pos.get("createdTime") or now_ms - 86_400_000),
                        "updatedTime": str(now_ms),
                        "totalFunding": str(pos.get("totalFunding") or "0"),
                    }
                )
                self.positions.pop(target_idx)
            else:
                pos["total"] = f"{rem_qty:.8g}"
                pos["available"] = f"{rem_qty:.8g}"
                pos["positionBalance"] = f"{float(pos['positionBalance']) - released_margin:.8f}"
        else:
            init_margin = notional / 4.0
            self.balance -= init_margin + fee
            existing = next(
                (
                    p
                    for p in self.positions
                    if str(p["symbol"]).upper() == sym
                    and str(p.get("posSide") or "").lower() == pos_side
                ),
                None,
            )
            if existing is None:
                self.positions.append(
                    {
                        "symbol": sym,
                        "category": "USDT-FUTURES",
                        "posSide": pos_side,
                        "holdMode": "hedge_mode",
                        "marginMode": "isolated",
                        "marginCoin": "USDT",
                        "leverage": "4",
                        "total": f"{qty:.8g}",
                        "available": f"{qty:.8g}",
                        "frozen": "0",
                        "avgPrice": f"{fill_price:.8g}",
                        "markPrice": f"{fill_price:.8g}",
                        "positionBalance": f"{init_margin:.8f}",
                        "unrealisedPnl": "0",
                        "totalFunding": "0",
                        "mmr": "0.01",
                        "liquidationPrice": f"{fill_price * 0.76:.6g}",
                        "positionStatus": "normal",
                        "createdTime": str(now_ms),
                        "updatedTime": str(now_ms),
                    }
                )
            else:
                old_qty = float(existing["total"])
                new_qty = old_qty + qty
                new_entry = (old_qty * float(existing["avgPrice"]) + qty * fill_price) / new_qty
                existing["total"] = f"{new_qty:.8g}"
                existing["available"] = f"{new_qty:.8g}"
                existing["avgPrice"] = f"{new_entry:.8g}"
                existing["positionBalance"] = (
                    f"{float(existing['positionBalance']) + init_margin:.8f}"
                )
                existing["updatedTime"] = str(now_ms)

        stop = kwargs.get("stop_loss")
        info: dict[str, Any] = {
            "orderId": oid,
            "clientOid": str(kwargs.get("client_oid") or ""),
            "symbol": sym,
            "side": side,
            "posSide": pos_side,
            "orderStatus": "filled",
            "qty": f"{qty:.8g}",
            "cumExecQty": f"{qty:.8g}",
            "avgPrice": f"{fill_price:.8g}",
            "cumExecValue": f"{notional:.8f}",
            "fee": f"{fee:.8f}",
            "feeCoin": "USDT",
            "createdTime": str(now_ms),
            "updatedTime": str(now_ms),
        }
        if stop is not None:
            info["stopLoss"] = str(stop)
            info["slTriggerBy"] = str(kwargs.get("sl_trigger_by") or "mark")
            info["slOrderType"] = str(kwargs.get("sl_order_type") or "market")
            self.strategy_orders.append(
                {
                    "orderId": f"strat-{oid}",
                    "symbol": sym,
                    "posSide": pos_side,
                    "side": "buy" if pos_side == "short" else "sell",
                    "qty": f"{qty:.8g}",
                    "stopLoss": str(stop),
                    "slTriggerBy": info["slTriggerBy"],
                    "slOrderType": info["slOrderType"],
                    "status": "normal",
                    "createdTime": str(now_ms),
                    "updatedTime": str(now_ms),
                }
            )
        self.order_infos[oid] = info
        self.order_history_rows.append(dict(info))
        self.placed_orders.append(dict(kwargs))
        self._recompute_marks()
        return {"orderId": oid, "clientOid": info["clientOid"]}

    def order_info(self, **kwargs: Any) -> dict[str, Any]:
        oid = str(kwargs.get("order_id") or "")
        if oid in self.order_infos:
            return dict(self.order_infos[oid])
        coid = str(kwargs.get("client_oid") or "")
        for info in self.order_infos.values():
            if info.get("clientOid") == coid:
                return dict(info)
        return {}

    def unfilled_orders(self, **_: Any) -> list[dict[str, Any]]:
        return []

    def cancel_order(self, **_: Any) -> dict[str, Any]:
        return {}

    def unfilled_strategy_orders(self, **_: Any) -> list[dict[str, Any]]:
        return [dict(s) for s in self.strategy_orders]

    def modify_strategy_order(self, **kwargs: Any) -> dict[str, Any]:
        oid = str(kwargs.get("order_id") or "")
        for row in self.strategy_orders:
            if str(row.get("orderId")) == oid:
                if kwargs.get("qty") is not None:
                    row["qty"] = str(kwargs["qty"])
                if kwargs.get("stop_loss") is not None:
                    row["stopLoss"] = str(kwargs["stop_loss"])
        return {"orderId": oid}

    def cancel_strategy_order(self, **kwargs: Any) -> dict[str, Any]:
        oid = str(kwargs.get("order_id") or "")
        coid = str(kwargs.get("client_oid") or "")
        kept: list[dict[str, Any]] = []
        for row in self.strategy_orders:
            if (oid and str(row.get("orderId")) == oid) or (
                coid and str(row.get("clientOid")) == coid
            ):
                self.cancelled_strategy_ids.append(str(row.get("orderId") or coid))
            else:
                kept.append(row)
        self.strategy_orders = kept
        return {}

    def order_history(self, **kwargs: Any) -> list[dict[str, Any]]:
        return self.order_history_all(**kwargs)

    def order_history_all(
        self,
        *,
        start_time_ms: int | None = None,
        end_time_ms: int | None = None,
        **_: Any,
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for row in self.order_history_rows:
            ts = int(row.get("updatedTime") or row.get("createdTime") or 0)
            if start_time_ms is not None and ts < start_time_ms:
                continue
            if end_time_ms is not None and ts > end_time_ms:
                continue
            out.append(dict(row))
        return out

    def strategy_order_history(
        self,
        *,
        start_time_ms: int | None = None,
        end_time_ms: int | None = None,
        **_: Any,
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for row in self.strategy_history:
            ts = int(row.get("updatedTime") or 0)
            if start_time_ms is not None and ts < start_time_ms:
                continue
            if end_time_ms is not None and ts > end_time_ms:
                continue
            out.append(dict(row))
        return out

    def position_history(
        self,
        *,
        start_time_ms: int | None = None,
        end_time_ms: int | None = None,
        **_: Any,
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for row in self.position_history_rows:
            ts = int(row.get("updatedTime") or 0)
            if start_time_ms is not None and ts < start_time_ms:
                continue
            if end_time_ms is not None and ts > end_time_ms:
                continue
            out.append(dict(row))
        return out


def _install_venue_patches(
    monkeypatch: pytest.MonkeyPatch,
    venue: _SimulatedBitgetVenue,
    instrument_rows: list[dict[str, Any]],
    clock: _ClockController,
    data_fingerprint: str = "sha256:" + "d" * 64,
) -> None:
    fake_creds = BitgetCredentials(
        api_key="k", secret_key="s", passphrase="p"
    )
    for mod in (
        execute_live_plan,
        audit_live_track,
        monitor_live_track,
        plan_live_execution,
    ):
        monkeypatch.setattr(mod.BitgetCredentials, "from_env", classmethod(lambda cls: fake_creds))
        monkeypatch.setattr(mod, "BitgetPrivateClient", lambda *_a, **_k: venue)
        monkeypatch.setattr(mod, "fetch_public_instruments", lambda _s: instrument_rows)

    def _fake_live_quotes(
        _session: Any,
        symbols: set[str],
        *,
        required_symbols: set[str] | None = None,
        **_kwargs: Any,
    ) -> tuple[dict[str, float], dict[str, ExecutionQuote], list[str]]:
        now_ts = pd.Timestamp(clock.current)
        quotes: dict[str, ExecutionQuote] = {}
        prices: dict[str, float] = {}
        for sym in set(symbols) | set(required_symbols or set()) | set(venue.prices):
            upper = str(sym).upper()
            px = float(venue.prices.get(upper, 100.0))
            prices[upper] = px
            quotes[upper] = ExecutionQuote(
                symbol=upper,
                last_price=px,
                bid_price=px * 0.9999,
                ask_price=px * 1.0001,
                mark_price=px,
                bid_size=10_000.0,
                ask_size=10_000.0,
                observed_at=now_ts,
                received_at=now_ts,
            )
        return prices, quotes, []

    monkeypatch.setattr(execute_live_plan, "_live_quote_snapshot", _fake_live_quotes)
    monkeypatch.setattr(
        execute_live_plan,
        "fetch_single_execution_quote",
        lambda session, sym: _fake_live_quotes(session, {sym})[1][sym.upper()],
    )
    monkeypatch.setattr(
        plan_live_execution,
        "fetch_public_prices",
        lambda _s: {k: float(v) for k, v in venue.prices.items()},
    )

    fake_audit_report = DataAuditReport(
        passed=True,
        checks=[],
        hard_failures=[],
        warnings=[],
        summary={},
        provenance={"fingerprint": data_fingerprint},
    )
    monkeypatch.setattr(
        execute_live_plan, "audit_derivatives_data", lambda *_a, **_k: fake_audit_report
    )
    monkeypatch.setattr(
        audit_live_track, "audit_derivatives_data", lambda *_a, **_k: fake_audit_report
    )

    def _inprocess_run_audit(
        capital_flows_file: Path,
        *,
        audit_out: Path | None = None,
        spec: str,
        targets_file: Path,
        symbol_map: Path,
        manifest_file: Path,
        state_file: Path,
        journal_file: Path,
        prior_track_registry: Path | None = None,
        acknowledged_restatements: Path | None = None,
    ) -> tuple[int, dict[str, Any], str]:
        assert audit_out is not None
        argv = [
            "--spec",
            str(spec),
            "--json-out",
            str(audit_out),
            "--capital-flows-file",
            str(capital_flows_file),
            "--symbol-map",
            str(symbol_map),
            "--targets-file",
            str(targets_file),
            "--manifest-file",
            str(manifest_file),
            "--state-file",
            str(state_file),
            "--journal-file",
            str(journal_file),
        ]
        if prior_track_registry is not None:
            argv.extend(["--prior-track-registry", str(prior_track_registry)])
        if acknowledged_restatements is not None:
            argv.extend(["--acknowledged-restatements", str(acknowledged_restatements)])
        rc = audit_live_track.main(argv)
        payload = json.loads(audit_out.read_text(encoding="utf-8"))
        return rc, payload, ""

    monkeypatch.setattr(monitor_live_track, "_run_audit", _inprocess_run_audit)


def test_l106_profile_makefile_and_pre_cutover_disk_invariants() -> None:
    """Verify track.env, Makefile targets, prior registry, and absent live state/journal."""
    assert L106_PROFILE_NAME in LIVE_TRACK_PROFILES
    profile = live_track_profile(L106_PROFILE_NAME)
    assert profile.spec == L106_SPEC_ID
    assert profile.venue_leverage == 4.0
    assert profile.max_margin_utilization == 0.90
    assert profile.frozen_config["short_stop_loss_pct"] is None
    assert float(profile.frozen_config["short_scale"]) == 0.0
    assert float(profile.frozen_config["max_total_gross"]) == 1.25

    # Active track.env is l106-purelong-g125-m090.
    track_lines = [
        line.strip()
        for line in (PROJECT_ROOT / "config" / "track.env")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert track_lines == [f"ATLAS20_TRACK_PROFILE={L106_PROFILE_NAME}"]

    # Before cutover neither state nor journal existed; post-cutover both exist and
    # must stay strictly isolated to L106_SPEC_ID (never sharing LS104/LS45 state).
    l106_state = PROJECT_ROOT / "data" / "l106_g125_execution_state.json"
    l106_journal = PROJECT_ROOT / "reports" / "l106_live_g125_live" / "journal.csv"
    if l106_state.exists():
        state_doc = json.loads(l106_state.read_text(encoding="utf-8"))
        assert state_doc["active_event"]["track_spec"] == L106_SPEC_ID
        assert l106_journal.exists(), "L106_JOURNAL must exist once L106_STATE exists"
    else:
        assert not l106_journal.exists(), "L106_JOURNAL must not exist before first live run"

    # Prior order registry covers 100% of LS45 + LS104 order IDs.
    l106_prior = json.loads(
        (
            PROJECT_ROOT
            / "reports"
            / "l106_live_g125_live"
            / "prior_track_order_registry.json"
        ).read_text(encoding="utf-8")
    )
    prior_ids = {str(item["order_id"]) for item in l106_prior["orders"]}
    ls104_prior = json.loads(
        (
            PROJECT_ROOT
            / "reports"
            / "ls45_live_g175_live"
            / "prior_track_order_registry.json"
        ).read_text(encoding="utf-8")
    )
    for item in ls104_prior["orders"]:
        assert str(item["order_id"]) in prior_ids
    ls104_journal = pd.read_csv(
        PROJECT_ROOT / "reports" / "ls45_live_g175_live" / "journal.csv"
    )
    for raw_trades in ls104_journal["trades"].dropna():
        for trade in json.loads(str(raw_trades)):
            if trade.get("order_id"):
                assert str(trade["order_id"]) in prior_ids

    ack_restatements = json.loads(
        (
            PROJECT_ROOT
            / "reports"
            / "l106_live_g125_live"
            / "acknowledged_restatements.json"
        ).read_text(encoding="utf-8")
    )
    assert ack_restatements == {"restatements": []}

    # Verify Makefile dry-run injects --bootstrap-track when L106_STATE is absent,
    # and wires prepare-live-l106, derivatives-live-l106, shadow-l106-mindof, and audits.
    exec_dry = subprocess.check_output(
        ["make", "-n", "execute-live-plan-l106"],
        cwd=PROJECT_ROOT,
        text=True,
    )
    assert f"--spec {L106_SPEC_ID}" in exec_dry
    if l106_state.exists():
        assert "--bootstrap-track" not in exec_dry
    else:
        assert "--bootstrap-track" in exec_dry
    exec_dry_bootstrap = subprocess.check_output(
        ["make", "-n", "execute-live-plan-l106", "L106_STATE=/nonexistent/l106_state.json"],
        cwd=PROJECT_ROOT,
        text=True,
    )
    assert "--bootstrap-track" in exec_dry_bootstrap
    assert "--leverage 4.0" in exec_dry
    assert "--max-gross-multiple 1.25" in exec_dry
    assert "--max-margin-utilization 0.90" in exec_dry
    assert "--lock-file data/derivatives_execution.lock" in exec_dry

    prep_dry = subprocess.check_output(
        ["make", "-n", "prepare-live-l106"],
        cwd=PROJECT_ROOT,
        text=True,
    )
    assert "derivatives-l106-signal" in prep_dry
    assert "audit-data-l106" in prep_dry
    assert "audit-symbols-l106" in prep_dry
    assert "audit-contract-specs-l106" in prep_dry
    assert "audit-signal-l106" in prep_dry
    assert "publish-live-preparation-l106" in prep_dry
    assert "execute_live_plan.py" not in prep_dry

    shadow_dry = subprocess.check_output(
        ["make", "-n", "shadow-l106-mindof"],
        cwd=PROJECT_ROOT,
        text=True,
    )
    assert L106_MINDOF_SPEC_ID in shadow_dry
    assert "--short-scale 0.0" in shadow_dry


def test_ops_wrappers_dispatch_l106_and_preserve_1line_ls104_rollback(
    tmp_path: Path,
) -> None:
    """Prove 08:18 prepare, 09:05 daily, and 19:00 monitor dispatch L106 & 1-line rollback."""
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / "bitget.env").write_text("", encoding="utf-8")
    (cfg / "telegram.env").write_text("", encoding="utf-8")

    stub_mk = tmp_path / "stub.mk"
    target_log = tmp_path / "make_targets.log"
    stub_mk.write_text(
        f"prepare-live-l106:\n\t@printf 'prepare-live-l106:%s\\n' \"$$ATLAS20_TRACK_PROFILE\" >> {target_log}\n"
        f"execute-live-plan-l106:\n\t@printf 'execute-live-plan-l106:%s\\n' \"$$ATLAS20_TRACK_PROFILE\" >> {target_log}\n"
        f"prepare-live-ls104:\n\t@printf 'prepare-live-ls104:%s\\n' \"$$ATLAS20_TRACK_PROFILE\" >> {target_log}\n"
        f"execute-live-plan-ls104:\n\t@printf 'execute-live-plan-ls104:%s\\n' \"$$ATLAS20_TRACK_PROFILE\" >> {target_log}\n",
        encoding="utf-8",
    )

    shells = [shutil.which("sh") or "/bin/sh"]
    zsh = shutil.which("zsh")
    if zsh is not None:
        shells.append(zsh)

    for shell in shells:
        target_log.write_text("", encoding="utf-8")
        # 1. Default repo config/track.env (no env override) -> dispatches L106!
        base_env = {
            **os.environ,
            "ATLAS20_CONFIG_DIR": str(cfg),
            "ATLAS20_EXECUTION_LOCK_FILE": str(tmp_path / "exec.lock"),
            "ATLAS20_ENFORCE_SHANGHAI_TZ": "0",
        }
        base_env.pop("ATLAS20_TRACK_PROFILE", None)

        prep_l106 = subprocess.run(
            [shell, str(PROJECT_ROOT / "ops" / "run_derivatives_prepare.sh"), "-f", str(stub_mk)],
            cwd=PROJECT_ROOT,
            env=base_env,
            check=False,
            capture_output=True,
            text=True,
        )
        assert prep_l106.returncode == 0, prep_l106.stderr

        daily_l106 = subprocess.run(
            [shell, str(PROJECT_ROOT / "ops" / "run_derivatives_daily.sh"), "-f", str(stub_mk)],
            cwd=PROJECT_ROOT,
            env=base_env,
            check=False,
            capture_output=True,
            text=True,
        )
        assert daily_l106.returncode == 0, daily_l106.stderr

        # 2. 1-line rollback override ATLAS20_TRACK_PROFILE=ls104-g175-m090 -> dispatches LS104!
        rollback_env = {**base_env, "ATLAS20_TRACK_PROFILE": LS104_PROFILE_NAME}
        prep_ls104 = subprocess.run(
            [shell, str(PROJECT_ROOT / "ops" / "run_derivatives_prepare.sh"), "-f", str(stub_mk)],
            cwd=PROJECT_ROOT,
            env=rollback_env,
            check=False,
            capture_output=True,
            text=True,
        )
        assert prep_ls104.returncode == 0, prep_ls104.stderr

        daily_ls104 = subprocess.run(
            [shell, str(PROJECT_ROOT / "ops" / "run_derivatives_daily.sh"), "-f", str(stub_mk)],
            cwd=PROJECT_ROOT,
            env=rollback_env,
            check=False,
            capture_output=True,
            text=True,
        )
        assert daily_ls104.returncode == 0, daily_ls104.stderr

        assert target_log.read_text(encoding="utf-8").splitlines() == [
            f"prepare-live-l106:{L106_PROFILE_NAME}",
            f"execute-live-plan-l106:{L106_PROFILE_NAME}",
            f"prepare-live-ls104:{LS104_PROFILE_NAME}",
            f"execute-live-plan-ls104:{LS104_PROFILE_NAME}",
        ]

    # 3. Verify run_live_monitor.sh passes exact L106 paths & registries (and LS104/LS45 on rollback).
    proj = tmp_path / "monitor_proj"
    (proj / "config").mkdir(parents=True)
    (proj / "scripts").mkdir(parents=True)
    shutil.copy2(PROJECT_ROOT / "config" / "track.env", proj / "config" / "track.env")
    captured_args = tmp_path / "monitor_args.json"
    (proj / "scripts" / "monitor_live_track.py").write_text(
        "import json, pathlib, sys\n"
        "args = sys.argv[1:]\n"
        f"pathlib.Path({str(captured_args)!r}).write_text(json.dumps(args), encoding='utf-8')\n"
        "out = pathlib.Path(args[args.index('--out') + 1])\n"
        "out.parent.mkdir(parents=True, exist_ok=True)\n"
        "out.write_text('{\"issues\": []}', encoding='utf-8')\n"
        "raise SystemExit(0)\n",
        encoding="utf-8",
    )
    mon_env = {
        **os.environ,
        "ATLAS20_PROJECT_ROOT": str(proj),
        "ATLAS20_CONFIG_DIR": str(cfg),
        "ATLAS20_MONITOR_PYTHON": str(PROJECT_ROOT / ".venv" / "bin" / "python"),
        "ATLAS20_ENFORCE_SHANGHAI_TZ": "0",
    }
    mon_env.pop("ATLAS20_TRACK_PROFILE", None)
    mon_l106 = subprocess.run(
        ["/bin/sh", str(PROJECT_ROOT / "ops" / "run_live_monitor.sh")],
        cwd=PROJECT_ROOT,
        env=mon_env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert mon_l106.returncode == 0, mon_l106.stderr
    parsed_mon_args = json.loads(captured_args.read_text(encoding="utf-8"))
    assert parsed_mon_args[parsed_mon_args.index("--spec") + 1] == L106_SPEC_ID
    assert (
        parsed_mon_args[parsed_mon_args.index("--state-file") + 1]
        == "data/l106_g125_execution_state.json"
    )
    assert (
        parsed_mon_args[parsed_mon_args.index("--prior-track-registry") + 1]
        == "reports/l106_live_g125_live/prior_track_order_registry.json"
    )
    assert (
        parsed_mon_args[parsed_mon_args.index("--acknowledged-restatements") + 1]
        == "reports/l106_live_g125_live/acknowledged_restatements.json"
    )

    # Rollback monitor check for ls104-g175-m090 and ls45-g125.
    for rb_profile, rb_spec in (
        (LS104_PROFILE_NAME, LS104_SPEC_ID),
        ("ls45-g125", "PR2026-11-LS45-H5-LS23-PROFITLOCK-STRONGER21"),
    ):
        mon_rb = subprocess.run(
            ["/bin/sh", str(PROJECT_ROOT / "ops" / "run_live_monitor.sh")],
            cwd=PROJECT_ROOT,
            env={**mon_env, "ATLAS20_TRACK_PROFILE": rb_profile},
            check=False,
            capture_output=True,
            text=True,
        )
        assert mon_rb.returncode == 0, mon_rb.stderr
        rb_args = json.loads(captured_args.read_text(encoding="utf-8"))
        assert rb_args[rb_args.index("--spec") + 1] == rb_spec


def test_full_ls104_to_l106_short_unwind_cutover_and_day2_purelong_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise cutover, long entries, margin maintenance, partial rotation and full exit."""
    # Seed from REAL checked-in artifacts!
    real_latest = json.loads(
        (PROJECT_ROOT / "reports" / "ls45_live_g175_live" / "latest.json").read_text(
            encoding="utf-8"
        )
    )
    real_prior_registry_path = (
        PROJECT_ROOT / "reports" / "l106_live_g125_live" / "prior_track_order_registry.json"
    )
    real_ack_path = (
        PROJECT_ROOT
        / "reports"
        / "l106_live_g125_live"
        / "acknowledged_restatements.json"
    )
    real_prior_orders = json.loads(real_prior_registry_path.read_text(encoding="utf-8"))[
        "orders"
    ]
    real_l106_targets = PROJECT_ROOT / "reports" / "l106_live_g125" / "oos_targets.csv"
    real_l106_manifest = PROJECT_ROOT / "reports" / "l106_live_g125" / "manifest.json"
    assert real_l106_targets.is_file(), "reports/l106_live_g125/oos_targets.csv must exist"
    assert real_l106_manifest.is_file(), "reports/l106_live_g125/manifest.json must exist"

    # Confirm the real L106 target book is 100% CASH at cutover!
    _, _, latest_book = send_derivatives_signal.load_latest_targets(real_l106_targets)
    assert float(latest_book["target_weight"].abs().sum()) == pytest.approx(0.0)

    clock = _ClockController(datetime(2026, 12, 22, 0, 25, 0, tzinfo=timezone.utc))
    _install_frozen_clock(monkeypatch, clock)

    data_fp = "sha256:" + "e" * 64
    venue = _SimulatedBitgetVenue(
        clock=clock,
        seed_latest=real_latest,
        prior_orders=real_prior_orders,
        include_pre_cutover_ls104_stop=True,
    )
    instrument_rows = _load_instrument_rows()
    _install_venue_patches(monkeypatch, venue, instrument_rows, clock, data_fingerprint=data_fp)
    monkeypatch.setenv("ATLAS20_TRACK_PROFILE", L106_PROFILE_NAME)

    # Copy real L106 targets & manifest into tmp_path advancing signal_end_date to 2026-12-21
    # (exact state produced by 08:18 Beijing prepare on 2026-12-22 morning).
    work_signal_dir = tmp_path / "l106_live_g125"
    work_live_dir = tmp_path / "l106_live_g125_live"
    work_data_dir = tmp_path / "data"
    work_signal_dir.mkdir(parents=True)
    work_live_dir.mkdir(parents=True)
    work_data_dir.mkdir(parents=True)

    targets_path = work_signal_dir / "oos_targets.csv"
    manifest_path = work_signal_dir / "manifest.json"
    shutil.copy2(real_l106_targets, targets_path)
    targets_sha = hashlib.sha256(targets_path.read_bytes()).hexdigest()

    manifest_payload = json.loads(real_l106_manifest.read_text(encoding="utf-8"))
    manifest_payload.update(
        {
            "signal_end_date": "2026-12-21",
            "index_end_date": "2026-12-21",
            "end_date": "2026-12-21",
            "last_mark": "2026-12-22T00:00:00+00:00",
            "targets_sha256": targets_sha,
            "data_fingerprint": data_fp,
            "data_audit_passed": True,
        }
    )
    # Bind all three trees to independent, verifiable files in this simulation.
    manifest_payload.update(candle_commitments(tmp_path))

    from atlas20.derivatives import top50_readiness as readiness

    ready_path = tmp_path / "latest_ready.json"
    monkeypatch.setattr(execute_live_plan, "DEFAULT_TOP50_READY", ready_path)
    universe = manifest_payload["executable_universe"]
    universe["source"] = str(ready_path)
    universe["input_files"] = {
        "panel": readiness._file_sha256(execute_live_plan.DEFAULT_PANEL_FILE),
        "metadata": readiness._file_sha256(execute_live_plan.DEFAULT_PANEL_FILE.with_name("metadata.csv")),
        "symbol_map": readiness._file_sha256(execute_live_plan.DEFAULT_SYMBOL_MAP),
    }

    def advance_ready() -> None:
        members = [dict(row, status="READY", failure_details=[]) for row in universe["members"]]
        universe["as_of"] = manifest_payload["signal_end_date"]
        payload = {
            "ready": True, "as_of": universe["as_of"], "members": members, "top20": members,
            "audit": {"passed": True, "hard_failures": [], "warnings": []},
            "source_fingerprint": universe["source_fingerprint"], "skipped": universe["skipped"],
            "input_files": universe["input_files"],
        }
        payload["fingerprint"] = universe["fingerprint"] = readiness._payload_fingerprint(payload)
        ready_path.write_text(json.dumps(payload), encoding="utf-8")
        universe["source_sha256"] = readiness._file_sha256(ready_path)

    advance_ready()
    manifest_path.write_text(
        json.dumps(manifest_payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    prepared_path = work_live_dir / "prepared.json"
    state_path = work_data_dir / "l106_g125_execution_state.json"
    journal_path = work_live_dir / "journal.csv"
    latest_out = work_live_dir / "latest.json"
    audit_out = work_live_dir / "audit.json"
    health_out = work_live_dir / "health.json"
    kill_path = work_data_dir / "l106_g125_execution.KILL"
    lock_path = work_data_dir / "derivatives_execution.lock"
    flows_path = work_data_dir / "capital_flows.csv"

    # ------------------------------------------------------------------
    # Phase 1: 08:18 Beijing (00:25 UTC) pre-fill preparation receipt + bootstrap plan preview
    # ------------------------------------------------------------------
    receipt = publish_preparation(
        receipt_path=prepared_path,
        targets_file=targets_path,
        manifest_file=manifest_path,
        track=L106_PROFILE_NAME,
        spec=L106_SPEC_ID,
        prepared_at="2026-12-22T00:25:00+00:00",
    )
    assert receipt["execution_day"] == "2026-12-22"
    assert len(venue.current_positions()) == 4
    assert len(venue.unfilled_strategy_orders()) == 4

    # Previewing the live plan before 09:05 with --bootstrap-track must emit 4 CLOSE orders!
    plan_preview_json = tmp_path / "preview_plan.json"
    monkeypatch.setattr(
        "sys.argv",
        [
            "plan_live_execution.py",
            "--live",
            "--spec",
            L106_SPEC_ID,
            "--targets-file",
            str(targets_path),
            "--manifest-file",
            str(manifest_path),
            "--execution-state-file",
            str(state_path),
            "--leverage",
            "4.0",
            "--max-gross-multiple",
            "1.25",
            "--max-margin-utilization",
            "0.90",
            "--cost-bps",
            "20.0",
            "--bootstrap-track",
            "--json-out",
            str(plan_preview_json),
        ],
    )
    plan_live_execution.main()
    preview_payload = json.loads(plan_preview_json.read_text(encoding="utf-8"))
    assert len(preview_payload["plan"]["orders"]) == 4
    assert {o["symbol"] for o in preview_payload["plan"]["orders"]} == {
        "BTCUSDT",
        "NEARUSDT",
        "SOLUSDT",
        "ZECUSDT",
    }
    assert all(o["action"] == "CLOSE" and o["side"] == "buy" for o in preview_payload["plan"]["orders"])

    # ------------------------------------------------------------------
    # Phase 2: 09:05 Beijing (01:05:10 UTC) Bootstrap Cutover Execution!
    # ------------------------------------------------------------------
    clock.set("2026-12-22T01:05:10+00:00")
    rc_cutover = execute_live_plan.main(
        [
            "--live",
            "--require-isolated",
            "--require-prepared",
            "--prepared-receipt",
            str(prepared_path),
            "--spec",
            L106_SPEC_ID,
            "--targets-file",
            str(targets_path),
            "--manifest-file",
            str(manifest_path),
            "--state-file",
            str(state_path),
            "--journal-file",
            str(journal_path),
            "--capital-flows-file",
            str(flows_path),
            "--json-out",
            str(latest_out),
            "--kill-switch",
            str(kill_path),
            "--lock-file",
            str(lock_path),
            "--leverage",
            "4.0",
            "--max-gross-multiple",
            "1.25",
            "--max-margin-utilization",
            "0.90",
            "--bootstrap-track",
        ]
    )
    assert rc_cutover == 0

    # All 4 legacy shorts MUST be closed to 100% cash and all 4 strategy stops cancelled!
    assert venue.current_positions() == []
    assert venue.unfilled_strategy_orders() == []
    assert len(venue.cancelled_strategy_ids) == 4

    persisted_state = json.loads(state_path.read_text(encoding="utf-8"))
    assert persisted_state["last_status"] == "ok"
    assert persisted_state["active_event"]["track_spec"] == L106_SPEC_ID
    assert persisted_state["active_event"]["target_weights"] == {}
    assert persisted_state["active_event"]["target_quantities"] == {}
    assert persisted_state["active_event"]["position_status"] == "ok"

    journal_df = load_journal(journal_path)
    assert len(journal_df) == 1
    row0 = journal_df.iloc[0]
    assert row0["position_value"] == pytest.approx(0.0)
    assert row0["funding_total"] == pytest.approx(0.0)
    assert json.loads(row0["positions"]) == []
    row0_trades = json.loads(row0["trades"])
    assert len(row0_trades) == 4
    assert {t["symbol"] for t in row0_trades} == {
        "BTCUSDT",
        "NEARUSDT",
        "SOLUSDT",
        "ZECUSDT",
    }
    assert all(t["action"] == "CLOSE" and t["side"] == "buy" for t in row0_trades)

    # Same-day idempotency: running again on 2026-12-22 without --bootstrap-track places 0 orders.
    orders_before_idem = len(venue.placed_orders)
    clock.set("2026-12-22T01:10:00+00:00")
    rc_idem = execute_live_plan.main(
        [
            "--live",
            "--require-isolated",
            "--require-prepared",
            "--prepared-receipt",
            str(prepared_path),
            "--spec",
            L106_SPEC_ID,
            "--targets-file",
            str(targets_path),
            "--manifest-file",
            str(manifest_path),
            "--state-file",
            str(state_path),
            "--journal-file",
            str(journal_path),
            "--capital-flows-file",
            str(flows_path),
            "--json-out",
            str(latest_out),
            "--kill-switch",
            str(kill_path),
            "--lock-file",
            str(lock_path),
            "--leverage",
            "4.0",
            "--max-gross-multiple",
            "1.25",
            "--max-margin-utilization",
            "0.90",
        ]
    )
    assert rc_idem == 0
    assert len(venue.placed_orders) == orders_before_idem

    def unrelated_history(**kwargs):
        pytest.fail("A flat or long L106 account must not depend on strategy order history")

    monkeypatch.setattr(venue, "strategy_order_history", unrelated_history)

    # 19:00 Beijing (11:00 UTC) Read-Only Audit & Monitor -> MUST return 0 issues!
    clock.set("2026-12-22T11:00:05+00:00")
    rc_audit_d1 = audit_live_track.main(
        [
            "--spec",
            L106_SPEC_ID,
            "--targets-file",
            str(targets_path),
            "--manifest-file",
            str(manifest_path),
            "--state-file",
            str(state_path),
            "--journal-file",
            str(journal_path),
            "--capital-flows-file",
            str(flows_path),
            "--prior-track-registry",
            str(real_prior_registry_path),
            "--acknowledged-restatements",
            str(real_ack_path),
            "--json-out",
            str(audit_out),
        ]
    )
    assert rc_audit_d1 == 0
    audit_d1 = json.loads(audit_out.read_text(encoding="utf-8"))
    assert audit_d1["hard_failures"] == 0
    assert all("止损" not in check["check"] for check in audit_d1["checks"])

    monitor_args = [
        "--quiet",
        "--spec",
        L106_SPEC_ID,
        "--targets-file",
        str(targets_path),
        "--manifest-file",
        str(manifest_path),
        "--state-file",
        str(state_path),
        "--journal-file",
        str(journal_path),
        "--capital-flows-file",
        str(flows_path),
        "--prior-track-registry",
        str(real_prior_registry_path),
        "--acknowledged-restatements",
        str(real_ack_path),
        "--out",
        str(health_out),
        "--audit-out",
        str(audit_out),
    ]
    rc_mon_d1 = monitor_live_track.main(monitor_args)
    assert rc_mon_d1 == 0
    assert json.loads(health_out.read_text(encoding="utf-8"))["issues"] == []

    # ------------------------------------------------------------------
    # Phase 3: Day-2 (2026-12-23) Pure-Long OPEN Execution (0 short stops, 51.5% margin)
    # ------------------------------------------------------------------
    clock.set("2026-12-23T00:25:00+00:00")
    venue.set_price("SOLUSDT", 60.0)
    venue.set_price("BTCUSDT", 46000.0)
    existing_targets_df = pd.read_csv(targets_path)
    day2_rows = pd.DataFrame(
        [
            {
                "signal_date": "2026-12-22 00:00:00+00:00",
                "execution_hint": "2026-12-23 01:05:00+00:00",
                "asset": "solana",
                "side": "LONG",
                "target_weight": 0.60,
                "target_notional_per_1k": 600.0,
                "change_weight": 0.60,
                "change_notional_per_1k": 600.0,
                "action": "OPEN",
            },
            {
                "signal_date": "2026-12-22 00:00:00+00:00",
                "execution_hint": "2026-12-23 01:05:00+00:00",
                "asset": "bitcoin",
                "side": "LONG",
                "target_weight": 0.40,
                "target_notional_per_1k": 400.0,
                "change_weight": 0.40,
                "change_notional_per_1k": 400.0,
                "action": "OPEN",
            },
        ]
    )
    pd.concat([existing_targets_df, day2_rows], ignore_index=True).to_csv(
        targets_path, index=False
    )
    targets_sha_d2 = hashlib.sha256(targets_path.read_bytes()).hexdigest()
    manifest_payload.update(
        {
            "signal_end_date": "2026-12-22",
            "index_end_date": "2026-12-22",
            "end_date": "2026-12-22",
            "last_mark": "2026-12-23T00:00:00+00:00",
            "targets_sha256": targets_sha_d2,
        }
    )
    advance_ready()
    manifest_path.write_text(
        json.dumps(manifest_payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    publish_preparation(
        receipt_path=prepared_path,
        targets_file=targets_path,
        manifest_file=manifest_path,
        track=L106_PROFILE_NAME,
        spec=L106_SPEC_ID,
        prepared_at="2026-12-23T00:25:00+00:00",
    )

    clock.set("2026-12-23T01:05:08+00:00")
    live_args = [
        "--live",
        "--require-isolated",
        "--require-prepared",
        "--prepared-receipt",
        str(prepared_path),
        "--spec",
        L106_SPEC_ID,
        "--targets-file",
        str(targets_path),
        "--manifest-file",
        str(manifest_path),
        "--state-file",
        str(state_path),
        "--journal-file",
        str(journal_path),
        "--capital-flows-file",
        str(flows_path),
        "--json-out",
        str(latest_out),
        "--kill-switch",
        str(kill_path),
        "--lock-file",
        str(lock_path),
        "--leverage",
        "4.0",
        "--max-gross-multiple",
        "1.25",
        "--max-margin-utilization",
        "0.90",
    ]
    rc_d2 = execute_live_plan.main(live_args)
    assert rc_d2 == 0
    open_d2 = venue.current_positions()
    assert len(open_d2) == 2
    assert {p["symbol"] for p in open_d2} == {"SOLUSDT", "BTCUSDT"}
    assert all(p["posSide"] == "long" and p["marginMode"] == "isolated" for p in open_d2)
    # Zero short stops placed on Pure-Long positions!
    assert venue.unfilled_strategy_orders() == []
    for p in open_d2:
        notional = float(p["total"]) * float(p["markPrice"])
        assert float(p["positionBalance"]) == pytest.approx(0.515 * notional, abs=0.05)

    # ------------------------------------------------------------------
    # Phase 4: Day-3 (2026-12-24) Maintain Mode + Adverse -10% Move -> 3-Term uPnL Margin Top-Up
    # ------------------------------------------------------------------
    clock.set("2026-12-24T00:25:00+00:00")
    venue.set_price("SOLUSDT", 54.0)   # -10% adverse move on long -> negative uPnL
    venue.set_price("BTCUSDT", 41400.0)
    venue.accrue_funding("SOLUSDT", -0.025)
    venue.accrue_funding("BTCUSDT", -0.015)

    manifest_payload.update(
        {
            "signal_end_date": "2026-12-23",
            "index_end_date": "2026-12-23",
            "end_date": "2026-12-23",
            "last_mark": "2026-12-24T00:00:00+00:00",
        }
    )
    advance_ready()
    manifest_path.write_text(
        json.dumps(manifest_payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    publish_preparation(
        receipt_path=prepared_path,
        targets_file=targets_path,
        manifest_file=manifest_path,
        track=L106_PROFILE_NAME,
        spec=L106_SPEC_ID,
        prepared_at="2026-12-24T00:25:00+00:00",
    )

    orders_before_d3 = len(venue.placed_orders)
    margin_calls_before_d3 = len(venue.margin_calls)
    clock.set("2026-12-24T01:05:09+00:00")
    rc_d3 = execute_live_plan.main(live_args)
    assert rc_d3 == 0
    # Maintain mode: 0 rebalance orders placed, frozen coin quantities preserved,
    # and 3-term uPnL-aware isolated margin topped up so positionBalance == 0.515*Q*P - uPnL!
    assert len(venue.placed_orders) == orders_before_d3
    assert len(venue.margin_calls) > margin_calls_before_d3
    for p in venue.current_positions():
        qty = float(p["total"])
        mark = float(p["markPrice"])
        entry = float(p["avgPrice"])
        expected_target = isolated_target_margin(
            qty=qty,
            mark_price=mark,
            entry_price=entry,
            margin_ratio=0.515,
            side="long",
        )
        assert float(p["positionBalance"]) == pytest.approx(expected_target, abs=0.05)

    # Full 3-day journal + audit + monitor check!
    clock.set("2026-12-24T11:00:05+00:00")
    rc_mon_d3 = monitor_live_track.main(monitor_args)
    assert rc_mon_d3 == 0
    assert json.loads(health_out.read_text(encoding="utf-8"))["issues"] == []
    assert len(load_journal(journal_path)) == 3
    audit_d3 = json.loads(audit_out.read_text())
    assert audit_d3["margin_utilization"] == pytest.approx(
        sum(float(p["positionBalance"]) for p in venue.current_positions()) / audit_d3["equity"]
    )
    assert audit_d3["manifest_sha256"] == hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    assert audit_d3["targets_sha256"] == hashlib.sha256(targets_path.read_bytes()).hexdigest()

    def prepare_rotation(rows: pd.DataFrame) -> None:
        day = str(rows.iloc[0]["signal_date"])[:10]
        pd.concat([pd.read_csv(targets_path), rows], ignore_index=True).to_csv(targets_path, index=False)
        ready_symbols = {
            str(member["coin_id"]): str(member["bitget_symbol"])
            for member in manifest_payload["executable_universe"]["members"]
        }
        manifest_payload.update(
            signal_end_date=day, index_end_date=day, end_date=day,
            last_mark=f"{day}T23:00:00+00:00",
            targets_sha256=hashlib.sha256(targets_path.read_bytes()).hexdigest(),
            target_symbols={
                str(row["asset"]): ready_symbols[str(row["asset"])]
                for row in rows.to_dict("records")
                if float(row["target_weight"]) != 0.0
            },
        )
        advance_ready()
        manifest_path.write_text(json.dumps(manifest_payload), encoding="utf-8")
        publish_preparation(
            receipt_path=prepared_path, targets_file=targets_path, manifest_file=manifest_path,
            track=L106_PROFILE_NAME, spec=L106_SPEC_ID, prepared_at=clock.current.isoformat(),
        )

    handoff_path = work_live_dir / "capital_handoff.json"

    # Day 4. The book rotates out of SOL and increases BTC. The venue returns
    # every position snapshot without the BTC holding until the manual retry.
    clock.set("2026-12-25T00:18:00+00:00")
    day4 = day2_rows.copy()
    day4["signal_date"] = "2026-12-24 00:00:00+00:00"
    day4["execution_hint"] = "2026-12-25 01:05:00+00:00"
    day4["side"] = ["FLAT", "LONG"]
    day4["target_weight"] = [0.0, 0.65]
    day4["target_notional_per_1k"] = [0.0, 650.0]
    day4["change_weight"] = [-0.60, 0.25]
    day4["change_notional_per_1k"] = [-600.0, 250.0]
    day4["action"] = ["CLOSE", "INCREASE"]
    prepare_rotation(day4)
    clock.set("2026-12-25T01:05:09+00:00")
    before_d4 = len(venue.placed_orders)
    prior_state = json.loads(state_path.read_text())
    read_positions = venue.current_positions
    original_btc = next(float(p["total"]) for p in read_positions() if p["symbol"] == "BTCUSDT")
    with monkeypatch.context() as stale:
        stale.setattr(venue, "current_positions", lambda **kw: [
            p for p in read_positions(**kw) if p["symbol"] != "BTCUSDT"
        ])
        assert execute_live_plan.main(live_args) == 1
    assert [(o["symbol"], o["side"]) for o in venue.placed_orders[before_d4:]] == [("SOLUSDT", "sell")]
    partial = json.loads(state_path.read_text())
    assert partial["last_status"] == "partial"
    assert json.loads(handoff_path.read_text())["idle_allocatable_usdt"] == 0.0
    assert partial["stop_reconciliation_through"] == prior_state["stop_reconciliation_through"]
    assert "long quantity below confirmed minimum" in latest_out.read_text()
    frozen_btc = partial["active_event"]["target_quantities"]["BTCUSDT"]
    assert frozen_btc > original_btc

    # A recovered read permits just the frozen difference, once. A changed
    # quote must not lead to resizing the event against the updated equity.
    clock.set("2026-12-25T01:10:00+00:00")
    venue.set_price("BTCUSDT", 43500.0)
    assert execute_live_plan.main(live_args) == 0
    assert len(venue.placed_orders) == before_d4 + 2
    increase = venue.placed_orders[-1]
    assert (increase["symbol"], increase["side"]) == ("BTCUSDT", "buy")
    assert float(increase["qty"]) == pytest.approx(frozen_btc - original_btc)
    assert float(venue.current_positions()[0]["total"]) == pytest.approx(frozen_btc)
    recovered = load_journal(journal_path)
    assert len(recovered) == 4
    assert [t["side"] for t in json.loads(recovered.iloc[-1]["trades"])] == ["sell", "buy"]
    assert json.loads(state_path.read_text())["last_status"] == "ok"
    handoff = json.loads(handoff_path.read_text())
    assert handoff["regime_state"] == "ACTIVE_TREND"
    assert 0 < handoff["idle_allocatable_usdt"] < handoff["available_usdt"]
    clock.set("2026-12-25T01:11:00+00:00")
    assert execute_live_plan.main(live_args) == 0
    assert len(venue.placed_orders) == before_d4 + 2

    clock.set("2026-12-25T11:00:05+00:00")
    assert monitor_live_track.main(monitor_args) == 0
    assert json.loads(health_out.read_text(encoding="utf-8"))["issues"] == []
    assert json.loads(audit_out.read_text(encoding="utf-8"))["hard_failures"] == 0

    # Day 5. The remaining long goes to cash with no BTC data for the handoff.
    from atlas20.api.data_access import live_dashboard

    monkeypatch.setattr(live_dashboard, "_load_panel_slice", lambda _path: pd.DataFrame())
    clock.set("2026-12-26T00:18:00+00:00")
    day5 = day4.loc[day4["asset"] == "bitcoin"].copy()
    day5["signal_date"] = "2026-12-25 00:00:00+00:00"
    day5["execution_hint"] = "2026-12-26 01:05:00+00:00"
    day5["side"] = "FLAT"
    day5["target_weight"] = 0.0
    day5["target_notional_per_1k"] = 0.0
    day5["change_weight"] = -0.65
    day5["change_notional_per_1k"] = -650.0
    day5["action"] = "CLOSE"
    prepare_rotation(day5)
    clock.set("2026-12-26T01:05:11+00:00")
    assert execute_live_plan.main(live_args) == 0
    assert len(venue.placed_orders) == before_d4 + 3
    close = venue.placed_orders[-1]
    assert (close["symbol"], close["side"]) == ("BTCUSDT", "sell")
    assert float(close["qty"]) == pytest.approx(frozen_btc)
    assert venue.current_positions() == []
    assert json.loads(state_path.read_text())["active_event"]["target_quantities"] == {}
    cash = json.loads(handoff_path.read_text())
    assert cash["target_gross_exposure"] == cash["current_gross_exposure"] == 0
    assert cash["regime_state"] == "WARMUP_DRAIN"
    assert cash["idle_allocatable_usdt"] == 0
    assert "BTC" in cash["handoff_reason_zh"]
    clock.set("2026-12-26T11:00:05+00:00")
    assert monitor_live_track.main(monitor_args) == 0
    assert len(load_journal(journal_path)) == 5
    assert json.loads(health_out.read_text(encoding="utf-8"))["issues"] == []
