"""Atomically export LiveDashboardPayload & LiveHandoffPayload snapshots to disk.

Enables zero-RAM unified multi-strategy dashboard hosting on the 2GB Tokyo server
(`tokyo_live_dashboard.py` on `:8787`), avoiding ~110 MB of resident `uvicorn` RAM
while keeping `dashboard_snapshot.json` 100% schema-identical to
`ConsoleService.get_live_dashboard().model_dump(mode="json")`.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import logging
import os
from pathlib import Path
import sys
import time
from typing import Any, Iterator

DEFAULT_PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = DEFAULT_PROJECT_ROOT / "src"
for _candidate_path in (DEFAULT_PROJECT_ROOT, SRC_DIR):
    if str(_candidate_path) not in sys.path:
        sys.path.insert(0, str(_candidate_path))

from atlas20.api.schemas import LiveDashboardPayload, LiveHandoffPayload  # noqa: E402
from atlas20.api.services.protocols import ConsoleService  # noqa: E402
from atlas20.api.services.real_impl import RealConsoleService  # noqa: E402
from atlas20.api.settings import get_settings  # noqa: E402
from atlas20.logging_utils import atomic_write_text  # noqa: E402


_LIVE_DIR_BY_TRACK: dict[str, str] = {
    "l106-purelong-g125-m090": "l106_live_g125_live",
    "ls104-g175-m090": "ls45_live_g175_live",
    "ls45-g125": "ls45_live_g125_live",
}


@contextmanager
def _scoped_settings_env(
    *,
    project_root: Path,
    data_root: Path,
    report_root: Path,
    peer_arb_url: str | None,
) -> Iterator[None]:
    overrides: dict[str, str] = {
        "ATLAS20_PROJECT_ROOT": str(project_root),
        "ATLAS20_DATA_ROOT": str(data_root),
        "ATLAS20_REPORT_ROOT": str(report_root),
        "ATLAS20_DAILY_REFRESH_ENABLED": "false",
        "ATLAS20_SKIP_HANDOFF_PERSIST": "1",
    }
    if peer_arb_url is not None:
        overrides["ATLAS20_PEER_ARB_URL"] = peer_arb_url

    previous: dict[str, str | None] = {key: os.environ.get(key) for key in overrides}
    try:
        for key, value in overrides.items():
            os.environ[key] = value
        get_settings.cache_clear()
        yield
    finally:
        for key, old_value in previous.items():
            if old_value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old_value
        get_settings.cache_clear()


def export_dashboard_snapshot(
    *,
    project_root: Path | None = None,
    data_root: Path | None = None,
    report_root: Path | None = None,
    snapshot_out: Path | None = None,
    handoff_out: Path | None = None,
    peer_arb_url: str | None = "",
    service: ConsoleService | None = None,
) -> tuple[Path, Path, dict[str, Any]]:
    """Compute `LiveDashboardPayload` via `ConsoleService` and atomically persist both JSON files."""
    resolved_project = (project_root or DEFAULT_PROJECT_ROOT).expanduser().resolve()
    resolved_data = (data_root or (resolved_project / "data")).expanduser().resolve()
    resolved_reports = (report_root or (resolved_project / "reports")).expanduser().resolve()

    console_service: ConsoleService = service if service is not None else RealConsoleService()
    with _scoped_settings_env(
        project_root=resolved_project,
        data_root=resolved_data,
        report_root=resolved_reports,
        peer_arb_url=peer_arb_url,
    ):
        dashboard_model = console_service.get_live_dashboard()

    # Validate strict Pydantic contract before serialization.
    validated_dashboard = LiveDashboardPayload.model_validate(dashboard_model)
    payload = validated_dashboard.model_dump(mode="json")
    handoff_payload = LiveHandoffPayload.model_validate(payload["handoff"]).model_dump(mode="json")

    active_track = str(payload["account"].get("active_track") or "").strip()
    live_dir = resolved_reports / _LIVE_DIR_BY_TRACK.get(active_track, "l106_live_g125_live")
    target_snapshot = (snapshot_out or (live_dir / "dashboard_snapshot.json")).expanduser().resolve()
    target_handoff = (handoff_out or (live_dir / "capital_handoff.json")).expanduser().resolve()

    snapshot_json = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    handoff_json = json.dumps(handoff_payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"

    atomic_write_text(target_snapshot, snapshot_json)
    atomic_write_text(target_handoff, handoff_json)
    return target_snapshot, target_handoff, payload


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--project-root",
        type=Path,
        default=None,
        help="Repository root directory (defaults to ATLAS20_PROJECT_ROOT or auto-detected repo root)",
    )
    parser.add_argument(
        "--data-root",
        type=Path,
        default=None,
        help="Override data root directory (defaults to <project-root>/data)",
    )
    parser.add_argument(
        "--report-root",
        type=Path,
        default=None,
        help="Override reports root directory (defaults to <project-root>/reports)",
    )
    parser.add_argument(
        "--snapshot-out",
        type=Path,
        default=None,
        help="Destination path for dashboard_snapshot.json",
    )
    parser.add_argument(
        "--handoff-out",
        type=Path,
        default=None,
        help="Destination path for capital_handoff.json",
    )
    parser.add_argument(
        "--probe-peer-arb",
        action="store_true",
        help="Enable optional 0.5s localhost :8787 peer arb HTTP probe (disabled by default for fast CLI export)",
    )
    parser.add_argument(
        "--peer-arb-url",
        type=str,
        default=None,
        help="Explicit peer arb URL when --probe-peer-arb is enabled",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress summary output line on stdout",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    logging.getLogger("atlas20.universe.builder").setLevel(logging.ERROR)

    env_project = os.environ.get("ATLAS20_PROJECT_ROOT", "").strip()
    env_data = os.environ.get("ATLAS20_DATA_ROOT", "").strip()
    env_reports = os.environ.get("ATLAS20_REPORT_ROOT", "").strip()

    project_root = args.project_root or (Path(env_project) if env_project else DEFAULT_PROJECT_ROOT)
    data_root = args.data_root or (Path(env_data) if env_data else None)
    report_root = args.report_root or (Path(env_reports) if env_reports else None)

    peer_url: str | None
    if args.peer_arb_url is not None:
        peer_url = args.peer_arb_url
    elif args.probe_peer_arb:
        peer_url = os.environ.get("ATLAS20_PEER_ARB_URL", "http://127.0.0.1:8787")
    else:
        peer_url = ""

    t0 = time.perf_counter()
    snap_path, handoff_path, payload = export_dashboard_snapshot(
        project_root=project_root,
        data_root=data_root,
        report_root=report_root,
        snapshot_out=args.snapshot_out,
        handoff_out=args.handoff_out,
        peer_arb_url=peer_url,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    if not args.quiet:
        handoff = payload["handoff"]
        print(
            f"[export_dashboard_snapshot] exported {snap_path} & {handoff_path} "
            f"(track={handoff['active_track']}, regime={handoff['regime_state']}, {elapsed_ms:.1f}ms)"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
