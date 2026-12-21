"""Read-only live research, command dashboard, and idle-cash handoff API routes."""

from __future__ import annotations

from collections.abc import Callable
from typing import TypeVar, cast

from fastapi import APIRouter, Depends, HTTPException, Request

from atlas20.api.dependencies.ratelimit import limiter
from atlas20.api.schemas import LiveDashboardPayload, LiveHandoffPayload, LiveResearchPayload
from atlas20.api.services import ConsoleService, get_console_service

router = APIRouter(prefix="/api", tags=["live"])

_RouteFn = TypeVar("_RouteFn", bound=Callable[..., object])


def _exempt(fn: _RouteFn) -> _RouteFn:
    exempt_fn = cast(Callable[[_RouteFn], _RouteFn], limiter.exempt)
    return exempt_fn(fn)


def _reject_unknown_query_params(request: Request) -> None:
    unknown = sorted(request.query_params.keys())
    if unknown:
        raise HTTPException(status_code=422, detail=f"unknown query parameter(s): {', '.join(unknown)}")


@router.get("/live/research", response_model=LiveResearchPayload, response_model_exclude_none=True)
def get_live_research(
    request: Request,
    service: ConsoleService = Depends(get_console_service),
) -> LiveResearchPayload:
    _reject_unknown_query_params(request)
    return service.get_live_research()


@router.get("/live/handoff", response_model=LiveHandoffPayload)
@_exempt
def get_live_handoff(
    request: Request,
    service: ConsoleService = Depends(get_console_service),
) -> LiveHandoffPayload:
    _reject_unknown_query_params(request)
    return service.get_live_handoff()


@router.get("/live/dashboard", response_model=LiveDashboardPayload)
@_exempt
def get_live_dashboard(
    request: Request,
    service: ConsoleService = Depends(get_console_service),
) -> LiveDashboardPayload:
    _reject_unknown_query_params(request)
    return service.get_live_dashboard()
