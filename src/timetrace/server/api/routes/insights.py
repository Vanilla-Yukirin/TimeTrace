"""Read-only activity and pipeline queries. Bounds use the request's X-Timezone."""

from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from timetrace.server.agent import tools

router = APIRouter(tags=["insights"])


class Window(BaseModel):
    period: Literal["today", "this_week", "this_month", "custom"] | None = None
    start_iso: str | None = Field(None, description="Inclusive ISO start, paired with end_iso")
    end_iso: str | None = Field(None, description="Exclusive ISO end, up to 31 days")
    device_id: str | None = Field(None, description="Device UUID or _unknown_device")
    gap_minutes: int = Field(15, ge=0, le=1440)


class AppSessions(Window):
    app: str = Field(min_length=1, description="Exact app or process name, e.g. editor.exe")
    hours_back: int = Field(24, ge=1, le=720)
    limit: int = Field(100, ge=1, le=2000)
    offset: int = Field(0, ge=0)


class SystemHealth(Window):
    hours_back: int = Field(168, ge=1, le=720)


def _checked(result: dict) -> dict:
    if "error" in result:
        raise HTTPException(status_code=422, detail=result["error"])
    return result


@router.get("/app-sessions")
async def app_sessions(request: Request, query: Annotated[AppSessions, Query()]) -> dict:
    """Foreground union in seconds plus chronological sessions for one app.

    Short gaps join sessions without adding time. Totals cover all pages.
    Use next_offset and the returned ISO bounds to continue a fixed window.
    Named periods start at civil midnight in the request timezone.
    """
    return _checked(await tools.get_app_sessions(request.app.state.db, **query.model_dump()))


@router.get("/system-health")
async def system_health(request: Request, query: Annotated[SystemHealth, Query()]) -> dict:
    """Device freshness, upload latency, analysis, summary coverage and recording gaps.

    Latest observations are all-time. Window statistics use capture time.
    No user presence or missing-upload conclusions are inferred.
    """
    state = request.app.state
    return _checked(
        await tools.get_system_health(
            state.db, background_tasks=state.background_tasks, **query.model_dump()
        )
    )
