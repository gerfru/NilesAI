# SPDX-License-Identifier: AGPL-3.0-only
"""Signal management routes: status, QR code, link, disconnect."""

import logging

from fastapi import Request, Response
from fastapi.responses import HTMLResponse

from ._core import (
    _require_admin,
    _require_admin_page,
    router,
    templates,
)

from ._deps import SessionDep, ActiveSettings, SignalService, SignalSetup

logger = logging.getLogger(__name__)


@router.get("/api/signal/status", response_class=HTMLResponse)
async def signal_status(
    request: Request, auth: SessionDep, settings: ActiveSettings, signal_setup: SignalSetup
) -> Response:
    """Return Signal connection status fragment.

    Auto-discovers the phone number after QR-code linking via /v1/accounts
    and saves it for the next restart.

    Query params:
        linking=1  Keep "connecting" state while user scans QR code.
    """
    user, error = await _require_admin_page(request, auth)
    if error:
        return error

    if not settings.signal_api_url or not signal_setup:
        return HTMLResponse('<p class="text-sm text-zinc-500 py-2">Signal nicht konfiguriert.</p>')

    linking = request.query_params.get("linking") == "1"
    async with signal_setup.lock:
        signal_disabled = signal_setup.disabled
        ctx = await signal_setup.get_status(settings)
    if linking and not signal_disabled and ctx["signal_status"] == "disconnected":
        ctx["signal_status"] = "connecting"

    return templates.TemplateResponse(request, "fragments/signal_status.html", ctx)


@router.get("/api/signal/qrcode")
async def signal_qrcode(request: Request, auth: SessionDep, signal_action: SignalService) -> Response:
    """Proxy QR code PNG from signal-cli-rest-api (admin only)."""
    user, error = await _require_admin_page(request, auth)
    if error:
        return error

    if not signal_action:
        return Response(status_code=404)

    png_bytes = await signal_action.get_qr_link(device_name="niles")
    if not png_bytes:
        return Response(status_code=502, content=b"QR code not available")

    return Response(content=png_bytes, media_type="image/png")


@router.post("/api/signal/link", response_class=HTMLResponse)
async def signal_link(request: Request, auth: SessionDep, signal_setup: SignalSetup) -> Response:
    """Start linking process (show QR code)."""
    user, error = await _require_admin(request, auth)
    if error:
        return error

    if not signal_setup:
        return Response(status_code=404)
    async with signal_setup.lock:
        await signal_setup.enable_linking()

    return templates.TemplateResponse(
        request,
        "fragments/signal_status.html",
        {"signal_status": "connecting", "signal_phone": ""},
    )


@router.post("/api/signal/disconnect", response_class=HTMLResponse)
async def signal_disconnect(
    request: Request, auth: SessionDep, settings: ActiveSettings, signal_setup: SignalSetup
) -> Response:
    """Unlink Signal device, stop listener, clear phone number."""
    _user, error = await _require_admin(request, auth)
    if error:
        return error

    if not signal_setup:
        return Response(status_code=404)
    async with signal_setup.lock:
        unlinked = await signal_setup.stop_and_disconnect(settings)

    logger.info("Signal disconnected")

    return templates.TemplateResponse(
        request,
        "fragments/signal_status.html",
        {"signal_status": "disconnected", "signal_phone": "", "unlink_failed": not unlinked},
    )
