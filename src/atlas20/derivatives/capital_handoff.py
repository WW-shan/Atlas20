"""Schema 1.0 cash handoff shared by preparation, execution and the dashboard.

The prepared files describe the next target. A committed execution and its
account checks authorize idle funds. Only during the pre-open window can
yesterday's verified book stand in for today's pending execution.
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
from typing import Any

from atlas20.derivatives.execution import isolated_target_margin
from atlas20.derivatives.gross import execution_gross_ok, passive_mark_drift_ok
from atlas20.derivatives.live_chain import (
    LIVE_EXECUTION_UTC,
    LIVE_TRACK_PROFILES,
    LiveTrackProfile,
    committed_report_issues,
    execution_state_track_issue,
    frozen_event_quantities,
    utc_timestamp,
)
from atlas20.derivatives.live_journal import effective_event_target_quantities
from atlas20.derivatives.live_targets import float_mapping_close, load_latest_targets, require_target_direction

DEFAULT_ACTIVE_TRACK = "l106-purelong-g125-m090"
PRIOR_TRACK = "ls104-g175-m090"
WARMUP_DRAIN_THRESHOLD_PCT = -4.0
MARGIN_RATIO = 0.515
PREPARE_UTC = time(0, 18)
_AUTHORIZING_STATES = ("ACTIVE_TREND", "IDLE_CASH_READY")


def resolve_profile(track: str | None, spec: str | None) -> tuple[str, LiveTrackProfile]:
    if not track and spec:
        track = next((k for k, p in LIVE_TRACK_PROFILES.items() if p.spec == spec), None)
    track = track or DEFAULT_ACTIVE_TRACK
    profile = LIVE_TRACK_PROFILES.get(track)
    if profile is None or (spec and profile.spec != spec):
        raise ValueError(f"unknown or inconsistent handoff track/spec: {track!r}, {spec!r}")
    return track, profile


def validate_track_path(path: Path, track: str) -> None:
    """Reject aliases into a different track's report or signal directory."""
    for candidate in (path, path.resolve()):
        for name, profile in LIVE_TRACK_PROFILES.items():
            if name != track and {profile.signal_dir.name, profile.live_dir.name}.intersection(
                candidate.parts
            ):
                raise ValueError(f"{track} cannot access {name} via {path}")


def publication_inputs(
    track: str, live_dir: Path, project_root: Path, data_root: Path, *,
    manifest: Path | None = None, targets: Path | None = None, prepared: Path | None = None,
    state_file: Path | None = None, panel: Path | None = None,
) -> list[Path]:
    """The same evidence must remain current for every handoff publisher."""
    profile = LIVE_TRACK_PROFILES[track]
    signal = live_dir.parent / profile.signal_dir.name
    panel = panel or data_root / "processed/panel_daily.csv"
    paths = [
        project_root / "config/track.env", project_root / "config/base.yaml",
        manifest or signal / "manifest.json", targets or signal / "oos_targets.csv",
        signal / "data_audit.json", panel, panel.with_name("metadata.csv"),
        state_file or data_root / profile.state_path("execution_state.json").name,
        prepared or live_dir / "prepared.json",
        *(live_dir / name for name in (
            "latest.json", "journal.csv", "audit.json", "health.json", "signal_equivalence.json",
        )),
    ]
    if track == DEFAULT_ACTIVE_TRACK:
        prior = live_dir.parent / LIVE_TRACK_PROFILES[PRIOR_TRACK].live_dir.name
        paths.extend([prior / "latest.json", prior / "journal.csv"])
    return paths


Generation = dict[Path, tuple[int, ...] | None]


def publication_generation(*paths: Path) -> Generation:
    result: Generation = {}
    for path in paths:
        try:
            st = path.stat()
        except FileNotFoundError:
            result[path] = None
        else:
            result[path] = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)
    return result


def publish_handoff_documents(
    generation: Generation, handoff_path: Path, handoff: dict[str, Any], *,
    dashboard: tuple[Path, dict[str, Any]] | None = None,
) -> None:
    """Serialize writers across atomic replacements, including split output roots.

    Stage both files before locking. Directory locks survive file replacement
    and leave no lock files beside live receipts or read-only source trees.
    """
    stamp = utc_timestamp(handoff.get("as_of_utc"))
    if not stamp:
        raise ValueError("missing handoff generation timestamp")
    documents = [(handoff_path, handoff)]
    if dashboard:
        account = dashboard[1].get("account")
        account_at = utc_timestamp(account.get("as_of_utc")) if isinstance(account, dict) else None
        if account_at and account_at > stamp:
            raise ValueError("handoff predates its dashboard account snapshot")
        documents.append(dashboard)
    with ExitStack() as stack:
        staged: list[tuple[Path, Path]] = []
        for path, document in documents:
            validate_track_path(path, handoff["active_track"])
            if path not in generation or path.is_symlink():
                raise ValueError(f"invalid handoff destination: {path}")
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False,
            ) as stream:
                temp = Path(stream.name)
                stack.callback(temp.unlink, missing_ok=True)
                json.dump(document, stream, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
                staged.append((temp, path))
        for directory in sorted({path.parent.resolve() for _, path in staged}):
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            stack.callback(os.close, fd)
            fcntl.flock(fd, fcntl.LOCK_EX)
        for _, path in staged:
            existing = _json(_bytes(path)) or {}
            if path != handoff_path:
                embedded = existing.get("handoff")
                existing = embedded if isinstance(embedded, dict) else {}
            # Only reauthorization may supersede a newer wall-clock revocation.
            reauthorizing = (
                existing.get("regime_state") not in _AUTHORIZING_STATES
                and handoff.get("regime_state") in _AUTHORIZING_STATES
            )
            if isinstance(existing, dict) and not reauthorizing:
                previous = utc_timestamp(existing.get("as_of_utc"))
                if previous and previous > stamp:
                    raise RuntimeError(f"refusing to replace newer handoff evidence at {path}")
        if generation != publication_generation(*generation) or any(path.is_symlink() for _, path in staged):
            raise RuntimeError("handoff inputs or published evidence changed during generation")
        for temp, path in staged:
            os.replace(temp, path)


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) else None


