from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Query, Request

from ...domain.state import State
from ...services.analytics import ANALYTICS_FILTER_KEYS, Analytics
from ..deps import ReadState


def query_dict(request: Request) -> dict[str, str]:
    return {key: value for key in ANALYTICS_FILTER_KEYS if (value := request.query_params.get(key))}


def build_analytics_router() -> APIRouter:
    router = APIRouter(prefix="/api/v1/analytics")

    def service(state: State, request: Request) -> Analytics:
        return Analytics(state, query_dict(request))

    @router.get("/guest-dashboard")
    def guest_dashboard(state: ReadState) -> dict[str, Any]:
        # Only unfiltered totals; guests cannot drill into records or operator comparisons.
        kpi = Analytics(state, {}).kpi()
        return {
            "nBatches": kpi["stage1"]["nBatches"],
            "nActivated": kpi["stage1"]["nActivated"],
            "nPromoted": kpi["stage1"]["nPromoted"],
            "nFish": kpi["stage2"]["nFish"],
            "nAlive": kpi["stage2"]["nAlive"],
            "nDead": kpi["stage2"]["nDead"],
        }

    @router.get("/dashboard")
    def dashboard(
        state: ReadState,
        request: Request,
        stage1GroupBy: Annotated[list[str] | None, Query()] = None,
        stage2GroupBy: Annotated[list[str] | None, Query()] = None,
    ) -> dict[str, Any]:
        return service(state, request).dashboard(stage1GroupBy, stage2GroupBy)

    @router.get("/kpi")
    def kpi(state: ReadState, request: Request) -> dict[str, Any]:
        return service(state, request).kpi()

    @router.get("/funnel")
    def funnel(state: ReadState, request: Request) -> dict[str, Any]:
        return service(state, request).funnel()

    @router.get("/survival")
    def survival(
        state: ReadState,
        request: Request,
        groupBy: Annotated[list[str] | None, Query()] = None,
    ) -> dict[str, Any]:
        return service(state, request).survival(groupBy)

    @router.get("/timing-deviation")
    def timing_deviation(
        state: ReadState,
        request: Request,
        groupBy: Annotated[list[str] | None, Query()] = None,
    ) -> dict[str, Any]:
        return service(state, request).timing_deviation(groupBy)

    @router.get("/abnormality-onset")
    def abnormality_onset(state: ReadState, request: Request) -> dict[str, Any]:
        return service(state, request).abnormality_onset()

    @router.get("/fish-survival")
    def fish_survival(
        state: ReadState,
        request: Request,
        splitByCondition: bool = False,
        groupBy: Annotated[list[str] | None, Query()] = None,
    ) -> dict[str, Any]:
        return service(state, request).fish_survival(splitByCondition, groupBy)

    @router.get("/observation-gaps")
    def observation_gaps(state: ReadState, request: Request) -> dict[str, Any]:
        return service(state, request).observation_gaps()

    @router.get("/pipeline")
    def pipeline(state: ReadState, request: Request) -> dict[str, Any]:
        return service(state, request).pipeline()

    return router
