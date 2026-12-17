# SPDX-License-Identifier: AGPL-3.0-only
"""Notion RAG routes: status, connect, disconnect, sync, search."""

import asyncio
import logging
from typing import Any

from fastapi import Form, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse

from ...config import apply_overrides
from ._core import (
    _get_session_user,
    _require_admin,
    _require_auth_and_csrf,
    router,
    templates,
)

logger = logging.getLogger(__name__)


async def _notion_status_ctx(request: Request) -> dict[str, Any]:
    """Build template context for notion_status.html fragment."""
    settings = request.app.state.settings
    connected = settings.feature_notion and bool(settings.notion_token)
    ctx: dict = {"connected": connected, "notion_error": None}
    if not connected:
        stored = await request.app.state.settings_store.get_all()
        ctx["notion_pending"] = bool(stored.get("feature_notion") and stored.get("notion_token"))
        return ctx

    # Mask token for display
    token = settings.notion_token
    if len(token) > 8:
        ctx["notion_token_masked"] = token[:7] + "..." + token[-4:]
    else:
        ctx["notion_token_masked"] = "****"  # noqa: S105

    notion_store = request.app.state.notion_store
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
async def notion_status(request: Request) -> Response:
    """Return Notion connection status fragment."""
    user = _get_session_user(request)
    if user is None:
        return Response(status_code=401, headers={"HX-Redirect": "/ui/login"})

    ctx = await _notion_status_ctx(request)
    return templates.TemplateResponse(
        request,
        "fragments/notion_status.html",
        ctx,
    )


@router.post("/api/notion/connect", response_class=HTMLResponse)
async def notion_connect(
    request: Request,
    token: str = Form(...),
) -> Response:
    """Validate and persist the connection for the next startup."""
    _user, error = await _require_admin(request)
    if error:
        return error

    token = token.strip()
    if not token:
        return templates.TemplateResponse(
            request,
            "fragments/notion_status.html",
            {"connected": False, "notion_error": "Token darf nicht leer sein."},
        )

    settings = request.app.state.settings
    if settings.feature_notion and settings.notion_token:
        ctx = await _notion_status_ctx(request)
        ctx["notion_error"] = "Bitte zuerst die aktive Notion-Verbindung trennen."
        return templates.TemplateResponse(request, "fragments/notion_status.html", ctx)

    # Test connection before persisting
    from ...sync.notion import NotionSync

    test_sync = NotionSync(request.app.state.pool, token)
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
    settings_store = request.app.state.settings_store
    try:
        await settings_store.enable_notion(token)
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
async def notion_disconnect(request: Request) -> Response:
    """Remove Notion token and clear all synced data."""
    _user, error = await _require_admin(request)
    if error:
        return error

    settings_store = request.app.state.settings_store

    # Delete settings
    for key in ("notion_token", "feature_notion"):
        await settings_store.delete(key)

    # Revert settings
    new_settings = apply_overrides(
        request.app.state.settings,
        {"notion_token": "", "feature_notion": False},
    )
    request.app.state.settings = new_settings

    # Remove scheduler job
    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler and scheduler.get_job("notion_sync"):
        scheduler.remove_job("notion_sync")

    # Clear data
    try:
        await request.app.state.notion_store.clear_all()
    except Exception:
        logger.exception("Failed to clear Notion data on disconnect")

    # Wait for any in-flight sync, then close embedder/summarizer
    async with _notion_sync_lock:
        old_embedder = getattr(request.app.state, "ollama_embedder", None)
        if old_embedder:
            await old_embedder.close()
        old_summarizer = getattr(request.app.state, "notion_summarizer", None)
        if old_summarizer:
            await old_summarizer.close()
    request.app.state.ollama_embedder = None
    request.app.state.notion_summarizer = None
    request.app.state.notion_sync = None
    request.app.state.notion_embedder = None
    request.app.state.notion_retriever = None

    agent = getattr(request.app.state, "agent", None)
    if agent:
        agent.notion_retriever = None
        agent._ctx.notion_retriever = None

    return templates.TemplateResponse(
        request,
        "fragments/notion_status.html",
        {"connected": False, "notion_error": None},
    )


_notion_sync_lock = asyncio.Lock()


@router.post("/api/notion/sync", response_class=HTMLResponse)
async def notion_sync_trigger(request: Request) -> Response:
    """Trigger a manual Notion sync + embed in the background."""
    _user, error = await _require_admin(request)
    if error:
        return error

    notion_sync = getattr(request.app.state, "notion_sync", None)
    notion_embedder = getattr(request.app.state, "notion_embedder", None)
    if not notion_sync:
        ctx = await _notion_status_ctx(request)
        ctx["notion_error"] = "Notion Sync nicht verfuegbar."
        return templates.TemplateResponse(
            request,
            "fragments/notion_status.html",
            ctx,
        )

    if _notion_sync_lock.locked():
        ctx = await _notion_status_ctx(request)
        ctx["notion_error"] = "Sync laeuft bereits."
        return templates.TemplateResponse(
            request,
            "fragments/notion_status.html",
            ctx,
        )

    async def _run_sync() -> None:
        async with _notion_sync_lock:
            try:
                await notion_sync.sync_all()
                if notion_embedder:
                    await notion_embedder.embed_pending()
            except Exception:
                logger.exception("Manual Notion sync failed")

    asyncio.create_task(_run_sync())

    ctx = await _notion_status_ctx(request)
    return templates.TemplateResponse(
        request,
        "fragments/notion_status.html",
        ctx,
    )


@router.post("/api/notion/reembed", response_class=HTMLResponse)
async def notion_force_reembed(request: Request) -> Response:
    """Force re-embedding of all Notion pages (e.g. after model/prefix change)."""
    _user, error = await _require_admin(request)
    if error:
        return error

    notion_embedder = getattr(request.app.state, "notion_embedder", None)
    if not notion_embedder:
        ctx = await _notion_status_ctx(request)
        ctx["notion_error"] = "Notion Embedder nicht verfuegbar."
        return templates.TemplateResponse(
            request,
            "fragments/notion_status.html",
            ctx,
        )

    if _notion_sync_lock.locked():
        ctx = await _notion_status_ctx(request)
        ctx["notion_error"] = "Sync laeuft bereits."
        return templates.TemplateResponse(
            request,
            "fragments/notion_status.html",
            ctx,
        )

    async def _run_reembed() -> None:
        async with _notion_sync_lock:
            try:
                count = await notion_embedder.force_reembed()
                logger.info("Force re-embed: marked %d pages", count)
                await notion_embedder.embed_pending()
            except Exception:
                logger.exception("Force re-embed failed")

    asyncio.create_task(_run_reembed())

    ctx = await _notion_status_ctx(request)
    return templates.TemplateResponse(
        request,
        "fragments/notion_status.html",
        ctx,
    )


@router.post("/api/notion/search", response_model=None)
async def notion_search(request: Request, query: str = Form(...)) -> Response | dict[str, Any]:
    """Direct Notion search (bypasses LLM tool selection)."""
    _user, error = await _require_auth_and_csrf(request)
    if error:
        return error

    retriever = getattr(request.app.state, "notion_retriever", None)
    if not retriever:
        return JSONResponse(
            status_code=404,
            content={"error": "Notion not configured"},
        )

    results = await retriever.search(query, max_results=5)
    return {"results": results}