def _bytes(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError:
        return b""


def _json(content: bytes) -> dict[str, Any] | None:
    try:
        doc = json.loads(content)
    except (ValueError, UnicodeError):
        return None
    return doc if isinstance(doc, dict) else None


def _committed_files_match(
    *,
    files: dict[str, Any],
    root_by_prefix: Mapping[str, Path | None],
    project_root: Path,
    candle_type: str,
) -> bool:
    from atlas20.derivatives.data_audit import default_audit_cache

    cache = default_audit_cache()
    for relative_name, expected_digest in files.items():
        prefix = next(
            (value for value in root_by_prefix if relative_name.startswith(value)),
            None,
        )
        root = root_by_prefix.get(prefix) if prefix is not None else None
        if root is None:
            return False
        root = root if root.is_absolute() else project_root / root
        relative_path = Path(relative_name[len(prefix):])
        if (
            relative_path.parent != Path("candles")
            or not relative_path.name.endswith(f"_{candle_type}.csv")
        ):
            return False
        path = root / relative_path
        if not path.is_file() or cache.maybe_sha256(path) != str(expected_digest):
            return False
    return True


def _receipt_ok(
    *,
    now: datetime,
    track: str,
    profile: LiveTrackProfile,
    prepared: dict[str, Any],
    manifest: dict[str, Any],
    manifest_bytes: bytes,
    targets: bytes,
    project_root: Path,
) -> bool:
    """Verify the on-disk receipt and actual frozen inputs, without venue I/O.

    The executor separately checks the source candle trees before trading.
    """
    signal_day = (now.date() - timedelta(days=1)).isoformat()
    prepared_at = utc_timestamp(prepared.get("prepared_at"))
    unsigned = {k: v for k, v in prepared.items() if k != "receipt_sha256"}
    encoded = json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode()
    targets_hash = hashlib.sha256(targets).hexdigest()
    if not (
        type(prepared.get("version")) is int
        and prepared["version"] == 1
        and prepared.get("status") == "prepared"
        and prepared.get("track") == track
        and prepared.get("spec") == profile.spec == manifest.get("tracked_spec")
        and prepared.get("execution_day") == now.date().isoformat()
        and prepared_at
        and prepared_at.date() == now.date()
        and prepared_at <= now
        and prepared.get("receipt_sha256") == hashlib.sha256(encoded).hexdigest()
        and prepared.get("signal_end_date") == manifest.get("signal_end_date") == signal_day
        and manifest.get("index_end_date") == signal_day
        and manifest.get("data_audit_passed") is True
        and prepared.get("manifest_sha256") == hashlib.sha256(manifest_bytes).hexdigest()
        and targets
        and prepared.get("targets_sha256") == targets_hash == manifest.get("targets_sha256")
        and re.fullmatch(r"sha256:[0-9a-f]{64}", str(manifest.get("data_fingerprint")))
        and prepared.get("data_fingerprint") == manifest.get("data_fingerprint")
    ):
        return False
    requires_market = profile.manifest_top_level.get("fill_price_source") == "bitget_market_1h_open"
    for key, files_key in (
        ("warmup_data_fingerprint", "warmup_mark_files"),
        ("market_fill_fingerprint", "market_fill_files"),
    ):
        files = manifest.get(files_key)
        if files_key == "market_fill_files" and files is None:
            provenance = manifest.get("market_fill_provenance")
            files = provenance.get("files") if isinstance(provenance, dict) else None
        if not (requires_market or files or key in prepared or manifest.get(key)):
            continue
        if not isinstance(files, dict) or not files:
            return False
        if not all(re.fullmatch(r"[0-9a-f]{64}", str(v)) for v in files.values()):
            return False
        raw = "\n".join(f"{k}\0{v}" for k, v in sorted(files.items())).encode()
        if not (prepared.get(key) == manifest.get(key) == "sha256:" + hashlib.sha256(raw).hexdigest()):
            return False
        if files_key == "warmup_mark_files":
            warmup_root = Path(
                manifest.get("warmup_raw_dir")
                or "data/raw/bitget_derivatives/merged_20261009"
            )
            roots = {"": warmup_root}
            candle_type = "mark"
        else:
            provenance = manifest.get("market_fill_provenance")
            provenance = provenance if isinstance(provenance, dict) else {}
            execution_root = Path(
                manifest.get("market_raw_dir")
                or provenance.get("execution_dir")
                or manifest.get("raw_dir")
                or "data/raw/bitget_derivatives/merged_oos_20261112"
            )
            warmup_root = Path(
                manifest.get("warmup_market_raw_dir")
                or provenance.get("warmup_dir")
                or "data/raw/bitget_derivatives/merged_market_20261009"
            )
            roots = {"execution/": execution_root, "warmup/": warmup_root}
            if not requires_market:
                roots[""] = execution_root
            candle_type = "market"
        if not _committed_files_match(
            files=files,
            root_by_prefix=roots,
            project_root=project_root,
            candle_type=candle_type,
        ):
            return False
        if files_key == "warmup_mark_files":
            if manifest.get("warmup_mark_file_count", len(files)) != len(files):
                return False
        elif requires_market and not all(
            any(k.startswith(prefix) for k in files) for prefix in ("execution/", "warmup/")
        ):
            return False
    return True


@dataclass(frozen=True)
class _Leg:
    symbol: str
    asset: str
    side: str
    qty: float
    notional: float
    locked: float
    required: float
    upnl: float = 0.0
    entry: float | None = None


@dataclass(frozen=True)
class _Positions:
    notional: float = 0.0
    locked: float = 0.0
    legs: tuple[_Leg, ...] = ()
    valid: bool = False


def position_side(row: dict[str, Any], qty: float) -> str:
    side = str(row.get("posSide") or row.get("side") or "").strip().lower()
    if side in ("net", ""):
        return "short" if qty < 0 else "long"
    return side


def _positions(report: dict[str, Any], *, pure_long: bool, leverage: float = 4.0) -> _Positions:
    rows = report.get("positions_after")
    if not isinstance(rows, list):
        return _Positions()
    notional = locked = 0.0
    legs: list[_Leg] = []
    seen: set[str] = set()
    valid = True
    for row in rows:
        if not isinstance(row, dict):
            return _Positions()
        total = _number(row.get("total", row.get("qty")))
        if total is None:
            return _Positions()
        if total == 0.0:
            continue
        qty = abs(total)
        side = position_side(row, total)
        symbol = str(row.get("symbol") or "").strip().upper()
        mode = str(row.get("marginMode", report.get("margin_mode", ""))).lower()
        mark = _number(row.get("markPrice", row.get("mark_price")))
        entry = _number(row.get("avgPrice", row.get("avg_price")))
        balance = _number(row.get("positionBalance", row.get("isolated_margin")))
        if (
            not symbol
            or symbol in seen
            or side not in ("long", "short")
            or (side == "long" and total < 0)
            or mark is None
            or mark <= 0
            or entry is None
            or entry <= 0
            or balance is None
            or balance <= 0
            or mode != "isolated"
        ):
            return _Positions()
        seen.add(symbol)
        if pure_long and side == "short":
            valid = False
        margin = isolated_target_margin(
            qty=qty, mark_price=mark, entry_price=entry, side=side, margin_ratio=MARGIN_RATIO,
            current_locked=balance, leverage=leverage,
        )
        notional += qty * mark
        locked += balance
        asset = str(row.get("asset") or "").strip().lower()
        upnl = qty * (mark - entry) * (1 if side == "long" else -1)
        legs.append(_Leg(symbol, asset, side, qty, qty * mark, balance, margin, upnl=upnl, entry=entry))
    if not all(math.isfinite(x) for x in (notional, locked, sum(leg.required for leg in legs))):
        return _Positions()
    if "position_value" in report:
        reported = _number(report["position_value"])
        if reported is None or not math.isclose(reported, notional, abs_tol=1e-6):
            valid = False
    return _Positions(notional, locked, tuple(legs), valid)


def _confirmed_openings(
    report: dict[str, Any], run: dict[str, Any], positions: _Positions,
) -> bool:
    """A gross-only execution receipt needs a complete opening from cash.

    Every audited leg must be explained by committed fills. Carried positions,
    reductions, and rotations require the ordinary post-execution position list.
    """
    fills = report.get("fills")
    gross = _number(report.get("gross_after"))
    if (report.get("live") is not True or report.get("DryRun") or report.get("dry_run")
            or _number(report.get("gross_before")) != 0 or gross is None or gross <= 0
            or not isinstance(fills, list) or not fills or not positions.valid
            or any(report.get(k) != run.get(k) for k in ("fills", "gross_after", "equity_after", "available_after"))):
        return False
    opened: dict[str, tuple[float, float]] = {}
    order_ids: set[str] = set()
    for fill in fills:
        if not isinstance(fill, dict):
            return False
        symbol = str(fill.get("symbol") or "").upper()
        order_id = str(fill.get("order_id") or "")
        qty = _number(fill.get("filled_size"))
        price = _number(fill.get("avg_price"))
        value = _number(fill.get("notional"))
        if (not symbol or not order_id or order_id in order_ids or fill.get("action") != "OPEN"
                or fill.get("side") != "buy" or fill.get("position_side") != "long"
                or fill.get("status") != "filled" or _number(fill.get("requested_size")) != qty
                or _number(fill.get("qty", qty)) != qty
                or not qty or qty < 0 or not price or price < 0 or not value or value < 0
                or not math.isclose(qty * price, value, abs_tol=1e-6)):
            return False
        order_ids.add(order_id)
        size, cost = opened.get(symbol, (0.0, 0.0))
        opened[symbol] = size + qty, cost + value
    # Without an independent execution mark, only a gross reproduced by the
    # actual opening fills can be corroborated.
    if not math.isclose(sum(cost for _, cost in opened.values()), gross, abs_tol=1e-6):
        return False
    return opened.keys() == {leg.symbol for leg in positions.legs} and all(
        abs(opened[leg.symbol][0] - leg.qty) <= 1e-9
        and leg.entry is not None
        and math.isclose(opened[leg.symbol][1], leg.qty * leg.entry, abs_tol=1e-6)
        for leg in positions.legs
    )


def _target_legs(
    target_book: dict[str, float],
    manifest: dict[str, Any],
) -> tuple[dict[str, float], bool]:
    """Prefer the frozen contract map. Older manifests require exact asset IDs."""
    symbols = manifest.get("target_symbols")
    if symbols is None and "target_symbols" not in manifest:
        return {asset: weight for asset, weight in target_book.items() if weight}, False
    if not isinstance(symbols, dict):
        raise ValueError("invalid target_symbols")
    by_symbol: dict[str, float] = {}
    for asset, weight in target_book.items():
        if not weight:
            continue
        symbol = symbols.get(asset)
        if not isinstance(symbol, str) or not symbol.strip():
            raise ValueError(f"no frozen contract for {asset}")
        symbol = symbol.strip().upper()
        if by_symbol.get(symbol, 0.0) * weight < 0:
            raise ValueError(f"opposite target directions for {symbol}")
        by_symbol[symbol] = by_symbol.get(symbol, 0.0) + weight
    return by_symbol, True


def _target_matches(
    positions: _Positions,
    targets: dict[str, float],
    by_symbol: bool,
    event: Mapping[str, Any],
    execution_at: datetime,
) -> bool:
    """Require every planned contract, with only documented risk reductions."""

    raw_weights = event.get("target_weights")
    if not isinstance(raw_weights, dict) or len(raw_weights) != len(targets):
        return False
    weights: dict[str, float] = {}
    for asset, raw in raw_weights.items():
        weight = _number(raw)
        if not isinstance(asset, str) or not asset.strip() or not weight:
            return False
        weights[asset] = weight
    if not by_symbol and not float_mapping_close(weights, targets):
        return False
    try:
        original = frozen_event_quantities(event.get("target_quantities"))
        quantities = frozen_event_quantities(effective_event_target_quantities(event))
    except ValueError:
        return False
    if len(original) != len(targets) or any(qty <= 0 for qty in original.values()):
        return False
    if by_symbol and original.keys() != targets.keys():
        return False
    overlay = event.get("risk_overlay")
    if overlay is not None:
        since = utc_timestamp(event.get("applied_at"))
        adjusted = utc_timestamp(overlay.get("applied_at"))
        if not since or not adjusted or not since <= adjusted <= execution_at:
            return False
    expected = {symbol for symbol, qty in quantities.items() if qty > 0}
    if {leg.symbol for leg in positions.legs} != expected:
        return False
    seen: set[str] = set()
    by_contract: dict[str, float] = {}
    for leg in positions.legs:
        weight = weights.get(leg.asset)
        if not weight or leg.asset in seen or leg.symbol in by_contract or (weight > 0) != (leg.side == "long"):
            return False
        if not math.isclose(leg.qty, quantities[leg.symbol], rel_tol=1e-9):
            return False
        by_contract[leg.symbol] = weight
        seen.add(leg.asset)
    if not by_symbol:
        return True
    # Rebrands can change the asset ID. Bind every open leg to its actual
    # contract. Only legs fully closed by the overlay lack a position linking
    # the asset to a symbol, so compare their remaining signed weights in order.
    closed = targets.keys() - by_contract.keys()
    if closed:
        remaining = sorted(weights[asset] for asset in weights.keys() - seen)
        by_contract.update(zip(sorted(closed, key=targets.__getitem__), remaining, strict=True))
    return float_mapping_close(by_contract, targets)


def _execution_committed(
    state: dict[str, Any] | None,
    latest: Mapping[str, object],
    *,
    now: datetime,
    execution_at: datetime,
    spec: str,
    event: object,
    targets_sha256: object,
) -> bool:
    """The executor commits state after writing the report and journal.

    A failed retry can leave a new report alongside an earlier success with
    the very same key. Only a commit at or after this report can confirm it.
    """
    if not state or state.get("last_status") != "ok":
        return False
    if committed_report_issues(latest, state, spec):
        return False
    last = state["runs"][-1]
    run_day = execution_at.date()
    if (now.date() - run_day).days not in (0, 1):
        return False
    # A new preparation can change the targets before yesterday's locked
    # margin is used for the pre-open estimate. Verify its own book then.
    frozen = state.get("active_event")
    if not isinstance(frozen, dict) or frozen.get("track_spec") != spec:
        return False
    if frozen.get("position_status") != "ok" or frozen.get("signal_date") != event:
        return False
    applied_at = utc_timestamp(frozen.get("applied_at"))
    if not applied_at or applied_at > execution_at:
        return False
    if frozen.get("position_failures") or execution_state_track_issue(state, spec) is not None:
        return False
    try:
        original = frozen_event_quantities(frozen.get("target_quantities"))
        if not float_mapping_close(frozen_event_quantities(last.get("target_quantities")), original):
            return False
    except ValueError:
        return False
    if run_day == now.date() and frozen.get("targets_sha256") != targets_sha256:
        return False
    targets_sha256 = frozen.get("targets_sha256")
    if not event or not re.fullmatch(r"[0-9a-f]{64}", str(targets_sha256)):
        return False
    key = f"{spec}|{event}|{targets_sha256}|{run_day}"
    committed = utc_timestamp(last.get("ran_at"))
    return bool(
        last.get("key") == state.get("last_key") == key
        and last.get("mode") == state.get("last_run_mode") == "execution"
        and last.get("status") == "ok"
        and last.get("failures") == []
        and committed
        and committed.date() == run_day
        and committed <= now
    )


@dataclass(frozen=True)
class HandoffState:
    now: datetime
    track: str
    profile: LiveTrackProfile
    manifest: dict[str, Any] | None
    prepared: dict[str, Any] | None
    latest: dict[str, Any] | None
    audit: dict[str, Any] | None
    health: dict[str, Any] | None
    cutover: bool
    signal_day: str | None
    event_day: str | None
    target_book: dict[str, float]
    target_legs: dict[str, float]
    by_symbol: bool
    prepared_ok: bool
    execution_at: datetime | None
    execution_ok: bool
    account_at: datetime | None
    account_ok: bool
    equity: float
    available: float
    positions: _Positions

    def payload(self, funnel: dict[str, Any]) -> dict[str, Any]:
        """Compute the external budget from the same account evidence as the dashboard."""
        gross = sum(abs(w) for w in self.target_book.values())
        current = self.positions.notional / self.equity if self.equity > 0 else 0.0
        usable = (
            self.account_ok
            and self.account_at is not None
            and (self.now.date() - self.account_at.date()).days in (0, 1)
        )
        raw_margin = MARGIN_RATIO * gross
        reclaim = raw_margin
        if usable and gross > 0:
            # A retained position cannot finance another symbol. A leg leaving
            # the book releases its balance net of losses, never forecast gains.
            remaining = self.target_legs.copy()
            reclaim = released = 0.0
            for leg in self.positions.legs:
                key = leg.symbol if self.by_symbol else leg.asset
                weight = remaining.get(key, 0.0)
                if not weight or (weight > 0) != (leg.side == "long"):
                    released += max(0.0, leg.locked + min(0.0, leg.upnl)) / self.equity
                    continue
                # Only the surviving quantity carries existing uPnL. New units
                # need a full deposit. The optional winner ratchet is funded
                # after execution and cannot trigger a compulsory cash recall.
                target = abs(remaining.pop(key)) * self.equity
                retained = min(1.0, target / leg.notional)
                demand = retained * leg.required + MARGIN_RATIO * max(0.0, target - leg.notional)
                raw_margin += (demand - MARGIN_RATIO * target) / self.equity
                reclaim += max(0.0, demand - retained * leg.locked) / self.equity
            reclaim += MARGIN_RATIO * sum(abs(weight) for weight in remaining.values())
            reclaim = max(0.0, reclaim - released)
        target_margin = min(self.profile.max_margin_utilization, raw_margin)
        cap_bound = raw_margin > target_margin + 1e-12
        pre_open = PREPARE_UTC <= self.now.time() < LIVE_EXECUTION_UTC
        prior_ok = (
            pre_open and usable and self.execution_at is not None
            and self.execution_at.date() == self.now.date() - timedelta(days=1)
        )
        reserve = 0.10 if gross > 0 else 0.0
        l1, l2, l3 = funnel["layer1_g4p"], funnel["layer2_b2"], funnel["layer3_d1"]
        distance = _number(l1["distance_to_wakeup_pct"])
        if not self.prepared_ok:
            state = "WARMUP_DRAIN"
            reason = "当日预备回执或目标账本未通过校验，暂停调配资金。"
        elif (
            pre_open and (gross > (current if usable else 0.0) + 1e-6
                          or (reclaim + reserve) * self.equity > self.available + 1e-6)
        ):
            state = "PRE_OPEN_RECLAIM_WARNING"
            reason = (
                f"盘前目标总敞口 {gross:.1%}，请于 09:05 前回收相当于权益 "
                f"{reclaim:.2%} 的保证金，暂停新增套利。"
            )
        elif self.cutover:
            state = "WARMUP_DRAIN"
            reason = "仍在显示上一轨道的账户快照，等待切换完成并核对持仓后再调配资金。"
        elif not (self.execution_ok and self.account_ok or prior_ok):
            state = "WARMUP_DRAIN"
            reason = "当日执行或账户核对尚未通过，暂停调配资金。"
        elif gross > 0 and self.positions.notional <= 0:
            state = "WARMUP_DRAIN"
            reason = "趋势目标尚未形成已核实的持仓，暂停调配资金。"
        elif gross > 0:
            state = "ACTIVE_TREND"
            reason = (
                f"趋势目标总敞口 {gross:.1%}，已预留逐仓保证金和 10% 安全储备，仅可调配可用余额中的剩余部分。"
            )
        elif self.positions.notional > 0 or self.positions.locked > 0:
            state = "WARMUP_DRAIN"
            reason = "现金目标下仍有持仓或锁定保证金，暂停调配资金。"
        elif distance is None or funnel.get("signal_date") != self.signal_day:
            state = "WARMUP_DRAIN"
            reason = "缺少信号日 BTC 唤醒均线数据，暂停新增套利。"
        elif distance >= WARMUP_DRAIN_THRESHOLD_PCT:
            state = "WARMUP_DRAIN"
            reason = f"BTC 距唤醒均线 {distance:+.2f}%，达到 -4.0% 预警线，套利只平不开。"
        else:
            state = "IDLE_CASH_READY"
            reason = "当日现金目标和空仓已核实，套利可使用已确认的闲置余额。"
        idle = 0.0
        if not cap_bound and state in _AUTHORIZING_STATES:
            # Available already excludes locked margin. Reserve only additional
            # margin there, while independently capping by total account equity.
            idle = max(
                0.0,
                min(self.available, self.equity - self.positions.locked) - (reclaim + reserve) * self.equity,
            )
        stamp = self.now
        if state in _AUTHORIZING_STATES:
            prepared_at = utc_timestamp((self.prepared or {}).get("prepared_at"))
            observed = [dt for dt in (prepared_at, self.account_at) if dt and dt <= self.now]
            stamp = max(observed) if observed else self.now
        return {
            "schema_version": "1.0",
            "active_track": self.track,
            "tracked_spec": self.profile.spec,
            "venue": "bitget_uta_v3",
            "as_of_utc": stamp.isoformat(),
            "signal_date": self.signal_day,
            "latest_event_date": self.event_day,
            "regime_state": state,
            "cutover_pending": self.cutover,
            "handoff_reason_zh": reason,
            "wakeup_sma_price": l1["wakeup_sma_price"],
            "wakeup_sma_window": l1["wakeup_sma_window"],
            "btc_distance_to_wakeup_pct": distance,
            "warmup_drain_threshold_pct": WARMUP_DRAIN_THRESHOLD_PCT,
            "target_gross_exposure": round(gross, 6),
            "current_gross_exposure": round(current, 6),
            "required_margin_fraction": round(target_margin, 6),
            "raw_required_margin_fraction": round(raw_margin, 6),
            "margin_cap_bound": cap_bound,
            "safety_reserve_fraction": reserve,
            "idle_allocatable_fraction": round(idle / self.equity, 6) if self.equity > 0 else 0.0,
            "incremental_reclaim_fraction": round(reclaim, 6),
            "account_equity_usdt": round(self.equity, 4),
            "available_usdt": round(self.available, 4),
            "locked_margin_usdt": round(self.positions.locked, 4),
            "idle_allocatable_usdt": round(idle, 4),
            "btc_price": l1["btc_price"],
            "btc_sma_75": l1["sma_75"],
            "btc_sma_100": l1["sma_100"],
            "btc_sma_125": l1["sma_125"],
            "g4p_btc_ramp": l1["ramp_value"],
            "b2_breadth_ramp": l2["book_b_ramp"],
            "b2_breadth_mean": l2["breadth_mean"],
            "d1_dispersion_scalar": l3["scalar"],
            "next_prepare_utc": "00:18:00Z",
            "next_execute_utc": "01:05:00Z",
            "prepared_manifest_ok": self.prepared_ok,
        }


def read_handoff_state(
    *,
    now: datetime,
    track: str,
    live_dir: Path,
    manifest_path: Path,
    targets_path: Path,
    prepared_path: Path | None = None,
    state_file: Path | None = None,
    prepared_doc: Mapping[str, Any] | None = None,
    active_latest_doc: Mapping[str, Any] | None = None,
) -> HandoffState:
    profile = LIVE_TRACK_PROFILES[track]
    max_gross = float(profile.manifest_top_level["max_total_gross"])
    now = now.astimezone(timezone.utc)
    project_root = live_dir.resolve().parent.parent
    scheduled = datetime.combine(now.date(), LIVE_EXECUTION_UTC, tzinfo=timezone.utc)
    prepared_path = prepared_path or live_dir / "prepared.json"
    for path in (manifest_path, targets_path, prepared_path, live_dir):
        validate_track_path(path, track)
    if state_file is None:
        root = live_dir.parent.parent
        if (
            live_dir == root / profile.live_dir
            and manifest_path == root / profile.signal_dir / "manifest.json"
            and targets_path == root / profile.signal_dir / "oos_targets.csv"
            and prepared_path == live_dir / "prepared.json"
        ):
            state_file = root / profile.state_path("execution_state.json")
    if state_file is not None:
        validate_track_path(state_file, track)
    manifest_bytes = _bytes(manifest_path)
    manifest = _json(manifest_bytes)
    targets = _bytes(targets_path)
    prepared = _json(_bytes(prepared_path))
    prepared_at = utc_timestamp((prepared or {}).get("prepared_at"))
    prepared_ok = (prepared_doc is None or prepared_doc == prepared) and _receipt_ok(
        now=now,
        track=track,
        profile=profile,
        prepared=prepared or {},
        manifest=manifest or {},
        manifest_bytes=manifest_bytes,
        targets=targets,
        project_root=project_root,
    )
    signal_day = str((manifest or {}).get("signal_end_date") or "") or None
    event_day = None
    target_book: dict[str, float] = {}
    target_legs: dict[str, float] = {}
    by_symbol = False
    if signal_day and targets and (manifest or {}).get("tracked_spec") == profile.spec:
        try:
            event, _, book = load_latest_targets(
                targets_path, content=targets, fallback_signal_date=signal_day
            )
            require_target_direction(book, profile.spec)
            event_day = event.date().isoformat() if not book.empty else None
            if event_day and event_day > signal_day:
                raise ValueError("target event after signal date")
            target_book = dict(zip(book["asset"], book["target_weight"], strict=True))
            gross = sum(abs(w) for w in target_book.values())
            if gross > max_gross + 1e-9:
                raise ValueError("target gross exceeds profile cap")
            target_legs, by_symbol = _target_legs(target_book, manifest or {})
        except (SystemExit, ValueError, TypeError, OverflowError):
            prepared_ok = False
            target_book = {}
    else:
        prepared_ok = False

    latest_path = live_dir / "latest.json"
    latest = dict(active_latest_doc) if active_latest_doc is not None else _json(_bytes(latest_path))
    cutover = False
    if latest is None and not latest_path.exists() and track == DEFAULT_ACTIVE_TRACK:
        prior = LIVE_TRACK_PROFILES[PRIOR_TRACK]
        fallback = _json(_bytes(live_dir.parent / prior.live_dir.name / "latest.json"))
        if fallback and fallback.get("spec") == prior.spec:
            latest, cutover = fallback, True
    if latest and not cutover and latest.get("spec") != profile.spec:
        latest = None
    active = latest or {}
    state = _json(_bytes(state_file)) if state_file is not None else None
    event_state = (state or {}).get("active_event")
    runs = (state or {}).get("runs")
    # Before timed reports, the reconciled snapshot was the execution clock.
    # Never repair a partially missing or malformed modern pair of receipts.
    legacy = bool(
        not cutover and "run_at_utc" not in active and isinstance(event_state, dict)
        and isinstance(runs, list) and runs and isinstance(runs[-1], dict)
        and "run_at_utc" not in runs[-1]
    )
    if legacy and state:
        active = {**active, "run_at_utc": state.get("stop_reconciliation_through")}
    execution_at = utc_timestamp(active.get("run_at_utc"))
    display_at = execution_at or utc_timestamp(
        active.get("live_execution_hint", active.get("execution_hint"))
    )
    report = active.get("report")
    if not isinstance(report, dict):
        report = {}
    pure_long = profile.long_only and not cutover
    execution_rows = report.get("positions_after")
    # Some opening receipts contain gross and fills only. They cannot authorize
    # cash until the audit below supplies the independently verified positions.
    compact = pure_long and "positions_after" not in report
    positions = _positions(report, pure_long=pure_long, leverage=profile.venue_leverage)
    equity = _number(report.get("equity_after"))
    available = _number(report.get("available_after"))
    expected_event = event_day or signal_day
    if execution_at and execution_at.date() != now.date():
        expected_event = active.get("signal_date")
    committed = utc_timestamp((state or {}).get("last_run_at"))
    account_ok = bool(
        not cutover
        and execution_at
        and execution_at <= now
        and execution_at.time() >= LIVE_EXECUTION_UTC
        and active.get("status") == "ok"
        and active.get("mode") == "execution"
        and report.get("failures") == []
        and (positions.valid or (compact and by_symbol and execution_at >= scheduled))
        and execution_gross_ok(report, max_gross=max_gross)
        and equity is not None
        and equity > 0
        and available is not None
        and available >= 0
        and all(doc.get("signal_date") == expected_event for doc in (active, report))
        and _execution_committed(
            state,
            active,
            now=now,
            execution_at=execution_at,
            spec=profile.spec,
            event=expected_event,
            targets_sha256=(manifest or {}).get("targets_sha256"),
        )
    )
    prior_day = execution_at is not None and execution_at.date() != now.date()
    if prior_day and account_ok and execution_at and isinstance(event_state, dict):
        prior_weights = event_state.get("target_weights")
        account_ok = isinstance(prior_weights, dict) and _target_matches(
            positions, prior_weights, False, event_state, execution_at
        )
    execution_ok = bool(
        account_ok
        and execution_at
        and execution_at >= scheduled
        and (not prepared_at or execution_at >= prepared_at)
        and isinstance(event_state, dict)
        and (compact or _target_matches(positions, target_legs, by_symbol, event_state, execution_at))
    )
    # A late preparation can only be used after a successful manual execution.
    if prepared_at and prepared_at > scheduled and not execution_ok:
        prepared_ok = False
    account_at = display_at if display_at and display_at <= now else None
    checks: dict[str, dict[str, Any]] = {}
    for label in ("audit", "health"):
        path = live_dir / f"{label}.json"
        if not path.exists() or cutover:
            continue
        doc = _json(_bytes(path)) or {}
        checked = utc_timestamp(doc.get("checked_at"))
        if checked and checked <= now:
            account_at = max(checked, account_at) if account_at else checked
        if checked and execution_at and checked < execution_at:
            continue
        if doc.get("spec") != profile.spec or not checked or checked > now:
            account_ok = False
            continue
        # A monitor can race a retry or the next preparation. New audit
        # snapshots bind all three fields, while legacy ones lack the hashes.
        if committed and checked < committed:
            account_ok = False
            continue
        if execution_ok and (
            ("signal_date" in doc and doc["signal_date"] != expected_event)
            or (("manifest_sha256" in doc or "targets_sha256" in doc) and (
                doc.get("signal_date") != expected_event
                or doc.get("manifest_sha256") != hashlib.sha256(manifest_bytes).hexdigest()
                or doc.get("targets_sha256") != hashlib.sha256(targets).hexdigest()
            ))
        ):
            account_ok = False
            continue
        checks[label] = doc
        checked_value = _number(doc.get("position_value"))
        checked_equity = _number(doc.get("equity"))
        if label == "audit":
            equity = checked_equity
            if (
                legacy and account_ok and checked_value == 0 and not positions.legs
                and available is not None and equity is not None
                and doc.get("positions", []) == []
                and not {"available", "isolated_margin"}.intersection(doc)
            ):
                available = min(available, equity)
                isolated: float | None = 0.0
            else:
                available = _number(doc.get("available"))
                isolated = _number(doc.get("isolated_margin"))
            if "positions" in doc:
                rows = doc["positions"]
                if isinstance(rows, list):
                    asset_by_symbol = {leg.symbol: leg.asset for leg in positions.legs}
                    if compact and by_symbol and manifest:
                        asset_by_symbol = {manifest["target_symbols"][asset].strip().upper(): asset
                                           for asset, weight in target_book.items() if weight}
                    rows = [
                        {
                            **row,
                            "asset": asset_by_symbol.get(str(row.get("symbol") or "").strip().upper(), ""),
                        }
                        if isinstance(row, dict)
                        else row
                        for row in rows
                    ]
                audited = {**report, "positions_after": rows, "position_value": checked_value}
                positions = _positions(audited, pure_long=pure_long, leverage=profile.venue_leverage)
                if latest:
                    latest = {**latest, "report": audited}
            if compact:
                account_ok = bool(
                    account_ok and execution_ok and committed and checked > committed
                    and active.get("manifest_sha256") == doc.get("manifest_sha256") == hashlib.sha256(manifest_bytes).hexdigest()
                    and active.get("targets_sha256") == doc.get("targets_sha256") == hashlib.sha256(targets).hexdigest()
                    and isinstance(runs, list) and _confirmed_openings(report, runs[-1], positions)
                )
            account_ok = bool(
                account_ok
                and type(doc.get("hard_failures")) is int
                and doc["hard_failures"] == 0
                and positions.valid
                and ("positions" in doc or positions.notional == 0.0)
                and (not (execution_ok or prior_day) or (
                    execution_at and isinstance(event_state, dict)
                    and _target_matches(
                        positions, event_state["target_weights"] if prior_day else target_legs,
                        by_symbol and not prior_day, event_state, execution_at,
                    )
                ))
                and equity is not None
                and equity > 0
                and (positions.notional <= equity * (max_gross + 1e-9) or (
                    pure_long and committed and checked > committed
                    and passive_mark_drift_ok(
                        doc.get("positions"), event_state, gross=positions.notional, equity=equity,
                        max_gross=max_gross, reference_positions=execution_rows,
                    )
                ))
                and available is not None
                and available >= 0
                and isolated is not None
                and math.isclose(positions.locked, isolated, abs_tol=1e-6)
            )
        else:
            account_ok = bool(
                account_ok
                and "audit" in checks
                and type(doc.get("audit_exit")) is int
                and doc["audit_exit"] == 0
                and doc.get("issues") == []
                and checked_equity is not None
                and equity is not None
                and math.isclose(equity, checked_equity, abs_tol=1e-6)
            )
        if checked_value is None or not math.isclose(positions.notional, checked_value, abs_tol=1e-6):
            account_ok = False
    if compact:
        account_ok = execution_ok = account_ok and execution_ok and "audit" in checks
    return HandoffState(
        now=now,
        track=track,
        profile=profile,
        manifest=manifest,
        prepared=prepared,
        latest=latest,
        audit=checks.get("audit"),
        health=checks.get("health"),
        cutover=cutover,
        signal_day=signal_day,
        event_day=event_day,
        target_book=target_book,
        prepared_ok=prepared_ok,
        target_legs=target_legs,
        by_symbol=by_symbol,
        execution_at=execution_at,
        execution_ok=execution_ok,
        account_at=account_at,
        account_ok=account_ok,
        equity=equity if equity is not None else 0.0,
        available=max(0.0, available or 0.0),
        positions=positions,
    )
