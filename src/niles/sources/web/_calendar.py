# SPDX-License-Identifier: AGPL-3.0-only
"""Calendar routes: CalDAV discovery and calendar source management."""

import logging

from fastapi import Form, Request, Response
from fastapi.responses import HTMLResponse

from ...sync.manager import CalendarSourceManager
from ._core import (
    _get_session_user,
    _require_auth_and_csrf,
    router,
    templates,
)
from ._deps import SessionDep, CalDAV, Calendar
from ._source_display import display_sources, source_error

logger = logging.getLogger(__name__)


# --- CalDAV discovery ---


@router.get("/api/caldav/calendars", response_class=HTMLResponse)
async def caldav_calendars(request: Request, auth: SessionDep, caldav: CalDAV) -> Response:
    """Discover available CalDAV calendars, return checkboxes fragment."""
    user = _get_session_user(request, auth)
    if user is None:
        return Response(status_code=401, headers={"HX-Redirect": "/ui/login"})

    if not caldav:
        return HTMLResponse("<p>CalDAV nicht konfiguriert.</p>")

    try:
        collections = await caldav.discover_collections()
    except Exception:
        logger.exception("CalDAV collection discovery failed")
        return HTMLResponse("<p>Fehler beim Laden der Kalender.</p>")

    # Determine which are currently selected
    selected = caldav.allowed_collections()

    return templates.TemplateResponse(
        request,
        "fragments/calendars.html",
        {
            "collections": collections,
            "selected": selected,
        },
    )


# --- Calendar source management ---


async def _source_list(
    request: Request, manager: CalendarSourceManager, uid: int, error: str | None = None
) -> Response:
    sources = await manager.get_sources(user_id=uid)
    return templates.TemplateResponse(
        request,
        "fragments/calendar_sources.html",
        {"sources": display_sources(sources), "error": error},
    )


@router.get("/api/calendar/sources", response_class=HTMLResponse)
async def calendar_sources_list(request: Request, auth: SessionDep, manager: Calendar) -> Response:
    """Return htmx fragment listing all calendar sources."""
    user = _get_session_user(request, auth)
    if user is None:
        return Response(status_code=401, headers={"HX-Redirect": "/ui/login"})

    if not manager:
        return templates.TemplateResponse(request, "fragments/calendar_unavailable.html", {})

    await manager.claim_orphan_sources(user["uid"])
    return await _source_list(request, manager, user["uid"])


@router.post("/api/calendar/sources", response_class=HTMLResponse)
async def calendar_source_add(
    request: Request,
    auth: SessionDep,
    manager: Calendar,
    source_type: str = Form(...),
    name: str = Form(""),
    url: str = Form(...),
    auth_user: str = Form(""),
    auth_password: str = Form(""),
) -> Response:
    """Add a new calendar source and return updated sources list."""
    _user, error = await _require_auth_and_csrf(request, auth)
    if error:
        return error
    if _user is None:
        return Response(status_code=401, headers={"HX-Redirect": "/ui/login"})

    if not manager:
        return HTMLResponse('<p class="text-sm text-red-500">Kalender-Manager nicht verfuegbar.</p>')

    writable = source_type == "caldav"

    uid = _user["uid"]

    try:
        await manager.add_source(
            name=name.strip(),
            url=url.strip(),
            source_type=source_type,
            writable=writable,
            auth_user=auth_user.strip() or None,
            auth_password=auth_password or None,
            user_id=uid,
        )
    except ValueError as exc:
        return await _source_list(request, manager, uid, source_error(exc))

    response = await _source_list(request, manager, uid)
    response.headers["HX-Trigger"] = "sourceAdded"
    return response


@router.delete("/api/calendar/sources/{source_id}", response_class=HTMLResponse)
async def calendar_source_remove(request: Request, auth: SessionDep, source_id: int, manager: Calendar) -> Response:
    """Remove a calendar source (CASCADE deletes events)."""
    _user, error = await _require_auth_and_csrf(request, auth)
    if error:
        return error
    if _user is None:
        return Response(status_code=401, headers={"HX-Redirect": "/ui/login"})

    if not manager:
        return HTMLResponse('<p class="text-sm text-red-500">Kalender-Manager nicht verfuegbar.</p>')

    uid = _user["uid"]
    removed = await manager.remove_source(source_id, user_id=uid)
    return await _source_list(request, manager, uid, None if removed else "Quelle nicht gefunden.")


@router.post("/api/calendar/sources/{source_id}/sync", response_class=HTMLResponse)
async def calendar_source_sync(request: Request, auth: SessionDep, source_id: int, manager: Calendar) -> Response:
    """Sync a single calendar source."""
    _user, error = await _require_auth_and_csrf(request, auth)
    if error:
        return error
    if _user is None:
        return Response(status_code=401, headers={"HX-Redirect": "/ui/login"})

    if not manager:
        return HTMLResponse('<p class="text-sm text-red-500">Kalender-Manager nicht verfuegbar.</p>')

    uid = _user["uid"]
    message = None
    try:
        count = await manager.sync_source(source_id, user_id=uid)
        if count is None:
            message = "Quelle nicht gefunden oder deaktiviert."
    except Exception:
        logger.error("Manual sync failed for source %d", source_id)
        message = "Kalender konnte nicht synchronisiert werden. Bitte Verbindung prüfen."
    return await _source_list(request, manager, uid, message)
