"""Atomically export LiveDashboardPayload & LiveHandoffPayload snapshots to disk.

Enables zero-RAM unified multi-strategy dashboard hosting on the 2GB Tokyo server
(`tokyo_live_dashboard.py` on `:8787`), avoiding ~110 MB of resident `uvicorn` RAM
while keeping `dashboard_snapshot.json` 100% schema-identical to
`ConsoleService.get_live_dashboard().model_dump(mode="json")`.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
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

from atlas20.api.data_access.live_dashboard import resolve_active_track  # noqa: E402
from atlas20.api.schemas import LiveDashboardPayload, LiveHandoffPayload  # noqa: E402
from atlas20.api.services.protocols import ConsoleService  # noqa: E402
from atlas20.api.services.real_impl import RealConsoleService  # noqa: E402
from atlas20.api.settings import get_settings  # noqa: E402
from atlas20.derivatives.capital_handoff import (  # noqa: E402
    publication_generation,
    publication_inputs,
    publish_handoff_documents,
    validate_track_path,
)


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
        selected_track, profile, _ = resolve_active_track(get_settings())
        live_dir = resolved_reports / profile.live_dir.name
        target_snapshot = (snapshot_out or (live_dir / "dashboard_snapshot.json")).expanduser()
        target_handoff = (handoff_out or (live_dir / "capital_handoff.json")).expanduser()
        for path in (target_snapshot, target_handoff):
            validate_track_path(path, selected_track)
            if path.is_symlink():
                raise ValueError(f"refusing to follow an output symlink: {path}")
        target_snapshot, target_handoff = target_snapshot.resolve(), target_handoff.resolve()
        if target_snapshot == target_handoff:
            raise ValueError("dashboard and handoff output paths must differ")
        sources = publication_inputs(selected_track, live_dir, resolved_project, resolved_data)
        if {target_snapshot, target_handoff}.intersection(p.resolve() for p in sources):
            raise ValueError("dashboard output overlaps a source receipt")
        generation = publication_generation(*sources, target_handoff, target_snapshot)
        dashboard_model = console_service.get_live_dashboard()

    # Validate strict Pydantic contract before serialization.
    validated_dashboard = LiveDashboardPayload.model_validate(dashboard_model)
    payload = validated_dashboard.model_dump(mode="json")
    handoff_payload = LiveHandoffPayload.model_validate(payload["handoff"]).model_dump(mode="json")

    account = payload["account"]
    active_track = str(account.get("active_track") or "").strip()
    if not active_track or not account.get("tracked_spec"):
        raise ValueError("dashboard has no active track/spec")
    if selected_track != active_track or account["tracked_spec"] != profile.spec:
        raise ValueError("dashboard differs from the selected track/spec")
    if (handoff_payload["active_track"] != active_track
            or handoff_payload["tracked_spec"] != profile.spec):
        raise ValueError("dashboard and handoff track/spec disagree")
    publish_handoff_documents(generation, target_handoff, handoff_payload, dashboard=(target_snapshot, payload))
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
