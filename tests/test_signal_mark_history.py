"""A venue backfill must not create yesterday's eligibility or hide a revision."""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import sys
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest

from atlas20.derivatives import signals
from atlas20.derivatives.signal_history import check_history_window, mark_history_commitment
from atlas20.derivatives.target_events import append_target_rows, read_committed_targets
from atlas20.logging_utils import atomic_write_text
from scripts import audit_signal_equivalence as audit
from scripts import run_derivatives_shadow as shadow
from scripts.run_h5_regime_short_router import L106_MINDOF_CANDIDATE_ID, LS45_CANDIDATE_ID


class _LocalSignal:
    """Use the actual mark filter, shadow runner, engine, and artifacts on local bars."""

    def __init__(self, directory: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.raw = directory / "raw"
        self.out = directory / "out"
        self.targets = self.out / "oos_targets.csv"
        self.manifest = self.out / "manifest.json"
        self.schedule = {"2026-09-22": {"near": 0.37, "chiliz": 0.2}, "2026-09-23": {},
                         "2026-09-26": {"chiliz": 0.2}}
        (self.raw / "candles").mkdir(parents=True)
        self.bars()

        def market_data(*args: Any, end_date: str, **kwargs: Any) -> tuple[Any, ...]:
            dates = pd.date_range("2026-09-21", end_date)
            prices = pd.DataFrame(100.0, index=dates, columns=["near", "chiliz"])
            return None, SimpleNamespace(price=prices), pd.DataFrame(), dates

        def raw_signal(*args: Any, **kwargs: Any) -> SimpleNamespace:
            targets = {pd.Timestamp(day): pd.Series(values, dtype=float)
                       for day, values in self.schedule.items()}
            return SimpleNamespace(targets=targets, exposures=dict.fromkeys(targets, 1.0))

        monkeypatch.setattr(shadow, "_load_market", market_data)
        monkeypatch.setattr(signals, "build_l106_purelong_targets", raw_signal)
        local_audit = SimpleNamespace(passed=True, provenance={}, warnings=[], hard_failures=[])
        monkeypatch.setattr(shadow, "audit_derivatives_data", lambda *a, **kw: local_audit)
        monkeypatch.setattr(sys, "argv", ["run_derivatives_shadow.py"])

    def bars(self, chz_start: str | None = None, *, near_start: str = "2026-09-21") -> None:
        mapping: list[dict[str, str]] = []
        for asset, symbol, start in [("near", "NEARUSDT", near_start), ("chiliz", "CHZUSDT", chz_start)]:
            if start is None:
                continue
            mapping.append({"coin_id": asset, "bitget_symbol": symbol})
            hours = pd.date_range(start, "2026-09-28 01:00", freq="h", tz="UTC")
            frame = pd.DataFrame(100.0, index=hours, columns=["open", "high", "low", "close"])
            for kind in ("market", "mark"):
                frame.to_csv(self.raw / "candles" / f"{symbol}_{kind}.csv", index_label="open_time")
        pd.DataFrame(mapping).to_csv(self.raw / "symbol_map.csv", index=False)

    def command(self, *, end_date: str, output_dir: str, **kwargs: Any) -> list[str]:
        return [sys.executable, "scripts/run_derivatives_shadow.py", "--trial-id", L106_MINDOF_CANDIDATE_ID,
                "--raw-dir", str(self.raw), "--market-raw-dir", str(self.raw), "--require-market-fills",
                "--warmup-start", "2026-09-21", "--start-date", "2026-09-22", "--end-date", end_date,
                "--allow-stale", "--preserve-existing-target-events", "--output-dir", output_dir]

    def run(self, day: str = "2026-09-25") -> None:
        sys.argv = self.command(end_date=day, output_dir=str(self.out))[1:]
        shadow.main()

    def legacy_freeze(self) -> None:
        sys.argv = self.command(end_date="2026-09-25", output_dir=str(self.out))[1:]
        sys.argv.extend(["--warmup-raw-dir", str(self.raw)])
        shadow.main()
        manifest = json.loads(self.manifest.read_bytes())
        del manifest["signal_mark_history"]
        del manifest["signal_mark_history_fingerprint"]
        self.manifest.write_text(json.dumps(manifest))

    def replay(self, monkeypatch: pytest.MonkeyPatch) -> pd.DataFrame:
        # Run the same CLI in-process to keep the controlled market inputs.
        def subprocess_run(command: list[str], **kwargs: Any) -> None:
            sys.argv = command[1:]
            shadow.main()

        monkeypatch.setattr(audit, "build_command", self.command)
        monkeypatch.setattr(audit, "subprocess", SimpleNamespace(run=subprocess_run))
        manifest = json.loads(self.manifest.read_bytes())
        bundle, _ = audit._rebuild_replay(manifest["signal_end_date"], frozen_manifest=manifest)
        return bundle["targets"]


@pytest.mark.parametrize("ending", [b"\n", b"\r\n", b""])
def test_append_preserves_noncanonical_csv_and_header_order(tmp_path: Path, ending: bytes) -> None:
    path = tmp_path / "oos_targets.csv"
    header = b"asset,signal_date,execution_hint,side,target_weight,target_notional_per_1k,change_weight,change_notional_per_1k,action"
    old = b'"near",2026-09-25T00:00:00Z,2026-09-26T01:05:00Z,long,0.505377374206874300,505.3773742068743,1.350638319120704e-1,135.06383191207038,INCREASE'
    prefix = header + (ending or b"\n") + old + ending
    path.write_bytes(prefix)
    digest = hashlib.sha256(prefix).hexdigest()
    content, frame = read_committed_targets(path, {"targets_sha256": digest})
    tail = shadow._shadow_targets({pd.Timestamp("2026-09-26", tz="UTC"): pd.Series({"chiliz": 0.2})})
    merged, changed = shadow._preserve_existing_target_events(frame, pd.concat([frame, tail]))
    assert changed
    path.write_bytes(append_target_rows(content, merged.iloc[len(frame):]).encode())
    assert path.read_bytes().startswith(prefix)
    assert hashlib.sha256(path.read_bytes()[:len(prefix)]).hexdigest() == digest
    assert pd.read_csv(path)["asset"].tolist() == ["near", "chiliz"]


@pytest.fixture
def local(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _LocalSignal:
    return _LocalSignal(tmp_path, monkeypatch)


@pytest.mark.parametrize("chz_start", [None, "2026-09-25"])
def test_backfilled_symbol_or_day_cannot_rewrite_a_frozen_signal(
    local: _LocalSignal, monkeypatch: pytest.MonkeyPatch, chz_start: str | None,
) -> None:
    local.bars(chz_start)
    local.run()
    prefix = local.targets.read_bytes()
    assert b"chiliz" not in prefix
    local.bars("2026-09-21")
    frozen = pd.read_csv(local.targets)
    assert audit._compare_target_ledgers(frozen, local.replay(monkeypatch))["passed"]
    local.run()
    assert local.targets.read_bytes() == prefix
    local.run("2026-09-26")
    extended = local.targets.read_bytes()
    assert extended.startswith(prefix)
    assert json.loads(local.manifest.read_bytes())["targets_sha256"] == hashlib.sha256(extended).hexdigest()
    ledger = pd.read_csv(local.targets)
    assert ledger["asset"].tolist() == ["near", "near", "chiliz"]
    assert ledger["action"].tolist() == ["OPEN", "CLOSE", "OPEN"]
    assert ledger.iloc[-1]["change_weight"] == pytest.approx(0.25)
    trades = pd.read_csv(local.out / "oos_trades.csv")
    assert trades.loc[trades.asset == "chiliz", "timestamp"].tolist() == ["2026-09-27 01:00:00+00:00"]
    assert audit._compare_target_ledgers(ledger, local.replay(monkeypatch))["passed"]
    local.run("2026-09-27")
    assert local.targets.read_bytes() == extended


@pytest.mark.parametrize("revision", ["weight", "removed", "inserted", "quiet_day"])
def test_backfill_never_excuses_other_restatements(
    local: _LocalSignal, monkeypatch: pytest.MonkeyPatch, revision: str,
) -> None:
    local.run()
    prefix, manifest = local.targets.read_bytes(), local.manifest.read_bytes()
    local.bars("2026-09-21")
    if revision == "weight":
        local.schedule["2026-09-22"]["near"] += 0.001
    elif revision == "removed":
        del local.schedule["2026-09-22"]["near"]
    elif revision == "inserted":
        local.schedule["2026-09-21"] = {"near": 0.12}
    else:
        # The last CSV event is the 23rd. The 24th and 25th are committed too.
        local.schedule["2026-09-24"] = {"near": 0.1}
    with pytest.raises(SystemExit, match="historical|restat"):
        local.run("2026-09-26")
    assert local.targets.read_bytes() == prefix
    assert local.manifest.read_bytes() == manifest
    assert audit._compare_target_ledgers(pd.read_csv(local.targets), local.replay(monkeypatch))["passed"] is False


def test_manifest_cutoff_covers_a_quiet_tail_without_backfill(local: _LocalSignal) -> None:
    local.run()
    local.schedule["2026-09-25"] = {"near": 0.03}
    with pytest.raises(SystemExit, match="historical"):
        local.run("2026-09-26")


def test_new_candle_file_cannot_rerank_another_assets_historical_short(
    local: _LocalSignal, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # NEAR exits twice. Adding CHZ to the funding reference population changes
    # NEAR's rank from 3/5 to 4/6, just enough to trigger an LS45 exit short.
    rates = {"chiliz": 0.0, "bitcoin": 0.0001, "a": 0.0002, "near": 0.0003, "b": 0.0004, "c": 0.0005}
    local.bars("2026-09-21")
    candles = local.raw / "candles"
    chz = candles / "CHZUSDT_mark.csv"
    backfill = chz.read_bytes()
    chz.unlink()
    with (local.raw / "symbol_map.csv").open("a") as mapping:
        for asset in ("bitcoin", "a", "b", "c"):
            symbol = asset.upper() + "USDT"
            mapping.write(f"{asset},{symbol}\n")
            (candles / f"{symbol}_mark.csv").write_bytes(backfill)

    def market(*args: Any, end_date: str, **kwargs: Any) -> tuple[Any, ...]:
        dates = pd.date_range("2026-09-21", end_date, tz="UTC")
        prices = pd.DataFrame(100.0, index=dates, columns=list(rates))
        universe = pd.DataFrame({"rebalance_date": dates[0], "coin_id": list(rates)})
        return None, SimpleNamespace(price=prices), universe, dates

    def command(*, end_date: str, output_dir: str, **kwargs: Any) -> list[str]:
        return [sys.executable, "scripts/run_derivatives_shadow.py", "--trial-id", LS45_CANDIDATE_ID,
                "--raw-dir", str(local.raw), "--funding-source", "bitget-exact", "--allow-stale",
                "--warmup-start", "2026-09-21", "--start-date", "2026-09-22", "--end-date", end_date,
                "--preserve-existing-target-events", "--output-dir", output_dir]

    targets = {pd.Timestamp(f"2026-09-{day}", tz="UTC"): pd.Series(weights, dtype=float)
               for day, weights in [(22, {"near": 0.3}), (23, {}), (25, {"near": 0.3}), (26, {})]}
    built = SimpleNamespace(targets=targets, exposures=dict.fromkeys(targets, 1.0))
    funding = pd.DataFrame(rates, index=pd.date_range("2026-09-21", "2026-09-28", freq="8h", tz="UTC"))
    monkeypatch.setattr(local, "command", command)
    monkeypatch.setattr(shadow, "_load_market", market)
    monkeypatch.setattr(shadow, "_resolve_build", lambda *a: (None, None, built, None))
    monkeypatch.setattr(shadow, "_funding_for_source", lambda *a, **kw: funding)
    local.run()
    prefix = local.targets.read_bytes()
    assert b",short," not in prefix
    chz.write_bytes(backfill)
    assert audit._compare_target_ledgers(pd.read_csv(local.targets), local.replay(monkeypatch))["passed"]
    local.run("2026-09-26")
    assert local.targets.read_bytes().startswith(prefix)
    ledger = pd.read_csv(local.targets)
    assert ledger.loc[ledger.side == "short", "signal_date"].tolist() == ["2026-09-26 00:00:00+00:00"]
    assert audit._compare_target_ledgers(ledger, local.replay(monkeypatch))["passed"]
    # A revision for an original peer must still be detected.
    funding["b"] = 0.00015
    with pytest.raises(SystemExit, match="restated"):
        local.run("2026-09-27")


def test_single_missing_warmup_bar_cannot_create_a_carry_in_signal(
    local: _LocalSignal, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The first T+1 trade can be generated by a signal before the OOS start.
    # Drop only the previous day's final mark, leaving market candles intact.
    local.bars("2026-09-21")
    local.schedule["2026-09-21"] = {"chiliz": 0.08}
    mark = local.raw / "candles" / "CHZUSDT_mark.csv"
    original = mark.read_bytes()
    mark.write_bytes(b"".join(row for row in original.splitlines(keepends=True)
                              if not row.startswith(b"2026-09-21 23:00")))
    sys.argv = local.command(end_date="2026-09-25", output_dir=str(local.out))[1:]
    sys.argv.remove("--preserve-existing-target-events")
    shadow.main()
    prefix = local.targets.read_bytes()
    assert b"2026-09-21" not in prefix and b"chiliz" in prefix
    mark.write_bytes(original)
    assert audit._compare_target_ledgers(pd.read_csv(local.targets), local.replay(monkeypatch))["passed"]
    local.run("2026-09-26")
    assert local.targets.read_bytes().startswith(prefix)
    assert b"2026-09-21" not in local.targets.read_bytes()


def test_ulp_only_replay_keeps_the_file_and_real_append_keeps_its_prefix(local: _LocalSignal) -> None:
    local.run()
    before = local.targets.stat()
    content = local.targets.read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    local.schedule["2026-09-22"]["near"] = math.nextafter(0.37, math.inf)
    local.run()
    assert local.targets.read_bytes() == content
    assert local.targets.stat().st_ino == before.st_ino
    assert local.targets.stat().st_mtime_ns == before.st_mtime_ns
    assert json.loads(local.manifest.read_bytes())["targets_sha256"] == digest
    local.bars("2026-09-21")
    local.run("2026-09-26")
    after = local.targets.read_bytes()
    assert after.startswith(content) and len(after) > len(content)
    assert json.loads(local.manifest.read_bytes())["targets_sha256"] == hashlib.sha256(after).hexdigest()


@pytest.mark.parametrize("mapped_before", [False, True])
def test_legacy_replay_requires_evidence_of_historical_absence(
    local: _LocalSignal, monkeypatch: pytest.MonkeyPatch, mapped_before: bool,
) -> None:
    if mapped_before:
        local.bars("2026-09-25")
    local.legacy_freeze()
    original = local.targets.read_bytes()
    local.bars("2026-09-21")
    replay = local.replay(monkeypatch)
    result = audit._compare_target_ledgers(pd.read_csv(local.targets), replay)
    if mapped_before:
        # Inventory alone cannot establish which days existed for this asset.
        assert result["passed"] is False
        with pytest.raises(SystemExit, match="historical"):
            local.run("2026-09-26")
        assert local.targets.read_bytes() == original
    else:
        assert result["passed"]
        local.run("2026-09-26")
        assert local.targets.read_bytes().startswith(original)
        assert "signal_mark_history" in json.loads(local.manifest.read_bytes())
        assert audit._compare_target_ledgers(pd.read_csv(local.targets), local.replay(monkeypatch))["passed"]


@pytest.mark.parametrize("change", ["source_hash", "membership", "added", "removed", "duplicate"])
def test_ready_history_can_advance_but_never_shift_the_earliest_ready_date(change: str) -> None:
    days = [f"2026-09-{i}" for i in range(23, 27)]
    pins = [{"as_of": d, "source_sha256": "sha256:" + "1" * 64, "fingerprint": "sha256:" + "2" * 64,
             "source": f"ready/{d}.json", "members": [{"coin_id": "near"}]} for d in days]
    manifest = {
        "tracked_spec": "track", "signal_trial_id": "trial", "start": "2026-09-22",
        "warmup_start": "2026-09-21", "signal_end_date": days[2], "index_end_date": days[2],
        "end_date": days[2], "executable_universe": {**pins[2], "source": "latest_ready.json"},
        "executable_universe_history": {"coverage_start": days[1], "coverage_end": days[2],
                                        "snapshots": pins[1:3]},
    }
    current = [dict(row) for row in pins[1:]]

    def check() -> pd.Timestamp:
        return check_history_window(
            manifest, spec="track", trial="trial", start=pd.Timestamp("2026-09-22", tz="UTC"),
            warmup_start=pd.Timestamp("2026-09-21", tz="UTC"), end=pd.Timestamp(days[-1], tz="UTC"),
            ready_history={"coverage_start": current[0]["as_of"], "coverage_end": days[-1],
                           "snapshots": current},
        )

    assert check() == pd.Timestamp(days[2], tz="UTC")
    if change == "source_hash":
        current[0]["source_sha256"] = "sha256:" + "3" * 64
    elif change == "membership":
        current[0]["members"] = [{"coin_id": "chiliz"}]
    elif change == "added":
        current.insert(0, pins[0])
    elif change == "removed":
        current.pop(0)
    else:
        current.insert(0, pins[1])
    with pytest.raises(ValueError, match="READY"):
        check()


@pytest.mark.parametrize("damage", ["missing_symbol", "market_hash", "market_files"])
def test_legacy_migration_rejects_conflicting_symbol_inventories(
    local: _LocalSignal, damage: str,
) -> None:
    # The old map knew CHZ, but only market fills were available. Losing
    # warmup_missing_symbols must not turn that into evidence of a new map.
    local.bars("2026-09-25")
    (local.raw / "candles" / "CHZUSDT_mark.csv").unlink()
    local.legacy_freeze()
    old = local.targets.read_bytes()
    manifest = json.loads(local.manifest.read_bytes())
    assert manifest["warmup_missing_symbols"] == ["CHZUSDT"]
    assert "execution/candles/CHZUSDT_market.csv" in manifest["market_fill_files"]
    if damage == "missing_symbol":
        manifest["warmup_missing_symbols"] = []
    elif damage == "market_hash":
        manifest["market_fill_fingerprint"] = "sha256:" + "0" * 64
    else:
        del manifest["market_fill_files"]
    local.manifest.write_text(json.dumps(manifest))
    local.bars("2026-09-21")
    with pytest.raises(SystemExit, match="historical.*market"):
        local.run("2026-09-26")
    assert local.targets.read_bytes() == old


def test_cash_placeholder_bytes_survive_transition_to_invested(
    local: _LocalSignal, monkeypatch: pytest.MonkeyPatch,
) -> None:
    local.schedule["2026-09-22"].pop("near")
    local.run()
    prefix = local.targets.read_bytes()
    assert b"flat" in prefix
    local.bars("2026-09-21")
    local.run("2026-09-26")
    assert local.targets.read_bytes().startswith(prefix)
    assert pd.read_csv(local.targets)["action"].tolist() == ["HOLD", "OPEN"]
    assert audit._compare_target_ledgers(pd.read_csv(local.targets), local.replay(monkeypatch))["passed"]


@pytest.mark.parametrize("damage", [
    "targets", "history", "history_digest", "missing_history", "manifest", "broken_json", "wrong_track",
    "missing_csv", "lost_mark", "rollback", "symbol_rebound", "invalid_inventory", "legacy_hash", "bool_count",
])
def test_malformed_or_unbound_inputs_stop_before_any_rewrite(local: _LocalSignal, damage: str) -> None:
    local.run()
    manifest = json.loads(local.manifest.read_bytes())
    if damage == "targets":
        local.targets.write_bytes(local.targets.read_bytes().replace(b",near,", b',"near",'))
    elif damage in {"history", "history_digest", "missing_history", "wrong_track"}:
        if damage == "history":
            manifest["signal_mark_history"]["assets"]["near"]["available_23h_utc"] = "00"
        elif damage == "history_digest":
            manifest["signal_mark_history_fingerprint"] = "sha256:" + "0" * 64
        elif damage == "wrong_track":
            manifest["tracked_spec"] = "other"
        else:
            del manifest["signal_mark_history"]
        local.manifest.write_text(json.dumps(manifest))
    elif damage in {"invalid_inventory", "legacy_hash", "bool_count"}:
        local.legacy_freeze()
        manifest = json.loads(local.manifest.read_bytes())
        if damage == "legacy_hash":
            manifest["warmup_data_fingerprint"] = "sha256:" + "0" * 64
        elif damage == "bool_count":
            manifest["warmup_mark_file_count"] = True
        else:
            manifest["warmup_mark_file_count"] += 1
        local.manifest.write_text(json.dumps(manifest))
    elif damage == "broken_json":
        local.manifest.write_text("{")
    elif damage == "manifest":
        local.manifest.unlink()
    elif damage == "missing_csv":
        local.targets.unlink()
    elif damage == "lost_mark":
        local.bars(near_start="2026-09-22")  # lose a committed, untraded day
    elif damage == "symbol_rebound":
        mapping = local.raw / "symbol_map.csv"
        mapping.write_text(mapping.read_text().replace("NEARUSDT", "ALIASUSDT"))
        for kind in ["market", "mark"]:
            path = local.raw / "candles" / f"NEARUSDT_{kind}.csv"
            path.rename(path.with_name(f"ALIASUSDT_{kind}.csv"))
    before = {p: p.read_bytes() for p in local.out.iterdir() if p.is_file()}
    with pytest.raises(SystemExit):
        local.run("2026-09-24" if damage == "rollback" else "2026-09-26")
    assert before == {p: p.read_bytes() for p in local.out.iterdir() if p.is_file()}


def test_audit_rejects_frozen_byte_changes_even_when_values_match(local: _LocalSignal) -> None:
    local.run()
    local.targets.write_bytes(local.targets.read_bytes().replace(b",near,", b',"near",'))
    with pytest.raises(SystemExit, match="targets_sha256"):
        audit.main(["--track", "ls45-g125", "--targets-file", str(local.targets),
                    "--manifest-file", str(local.manifest), "--replay-targets-file", str(local.targets),
                    "--json-out", str(local.out / "audit.json")])


@pytest.mark.parametrize(("field", "bad_value"), [
    ("funding_peer_from", "2026-09-20"), ("funding_peer_from", "2026-09-27"),
    ("funding_peer_from", "2026-09-22"), ("funding_peer_from", None),
    ("available_23h_utc", "ff"), ("available_23h_utc", "ffff"), ("available_23h_utc", "x0"),
])
def test_even_a_correctly_hashed_invalid_history_stops_both_paths(
    local: _LocalSignal, monkeypatch: pytest.MonkeyPatch, field: str, bad_value: object,
) -> None:
    local.run()
    prefix = local.targets.read_bytes()
    manifest = json.loads(local.manifest.read_bytes())
    assets = manifest["signal_mark_history"]["assets"]
    assets["near"][field] = bad_value
    manifest.update(mark_history_commitment(
        assets, warmup_start=pd.Timestamp("2026-09-21", tz="UTC"), end=pd.Timestamp("2026-09-25", tz="UTC"),
        targets_sha256=manifest["targets_sha256"], cash_placeholder_date=None,
    ))
    local.manifest.write_text(json.dumps(manifest))
    with pytest.raises(SystemExit, match="cannot verify historical signal inputs"):
        local.replay(monkeypatch)
    with pytest.raises(SystemExit, match="cannot verify historical signal inputs"):
        local.run("2026-09-26")
    assert local.targets.read_bytes() == prefix


def test_replaced_csv_cannot_be_adopted_by_the_publication_manifest(
    local: _LocalSignal, monkeypatch: pytest.MonkeyPatch,
) -> None:
    local.run()
    original_manifest = local.manifest.read_bytes()
    local.bars("2026-09-21")

    def replace_after_write(path: Path, text: str, *, encoding: str = "utf-8") -> None:
        atomic_write_text(path, text, encoding=encoding)
        if path == local.targets:
            path.write_bytes(path.read_bytes().replace(b",near,", b",other,"))

    monkeypatch.setattr(shadow, "atomic_write_text", replace_after_write)
    with pytest.raises(SystemExit, match="changed during publication"):
        local.run("2026-09-26")
    assert local.manifest.read_bytes() == original_manifest
    with pytest.raises(ValueError, match="targets_sha256 mismatch"):
        read_committed_targets(local.targets, json.loads(original_manifest))
