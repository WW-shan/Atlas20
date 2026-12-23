"""Fail-closed reliability audit for the derivatives live data chain.

The audit deliberately separates hard failures from warnings.  A hard failure
means the live executor must not plan or place an order: the panel is missing
its last completed day, a mark file is duplicated/future/invalid, a contract is
not online/perpetual at the profile's required leverage, or a required short
lacks fresh funding.
Historical or provider-window warnings remain visible without being silently
converted into zero-filled data.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile
import time as time_module
from typing import Any, Iterable

import numpy as np
import pandas as pd

from atlas20.derivatives.mapping import PRICE_RATIO_BOUNDS, check_mark_to_cmc, is_rwa_contract
from atlas20.derivatives.funding_cadence import (
    analyze_funding_cadence,
    load_snapshot_funding_intervals,
)

UTC = timezone.utc
DEFAULT_EXECUTION_UTC = time(1, 5)
DEFAULT_FUNDING_STALE_HOURS = 12.0
_RECENT_WRITE_GUARD_NS = 2_000_000_000


def _normalise_text(value: object) -> str:
    if value is None:
        return ""
    try:
        if bool(pd.isna(value)):
            return ""
    except (TypeError, ValueError):
        pass
    text = str(value).strip()
    return "" if text.lower() in {"nan", "none", "<na>"} else text


@dataclass
class DataAuditReport:
    """One auditable data snapshot and its typed pass/fail evidence."""

    passed: bool
    checks: list[dict[str, Any]] = field(default_factory=list)
    hard_failures: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    provenance: dict[str, Any] = field(default_factory=dict)
    summary: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "checks": self.checks,
            "hard_failures": self.hard_failures,
            "warnings": self.warnings,
            "provenance": self.provenance,
            "summary": self.summary,
        }


def _as_utc(value: object) -> datetime:
    stamp = pd.Timestamp(value)
    if stamp.tzinfo is None:
        stamp = stamp.tz_localize("UTC")
    else:
        stamp = stamp.tz_convert("UTC")
    py_dt: datetime = stamp.to_pydatetime()
    return py_dt


def _opt_float(value: object) -> float:
    if value is None:
        return float("nan")
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return float("nan")


def required_last_mark_time(
    now: datetime | pd.Timestamp,
    *,
    execution_utc: time = DEFAULT_EXECUTION_UTC,
) -> pd.Timestamp:
    """Return the newest mark bar the live chain must have before trading."""

    moment = pd.Timestamp(_as_utc(now))
    last_completed = moment.date() - timedelta(days=1)
    # The signal is a completed-daily-bar strategy.  The 01:05 clock is the
    # execution time, not the signal-data boundary: a 00:00 hourly mark bar is
    # neither a return observation nor a fill input for the daily decision.
    # Requiring it would force the entire data/signal build into the execution
    # window.  Demand only the completed daily close (23:00 open of D-1, whose
    # covering close is D-1 23:59), while market candles separately prove the
    # 01:00 open fill anchor.
    del execution_utc
    return pd.Timestamp(last_completed, tz=UTC) + pd.Timedelta(hours=23)


def _file_sha256(path: Path, *, cache: GateSafeAuditCache | None = None) -> str | None:
    if cache is not None:
        return cache.maybe_sha256(path)
    if not path.is_file():
        return None
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _max_recent_gap_hours(index: pd.DatetimeIndex) -> float:
    """Include a gap spanning the start of the final 24 hours of coverage."""

    start = index.searchsorted(index[-1] - pd.Timedelta(days=1))
    recent = index[max(0, int(start) - 1):]
    if len(recent) < 2:
        return 1.0
    return float(np.diff(recent.as_unit("ns").asi8).max() / 3_600_000_000_000.0)


class GateSafeAuditCache:
    """Stat-verified file summary and SHA-256 cache for ``audit_derivatives_data``.

    Caches ONLY immutable per-file structural summaries and SHA-256 digests
    keyed by ``(resolved_path, st_size, st_mtime_ns, st_ctime_ns, st_ino)``
    (with an extra content-hash guard whenever a file's ``mtime`` is within 2
    seconds of wall-clock ``now``, preventing coarse-filesystem tick races in
    rapid unit tests).  Every ``now``/``publication_now``-dependent gate and
    every contract/symbol-map/manifest/publication check runs LIVE on every
    call, preserving 100% of ``DataAuditReport.checks`` and byte-for-byte
    ``provenance["fingerprint"]`` equality.
    """

    def __init__(
        self,
        cache_path: Path | str | None = None,
        *,
        enabled: bool = True,
    ) -> None:
        self.enabled = bool(enabled)
        self.cache_path = (
            Path(cache_path) if (cache_path is not None and self.enabled) else None
        )
        self.store: dict[str, dict[str, Any]] = {}
        self.dirty = False
        if self.enabled and self.cache_path is not None and self.cache_path.is_file():
            try:
                loaded = json.loads(self.cache_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.store = loaded
            except (OSError, json.JSONDecodeError):
                self.store = {}

    def save(self) -> None:
        if not self.enabled or self.cache_path is None or not self.dirty:
            return
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                dir=self.cache_path.parent,
                prefix=f".{self.cache_path.name}.",
                suffix=".tmp",
            )
            os.close(fd)
            tmp = Path(tmp_name)
            try:
                tmp.write_text(
                    json.dumps(self.store, separators=(",", ":")),
                    encoding="utf-8",
                )
                os.replace(tmp, self.cache_path)
                self.dirty = False
            finally:
                tmp.unlink(missing_ok=True)
        except OSError:
            pass

    @staticmethod
    def _stat_sig(path: Path) -> tuple[list[int], bool]:
        st = path.stat()
        sig = [st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino]
        recent = abs(time_module.time_ns() - st.st_mtime_ns) < _RECENT_WRITE_GUARD_NS
        return sig, recent

    def sha256(self, path: Path) -> str:
        if not self.enabled:
            h = hashlib.sha256()
            with path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    h.update(chunk)
            return h.hexdigest()
        resolved = str(path.resolve())
        key = f"sha::{resolved}"
        sig, recent = self._stat_sig(path)
        entry = self.store.get(key)
        if not recent and entry is not None and entry.get("sig") == sig:
            return str(entry["val"])
        h = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                h.update(chunk)
        val = h.hexdigest()
        if entry is None or entry.get("sig") != sig or entry.get("val") != val:
            self.store[key] = {"sig": sig, "val": val}
            self.dirty = True
        return val

    def maybe_sha256(self, path: Path) -> str | None:
        if not path.is_file():
            return None
        try:
            return self.sha256(path)
        except OSError:
            return None

    def _entry_key_token(self, path: Path) -> list[Any]:
        sig, recent = self._stat_sig(path)
        if recent:
            return [*sig, self.sha256(path)]
        return sig

    def pub_identity(self, path: Path) -> str:
        if not self.enabled:
            return _funding_publication_data_identity(path)
        resolved = str(path.resolve())
        key = f"pubid::{resolved}"
        token = self._entry_key_token(path)
        entry = self.store.get(key)
        if entry is not None and entry.get("sig") == token:
            return str(entry["val"])
        val = _funding_publication_data_identity(path)
        self.store[key] = {"sig": token, "val": val}
        self.dirty = True
        return val

    def panel_summary(self, path: Path) -> dict[str, Any] | None:
        if not path.is_file():
            return None
        resolved = str(path.resolve())
        key = f"panel_v2::{resolved}"
        if self.enabled:
            try:
                token = self._entry_key_token(path)
            except OSError:
                return None
            entry = self.store.get(key)
            if entry is not None and entry.get("sig") == token:
                cached_val = entry.get("val")
                return dict(cached_val) if isinstance(cached_val, dict) else None
        else:
            token = []
        try:
            frame = pd.read_csv(path)
        except (OSError, ValueError, pd.errors.ParserError, pd.errors.EmptyDataError) as exc:
            val: dict[str, Any] = {"readable": False, "error": str(exc)}
            self.store[key] = {"sig": token, "val": val}
            self.dirty = True
            return val
        required = {"date", "coin_id", "symbol", "price", "volume_usd", "market_cap"}
        missing = sorted(required.difference(frame.columns))
        if missing:
            val = {"readable": True, "missing_cols": missing}
            self.store[key] = {"sig": token, "val": val}
            self.dirty = True
            return val

        work = frame.copy()
        try:
            work["date"] = pd.to_datetime(
                work["date"], utc=True, format="ISO8601"
            ).dt.normalize()
        except (TypeError, ValueError):
            work["date"] = pd.to_datetime(
                work["date"], utc=True, format="mixed", errors="coerce"
            ).dt.normalize()
        work["coin_id"] = [_normalise_text(v) for v in work["coin_id"]]
        work["symbol"] = [_normalise_text(v).upper() for v in work["symbol"]]
        invalid_coin_id_count = int(work["coin_id"].eq("").sum())
        invalid_symbol_count = int(work["symbol"].eq("").sum())
        for col in ("price", "volume_usd", "market_cap"):
            work[col] = pd.to_numeric(work[col], errors="coerce")
        invalid_date = work["date"].isna()
        invalid_date_count = int(invalid_date.sum())
        work = work.loc[~invalid_date]
        duplicate_count = int(work.duplicated(["date", "coin_id"], keep=False).sum())

        if work.empty:
            val = {
                "readable": True,
                "missing_cols": [],
                "empty": True,
                "invalid_coin_id_count": invalid_coin_id_count,
                "invalid_symbol_count": invalid_symbol_count,
                "invalid_date_count": invalid_date_count,
                "duplicate_count": duplicate_count,
            }
            self.store[key] = {"sig": token, "val": val}
            self.dirty = True
            return val

        prices = work["price"].to_numpy(dtype=float)
        vols = work["volume_usd"].to_numpy(dtype=float)
        caps = work["market_cap"].to_numpy(dtype=float)
        invalid_price = ~np.isfinite(prices) | (prices <= 0.0)
        invalid_vol = ~np.isfinite(vols) | (vols < 0.0)
        invalid_cap = ~np.isfinite(caps) | (caps <= 0.0)
        latest_ts = work["date"].max()
        latest_mask = work["date"].eq(latest_ts).to_numpy()
        latest_price_bad = int(invalid_price[latest_mask].sum())
        latest_vol_bad = int(invalid_vol[latest_mask].sum())
        latest_cap_bad = int(invalid_cap[latest_mask].sum())
        hist_invalid_cap = invalid_cap & ~latest_mask
        valid_cap_coins = set(work.loc[~invalid_cap, "coin_id"])
        hist_invalid_coins = set(work.loc[hist_invalid_cap, "coin_id"])
        unbacked_cap_coins = sorted(hist_invalid_coins.difference(valid_cap_coins))

        by_day_counts = {
            str(day_ts.date()): int(cnt)
            for day_ts, cnt in work.groupby("date")["coin_id"].nunique().items()
        }
        latest_df = (
            work.sort_values(["date", "coin_id"], kind="stable")
            .drop_duplicates("coin_id", keep="last")
            .set_index("coin_id")
        )
        latest_symbols = {
            str(cid): _normalise_text(sym).upper()
            for cid, sym in latest_df["symbol"].items()
        }
        val = {
            "readable": True,
            "missing_cols": [],
            "empty": False,
            "invalid_coin_id_count": invalid_coin_id_count,
            "invalid_symbol_count": invalid_symbol_count,
            "invalid_date_count": invalid_date_count,
            "duplicate_count": duplicate_count,
            "max_day_iso": str(latest_ts.date()),
            "invalid_price_count": int(invalid_price.sum()),
            "invalid_vol_count": int(invalid_vol.sum()),
            "invalid_cap_count": int(invalid_cap.sum()),
            "latest_price_bad": latest_price_bad,
            "latest_vol_bad": latest_vol_bad,
            "latest_cap_bad": latest_cap_bad,
            "unbacked_cap_coins": unbacked_cap_coins,
            "by_day_counts": by_day_counts,
            "latest_symbols": latest_symbols,
        }
        self.store[key] = {"sig": token, "val": val}
        self.dirty = True
        return val

    def candle_summary(self, path: Path) -> dict[str, Any]:
        resolved = str(path.resolve())
        key = f"candle_v3::{resolved}"
        if self.enabled:
            token = self._entry_key_token(path)
            entry = self.store.get(key)
            if entry is not None and entry.get("sig") == token:
                cached_val = entry.get("val")
                if isinstance(cached_val, dict):
                    return dict(cached_val)
        else:
            token = []
        try:
            frame = pd.read_csv(path)
        except (OSError, ValueError, pd.errors.ParserError, pd.errors.EmptyDataError) as exc:
            val: dict[str, Any] = {"readable": False, "error": str(exc)}
            self.store[key] = {"sig": token, "val": val}
            self.dirty = True
            return val
        missing = sorted(
            {
                "open_time",
                "open",
                "high",
                "low",
                "close",
                "volume",
                "quote_volume",
            }.difference(frame.columns)
        )
        if missing:
            val = {"readable": True, "missing_cols": missing}
            self.store[key] = {"sig": token, "val": val}
            self.dirty = True
            return val

        try:
            stamps = pd.to_datetime(frame["open_time"], utc=True, format="ISO8601")
        except (TypeError, ValueError):
            stamps = pd.to_datetime(
                frame["open_time"], utc=True, format="mixed", errors="coerce"
            )
        num_cols = ["open", "high", "low", "close", "volume", "quote_volume"]
        if all(pd.api.types.is_numeric_dtype(frame[col]) for col in num_cols):
            numeric = frame.loc[:, num_cols].astype(float)
        else:
            numeric = frame.loc[:, num_cols].apply(pd.to_numeric, errors="coerce")
        num_arr = numeric.to_numpy(dtype=float)
        valid = stamps.notna().to_numpy() & np.isfinite(num_arr).all(axis=1)
        invalid_row_count = int((~valid).sum())
        valid_stamps = stamps.loc[valid].reset_index(drop=True)
        monotonic = bool(valid_stamps.is_monotonic_increasing)
        non_hourly = valid_stamps[valid_stamps != valid_stamps.dt.floor("h")]
        non_hourly_count = int(len(non_hourly))
        first_non_hourly = str(non_hourly.iloc[0]) if non_hourly_count else None

        valid_num = num_arr[valid]
        idx = pd.DatetimeIndex(valid_stamps)
        if not monotonic:
            order = np.argsort(idx.as_unit("ns").asi8, kind="mergesort")
            idx = idx[order]
            valid_num = valid_num[order]
        duplicate_count = int(idx.duplicated(keep=False).sum())

        if len(idx) == 0:
            val = {
                "readable": True,
                "missing_cols": [],
                "empty": True,
                "invalid_row_count": invalid_row_count,
                "monotonic": monotonic,
                "non_hourly_count": non_hourly_count,
                "first_non_hourly": first_non_hourly,
                "duplicate_count": duplicate_count,
            }
            self.store[key] = {"sig": token, "val": val}
            self.dirty = True
            return val

        invalid_price = bool((valid_num[:, :4] <= 0.0).any())
        o_a, h_a, l_a, c_a = (
            valid_num[:, 0],
            valid_num[:, 1],
            valid_num[:, 2],
            valid_num[:, 3],
        )
        invalid_ohlc = bool(
            (h_a < np.maximum(np.maximum(o_a, c_a), l_a)).any()
            or (l_a > np.minimum(np.minimum(o_a, c_a), h_a)).any()
        )
        invalid_vol_count = int((valid_num[:, 4:] < 0.0).any(axis=1).sum())
        last_ts = pd.Timestamp(idx[-1])
        first_ts = pd.Timestamp(idx[0])
        max_gap = _max_recent_gap_hours(idx)
        tail_cutoff = last_ts - pd.Timedelta(days=14)
        tail_bars_iso = [str(pd.Timestamp(ts)) for ts in idx[idx >= tail_cutoff]]
        val = {
            "readable": True,
            "missing_cols": [],
            "empty": False,
            "invalid_row_count": invalid_row_count,
            "monotonic": monotonic,
            "non_hourly_count": non_hourly_count,
            "first_non_hourly": first_non_hourly,
            "duplicate_count": duplicate_count,
            "invalid_price": invalid_price,
            "invalid_ohlc": invalid_ohlc,
            "invalid_vol_count": invalid_vol_count,
            "first_iso": str(first_ts),
            "last_iso": str(last_ts),
            "max_recent_gap_hours": max_gap,
            "tail_cutoff_iso": str(tail_cutoff),
            "tail_bars_iso": tail_bars_iso,
        }
        self.store[key] = {"sig": token, "val": val}
        self.dirty = True
        return val

    def funding_summary(self, path: Path) -> dict[str, Any]:
        resolved = str(path.resolve())
        key = f"fund_v3::{resolved}"
        if self.enabled:
            token = self._entry_key_token(path)
            entry = self.store.get(key)
            if entry is not None and entry.get("sig") == token:
                cached_val = entry.get("val")
                if isinstance(cached_val, dict):
                    return dict(cached_val)
        else:
            token = []
        try:
            frame = pd.read_csv(path)
        except (OSError, ValueError, pd.errors.ParserError, pd.errors.EmptyDataError) as exc:
            val: dict[str, Any] = {"readable": False, "error": str(exc)}
            self.store[key] = {"sig": token, "val": val}
            self.dirty = True
            return val
        if not {"funding_time", "funding_rate"}.issubset(frame.columns):
            val = {"readable": True, "has_req_cols": False}
            self.store[key] = {"sig": token, "val": val}
            self.dirty = True
            return val
        has_symbol_col = "symbol" in frame.columns
        observed_symbols = (
            sorted(
                {
                    _normalise_text(v).upper()
                    for v in frame["symbol"].unique()
                }
            )
            if has_symbol_col
            else []
        )
        try:
            stamps = pd.to_datetime(frame["funding_time"], utc=True, format="ISO8601")
        except (TypeError, ValueError):
            stamps = pd.to_datetime(
                frame["funding_time"], utc=True, format="mixed", errors="coerce"
            )
        rates = pd.to_numeric(frame["funding_rate"], errors="coerce")
        rates_arr = rates.to_numpy(dtype=float)
        valid = stamps.notna().to_numpy() & np.isfinite(rates_arr)
        invalid_row_count = int((~valid).sum())
        valid_stamps = stamps.loc[valid].reset_index(drop=True)
        monotonic = bool(valid_stamps.is_monotonic_increasing)
        idx = pd.DatetimeIndex(valid_stamps)
        valid_rates = rates_arr[valid]
        order = np.argsort(idx.as_unit("ns").asi8, kind="mergesort")
        idx = idx[order]
        valid_rates = valid_rates[order]
        duplicate_count = int(idx.duplicated().sum())
        row_count = int(len(idx))
        max_abs_rate = float(np.abs(valid_rates).max()) if row_count else None
        first_iso = str(pd.Timestamp(idx[0])) if row_count else None
        last_iso = str(pd.Timestamp(idx[-1])) if row_count else None
        last_rate = float(valid_rates[-1]) if row_count else None
        clean_ns = idx.as_unit("ns").asi8.tolist()
        val = {
            "readable": True,
            "has_req_cols": True,
            "has_symbol_col": has_symbol_col,
            "observed_symbols": observed_symbols,
            "invalid_row_count": invalid_row_count,
            "monotonic": monotonic,
            "duplicate_count": duplicate_count,
            "row_count": row_count,
            "max_abs_rate": max_abs_rate,
            "first_iso": first_iso,
            "last_iso": last_iso,
            "last_rate": last_rate,
            "clean_ns": clean_ns,
        }
        self.store[key] = {"sig": token, "val": val}
        self.dirty = True
        return val

    def audit(
        self,
        raw_dir: str | Path,
        panel_path: str | Path,
        symbol_map_path: str | Path | None = None,
        manifest_path: str | Path | None = None,
        **kwargs: Any,
    ) -> DataAuditReport:
        return audit_derivatives_data(
            raw_dir,
            panel_path,
            symbol_map_path,
            manifest_path,
            cache=self,
            **kwargs,
        )


_DEFAULT_AUDIT_CACHE: GateSafeAuditCache | None = None
_DEFAULT_AUDIT_CACHE_PATH: Path | None = None


def default_audit_cache_path() -> Path:
    configured = os.environ.get("ATLAS20_AUDIT_CACHE_PATH")
    if configured:
        return Path(configured)
    return Path(tempfile.gettempdir()) / f"atlas20_gate_safe_audit_cache_{os.getuid()}.json"


def default_audit_cache() -> GateSafeAuditCache:
    global _DEFAULT_AUDIT_CACHE, _DEFAULT_AUDIT_CACHE_PATH
    target_path = default_audit_cache_path()
    if _DEFAULT_AUDIT_CACHE is None or _DEFAULT_AUDIT_CACHE_PATH != target_path:
        _DEFAULT_AUDIT_CACHE = GateSafeAuditCache(target_path)
        _DEFAULT_AUDIT_CACHE_PATH = target_path
    return _DEFAULT_AUDIT_CACHE


def _tree_fingerprint(paths: Iterable[Path], *, root: Path | None = None) -> str | None:
    entries: list[tuple[str, str]] = []
    for path in sorted({Path(item) for item in paths if Path(item).is_file()}, key=str):
        name = str(path.relative_to(root)) if root is not None and path.is_relative_to(root) else str(path)
        digest = _file_sha256(path)
        if digest is not None:
            entries.append((name, digest))
    if not entries:
        return None
    payload = "\n".join(f"{name}\0{digest}" for name, digest in entries).encode()
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def _provenance_name(path: Path, raw: Path) -> str:
    """Return a path spelling that is stable across equivalent invocations.

    The finalize job passes an absolute raw directory while the executor uses
    the CLI's relative default.  Hashing the caller's spelling made the same
    bytes produce two identities and blocked live execution.  Prefer the
    raw-relative name, then a cwd-relative name, and only fall back to the
    resolved path for inputs outside both roots.
    """

    lexical = Path(os.path.abspath(Path(path).expanduser()))
    lexical_raw = Path(os.path.abspath(Path(raw).expanduser()))
    if lexical.is_relative_to(lexical_raw):
        return str(lexical.relative_to(lexical_raw))
    resolved = lexical.resolve()
    raw_resolved = Path(raw).expanduser().resolve()
    if resolved.is_relative_to(raw_resolved):
        return str(resolved.relative_to(raw_resolved))
    cwd = Path.cwd()
    if lexical.is_relative_to(cwd):
        return str(lexical.relative_to(cwd))
    if resolved.is_relative_to(cwd):
        return str(resolved.relative_to(cwd))
    # Auditors may run from a detached receipt directory with absolute paths
    # into a single data tree. Keep the panel's canonical data/processed name
    # only when that tree also contains the actual raw inputs.
    for parent in raw_resolved.parents:
        if parent.name == "data" and raw_resolved.is_relative_to(parent / "raw"):
            if resolved.is_relative_to(parent / "processed"):
                return str(resolved.relative_to(parent.parent))
            break
    return str(resolved)


def _funding_publication_data_identity(path: Path) -> str:
    """Stable identity of funding evidence, excluding observation timestamps.

    ``funding_publication.json`` is both proof and a query log.  A repeated
    audit may refresh request/observation times without changing the funding
    rows it proves.  Hashing those timestamps as market data made the
    manifest's ``data_fingerprint`` move on a read-only re-audit, blocking the
    executor immediately after a successful finalize.  Keep the funding-file
    byte hash and rate/settlement identity in provenance, but do not let the
    observation clock become data identity.
    """

    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return "unreadable"
    if not isinstance(payload, dict):
        return "not-object"
    assets = payload.get("assets")
    if not isinstance(assets, dict):
        return "missing-assets"
    stable_assets: dict[str, dict[str, object]] = {}
    for raw_asset, raw_entry in assets.items():
        if not isinstance(raw_entry, dict):
            stable_assets[str(raw_asset)] = {"invalid": True}
            continue
        stable_assets[str(raw_asset)] = {
            key: raw_entry.get(key)
            for key in (
                "symbol",
                "funding_sha256",
                "funding_last",
                "funding_rate",
                "history_last",
                "current_settlement_time",
                "current_funding_rate",
                "api_interval_hours",
                "contract_interval_hours",
                "interval_matches_contract",
                "history_rate_at_current_settlement",
                "rate_relation",
                "latest_source",
            )
        }
    encoded = json.dumps(stable_assets, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _check(
    report: DataAuditReport,
    name: str,
    passed: bool,
    detail: str,
    *,
    hard: bool = True,
) -> None:
    report.checks.append({"name": name, "passed": bool(passed), "detail": detail})
    if not passed:
        if hard:
            report.hard_failures.append(f"{name}: {detail}")
        else:
            report.warnings.append(f"{name}: {detail}")


def _read_panel(
    path: Path,
    report: DataAuditReport,
    now: datetime,
    *,
    historical: bool = False,
) -> pd.DataFrame | None:
    if not path.is_file():
        _check(report, "panel.exists", False, f"missing panel {path}")
        return None
    try:
        frame = pd.read_csv(path)
    except (OSError, ValueError, pd.errors.ParserError, pd.errors.EmptyDataError) as exc:
        _check(report, "panel.readable", False, str(exc))
        return None
    required = {"date", "coin_id", "symbol", "price", "volume_usd", "market_cap"}
    missing = sorted(required.difference(frame.columns))
    _check(report, "panel.columns", not missing, f"missing columns {missing}" if missing else "all required columns present")
    if missing:
        return None
    frame = frame.copy()
    frame["date"] = pd.to_datetime(frame["date"], utc=True, format="mixed", errors="coerce").dt.normalize()
    frame["coin_id"] = [_normalise_text(value) for value in frame["coin_id"]]
    frame["symbol"] = [_normalise_text(value).upper() for value in frame["symbol"]]
    invalid_coin_id = frame["coin_id"].eq("")
    invalid_symbol = frame["symbol"].eq("")
    _check(
        report,
        "panel.valid_coin_ids",
        not invalid_coin_id.any(),
        f"{int(invalid_coin_id.sum())} missing/non-finite coin id row(s)",
    )
    _check(
        report,
        "panel.valid_symbols",
        not invalid_symbol.any(),
        f"{int(invalid_symbol.sum())} missing/non-finite symbol row(s)",
    )
    for column in ("price", "volume_usd", "market_cap"):
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    invalid_date = frame["date"].isna()
    _check(report, "panel.valid_dates", not invalid_date.any(), f"{int(invalid_date.sum())} invalid date row(s)")
    frame = frame.loc[~invalid_date]
    duplicate = frame.duplicated(["date", "coin_id"], keep=False)
    _check(report, "panel.unique_date_asset", not duplicate.any(), f"{int(duplicate.sum())} duplicate (date, coin_id) row(s)")
    if not frame.empty:
        future = frame["date"] > pd.Timestamp(now).normalize()
        if historical:
            # A cumulative point-in-time panel is expected to gain later
            # completed days. Audit only the rows that existed at the replay
            # boundary; do not confuse archived later observations with a
            # signal-date lookahead.
            frame = frame.loc[~future].copy()
        else:
            _check(report, "panel.no_future_dates", not future.any(), f"{int(future.sum())} future row(s)")
        invalid_price = ~np.isfinite(frame["price"].to_numpy(dtype=float)) | (frame["price"] <= 0.0)
        invalid_volume = ~np.isfinite(frame["volume_usd"].to_numpy(dtype=float)) | (frame["volume_usd"] < 0.0)
        invalid_cap = ~np.isfinite(frame["market_cap"].to_numpy(dtype=float)) | (frame["market_cap"] <= 0.0)
        latest = frame["date"].max()
        latest_rows = frame.loc[frame["date"] == latest]
        latest_cap = pd.to_numeric(latest_rows["market_cap"], errors="coerce").to_numpy(dtype=float)
        latest_cap_bad = ~np.isfinite(latest_cap) | (latest_cap <= 0.0)
        historical_invalid_cap = invalid_cap & ~frame["date"].eq(latest).to_numpy()
        valid_cap_coins = set(frame.loc[~invalid_cap, "coin_id"])
        historical_invalid_coins = set(frame.loc[historical_invalid_cap, "coin_id"])
        unbacked_cap_coins = historical_invalid_coins.difference(valid_cap_coins)
        _check(report, "panel.valid_price", not invalid_price.any(), f"{int(invalid_price.sum())} non-positive/non-finite price row(s)", hard=False)
        _check(report, "panel.valid_volume", not invalid_volume.any(), f"{int(invalid_volume.sum())} negative/non-finite volume row(s)", hard=False)
        market_cap_ok = not latest_cap_bad.any() and not unbacked_cap_coins
        if latest_cap_bad.any():
            market_cap_detail = f"{int(latest_cap_bad.sum())} invalid latest market-cap row(s)"
        elif invalid_cap.any():
            market_cap_detail = (
                f"{int(invalid_cap.sum())} historical market-cap row(s) are unrankable; "
                "all latest rows and affected assets retain a real positive cap"
            )
        else:
            market_cap_detail = "all market-cap rows are positive and finite"
        _check(report, "panel.valid_market_cap", market_cap_ok, market_cap_detail, hard=False)
        latest_price = pd.to_numeric(latest_rows["price"], errors="coerce").to_numpy(dtype=float)
        latest_volume = pd.to_numeric(latest_rows["volume_usd"], errors="coerce").to_numpy(dtype=float)
        latest_price_bad = ~np.isfinite(latest_price) | (latest_price <= 0.0)
        latest_volume_bad = ~np.isfinite(latest_volume) | (latest_volume < 0.0)
        _check(report, "panel.latest_price", not latest_price_bad.any(), f"{int(latest_price_bad.sum())} non-positive/non-finite latest price row(s)")
        _check(report, "panel.latest_volume", not latest_volume_bad.any(), f"{int(latest_volume_bad.sum())} negative/non-finite latest volume row(s)")
        _check(report, "panel.latest_market_cap", not latest_cap_bad.any(), f"{int(latest_cap_bad.sum())} non-positive/non-finite latest market-cap row(s)")
    return frame


def _read_symbol_map(path: Path, report: DataAuditReport) -> pd.DataFrame | None:
    if not path.is_file():
        _check(report, "symbol_map.exists", False, f"missing symbol map {path}")
        return None
    try:
        frame = pd.read_csv(path)
    except (OSError, ValueError, pd.errors.ParserError, pd.errors.EmptyDataError) as exc:
        _check(report, "symbol_map.readable", False, str(exc))
        return None
    required = {
        "coin_id",
        "panel_symbol",
        "bitget_symbol",
        "base_coin",
        "contract_status",
        "reason",
        "fund_interval",
        "min_trade_usdt",
        "size_multiplier",
    }
    missing = sorted(required.difference(frame.columns))
    _check(report, "symbol_map.columns", not missing, f"missing columns {missing}" if missing else "all required columns present")
    if missing:
        return None
    frame = frame.copy()
    for column in (
        "coin_id",
        "panel_symbol",
        "bitget_symbol",
        "base_coin",
        "contract_status",
        "reason",
    ):
        frame[column] = (
            frame[column]
            .fillna("")
            .astype(str)
            .str.strip()
            .replace({"nan": "", "NaN": "", "NAN": "", "None": ""})
        )
    duplicate_coin = frame["coin_id"].duplicated(keep=False)
    _check(report, "symbol_map.unique_coin", not duplicate_coin.any(), f"{int(duplicate_coin.sum())} duplicate coin_id row(s)")
    normal = frame.loc[frame["contract_status"].astype(str).str.lower().eq("normal")].copy()
    missing_symbol = normal["bitget_symbol"].eq("")
    _check(report, "symbol_map.normal_symbol", not missing_symbol.any(), f"{int(missing_symbol.sum())} normal row(s) without Bitget symbol")
    missing_panel_symbol = normal["panel_symbol"].eq("")
    _check(
        report,
        "symbol_map.normal_panel_symbol",
        not missing_panel_symbol.any(),
        f"{int(missing_panel_symbol.sum())} normal row(s) without the source panel symbol",
    )
    missing_base = normal["base_coin"].eq("")
    _check(
        report,
        "symbol_map.normal_base_coin",
        not missing_base.any(),
        f"{int(missing_base.sum())} normal row(s) without a base coin",
    )
    unusable_with_symbol = frame.loc[
        ~frame["contract_status"].str.lower().eq("normal")
        & frame["bitget_symbol"].ne("")
    ]
    _check(
        report,
        "symbol_map.unusable_has_no_symbol",
        unusable_with_symbol.empty,
        (
            f"{len(unusable_with_symbol)} non-normal row(s) still carry a tradeable symbol"
            if not unusable_with_symbol.empty
            else "non-normal rows carry no venue symbol"
        ),
    )
    symbol_dupes = normal.loc[normal["bitget_symbol"].ne("") & normal["bitget_symbol"].duplicated(keep=False)]
    if not symbol_dupes.empty:
        alias_only = symbol_dupes.groupby("bitget_symbol", dropna=False).apply(
            lambda group: len(group) == 2
            and set(group["reason"].astype(str).str.lower()) >= {"direct"}
            and group["reason"].astype(str).str.lower().str.contains("alias").any()
        )
        ambiguous = [str(symbol) for symbol, allowed in alias_only.items() if not bool(allowed)]
        _check(report, "symbol_map.unambiguous_symbol", not ambiguous, f"ambiguous Bitget symbol(s): {ambiguous}" if ambiguous else "explicit alias/direct pairs only")
    for column in ("fund_interval", "min_trade_usdt", "size_multiplier"):
        numeric = pd.to_numeric(normal[column], errors="coerce")
        invalid = numeric.isna() | ~np.isfinite(numeric.to_numpy(dtype=float)) | (numeric <= 0.0)
        _check(report, f"symbol_map.valid_{column}", not invalid.any(), f"{int(invalid.sum())} invalid normal row(s)")
    return frame


def _check_panel_symbol_alignment(
    panel: pd.DataFrame,
    symbol_map: pd.DataFrame,
    report: DataAuditReport,
) -> None:
    """Prove the cached map was built from the current per-asset symbols."""

    latest = (
        panel.sort_values(["date", "coin_id"], kind="stable")
        .drop_duplicates("coin_id", keep="last")
        .set_index("coin_id")
    )
    latest_symbols = {
        str(coin_id): _normalise_text(value).upper()
        for coin_id, value in latest["symbol"].items()
    }
    mapped = symbol_map.drop_duplicates("coin_id", keep="last").set_index("coin_id", drop=False)
    missing = sorted(set(latest_symbols).difference(mapped.index.astype(str)))
    _check(
        report,
        "symbol_map.latest_panel_coverage",
        not missing,
        f"latest panel asset(s) absent from symbol map: {missing}" if missing else "all latest panel assets mapped",
    )

    drift: list[str] = []
    for coin_id, panel_symbol in latest_symbols.items():
        if coin_id not in mapped.index:
            continue
        row = mapped.loc[coin_id]
        mapped_symbol = str(row.get("panel_symbol") or "").strip().upper()
        if panel_symbol != mapped_symbol:
            drift.append(f"{coin_id}:{mapped_symbol or '<missing>'}->{panel_symbol or '<missing>'}")
    _check(
        report,
        "symbol_map.latest_panel_symbols",
        not drift,
        "panel symbol drift: " + ", ".join(sorted(drift)) if drift else "panel symbols current",
    )


def _read_contracts(path: Path, report: DataAuditReport) -> dict[str, dict[str, Any]]:
    if not path.is_file():
        _check(report, "contracts.exists", False, f"missing contracts file {path}")
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        _check(report, "contracts.readable", False, str(exc))
        return {}
    if not isinstance(payload, list):
        _check(report, "contracts.list", False, "contracts.json must contain a list")
        return {}
    rows = [item for item in payload if isinstance(item, dict)]
    _check(report, "contracts.list", bool(rows), f"{len(rows)} contract row(s)")
    symbols = [str(row.get("symbol") or "").upper() for row in rows if row.get("symbol")]
    duplicates = sorted(
        {symbol for symbol in symbols if symbols.count(symbol) > 1}
    )
    _check(
        report,
        "contracts.unique_symbol",
        not duplicates,
        f"duplicate contract symbol(s): {duplicates}" if duplicates else "symbols unique",
    )
    return {str(row.get("symbol") or "").upper(): row for row in rows if row.get("symbol")}


def _check_funding_publication(
    report: DataAuditReport,
    *,
    asset: str,
    symbol: str,
    funding_path: Path,
    entry: object,
    actual_last: pd.Timestamp,
    actual_rate: float,
    declared_interval: float,
    now: datetime,
    cache: GateSafeAuditCache | None = None,
) -> None:
    """Verify that this funding snapshot was observed after its last print."""

    if not isinstance(entry, dict):
        _check(
            report,
            f"funding.{asset}.publication_evidence",
            False,
            "required funding has no matching publication observation",
        )
        return

    expected_hash = _file_sha256(funding_path, cache=cache)
    observed_hash = str(entry.get("funding_sha256") or "")
    _check(
        report,
        f"funding.{asset}.publication_hash",
        bool(expected_hash) and observed_hash == expected_hash,
        "publication evidence is not bound to the current funding file bytes",
    )

    try:
        evidence_last = pd.Timestamp(entry.get("funding_last"))
    except (TypeError, ValueError):
        evidence_last = pd.NaT
    try:
        verified_at = pd.Timestamp(entry.get("verified_at"))
    except (TypeError, ValueError):
        verified_at = pd.NaT
    evidence_identity_ok = bool(
        not pd.isna(evidence_last)
        and _as_utc(evidence_last) == _as_utc(actual_last)
        and not pd.isna(verified_at)
        and funding_tail_was_observed(entry, symbol=symbol, funding_last=actual_last)
    )
    _check(
        report,
        f"funding.{asset}.publication_evidence",
        evidence_identity_ok,
        (
            "publication evidence covers the current funding tail"
            if evidence_identity_ok
            else f"no matching {symbol} observation for {actual_last}, "
            f"publication last={entry.get('funding_last')!r}"
        ),
    )

    reported_lag = _opt_float(entry.get("publication_lag_seconds"))
    actual_lag = (
        (_as_utc(verified_at) - _as_utc(actual_last)).total_seconds()
        if not pd.isna(verified_at)
        else float("nan")
    )
    time_ok = bool(
        not pd.isna(verified_at)
        and np.isfinite(actual_lag)
        and np.isfinite(reported_lag)
        and actual_lag >= 0.0
        and abs(actual_lag - reported_lag) <= 1.0
        and _as_utc(verified_at) <= _as_utc(now) + pd.Timedelta(minutes=5)
    )
    _check(
        report,
        f"funding.{asset}.publication_time",
        time_ok,
        (
            f"verified at {verified_at} after settlement {actual_last} "
            f"(lag {actual_lag:.0f}s)"
            if time_ok
            else f"verified_at={verified_at}, last={actual_last}, "
            f"reported_lag={reported_lag}, actual_lag={actual_lag}"
        ),
    )

    evidence_rate = _opt_float(entry.get("funding_rate"))
    relation = str(entry.get("rate_relation") or "").strip().lower()
    current_settlement: pd.Timestamp | Any
    try:
        current_settlement = pd.Timestamp(entry.get("current_settlement_time"))
    except (TypeError, ValueError):
        current_settlement = pd.NaT
    current_rate = _opt_float(entry.get("current_funding_rate"))
    current_rate_ok = True
    if (
        not pd.isna(current_settlement)
        and _as_utc(current_settlement) == _as_utc(actual_last)
        and np.isfinite(current_rate)
    ):
        current_rate_ok = bool(
            math.isclose(current_rate, actual_rate, rel_tol=1e-12, abs_tol=1e-12)
        )
    rate_ok = bool(
        np.isfinite(evidence_rate)
        and math.isclose(evidence_rate, actual_rate, rel_tol=1e-12, abs_tol=1e-12)
        and relation != "conflict"
        and current_rate_ok
    )
    _check(
        report,
        f"funding.{asset}.publication_rate",
        rate_ok,
        (
            f"rate {actual_rate:.12g} matches history/current evidence ({relation})"
            if rate_ok
            else f"history rate={actual_rate:.12g}, evidence rate={evidence_rate:.12g}, "
            f"current rate={current_rate:.12g}, relation={relation or '<missing>'}"
        ),
    )

    api_interval = _opt_float(entry.get("api_interval_hours"))
    interval_ok = bool(
        np.isfinite(declared_interval)
        and np.isfinite(api_interval)
        and math.isclose(api_interval, declared_interval, abs_tol=1e-9)
        and entry.get("interval_matches_contract") is True
    )
    _check(
        report,
        f"funding.{asset}.publication_interval",
        interval_ok,
        (
            f"venue current-fund-rate interval {api_interval:g}h matches contract {declared_interval:g}h"
            if interval_ok
            else f"venue interval={api_interval}, contract interval={declared_interval}, "
            f"flag={entry.get('interval_matches_contract')!r}"
        ),
    )


def funding_tail_was_observed(
    entry: dict[str, Any], *, symbol: str, funding_last: pd.Timestamp
) -> bool:
    """The venue response itself must have observed the cached settlement."""

    if pd.isna(funding_last) or _normalise_text(entry.get("symbol")).upper() != symbol.strip().upper():
        return False
    source = str(entry.get("latest_source") or "")
    if source in {"history", "history_reverification"}:
        settlement_key, request_key = "history_last", "history_request_time"
    elif source == "current_fund_rate":
        settlement_key, request_key = "current_settlement_time", "current_request_time"
        rate = _opt_float(entry.get("current_funding_rate"))
        if not math.isfinite(rate) or not math.isclose(
            rate, _opt_float(entry.get("funding_rate")), rel_tol=1e-12, abs_tol=1e-12
        ):
            return False
    else:
        return False
    try:
        settlement = pd.Timestamp(entry.get(settlement_key))
        observed = pd.Timestamp(entry.get(request_key))
        verified = pd.Timestamp(entry.get("verified_at"))
    except (TypeError, ValueError, OverflowError):
        return False
    return bool(
        not any(pd.isna(stamp) for stamp in (settlement, observed, verified))
        and _as_utc(settlement) == _as_utc(funding_last)
        and _as_utc(settlement) <= _as_utc(observed) <= _as_utc(verified)
    )


def _read_funding(
    raw_dir: Path,
    symbol_map: pd.DataFrame,
    report: DataAuditReport,
    *,
    required_short_assets: set[str],
    required_assets: set[str] | None,
    require_all_fresh: bool,
    stale_hours: float,
    now: datetime,
    publication_now: datetime,
    frozen_boundary: bool = False,
    cache: GateSafeAuditCache | None = None,
) -> dict[str, dict[str, Any]]:
    manifest_path = raw_dir / "funding_manifest.json"
    manifest_payload: object = None
    if manifest_path.is_file():
        try:
            manifest_payload = json.loads(manifest_path.read_text(encoding="utf-8"))
            _check(
                report,
                "funding.manifest_object",
                isinstance(manifest_payload, dict),
                "funding manifest must be a JSON object",
            )
        except (OSError, json.JSONDecodeError) as exc:
            _check(report, "funding.manifest_readable", False, str(exc))
    else:
        _check(report, "funding.manifest_exists", False, f"missing {manifest_path}")
    publication_path = raw_dir / "funding_publication.json"
    publication_assets: dict[str, Any] = {}
    if publication_path.is_file():
        try:
            publication_payload = json.loads(
                publication_path.read_text(encoding="utf-8")
            )
            if isinstance(publication_payload, dict) and isinstance(
                publication_payload.get("assets"), dict
            ):
                publication_assets = publication_payload["assets"]
        except (OSError, json.JSONDecodeError):
            publication_assets = {}
    normal = symbol_map.loc[symbol_map["contract_status"].astype(str).str.lower().eq("normal")]
    excluded_assets = set(
        report.summary.get("historical_assets_without_mark_coverage") or ()
    )
    if excluded_assets:
        normal = normal.loc[~normal["coin_id"].astype(str).isin(excluded_assets)]
    required_funding_assets = required_short_assets.union(required_assets or ())
    mapped_assets = {str(asset).strip().lower() for asset in normal["coin_id"]}
    missing_mappings = sorted(required_funding_assets - mapped_assets)
    if missing_mappings:
        _check(
            report, "funding.required_mappings", False,
            "missing normal Bitget mapping for required funding asset(s): "
            + ", ".join(missing_mappings),
        )
    if require_all_fresh:
        required_funding_assets.update(mapped_assets)
    summary: dict[str, dict[str, Any]] = {}
    snapshot_funding_intervals = load_snapshot_funding_intervals(raw_dir)
    for row in normal.to_dict("records"):
        asset = str(row["coin_id"])
        expected_symbol = str(row.get("bitget_symbol") or "").strip().upper()
        path = raw_dir / "funding" / f"{asset}.csv"
        refresh = manifest_payload.get(asset) if isinstance(manifest_payload, dict) else None
        if isinstance(refresh, dict) and refresh.get("refresh_error"):
            _check(report, f"funding.{asset}.refresh", False, str(refresh["refresh_error"]),
                   hard=asset.lower() in required_funding_assets)
            continue
        if not path.is_file():
            _check(report, f"funding.{asset}.exists", False, f"missing {path}")
            continue
        fs = cache.funding_summary(path) if cache is not None else None
        if fs is None:
            fs = GateSafeAuditCache(None).funding_summary(path)
        if not fs.get("readable", False):
            _check(report, f"funding.{asset}.readable", False, str(fs.get("error") or "unreadable"))
            continue
        if not fs.get("has_req_cols", False):
            _check(report, f"funding.{asset}.columns", False, "missing funding_time/funding_rate")
            continue
        if not fs.get("has_symbol_col", False):
            _check(
                report,
                f"funding.{asset}.symbol",
                False,
                "funding file has no symbol column; venue identity is unproven",
                hard=asset.lower() in required_funding_assets,
            )
        else:
            observed_symbols_list: list[str] = list(fs.get("observed_symbols") or [])
            _check(
                report,
                f"funding.{asset}.symbol",
                bool(expected_symbol)
                and set(observed_symbols_list) == {expected_symbol},
                (
                    f"symbol mismatch: file={observed_symbols_list} "
                    f"map={expected_symbol or '<missing>'}"
                ),
            )
        invalid_rows = int(fs.get("invalid_row_count") or 0)
        _check(report, f"funding.{asset}.valid_rows", invalid_rows == 0, f"{invalid_rows} invalid row(s)")
        _check(
            report,
            f"funding.{asset}.monotonic",
            bool(fs.get("monotonic", False)),
            "funding_time is not monotonic",
        )
        dup_count = int(fs.get("duplicate_count") or 0)
        _check(
            report,
            f"funding.{asset}.unique_time",
            dup_count == 0,
            f"{dup_count} duplicate timestamp(s)",
        )
        clean_ns: list[int] = list(fs.get("clean_ns") or [])
        clean_times = pd.DatetimeIndex(clean_ns, tz="UTC")
        row_count = int(fs.get("row_count") or 0)
        if row_count > 0:
            max_abs_rate = float(fs.get("max_abs_rate") or 0.0)
            _check(
                report,
                f"funding.{asset}.rate_sanity",
                np.isfinite(max_abs_rate) and max_abs_rate <= 0.10,
                f"max |funding_rate|={max_abs_rate:.6g} exceeds 10% per settlement",
            )
        last = pd.Timestamp(fs["last_iso"]) if fs.get("last_iso") else pd.NaT
        _check(
            report,
            f"funding.{asset}.no_future",
            bool(
                pd.isna(last)
                or _as_utc(last) <= _as_utc(now) + pd.Timedelta(hours=1)
                or frozen_boundary
            ),
            f"latest funding timestamp {last} is materially in the future",
        )
        if isinstance(manifest_payload, dict):
            entry = manifest_payload.get(asset)
            manifest_last = entry.get("last") if isinstance(entry, dict) else None
            try:
                manifest_last_ts = pd.Timestamp(manifest_last) if manifest_last else pd.NaT
                manifest_first_ts = pd.Timestamp(entry.get("first")) if isinstance(entry, dict) else pd.NaT
            except (TypeError, ValueError):
                manifest_last_ts = pd.NaT
                manifest_first_ts = pd.NaT
            _check(
                report,
                f"funding.{asset}.manifest_matches",
                isinstance(entry, dict)
                and _normalise_text(entry.get("symbol")).upper() == expected_symbol
                and entry.get("rows") == row_count
                and row_count > 0
                and not pd.isna(manifest_first_ts)
                and _as_utc(clean_times[0]) == _as_utc(manifest_first_ts)
                and not pd.isna(manifest_last_ts)
                and _as_utc(last) == _as_utc(manifest_last_ts),
                f"manifest must match {expected_symbol}, {row_count} row(s), "
                f"first={fs.get('first_iso')}, last={last} (manifest last={manifest_last!r})",
            )
        interval = float(pd.to_numeric(row.get("fund_interval"), errors="coerce")) if pd.notna(row.get("fund_interval")) else float("nan")
        if asset.lower() in required_funding_assets:
            actual_rate = (
                float(fs["last_rate"])
                if fs.get("last_rate") is not None
                else float("nan")
            )
            _check_funding_publication(
                report,
                asset=asset,
                symbol=expected_symbol,
                funding_path=path,
                entry=publication_assets.get(asset),
                actual_last=pd.Timestamp(last) if not pd.isna(last) else pd.NaT,
                actual_rate=actual_rate,
                declared_interval=interval,
                now=publication_now,
                cache=cache,
            )
        observed_interval: float | None = None
        interval_history_matches = False
        symbol_key = str(row.get("bitget_symbol") or "").strip().upper()
        allowed_intervals = snapshot_funding_intervals.get(symbol_key)
        if np.isfinite(interval) and interval > 0.0 and row_count >= 1:
            now_utc = pd.Timestamp(_as_utc(now))
            cutoff = now_utc - pd.Timedelta(hours=1.0)
            analysis = analyze_funding_cadence(
                clean_times,
                declared_interval_hours=interval,
                allowed_intervals_hours=allowed_intervals,
                now=now_utc,
                required_end=cutoff if asset.lower() in required_funding_assets else None,
            )
            observed_interval = analysis.observed_interval_hours
            interval_history_matches = analysis.interval_history_matches
            allowed_label = (
                f"{interval:g}h"
                if len(analysis.allowed_intervals_hours) <= 1
                else "/".join(f"{value:g}h" for value in analysis.allowed_intervals_hours)
            )
            _check(
                report,
                f"funding.{asset}.observed_gap_grid",
                not analysis.off_grid_gaps,
                (
                    f"observed gap(s) {list(analysis.off_grid_gaps[:5])} are not multiples of "
                    f"declared {allowed_label}; interval may have changed"
                    if analysis.off_grid_gaps
                    else f"all {row_count - 1} observed gaps are multiples of {allowed_label}"
                ),
            )
            if not interval_history_matches:
                problem_gaps = list(analysis.off_cadence_gaps[:5]) or list(
                    analysis.isolated_regime_gaps[:5]
                )
                history_detail = (
                    f"observed cadence {observed_interval if observed_interval is not None else 'unknown'}h "
                    f"does not match declared {interval:g}h; "
                    f"{len(analysis.off_cadence_gaps) + len(analysis.isolated_regime_gaps)} gap(s) differ"
                    + (f", e.g. {problem_gaps}" if problem_gaps else "")
                )
            elif len(analysis.segments) > 1:
                regime_desc = " -> ".join(
                    f"{seg.interval_hours:g}h({seg.gap_count})"
                    for seg in analysis.segments
                )
                history_detail = (
                    f"all {row_count - 1} gaps match snapshot-proven cadence regimes "
                    f"{regime_desc} (current {interval:g}h)"
                )
            else:
                history_detail = (
                    f"all {row_count - 1} gaps match the declared {interval:g}h cadence"
                )
            # One settlement can prove the next due time, but no interval
            # has yet been observed for a newly listed contract.
            if row_count >= 2:
                _check(
                    report,
                    f"funding.{asset}.interval_history",
                    interval_history_matches,
                    history_detail,
                )
            if analysis.recent_largest_gap_hours is not None:
                bound = (
                    analysis.recent_allowed_max_hours
                    if analysis.recent_allowed_max_hours is not None
                    else interval
                )
                _check(
                    report,
                    f"funding.{asset}.recent_gap",
                    analysis.recent_gap_ok,
                    f"funding gap {analysis.recent_largest_gap_hours:.2f}h exceeds interval {bound:.2f}h",
                )

            if asset.lower() in required_funding_assets and row_count > 0:
                first = pd.Timestamp(clean_times[0])
                if cutoff >= first:
                    missing = list(analysis.missing_settlements)
                    expected_last = (
                        missing[-1]
                        if missing
                        else pd.Timestamp(clean_times[-1])
                    )
                    _check(
                        report,
                        f"funding.{asset}.settlement_coverage",
                        not missing,
                        (
                            f"missing {len(missing)} expected settlement(s) through "
                            f"{expected_last}, e.g. {missing[:3]}"
                            if missing
                            else f"all expected settlements present through {expected_last}"
                        ),
                    )
        stale = False
        if pd.isna(last):
            stale = True
        else:
            age = (_as_utc(now) - _as_utc(last)).total_seconds() / 3600.0
            stale = age > max(
                stale_hours, interval if np.isfinite(interval) else 0.0
            )
        if asset.lower() in required_funding_assets:
            _check(
                report,
                f"funding.{asset}.fresh",
                not stale,
                (
                    "funding is stale for the live short sleeve"
                    if stale and require_all_fresh
                    else "funding is stale for a required live leg"
                    if stale
                    else "fresh"
                ),
                hard=False,
            )
        elif asset.lower() in required_short_assets:
            _check(report, f"funding.{asset}.fresh_for_short", not stale, "funding is stale for a required short" if stale else "fresh for required short", hard=False)
        elif stale:
            _check(report, f"funding.{asset}.fresh", False, "funding is stale but no short is required", hard=False)
        publication_entry = publication_assets.get(asset)
        summary[asset] = {
            "last": None if pd.isna(last) else str(last),
            "rows": row_count,
            "stale": bool(stale),
            "observed_interval_hours": observed_interval,
            "interval_matches_contract": interval_history_matches,
            "publication": (
                {
                    key: publication_entry.get(key)
                    for key in (
                        "verified_at",
                        "publication_lag_seconds",
                        "latest_source",
                        "rate_relation",
                        "api_interval_hours",
                    )
                }
                if isinstance(publication_entry, dict)
                else None
            ),
        }
    report.summary["funding_assets"] = len(summary)
    return summary


def _historical_assets_without_mark_coverage(
    raw: Path,
    symbol_map: pd.DataFrame,
    cutoff: pd.Timestamp,
) -> set[str]:
    """Scope historical audits to series that have a mark by the cutoff.

    This is an observed mark-coverage boundary, not a claim that the asset or
    its CMC history did not exist. Normal validators still reject missing,
    unreadable or malformed files and truncate-at-the-end live series. Later
    observations are not evidence that a contract was tradeable in this
    historical window.
    """

    future: set[str] = set()
    normal = symbol_map.loc[
        symbol_map["contract_status"].astype(str).str.lower().eq("normal")
    ]
    for row in normal.to_dict("records"):
        path = raw / "candles" / f"{str(row['bitget_symbol']).strip().upper()}_mark.csv"
        if not path.is_file():
            continue
        try:
            frame = pd.read_csv(path, usecols=["open_time"])
        except (OSError, ValueError, pd.errors.ParserError, pd.errors.EmptyDataError):
            continue
        if frame.empty:
            continue
        stamps = pd.to_datetime(frame["open_time"], utc=True, format="mixed", errors="coerce")
        if stamps.isna().any() or stamps.empty:
            continue
        if bool((stamps <= cutoff).any()):
            continue
        if pd.Timestamp(stamps.min()) > cutoff:
            future.add(str(row["coin_id"]))
    return future


def _audit_candle_file(
    report: DataAuditReport,
    *,
    candle_path: Path,
    check_prefix: str,
    label: str,
    moment: datetime,
    historical_panel_day: date | None,
    execution_utc: time,
    cache: GateSafeAuditCache,
) -> pd.Timestamp | None:
    """Audit one mark or market candle CSV using stat-cached static summaries + live ``moment`` gates."""

    cs = cache.candle_summary(candle_path) if historical_panel_day is None else None
    if cs is not None and not cs.get("readable", False):
        _check(report, f"{check_prefix}.readable", False, str(cs.get("error") or "unreadable"))
        return None
    if cs is not None and cs.get("missing_cols"):
        missing = list(cs["missing_cols"])
        _check(report, f"{check_prefix}.columns", False, f"missing columns {missing}")
        return None
    if cs is not None and cs.get("empty", False):
        _check(report, f"{check_prefix}.required_bar", False, f"no usable {label} bars")
        _check(report, f"{check_prefix}.columns", True, "required OHLCV columns present")
        _check(
            report,
            f"{check_prefix}.valid_rows",
            int(cs["invalid_row_count"]) == 0,
            f"{int(cs['invalid_row_count'])} invalid row(s)",
        )
        _check(
            report,
            f"{check_prefix}.monotonic",
            bool(cs["monotonic"]),
            f"{label} open_time is not monotonic",
        )
        _check(
            report,
            f"{check_prefix}.hour_grid",
            int(cs["non_hourly_count"]) == 0,
            (
                f"{int(cs['non_hourly_count'])} non-hourly {label} open_time row(s), "
                f"first {cs['first_non_hourly']}"
                if int(cs["non_hourly_count"])
                else f"all {label} timestamps are on the UTC hour"
            ),
        )
        _check(
            report,
            f"{check_prefix}.unique_time",
            int(cs["duplicate_count"]) == 0,
            f"{int(cs['duplicate_count'])} duplicate {label} timestamp(s)",
        )
        _check(report, f"{check_prefix}.no_future", True, f"0 future {label} timestamp(s)")
        _check(report, f"{check_prefix}.positive", True, "non-positive OHLC value")
        _check(report, f"{check_prefix}.ohlc", True, "invalid OHLC relationship")
        _check(report, f"{check_prefix}.volume", True, f"0 invalid {label} volume row(s)")
        return None

    if cs is not None:
        last_cached = pd.Timestamp(cs["last_iso"])
        required_last = required_last_mark_time(moment, execution_utc=execution_utc)
        tail_cutoff = pd.Timestamp(cs["tail_cutoff_iso"])
        if last_cached <= pd.Timestamp(moment) and required_last >= tail_cutoff:
            _check(report, f"{check_prefix}.columns", True, "required OHLCV columns present")
            inv_rows = int(cs["invalid_row_count"])
            _check(report, f"{check_prefix}.valid_rows", inv_rows == 0, f"{inv_rows} invalid row(s)")
            _check(
                report,
                f"{check_prefix}.monotonic",
                bool(cs["monotonic"]),
                f"{label} open_time is not monotonic",
            )
            nh_cnt = int(cs["non_hourly_count"])
            _check(
                report,
                f"{check_prefix}.hour_grid",
                nh_cnt == 0,
                (
                    f"{nh_cnt} non-hourly {label} open_time row(s), first {cs['first_non_hourly']}"
                    if nh_cnt
                    else f"all {label} timestamps are on the UTC hour"
                ),
            )
            dup_cnt = int(cs["duplicate_count"])
            _check(
                report,
                f"{check_prefix}.unique_time",
                dup_cnt == 0,
                f"{dup_cnt} duplicate {label} timestamp(s)",
            )
            _check(report, f"{check_prefix}.no_future", True, f"0 future {label} timestamp(s)")
            _check(
                report,
                f"{check_prefix}.positive",
                not bool(cs["invalid_price"]),
                "non-positive OHLC value",
            )
            _check(
                report,
                f"{check_prefix}.ohlc",
                not bool(cs["invalid_ohlc"]),
                "invalid OHLC relationship",
            )
            inv_vol = int(cs["invalid_vol_count"])
            _check(
                report,
                f"{check_prefix}.volume",
                inv_vol == 0,
                f"{inv_vol} invalid {label} volume row(s)",
            )
            _check(
                report,
                f"{check_prefix}.last_bar",
                last_cached >= required_last,
                f"last {label} {last_cached} is before required {required_last}",
            )
            required_bar_present = str(required_last) in set(cs["tail_bars_iso"])
            _check(
                report,
                f"{check_prefix}.required_bar",
                required_bar_present,
                f"required {label} bar {required_last} "
                + ("present" if required_bar_present else "is missing"),
            )
            max_gap = float(cs["max_recent_gap_hours"])
            _check(
                report,
                f"{check_prefix}.recent_gap",
                max_gap <= 1.01,
                f"max recent gap {max_gap:.2f}h",
            )
            return last_cached

    try:
        frame = pd.read_csv(candle_path)
    except (OSError, ValueError, pd.errors.ParserError, pd.errors.EmptyDataError) as exc:
        _check(report, f"{check_prefix}.readable", False, str(exc))
        return None
    missing = sorted(
        {
            "open_time",
            "open",
            "high",
            "low",
            "close",
            "volume",
            "quote_volume",
        }.difference(frame.columns)
    )
    _check(
        report,
        f"{check_prefix}.columns",
        not missing,
        f"missing columns {missing}" if missing else "required OHLCV columns present",
    )
    if missing:
        return None
    stamps = pd.to_datetime(frame["open_time"], utc=True, format="mixed", errors="coerce")
    numeric = frame.loc[:, ["open", "high", "low", "close", "volume", "quote_volume"]].apply(
        pd.to_numeric, errors="coerce"
    )
    valid = stamps.notna() & np.isfinite(numeric.to_numpy(dtype=float)).all(axis=1)
    _check(report, f"{check_prefix}.valid_rows", bool(valid.all()), f"{int((~valid).sum())} invalid row(s)")
    valid_stamps = stamps.loc[valid].reset_index(drop=True)
    _check(
        report,
        f"{check_prefix}.monotonic",
        bool(valid_stamps.is_monotonic_increasing),
        f"{label} open_time is not monotonic",
    )
    non_hourly = valid_stamps[valid_stamps != valid_stamps.dt.floor("h")]
    _check(
        report,
        f"{check_prefix}.hour_grid",
        non_hourly.empty,
        (
            f"{len(non_hourly)} non-hourly {label} open_time row(s), "
            f"first {non_hourly.iloc[0]}"
            if not non_hourly.empty
            else f"all {label} timestamps are on the UTC hour"
        ),
    )
    clean = numeric.loc[valid].copy()
    clean.index = pd.DatetimeIndex(stamps.loc[valid])
    clean = clean.sort_index()
    duplicate = clean.index.duplicated(keep=False)
    _check(
        report,
        f"{check_prefix}.unique_time",
        not duplicate.any(),
        f"{int(duplicate.sum())} duplicate {label} timestamp(s)",
    )
    future = clean.index > pd.Timestamp(moment)
    if historical_panel_day is not None:
        signal_close = pd.Timestamp(historical_panel_day, tz="UTC") + pd.Timedelta(hours=23)
        clean = clean.loc[~future & (clean.index <= signal_close)].copy()
    else:
        _check(
            report,
            f"{check_prefix}.no_future",
            not future.any(),
            f"{int(future.sum())} future {label} timestamp(s)",
        )
    invalid_price = (clean.loc[:, ["open", "high", "low", "close"]] <= 0.0).any().any()
    invalid_ohlc = bool(
        (clean["high"] < clean[["open", "close", "low"]].max(axis=1)).any()
        or (clean["low"] > clean[["open", "close", "high"]].min(axis=1)).any()
    )
    _check(report, f"{check_prefix}.positive", not invalid_price, "non-positive OHLC value")
    _check(report, f"{check_prefix}.ohlc", not invalid_ohlc, "invalid OHLC relationship")
    invalid_volume = (clean.loc[:, ["volume", "quote_volume"]] < 0.0).any(axis=1)
    _check(
        report,
        f"{check_prefix}.volume",
        not invalid_volume.any(),
        f"{int(invalid_volume.sum())} invalid {label} volume row(s)",
    )
    if clean.empty:
        _check(report, f"{check_prefix}.required_bar", False, f"no usable {label} bars")
        return None
    last = pd.Timestamp(clean.index.max())
    required_last = (
        pd.Timestamp(historical_panel_day, tz="UTC") + pd.Timedelta(hours=23)
        if historical_panel_day is not None
        else required_last_mark_time(moment, execution_utc=execution_utc)
    )
    _check(
        report,
        f"{check_prefix}.last_bar",
        last >= required_last,
        f"last {label} {last} is before required {required_last}",
    )
    required_bar_present = required_last in clean.index
    _check(
        report,
        f"{check_prefix}.required_bar",
        required_bar_present,
        f"required {label} bar {required_last} "
        + ("present" if required_bar_present else "is missing"),
    )
    max_gap = _max_recent_gap_hours(pd.DatetimeIndex(clean.index))
    _check(report, f"{check_prefix}.recent_gap", max_gap <= 1.01, f"max recent gap {max_gap:.2f}h")
    return last


def _audit_panel_with_cache(
    panel_file: Path,
    symbol_map: pd.DataFrame | None,
    report: DataAuditReport,
    *,
    moment: datetime,
    expected_panel_day: date | None,
    historical_panel_day: date | None,
    min_panel_assets: int,
    cache: GateSafeAuditCache,
) -> None:
    if expected_panel_day is not None and historical_panel_day is not None:
        raise ValueError(
            "expected_panel_day and historical_panel_day are mutually exclusive"
        )
    if historical_panel_day is None:
        if not panel_file.is_file():
            _check(report, "panel.exists", False, f"missing panel {panel_file}")
            return
        ps = cache.panel_summary(panel_file)
        if ps is not None:
            if not ps.get("readable", False):
                _check(report, "panel.readable", False, str(ps.get("error") or "unreadable"))
                return
            missing_cols = list(ps.get("missing_cols") or [])
            _check(
                report,
                "panel.columns",
                not missing_cols,
                f"missing columns {missing_cols}" if missing_cols else "all required columns present",
            )
            if missing_cols:
                return
            max_day_iso = ps.get("max_day_iso")
            has_future = (
                max_day_iso is not None
                and pd.Timestamp(str(max_day_iso)) > pd.Timestamp(moment).normalize().tz_localize(None)
            )
            if not has_future:
                inv_cid = int(ps.get("invalid_coin_id_count") or 0)
                inv_sym = int(ps.get("invalid_symbol_count") or 0)
                inv_dt = int(ps.get("invalid_date_count") or 0)
                dup_cnt = int(ps.get("duplicate_count") or 0)
                _check(report, "panel.valid_coin_ids", inv_cid == 0, f"{inv_cid} missing/non-finite coin id row(s)")
                _check(report, "panel.valid_symbols", inv_sym == 0, f"{inv_sym} missing/non-finite symbol row(s)")
                _check(report, "panel.valid_dates", inv_dt == 0, f"{inv_dt} invalid date row(s)")
                _check(report, "panel.unique_date_asset", dup_cnt == 0, f"{dup_cnt} duplicate (date, coin_id) row(s)")
                if ps.get("empty", False):
                    _check(report, "panel.last_completed_day", False, "panel has no usable dates")
                    return
                if not ps.get("empty", False):
                    _check(report, "panel.no_future_dates", True, "0 future row(s)")
                    inv_price = int(ps.get("invalid_price_count") or 0)
                    inv_vol = int(ps.get("invalid_vol_count") or 0)
                    inv_cap = int(ps.get("invalid_cap_count") or 0)
                    lat_price_bad = int(ps.get("latest_price_bad") or 0)
                    lat_vol_bad = int(ps.get("latest_vol_bad") or 0)
                    lat_cap_bad = int(ps.get("latest_cap_bad") or 0)
                    unbacked = list(ps.get("unbacked_cap_coins") or [])
                    _check(report, "panel.valid_price", inv_price == 0, f"{inv_price} non-positive/non-finite price row(s)", hard=False)
                    _check(report, "panel.valid_volume", inv_vol == 0, f"{inv_vol} negative/non-finite volume row(s)", hard=False)
                    market_cap_ok = lat_cap_bad == 0 and not unbacked
                    if lat_cap_bad > 0:
                        market_cap_detail = f"{lat_cap_bad} invalid latest market-cap row(s)"
                    elif inv_cap > 0:
                        market_cap_detail = (
                            f"{inv_cap} historical market-cap row(s) are unrankable; "
                            "all latest rows and affected assets retain a real positive cap"
                        )
                    else:
                        market_cap_detail = "all market-cap rows are positive and finite"
                    _check(report, "panel.valid_market_cap", market_cap_ok, market_cap_detail, hard=False)
                    _check(report, "panel.latest_price", lat_price_bad == 0, f"{lat_price_bad} non-positive/non-finite latest price row(s)")
                    _check(report, "panel.latest_volume", lat_vol_bad == 0, f"{lat_vol_bad} negative/non-finite latest volume row(s)")
                    _check(report, "panel.latest_market_cap", lat_cap_bad == 0, f"{lat_cap_bad} non-positive/non-finite latest market-cap row(s)")

                if symbol_map is not None:
                    latest_symbols: dict[str, str] = dict(ps.get("latest_symbols") or {})
                    mapped = symbol_map.drop_duplicates("coin_id", keep="last").set_index("coin_id", drop=False)
                    missing_mapped = sorted(set(latest_symbols).difference(mapped.index.astype(str)))
                    _check(
                        report,
                        "symbol_map.latest_panel_coverage",
                        not missing_mapped,
                        f"latest panel asset(s) absent from symbol map: {missing_mapped}"
                        if missing_mapped
                        else "all latest panel assets mapped",
                    )
                    drift: list[str] = []
                    for coin_id, panel_symbol in latest_symbols.items():
                        if coin_id not in mapped.index:
                            continue
                        row = mapped.loc[coin_id]
                        mapped_symbol = str(row.get("panel_symbol") or "").strip().upper()
                        if panel_symbol != mapped_symbol:
                            drift.append(f"{coin_id}:{mapped_symbol or '<missing>'}->{panel_symbol or '<missing>'}")
                    _check(
                        report,
                        "symbol_map.latest_panel_symbols",
                        not drift,
                        "panel symbol drift: " + ", ".join(sorted(drift)) if drift else "panel symbols current",
                    )

                if not ps.get("empty", False) and max_day_iso is not None:
                    latest = date.fromisoformat(str(max_day_iso))
                    audited_day = (
                        expected_panel_day
                        if expected_panel_day is not None
                        else moment.date() - timedelta(days=1)
                    )
                    _check(
                        report,
                        "panel.last_completed_day",
                        latest == audited_day,
                        f"panel does not reach the last completed UTC day {audited_day} (latest {latest})"
                        if latest != audited_day
                        else f"panel reaches {audited_day}",
                    )
                    by_day_counts = ps.get("by_day_counts") or {}
                    audited_assets = int(by_day_counts.get(str(audited_day), 0))
                    _check(
                        report,
                        "panel.min_assets",
                        audited_assets >= int(min_panel_assets),
                        f"{audited_assets} asset(s) on {audited_day}, require {min_panel_assets}",
                    )
                    report.summary["panel_latest"] = str(latest)
                    report.summary["panel_latest_assets"] = int(by_day_counts.get(str(latest), 0))
                    report.summary["panel_audited_day"] = str(audited_day)
                    report.summary["panel_audited_day_assets"] = audited_assets
                return

    panel = _read_panel(
        panel_file, report, moment, historical=historical_panel_day is not None
    )
    if panel is not None and panel.empty:
        if historical_panel_day is not None:
            _check(report, "panel.historical_day_present", False,
                   f"panel does not contain historical day {historical_panel_day}")
        else:
            _check(report, "panel.last_completed_day", False, "panel has no usable dates")
        return
    if panel is not None and symbol_map is not None:
        _check_panel_symbol_alignment(panel, symbol_map, report)
    if panel is not None and not panel.empty:
        latest = panel["date"].max().date()
        if historical_panel_day is not None:
            audited_day = historical_panel_day
            present = bool((panel["date"] == pd.Timestamp(audited_day, tz="UTC")).any())
            _check(
                report,
                "panel.historical_day_present",
                present,
                f"panel does not contain historical day {audited_day}",
            )
        else:
            audited_day = (
                expected_panel_day
                if expected_panel_day is not None
                else moment.date() - timedelta(days=1)
            )
            _check(
                report,
                "panel.last_completed_day",
                latest == audited_day,
                f"panel does not reach the last completed UTC day {audited_day} (latest {latest})"
                if latest != audited_day
                else f"panel reaches {audited_day}",
            )
        audited = panel.loc[panel["date"] == pd.Timestamp(audited_day, tz="UTC")]
        audited_assets = int(audited["coin_id"].nunique())
        _check(
            report,
            "panel.min_assets",
            audited_assets >= int(min_panel_assets),
            f"{audited_assets} asset(s) on {audited_day}, require {min_panel_assets}",
        )
        report.summary["panel_latest"] = str(latest)
        report.summary["panel_latest_assets"] = int(
            panel.loc[panel["date"] == pd.Timestamp(latest, tz="UTC"), "coin_id"].nunique()
        )
        report.summary["panel_audited_day"] = str(audited_day)
        report.summary["panel_audited_day_assets"] = audited_assets


def _audit_input_state(
    raw: Path, panel: Path, mapping: Path, manifest: Path | None,
) -> dict[Path, tuple[int, int, int, int]]:
    """Detect replacements between parsing inputs and committing their hashes."""

    paths = [
        panel, mapping, raw / "contracts.json", raw / "coverage.json",
        raw / "funding_manifest.json", raw / "funding_publication.json",
        *(raw / "funding").glob("*.csv"),
        *(raw / "candles").glob("*_mark.csv"),
        *(raw / "candles").glob("*_market.csv"),
        *(raw / "contract_snapshots").glob("contracts_*.json"),
    ]
    if manifest is not None:
        paths.append(manifest)
        paths.extend(manifest.parent / name for name in _EXECUTION_LEDGERS)
    state: dict[Path, tuple[int, int, int, int]] = {}
    for path in paths:
        try:
            stat = path.stat()
        except FileNotFoundError:
            continue
        state[path] = (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    return state


_EXECUTION_LEDGERS = ("oos_targets.csv", "oos_trades.csv", "trades.csv")


def _execution_assets(manifest: Path | None, payload: dict[str, Any] | None,
                      report: DataAuditReport) -> tuple[dict[str, str], set[str]]:
    ready: dict[str, str] = {}
    traded: set[str] = set()
    if manifest is None or payload is None:
        return ready, traded
    universe = payload.get("executable_universe")
    if isinstance(universe, dict):
        members = universe.get("members") or []
        if not isinstance(members, list):
            _check(report, "contracts.ready_members", False, "invalid executable membership")
            members = []
        for member in members:
            asset = str(member.get("coin_id") or "").strip().lower() if isinstance(member, dict) else ""
            if not asset or asset in ready:
                _check(report, "contracts.ready_members", False, "missing or duplicate executable asset")
                continue
            ready[asset] = str(member.get("bitget_symbol") or "").strip().upper()
    for name in _EXECUTION_LEDGERS:
        path = manifest.parent / name
        if path.is_file() and path.stat().st_size > 1:
            try:
                rows = pd.read_csv(path, usecols=["asset"])
            except (ValueError, OSError) as exc:
                _check(report, f"contracts.{name}.readable", False, str(exc))
                continue
            traded.update(rows["asset"].dropna().astype(str).str.strip().str.lower())
    return ready, traded


def audit_derivatives_data(
    raw_dir: str | Path,
    panel_path: str | Path,
    symbol_map_path: str | Path | None = None,
    manifest_path: str | Path | None = None,
    *,
    now: datetime | None = None,
    required_through: datetime | None = None,
    expected_panel_day: date | None = None,
    historical_panel_day: date | None = None,
    min_panel_assets: int = 20,
    required_short_assets: Iterable[str] | None = None,
    required_leverage_assets: Iterable[str] | None = None,
    required_leverage: float = 2.0,
    required_funding_assets: Iterable[str] | None = None,
    require_all_funding_fresh: bool = False,
    require_market_candles: bool | None = None,
    execution_utc: time = DEFAULT_EXECUTION_UTC,
    funding_stale_hours: float = DEFAULT_FUNDING_STALE_HOURS,
    publication_now: datetime | None = None,
    cache: GateSafeAuditCache | bool | None = None,
    cache_path: str | Path | None = None,
    price_ratio_bounds: tuple[float, float] = PRICE_RATIO_BOUNDS,
) -> DataAuditReport:
    """Audit one live derivatives data snapshot without changing any data file."""

    raw = Path(raw_dir)
    panel_file = Path(panel_path)
    symbol_file = Path(symbol_map_path) if symbol_map_path is not None else raw / "symbol_map.csv"
    if isinstance(cache, GateSafeAuditCache):
        active_cache = cache
    elif cache is False:
        active_cache = GateSafeAuditCache(None, enabled=False)
    elif cache_path is not None:
        active_cache = GateSafeAuditCache(cache_path)
    else:
        active_cache = default_audit_cache()
    moment = _as_utc(now or datetime.now(UTC))
    required_moment = _as_utc(required_through) if required_through is not None else moment
    publication_moment = _as_utc(publication_now or datetime.now(UTC))
    if not np.isfinite(float(required_leverage)) or float(required_leverage) <= 0.0:
        raise ValueError("required_leverage must be positive and finite")
    required_short_set = {
        str(asset).strip().lower() for asset in (required_short_assets or ())
    }
    required_funding_set = (
        None
        if required_funding_assets is None
        else {
            str(asset).strip().lower()
            for asset in required_funding_assets
            if str(asset).strip()
        }
    )
    required_leverage_set = {
        str(asset).strip().lower()
        for asset in (
            required_short_set
            if required_leverage_assets is None
            else required_leverage_assets
        )
    }
    report = DataAuditReport(passed=False)
    manifest = Path(manifest_path) if manifest_path is not None else None
    before = _audit_input_state(raw, panel_file, symbol_file, manifest)
    manifest_obj: dict[str, Any] | None = None
    if manifest is not None and manifest.is_file():
        try:
            parsed_manifest = json.loads(manifest.read_text(encoding="utf-8"))
            if not isinstance(parsed_manifest, dict):
                raise ValueError("manifest must be a JSON object")
            manifest_obj = parsed_manifest
        except (OSError, ValueError) as exc:
            _check(report, "manifest.readable", False, str(exc))
    market_required = (
        bool(require_market_candles)
        if require_market_candles is not None
        else bool(
            manifest_obj is not None
            and (
                str(manifest_obj.get("fill_price_source") or "") == "bitget_market_1h_open"
                or bool(manifest_obj.get("market_fill_fingerprint"))
            )
        )
    )

    report.summary["now"] = moment.isoformat()
    report.summary["publication_now"] = publication_moment.isoformat()
    report.summary["required_leverage"] = float(required_leverage)
    report.summary["required_leverage_assets"] = sorted(required_leverage_set)
    if historical_panel_day is not None and required_through is None:
        required_moment = datetime.combine(
            historical_panel_day + timedelta(days=1),
            time(0, 0),
            tzinfo=UTC,
        )
    report.summary["required_through"] = required_moment.isoformat()
    symbol_map = _read_symbol_map(symbol_file, report)
    contracts = _read_contracts(raw / "contracts.json", report)
    _audit_panel_with_cache(
        panel_file,
        symbol_map,
        report,
        moment=moment,
        expected_panel_day=expected_panel_day,
        historical_panel_day=historical_panel_day,
        min_panel_assets=min_panel_assets,
        cache=active_cache,
    )

    ready_assets, traded_assets = _execution_assets(manifest, manifest_obj, report)
    executable = set(ready_assets) | required_short_set | required_leverage_set | (required_funding_set or set())
    price_panel = pd.DataFrame()
    if executable:
        try:
            price_panel = pd.read_csv(panel_file, usecols=["coin_id", "price", "date"])
            price_panel = price_panel.loc[price_panel["coin_id"].isin(executable)]
        except (OSError, ValueError) as exc:
            _check(report, "contracts.price_ratio", False, str(exc))
    mark_lasts: dict[str, pd.Timestamp] = {}
    market_lasts: dict[str, pd.Timestamp] = {}
    mark_paths: list[Path] = []
    market_paths: list[Path] = []
    uncovered_assets: set[str] = set()
    if symbol_map is not None and historical_panel_day is not None:
        uncovered_assets = _historical_assets_without_mark_coverage(
            raw, symbol_map, pd.Timestamp(required_moment)
        )
    report.summary["historical_assets_without_mark_coverage"] = sorted(uncovered_assets)
    if symbol_map is not None:
        normal = symbol_map.loc[symbol_map["contract_status"].astype(str).str.lower().eq("normal")]
        normal_assets = {
            str(asset).strip().lower() for asset in normal["coin_id"].astype(str)
        }
        for asset in sorted(ready_assets.keys() - normal_assets):
            _check(report, f"contracts.{asset}.ready", False, "missing normal mapping for ready asset")
        missing_required_leverage = sorted(
            required_leverage_set.difference(normal_assets)
        )
        _check(
            report,
            "contracts.required_leverage_mappings",
            not missing_required_leverage,
            (
                "missing normal Bitget mapping for required leverage asset(s): "
                + ", ".join(missing_required_leverage)
                if missing_required_leverage
                else "all required leverage assets have a normal Bitget mapping"
            ),
        )
        for row in normal.to_dict("records"):
            asset = str(row["coin_id"])
            symbol = str(row["bitget_symbol"]).strip().upper()
            contract = contracts.get(symbol)
            frozen = ready_assets.get(asset.lower())
            if frozen and frozen != symbol:
                _check(report, f"contracts.{asset}.ready", False,
                       f"ready contract {frozen} disagrees with mapped contract {symbol}")
            if is_rwa_contract(contract or {}) or is_rwa_contract(row):
                _check(report, f"contracts.{asset}.crypto", False, f"{symbol} is an RWA contract",
                       hard=asset.lower() in executable | traded_assets)
            if asset in uncovered_assets:
                continue
            _check(report, f"contracts.{asset}.exists", contract is not None, f"missing contract {symbol}")
            if contract is not None:
                status = str(contract.get("symbolStatus") or "").lower()
                kind = str(contract.get("symbolType") or "").lower()
                contract_symbol = str(contract.get("symbol") or "").strip().upper()
                contract_base = str(contract.get("baseCoin") or "").strip().upper()
                contract_quote = str(contract.get("quoteCoin") or "").strip().upper()
                mapped_base = str(row.get("base_coin") or "").strip().upper()
                _check(
                    report,
                    f"contracts.{asset}.base_coin",
                    bool(mapped_base) and contract_base == mapped_base,
                    f"base coin mismatch: contract baseCoin={contract_base or 'missing'} vs map base_coin={mapped_base or 'missing'}",
                )
                _check(
                    report,
                    f"contracts.{asset}.quote_coin",
                    contract_quote == "USDT",
                    f"quoteCoin={contract_quote or 'missing'}",
                )
                _check(
                    report,
                    f"contracts.{asset}.symbol_identity",
                    bool(contract_base and contract_quote)
                    and contract_symbol == f"{contract_base}{contract_quote}",
                    f"symbol={contract_symbol or 'missing'} vs baseCoin+quoteCoin={contract_base or '?'}+{contract_quote or '?'}",
                )
                min_lever = _opt_float(contract.get("minLever"))
                max_lever = _opt_float(contract.get("maxLever"))
                min_qty = _opt_float(contract.get("minTradeNum"))
                min_usdt = _opt_float(contract.get("minTradeUSDT"))
                step = _opt_float(contract.get("sizeMultiplier"))
                taker = _opt_float(contract.get("takerFeeRate"))
                interval = _opt_float(contract.get("fundInterval"))
                _check(report, f"contracts.{asset}.normal", status == "normal", f"status={status or 'missing'}")
                _check(report, f"contracts.{asset}.perpetual", kind == "perpetual", f"type={kind or 'missing'}")
                _check(report, f"contracts.{asset}.two_x", np.isfinite(min_lever) and np.isfinite(max_lever) and min_lever <= 2.0 <= max_lever, f"leverage range {min_lever:g}..{max_lever:g}" if np.isfinite(min_lever) and np.isfinite(max_lever) else "missing leverage")
                if str(asset).strip().lower() in required_leverage_set:
                    _check(
                        report,
                        f"contracts.{asset}.required_leverage",
                        np.isfinite(min_lever)
                        and np.isfinite(max_lever)
                        and min_lever <= float(required_leverage) <= max_lever,
                        (
                            f"leverage range {min_lever:g}..{max_lever:g}, "
                            f"require {float(required_leverage):g}"
                            if np.isfinite(min_lever) and np.isfinite(max_lever)
                            else "missing leverage"
                        ),
                    )
                _check(report, f"contracts.{asset}.steps", all(np.isfinite(v) and v > 0.0 for v in (min_qty, min_usdt, step, interval)), "min quantity/notional, size step and funding interval must be positive")
                _check(report, f"contracts.{asset}.taker_fee", np.isfinite(taker) and taker >= 0.0, f"taker fee={taker:g}" if np.isfinite(taker) else "missing taker fee")
                for map_key, contract_key, contract_value in (
                    ("fund_interval", "fundInterval", interval),
                    ("min_trade_usdt", "minTradeUSDT", min_usdt),
                    ("size_multiplier", "sizeMultiplier", step),
                ):
                    mapped_value = _opt_float(row.get(map_key))
                    _check(
                        report,
                        f"contracts.{asset}.{map_key}_matches",
                        np.isfinite(mapped_value)
                        and np.isfinite(contract_value)
                        and abs(mapped_value - contract_value)
                        <= 1e-9 * max(1.0, abs(mapped_value), abs(contract_value)),
                        (
                            f"symbol_map {map_key}={mapped_value:g} vs "
                            f"contract {contract_key}={contract_value:g}"
                            if np.isfinite(mapped_value) and np.isfinite(contract_value)
                            else f"invalid {map_key}"
                        ),
                    )
            mark_path = raw / "candles" / f"{symbol}_mark.csv"
            mark_paths.append(mark_path)
            if asset.lower() in executable:
                try:
                    check_mark_to_cmc(price_panel, asset, symbol, mark_path,
                                      report.summary.get("panel_audited_day"), price_ratio_bounds)
                except ValueError as exc:
                    _check(report, f"contracts.{asset}.price_ratio", False, str(exc))
            if not mark_path.is_file():
                _check(report, f"marks.{asset}.exists", False, f"missing {mark_path}")
            else:
                last_mark_ts = _audit_candle_file(
                    report,
                    candle_path=mark_path,
                    check_prefix=f"marks.{asset}",
                    label="mark",
                    moment=moment,
                    historical_panel_day=historical_panel_day,
                    execution_utc=execution_utc,
                    cache=active_cache,
                )
                if last_mark_ts is not None:
                    mark_lasts[asset] = last_mark_ts

            market_path = raw / "candles" / f"{symbol}_market.csv"
            if market_path.is_file():
                market_paths.append(market_path)
                last_market_ts = _audit_candle_file(
                    report,
                    candle_path=market_path,
                    check_prefix=f"marks.{asset}.market",
                    label="market",
                    moment=moment,
                    historical_panel_day=historical_panel_day,
                    execution_utc=execution_utc,
                    cache=active_cache,
                )
                if last_market_ts is not None:
                    market_lasts[asset] = last_market_ts
            elif market_required:
                _check(
                    report,
                    f"marks.{asset}.market_exists",
                    False,
                    f"missing {market_path}",
                )

    if mark_paths:
        report.summary["mark_assets"] = len(mark_lasts)
        if mark_lasts:
            report.summary["last_mark"] = str(max(mark_lasts.values()))
    if market_paths or market_required:
        report.summary["market_assets"] = len(market_lasts)
        if market_lasts:
            report.summary["last_market"] = str(max(market_lasts.values()))

    funding_summary: dict[str, dict[str, Any]] = {}
    if symbol_map is not None:
        funding_summary = _read_funding(
            raw,
            symbol_map,
            report,
            required_short_assets=required_short_set,
            required_assets=set(ready_assets).union(required_funding_set or ()),
            require_all_fresh=bool(require_all_funding_fresh),
            stale_hours=float(funding_stale_hours),
            now=required_moment,
            publication_now=publication_moment,
            frozen_boundary=historical_panel_day is not None
            or (required_through is not None and required_moment < moment),
            cache=active_cache,
        )
    report.summary["funding"] = funding_summary

    funding_paths = sorted((raw / "funding").glob("*.csv"))
    files = [
        panel_file,
        symbol_file,
        raw / "contracts.json",
        raw / "coverage.json",
        raw / "funding_manifest.json",
        raw / "funding_publication.json",
        *mark_paths,
        *funding_paths,
    ]
    provenance_paths = [path for path in files if path.is_file()]
    file_hashes = {
        _provenance_name(path, raw): _file_sha256(path, cache=active_cache)
        for path in provenance_paths
    }
    fingerprint_paths = [
        path
        for path in provenance_paths
        if path.name != "funding_publication.json"
    ]
    publication_path = raw / "funding_publication.json"
    fingerprint_payload = "\n".join(
        f"{_provenance_name(path, raw)}\0{file_hashes[_provenance_name(path, raw)]}"
        for path in sorted(fingerprint_paths, key=lambda item: _provenance_name(item, raw))
    ).encode()
    if publication_path.is_file():
        pub_id = active_cache.pub_identity(publication_path)
        fingerprint_payload += f"\nfunding_publication.json\0{pub_id}".encode()
    report.provenance = {
        "raw_dir": str(raw),
        "panel_path": str(panel_file),
        "symbol_map_path": str(symbol_file),
        "files": file_hashes,
        "fingerprint": (
            "sha256:" + hashlib.sha256(fingerprint_payload).hexdigest()
            if fingerprint_payload
            else None
        ),
    }
    market_file_hashes: dict[str, str | None] = {}
    if market_paths or market_required:
        market_file_hashes = {
            _provenance_name(path, raw): _file_sha256(path, cache=active_cache)
            for path in market_paths
            if path.is_file()
        }
        market_payload = "\n".join(
            f"{name}\0{digest}"
            for name, digest in sorted(market_file_hashes.items())
            if digest is not None
        ).encode()
        report.provenance["market_files"] = market_file_hashes
        report.provenance["market_fingerprint"] = (
            "sha256:" + hashlib.sha256(market_payload).hexdigest()
            if market_payload
            else None
        )
    unhashed = [name for name, digest in {**file_hashes, **market_file_hashes}.items() if not digest]
    if manifest is not None and manifest.is_file():
        report.provenance["manifest_sha256"] = _file_sha256(manifest, cache=active_cache)
        if not report.provenance["manifest_sha256"]:
            unhashed.append(str(manifest))
    if unhashed:
        _check(report, "provenance.hashes", False, f"unreadable file(s): {sorted(unhashed)}")
    after = _audit_input_state(raw, panel_file, symbol_file, manifest)
    if before != after:
        changed = sorted(str(path) for path in before.keys() | after.keys() if before.get(path) != after.get(path))
        _check(report, "provenance.stable", False, f"input(s) changed during audit: {changed}")
    active_cache.save()
    report.passed = not report.hard_failures
    report.summary["checks"] = len(report.checks)
    report.summary["hard_failures"] = len(report.hard_failures)
    report.summary["warnings"] = len(report.warnings)
    return report


__all__ = [
    "DataAuditReport",
    "GateSafeAuditCache",
    "audit_derivatives_data",
    "default_audit_cache",
    "default_audit_cache_path",
    "required_last_mark_time",
]
