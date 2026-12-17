# SPDX-License-Identifier: AGPL-3.0-only
"""CardDAV contacts routes: status, connect, disconnect, sync."""

import logging

from fastapi import Form, Request, Response
from fastapi.responses import HTMLResponse

from ._core import (
    _get_session_user,
    _require_auth_and_csrf,
    router,
    templates,
)
from ._deps import SessionDep, CardDAV, Contacts

logger = logging.getLogger(__name__)


async def _contacts_status_ctx(manager: CardDAV, contacts_action: Contacts, user_id: int) -> dict:
    """Build template context for carddav_status.html fragment."""

    # Claim orphan sources on first visit (legacy migration)
    await manager.claim_orphan_sources(user_id)

    sources = await manager.get_sources(user_id=user_id)
    stats = await contacts_action.get_sync_status(user_id=user_id)

    return {
        "sources": sources,
        "contact_count": stats["cnt"],
        "last_sync": stats["last_sync"],
        "carddav_error": None,
    }


@router.get("/api/contacts/status", response_class=HTMLResponse)
async def contacts_status(request: Request, auth: SessionDep, manager: CardDAV, contacts_action: Contacts) -> Response:
    """Return CardDAV sync status fragment (sources list or connect form)."""
    user = _get_session_user(request, auth)
    if user is None:
        return Response(status_code=401, headers={"HX-Redirect": "/ui/login"})

    ctx = await _contacts_status_ctx(manager, contacts_action, user["uid"])
    return templates.TemplateResponse(
        request,
        "fragments/carddav_status.html",
        ctx,
    )


@router.post("/api/contacts/connect", response_class=HTMLResponse)
async def contacts_connect(
    request: Request,
    auth: SessionDep,
    manager: CardDAV,
    contacts_action: Contacts,
    url: str = Form(...),
    username: str = Form(...),
    password: str = Form(...),
) -> Response:
    """Test CardDAV connection, then save source and trigger initial sync."""
    user, error = await _require_auth_and_csrf(request, auth)
    if error:
        return error
    assert user is not None

    error_message = None
    try:
        await contacts_action.connect(url, username, password, user_id=user["uid"])
    except (ConnectionError, ValueError) as e:
        error_message = str(e)
    except Exception:
        logger.exception("Failed to connect CardDAV source")
        error_message = "Verbindung fehlgeschlagen. Details siehe Logs."

    ctx = await _contacts_status_ctx(manager, contacts_action, user["uid"])
    ctx["carddav_error"] = error_message
    return templates.TemplateResponse(
        request,
        "fragments/carddav_status.html",
        ctx,
    )


@router.post("/api/contacts/{source_id}/disconnect", response_class=HTMLResponse)
async def contacts_disconnect(
    request: Request, auth: SessionDep, source_id: int, manager: CardDAV, contacts_action: Contacts
) -> Response:
    """Remove a CardDAV source (contacts are CASCADE-deleted)."""
    user, error = await _require_auth_and_csrf(request, auth)
    if error:
        return error
    assert user is not None

    try:
        await contacts_action.disconnect(source_id, user_id=user["uid"])
    except Exception:
        logger.exception("Failed to disconnect CardDAV source %d", source_id)

    ctx = await _contacts_status_ctx(manager, contacts_action, user["uid"])
    return templates.TemplateResponse(
        request,
        "fragments/carddav_status.html",
        ctx,
    )


@router.post("/api/contacts/{source_id}/sync", response_class=HTMLResponse)
async def contacts_sync(
    request: Request, auth: SessionDep, source_id: int, manager: CardDAV, contacts_action: Contacts
) -> Response:
    """Trigger a manual CardDAV contact sync for a specific source."""
    user, error = await _require_auth_and_csrf(request, auth)
    if error:
        return error
    assert user is not None

    try:
        await manager.sync_source(source_id, user_id=user["uid"])
    except Exception:
        logger.exception("Manual CardDAV sync failed for source %d", source_id)

    ctx = await _contacts_status_ctx(manager, contacts_action, user["uid"])
    return templates.TemplateResponse(
        request,
        "fragments/carddav_status.html",
        ctx,
    )
