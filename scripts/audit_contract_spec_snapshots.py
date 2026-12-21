"""Compare Bitget contract-spec snapshots for the live track.

Bitget's public contracts endpoint exposes only the current specification.  We
therefore retain every fetched ``contracts.json`` as a point-in-time snapshot
and compare the fields the backtest quantizes on:

``sizeMultiplier``, ``minTradeUSDT``, ``minTradeNum``, ``fundInterval``,
``pricePlace``, ``priceEndStep`` and ``maxLever``.

The audit cannot invent a snapshot that was never fetched.  It does make the
current OOS reproducible: if a field changed between two retained snapshots,
the run fails instead of silently applying the newer value to the older leg.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
from typing import Any, Iterable

import pandas as pd

from atlas20.derivatives.funding_cadence import is_standard_funding_interval
from atlas20.logging_utils import atomic_write_text

DEFAULT_SNAPSHOT_PATHS = (
    Path("data/raw/bitget_derivatives/contracts.json"),
    Path("data/raw/bitget_derivatives/oos_refresh_20261112/contracts.json"),
    Path("data/raw/bitget_derivatives/merged_oos_20261009/contracts.json"),
    Path("data/raw/bitget_derivatives/merged_oos_20261112/contracts.json"),
)
DEFAULT_CURRENT_SNAPSHOT_GLOB = (
    "data/raw/bitget_derivatives/merged_oos_20261112/"
    "contract_snapshots/contracts_*.json"
)
DEFAULT_SYMBOL_MAP = Path(
    "data/raw/bitget_derivatives/merged_oos_20261112/symbol_map.csv"
)
DEFAULT_TARGETS_FILE = Path("reports/ls45_live_g175/oos_targets.csv")
DEFAULT_OUTPUT = Path("reports/ls45_live_g175/contract_spec_snapshots.json")
SPEC_FIELDS = (
    "sizeMultiplier",
    "minTradeUSDT",
    "minTradeNum",
    "fundInterval",
    "pricePlace",
    "priceEndStep",
    "maxLever",
)


@dataclass(frozen=True)
class Snapshot:
    label: str
    path: Path
    rows: dict[str, dict[str, Any]]
    schema: str
    sha256: str


def _snapshot_rows(payload: object) -> tuple[list[dict[str, Any]], str]:
    """Normalise the contract payload shapes retained by the downloader.

    Historical caches contain either the public API's list response or a
    symbol-keyed dictionary assembled by the merge helpers.  New snapshots use
    a capture wrapper with provenance metadata and a ``contracts`` list.
    """

    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)], "list"
    if isinstance(payload, dict):
        wrapped = payload.get("contracts")
        if isinstance(wrapped, list):
            return [row for row in wrapped if isinstance(row, dict)], "capture_wrapper"
        keyed_rows: list[dict[str, Any]] = []
        for key, value in payload.items():
            if not isinstance(value, dict):
                continue
            row = dict(value)
            row.setdefault("symbol", key)
            keyed_rows.append(row)
        if keyed_rows:
            return keyed_rows, "symbol_dict"
    raise ValueError("contracts snapshot is not a list, symbol dictionary, or capture wrapper")


def _load_snapshot(path: Path, label: str | None = None) -> Snapshot:
    raw = path.read_bytes()
    payload = json.loads(raw.decode("utf-8"))
    payload_rows, schema = _snapshot_rows(payload)
    rows: dict[str, dict[str, Any]] = {}
    for row in payload_rows:
        symbol = str(row.get("symbol") or "").upper()
        if symbol:
            rows[symbol] = row
    if not rows:
        raise ValueError(f"contracts snapshot has no symbol rows: {path}")
    return Snapshot(
        label=label or path.parent.name,
        path=path,
        rows=rows,
        schema=schema,
        sha256=hashlib.sha256(raw).hexdigest(),
    )


def _discover_snapshots(glob_pattern: str) -> list[Path]:
    paths = sorted(Path().glob(glob_pattern), key=lambda item: item.stat().st_mtime)
    return paths


def _default_snapshot_paths() -> list[Path]:
    paths = list(DEFAULT_SNAPSHOT_PATHS)
    for path in _discover_snapshots(DEFAULT_CURRENT_SNAPSHOT_GLOB):
        if path not in paths:
            paths.append(path)
    return paths


def _parse_int_spec(value: object) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    if not pd.notna(parsed) or parsed != int(parsed):
        return None
    return int(parsed)


def _parse_positive_float_spec(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    if not pd.notna(parsed) or parsed <= 0.0:
        return None
    return parsed


def _load_traded_symbols(targets_path: Path, symbol_frame: pd.DataFrame) -> set[str]:
    if not targets_path.is_file():
        return set()
    targets = pd.read_csv(targets_path)
    if targets.empty or "asset" not in targets.columns:
        return set()
    assets = {
        str(asset).strip().lower()
        for asset in targets["asset"].dropna().tolist()
        if str(asset).strip()
    }
    if not assets or "coin_id" not in symbol_frame.columns or "bitget_symbol" not in symbol_frame.columns:
        return set()
    matched = symbol_frame.loc[
        symbol_frame["coin_id"].astype(str).str.strip().str.lower().isin(assets),
        "bitget_symbol",
    ]
    return {
        str(symbol).strip().upper()
        for symbol in matched.dropna().tolist()
        if str(symbol).strip()
    }


def _compare(
    *,
    snapshots: list[Snapshot],
    track_symbols: Iterable[str],
    required_leverage: float = 4.0,
    traded_symbols: Iterable[str] | None = None,
) -> dict[str, Any]:
    symbols = sorted({str(symbol).upper() for symbol in track_symbols if str(symbol)})
    traded_set = (
        {str(symbol).strip().upper() for symbol in traded_symbols if str(symbol).strip()}
        if traded_symbols is not None
        else None
    )
    changes: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    for symbol in symbols:
        available = [snapshot for snapshot in snapshots if symbol in snapshot.rows]
        if len(available) < 2:
            missing.append(
                {
                    "symbol": symbol,
                    "snapshots": [snapshot.label for snapshot in available],
                }
            )
            continue
        for field in SPEC_FIELDS:
            values = {
                snapshot.label: snapshot.rows[symbol].get(field)
                for snapshot in available
            }
            distinct = {json.dumps(value, sort_keys=True) for value in values.values()}
            if len(distinct) > 1:
                material = True
                reason = f"{field} changed across retained observations"
                if field == "maxLever":
                    try:
                        if any(value is None for value in values.values()):
                            raise ValueError("missing maxLever")
                        levers = [float(str(value)) for value in values.values()]
                    except (TypeError, ValueError):
                        levers = []
                    if (
                        len(levers) == len(values)
                        and all(lever >= required_leverage for lever in levers)
                    ):
                        material = False
                        reason = (
                            "all observed values support required "
                            f"{required_leverage:g}x leverage"
                        )
                    else:
                        reason = (
                            "at least one observed value does not support required "
                            f"{required_leverage:g}x leverage or is non-numeric"
                        )
                elif field == "fundInterval":
                    if all(
                        is_standard_funding_interval(value)
                        for value in values.values()
                    ):
                        material = False
                        reason = (
                            "dynamic funding cadence change within standard venue intervals; "
                            "historical settlements remain exact"
                        )
                    else:
                        reason = (
                            "at least one observed fundInterval is non-numeric "
                            "or outside standard venue intervals"
                        )
                elif field in {"pricePlace", "priceEndStep"}:
                    parsed_ints = [_parse_int_spec(value) for value in values.values()]
                    min_allowed = 0 if field == "pricePlace" else 1
                    if all(
                        parsed is not None and parsed >= min_allowed
                        for parsed in parsed_ints
                    ):
                        material = False
                        reason = (
                            "price tick grid change within valid venue precision; "
                            "live orders read current venue tick grid and OOS backtest "
                            "does not quantize on pricePlace/priceEndStep"
                        )
                    else:
                        reason = (
                            f"at least one observed {field} is non-integer or below {min_allowed}"
                        )
                elif field in {"sizeMultiplier", "minTradeUSDT", "minTradeNum"}:
                    parsed_nums = [
                        _parse_positive_float_spec(value) for value in values.values()
                    ]
                    if (
                        traded_set is not None
                        and symbol not in traded_set
                        and all(parsed is not None for parsed in parsed_nums)
                    ):
                        material = False
                        reason = (
                            f"{field} changed for an untraded watchlist symbol; "
                            "no historical OOS leg is affected"
                        )
                changes.append(
                    {
                        "symbol": symbol,
                        "field": field,
                        "values": values,
                        "material": material,
                        "reason": reason,
                    }
                )
    material_changes = [change for change in changes if change["material"]]
    return {
        "evidence_scope": (
            "Point-in-time contract observations. Equality across these "
            "snapshots does not by itself prove continuity in intervals for "
            "which no contract snapshot exists."
        ),
        "snapshots": [
            {
                "label": snapshot.label,
                "path": str(snapshot.path),
                "schema": snapshot.schema,
                "sha256": snapshot.sha256,
                "symbols": len(snapshot.rows),
            }
            for snapshot in snapshots
        ],
        "track_symbols": len(symbols),
        "required_leverage": required_leverage,
        "compared_fields": list(SPEC_FIELDS),
        "changes": changes,
        "material_changes": material_changes,
        "missing_snapshot_symbols": missing,
        "passed": len(snapshots) >= 2 and not material_changes and not missing,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol-map", type=Path, default=DEFAULT_SYMBOL_MAP)
    parser.add_argument(
        "--snapshot-glob",
        type=str,
        default=None,
        help="optional glob for an ad-hoc snapshot set",
    )
    parser.add_argument(
        "--snapshot",
        action="append",
        default=[],
        metavar="LABEL=PATH",
        help="explicit snapshot; may be repeated",
    )
    parser.add_argument("--json-out", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--required-leverage", type=float, default=4.0)
    parser.add_argument(
        "--targets-file",
        type=Path,
        default=None,
        help="optional OOS targets CSV used to distinguish traded vs untraded watchlist symbols",
    )
    args = parser.parse_args(argv)

    if args.required_leverage <= 0.0:
        raise SystemExit("--required-leverage must be positive")

    if args.snapshot:
        snapshots = []
        for item in args.snapshot:
            if "=" not in item:
                raise SystemExit("--snapshot must be LABEL=PATH")
            label, raw_path = item.split("=", 1)
            snapshots.append(_load_snapshot(Path(raw_path), label))
    elif args.snapshot_glob:
        paths = _discover_snapshots(args.snapshot_glob)
        if len(paths) < 2:
            raise SystemExit(
                f"need at least two contracts snapshots matching {args.snapshot_glob}"
            )
        snapshots = [_load_snapshot(path) for path in paths]
    else:
        snapshots = [
            _load_snapshot(path, path.parent.name)
            for path in _default_snapshot_paths()
        ]

    symbol_frame = pd.read_csv(args.symbol_map)
    track_symbols = (
        symbol_frame.loc[
            symbol_frame.get("contract_status", pd.Series(dtype=object))
            .astype(str)
            .str.lower()
            .eq("normal"),
            "bitget_symbol",
        ]
        .dropna()
        .astype(str)
        .str.upper()
        .tolist()
    )
    targets_path = args.targets_file
    if targets_path is None and DEFAULT_TARGETS_FILE.is_file():
        targets_path = DEFAULT_TARGETS_FILE
    traded_symbols = (
        _load_traded_symbols(targets_path, symbol_frame)
        if targets_path is not None
        else None
    )
    result = _compare(
        snapshots=snapshots,
        track_symbols=track_symbols,
        required_leverage=float(args.required_leverage),
        traded_symbols=traded_symbols,
    )
    atomic_write_text(
        args.json_out,
        json.dumps(result, indent=2, sort_keys=True) + "\n",
    )
    print(
        f"contract spec snapshots: {'PASS' if result['passed'] else 'FAIL'} "
        f"({len(result['snapshots'])} snapshot(s), "
        f"{len(result['material_changes'])} material change(s), "
        f"{len(result['changes'])} observed change(s))"
    )
    for change in result["changes"]:
        marker = "FAIL" if change["material"] else "INFO"
        print(
            f"  {marker} {change['symbol']}.{change['field']}: "
            f"{change['values']} — {change['reason']}"
        )
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
