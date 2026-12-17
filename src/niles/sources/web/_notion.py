# SPDX-License-Identifier: AGPL-3.0-only
"""Notion RAG routes: status, connect, disconnect, sync, search."""

import logging
from typing import Any

from fastapi import Form, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse

from ._core import (
    _get_session_user,
    _require_admin,
    _require_auth_and_csrf,
    router,
    templates,
)

from ._deps import SessionDep, Agent, NotionSetup

logger = logging.getLogger(__name__)


async def _notion_status_ctx(setup: NotionSetup) -> dict[str, Any]:
    """Build template context for notion_status.html fragment."""
    settings = setup.settings
    connected = settings.feature_notion and bool(settings.notion_token)
    ctx: dict = {"connected": connected, "notion_error": None}
    if not connected:
        stored = await setup.settings_store.get_all()
        ctx["cleanup_pending"] = stored.get("notion_cleanup_pending") is True
        ctx["notion_pending"] = bool(stored.get("feature_notion") and stored.get("notion_token"))
        return ctx

    # Mask token for display
    token = settings.notion_token
    if len(token) > 8:
        ctx["notion_token_masked"] = token[:7] + "..." + token[-4:]
    else:
        ctx["notion_token_masked"] = "****"  # noqa: S105

    notion_store = setup.store
    try:
        stats = await notion_store.get_page_stats()
        ctx["page_count"] = stats["cnt"]
        ctx["last_sync"] = stats["last_sync"]
    except Exception:
        logger.warning("Failed to fetch notion page count")

    try:
        rows = await notion_store.get_embedding_stats()
        for row in rows:
            if row["chunk_level"] == 1:
                ctx["chunk_count"] = row["cnt"]
            elif row["chunk_level"] == 0:
                ctx["summary_count"] = row["cnt"]
    except Exception:
        logger.warning("Failed to fetch notion chunk count")

    return ctx


@router.get("/api/notion/status", response_class=HTMLResponse)
async def notion_status(request: Request, auth: SessionDep, setup: NotionSetup) -> Response:
    """Return Notion connection status fragment."""
    user = _get_session_user(request, auth)
    if user is None:
        return Response(status_code=401, headers={"HX-Redirect": "/ui/login"})

    ctx = await _notion_status_ctx(setup)
    return templates.TemplateResponse(
        request,
        "fragments/notion_status.html",
        ctx,
    )


@router.post("/api/notion/connect", response_class=HTMLResponse)
async def notion_connect(
    request: Request,
    auth: SessionDep,
    setup: NotionSetup,
    token: str = Form(...),
) -> Response:
    """Validate and persist the connection for the next startup."""
    _user, error = await _require_admin(request, auth)
    if error:
        return error

    token = token.strip()
    if not token:
        return templates.TemplateResponse(
            request,
            "fragments/notion_status.html",
            {"connected": False, "notion_error": "Token darf nicht leer sein."},
        )

    async with setup.lock:
        return await _connect(request, setup, token)


async def _connect(request: Request, setup: NotionSetup, token: str) -> Response:
    ctx = await _notion_status_ctx(setup)
    if ctx.get("cleanup_pending") or ctx.get("notion_pending"):
        return templates.TemplateResponse(request, "fragments/notion_status.html", ctx)
    if ctx["connected"]:
        ctx["notion_error"] = "Bitte zuerst die aktive Notion-Verbindung trennen."
        return templates.TemplateResponse(request, "fragments/notion_status.html", ctx)

    # Test connection before persisting
    from ...sync.notion import NotionSync

    test_sync = NotionSync(setup.store, token)
    try:
        ok, message = await test_sync.test_connection()
    finally:
        await test_sync.close()
    if not ok:
        return templates.TemplateResponse(
            request,
            "fragments/notion_status.html",
            {"connected": False, "notion_error": message},
        )

    # Persist settings
    try:
        await setup.settings_store.enable_notion(token)
    except (ValueError, OSError, RuntimeError) as exc:
        logger.error("Failed to save Notion configuration: %s", type(exc).__name__)
        return templates.TemplateResponse(
            request,
            "fragments/notion_status.html",
            {
                "connected": False,
                "notion_error": "Speichern fehlgeschlagen. Details siehe Logs.",
            },
        )

    return templates.TemplateResponse(
        request,
        "fragments/notion_status.html",
        {"connected": False, "notion_pending": True},
    )


@router.post("/api/notion/disconnect", response_class=HTMLResponse)
async def notion_disconnect(request: Request, auth: SessionDep, setup: NotionSetup) -> Response:
    """Remove Notion token and clear all synced data."""
    _user, error = await _require_admin(request, auth)
    if error:
        return error

    async with setup.lock:
        try:
            await setup.settings_store.disable_notion()
        except (RuntimeError, OSError) as exc:
            logger.error("Notion deactivation failed: %s", type(exc).__name__)
            return templates.TemplateResponse(
                request,
                "fragments/notion_status.html",
                {"notion_error": "Deaktivierung fehlgeschlagen. Bitte erneut versuchen.", "disconnect_failed": True},
            )
        try:
            await setup.stop_and_clear()
        except (RuntimeError, OSError) as exc:
            logger.error("Notion cleanup failed: %s", type(exc).__name__)
            return templates.TemplateResponse(
                request,
                "fragments/notion_status.html",
                {"cleanup_pending": True},
            )
    return templates.TemplateResponse(request, "fragments/notion_status.html", {"connected": False})


async def _trigger(request: Request, setup: NotionSetup, *, reembed: bool) -> Response:
    jobs = setup.jobs
    error = None
    if not jobs:
        error = "Notion Sync nicht verfuegbar."
    elif not jobs.start(reembed=reembed):
        error = "Sync laeuft bereits."
    ctx = await _notion_status_ctx(setup)
    ctx["notion_error"] = error
    return templates.TemplateResponse(request, "fragments/notion_status.html", ctx)


@router.post("/api/notion/sync", response_class=HTMLResponse)
async def notion_sync_trigger(request: Request, auth: SessionDep, setup: NotionSetup) -> Response:
    """Trigger a manual Notion sync + embed in the background."""
    _user, error = await _require_admin(request, auth)
    if error:
        return error

    return await _trigger(request, setup, reembed=False)


@router.post("/api/notion/reembed", response_class=HTMLResponse)
async def notion_force_reembed(request: Request, auth: SessionDep, setup: NotionSetup) -> Response:
    """Force re-embedding of all Notion pages (e.g. after model/prefix change)."""
    _user, error = await _require_admin(request, auth)
    if error:
        return error

    return await _trigger(request, setup, reembed=True)


@router.post("/api/notion/search", response_model=None)
async def notion_search(
    request: Request, auth: SessionDep, agent: Agent, query: str = Form(...)
) -> Response | dict[str, Any]:
    """Direct Notion search (bypasses LLM tool selection)."""
    _user, error = await _require_auth_and_csrf(request, auth)
    if error:
        return error

    retriever = agent.notion_retriever
    if not retriever:
        return JSONResponse(
            status_code=404,
            content={"error": "Notion not configured"},
        )

    results = await retriever.search(query, max_results=5)
    return {"results": results}
