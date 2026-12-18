# SPDX-License-Identifier: AGPL-3.0-only
"""The authenticated Today workspace."""

from datetime import datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from fastapi import Query, Request, Response
from fastapi.responses import HTMLResponse

from ._core import _ensure_csrf_cookie, _require_auth_page, _workspace_context, router, templates
from ._deps import ActiveSettings, SessionDep, Today, WorkspaceDep
from ._source_display import source_name

_DAYS = ("Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag")
_MONTHS = (
    "Januar",
    "Februar",
    "März",
    "April",
    "Mai",
    "Juni",
    "Juli",
    "August",
    "September",
    "Oktober",
    "November",
    "Dezember",
)


def _heading(now: datetime) -> dict[str, str | int]:
    if 5 <= now.hour < 11:
        greeting = "Guten Morgen"
    elif 11 <= now.hour < 18:
        greeting = "Guten Tag"
    elif now.hour >= 18:
        greeting = "Guten Abend"
    else:
        greeting = "Hallo"
    boundary = next(hour for hour in (5, 11, 18, 24) if hour > now.hour)
    change = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(hours=boundary)
    return {
        "heading_seconds": int((change.timestamp() - now.timestamp())) + 1,
        "greeting": greeting,
        "date_label": f"{_DAYS[now.weekday()]}, {now.day}. {_MONTHS[now.month - 1]} {now.year}",
    }


@router.get("/today", response_class=HTMLResponse)
async def today_page(
    request: Request,
    auth: SessionDep,
    workspace: WorkspaceDep,
) -> Response:
    user, error = await _require_auth_page(request, auth)
    if error:
        return error
    if user is None:
        raise RuntimeError("Authenticated request has no user")

    now = datetime.now(ZoneInfo(workspace.settings.timezone))
    context = await _workspace_context(workspace, user)
    response = templates.TemplateResponse(
        request,
        "today.html",
        {**context, **_heading(now), "active_page": "today", "today": now},
    )
    _ensure_csrf_cookie(request, response)
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/api/today/{section}", response_class=HTMLResponse)
async def today_section(
    request: Request,
    section: Literal["calendar", "tasks"],
    auth: SessionDep,
    overview: Today,
    settings: ActiveSettings,
    page: int = Query(1, ge=1, le=100_000),
) -> Response:
    user, error = await _require_auth_page(request, auth)
    if error or not user:
        return Response(status_code=401, headers={"HX-Redirect": "/ui/login"})
    now = datetime.now(overview.tz)
    load = overview.calendar if section == "calendar" else overview.tasks
    data = await load(user["uid"], now, page)
    if section == "calendar":
        for event in data["events"] + data.get("past", []):
            event["calendar_name"] = source_name(event["calendar_name"], "Kalender")
    return templates.TemplateResponse(
        request,
        "fragments/today_section.html",
        {
            "section": section,
            "data": data,
            "today": now,
            "page": page,
            "vikunja_url": settings.vikunja_public_url,
        },
        headers={"Cache-Control": "no-store"},
    )
