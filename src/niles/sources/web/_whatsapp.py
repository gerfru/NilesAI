# SPDX-License-Identifier: AGPL-3.0-only
"""WhatsApp session management routes."""

from fastapi import Request, Response
from fastapi.responses import HTMLResponse

from ...user_store import UserUnavailable
from ._core import (
    _invalid_session,
    _get_session_user,
    _require_auth_and_csrf,
    router,
    templates,
)

from ._deps import SessionDep, WhatsAppSetup


@router.get("/api/whatsapp/status", response_class=HTMLResponse)
async def whatsapp_status(request: Request, auth: SessionDep, wa_setup: WhatsAppSetup) -> Response:
    """Return WhatsApp connection status fragment."""
    user = _get_session_user(request, auth)
    if user is None:
        return Response(status_code=401, headers={"HX-Redirect": "/ui/login"})

    if not wa_setup:
        return HTMLResponse('<p class="text-sm text-zinc-500 dark:text-zinc-400 py-2">WhatsApp nicht verfuegbar.</p>')

    ctx = await wa_setup.get_status(user["uid"])
    return templates.TemplateResponse(request, "fragments/whatsapp_status.html", ctx)


@router.post("/api/whatsapp/connect", response_class=HTMLResponse)
async def whatsapp_connect(request: Request, auth: SessionDep, wa_setup: WhatsAppSetup) -> Response:
    """Create an Evolution API instance and return QR code fragment."""
    user, error = await _require_auth_and_csrf(request, auth)
    if error:
        return error
    assert user is not None

    if not wa_setup:
        return HTMLResponse('<p class="text-sm text-red-500">WhatsApp nicht verfuegbar.</p>')

    try:
        ctx = await wa_setup.connect(user["uid"])
    except UserUnavailable:
        return _invalid_session(user["uid"])

    return templates.TemplateResponse(request, "fragments/whatsapp_status.html", ctx)


@router.post("/api/whatsapp/disconnect", response_class=HTMLResponse)
async def whatsapp_disconnect(request: Request, auth: SessionDep, wa_setup: WhatsAppSetup) -> Response:
    """Logout and delete the user's Evolution API instance."""
    user, error = await _require_auth_and_csrf(request, auth)
    if error:
        return error
    assert user is not None

    if not wa_setup:
        return HTMLResponse('<p class="text-sm text-red-500">WhatsApp nicht verfuegbar.</p>')

    await wa_setup.disconnect(user["uid"])

    return templates.TemplateResponse(
        request,
        "fragments/whatsapp_status.html",
        {"wa_status": "disconnected", "wa_phone": "", "wa_qr": ""},
    )
