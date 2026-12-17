# SPDX-License-Identifier: AGPL-3.0-only
"""Chat routes: page, history, send, stream, clear."""

import json
import logging
from collections.abc import AsyncGenerator
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

import structlog
from fastapi import Form, Query, Request, Response
from fastapi.responses import HTMLResponse, StreamingResponse

from ...metrics import ACTIVE_SSE
from ..triggers import is_niles_trigger, strip_trigger
from ._core import (
    _CHAT_PAGE_SIZE,
    _ensure_csrf_cookie,
    _get_session_user,
    _require_auth_and_csrf,
    _require_auth_page,
    _resolve_active_chat,
    _resolve_channel,
    router,
    templates,
)

if TYPE_CHECKING:
    from ...actions.notion import NotionRetriever
    from ...actions.whatsapp import WhatsAppAction

logger = logging.getLogger(__name__)


async def _fetch_wa_history(
    whatsapp_action: WhatsAppAction,
    phone: str,
    instance: str,
    limit: int = 20,
    offset: int = 0,
) -> tuple[list[dict[str, Any]], bool]:
    """Fetch WhatsApp self-chat history from Evolution API.

    Returns (messages, has_more) in the same format as
    ``ConversationHistory.get_recent()``.

    Role detection uses the Niles trigger phrases: messages starting with
    "Hey Niles" etc. are attributed to the user; everything else (replies,
    briefings) is shown as assistant messages.
    """
    jid = f"{phone}@s.whatsapp.net"
    raw = await whatsapp_action.fetch_messages(jid, instance=instance)

    # Convert to UI format (raw is sorted oldest-first)
    all_msgs: list[dict] = []
    for msg in raw:
        text = msg.get("text", "")
        if not text:
            continue

        if is_niles_trigger(text):
            role = "user"
            content = strip_trigger(text) or text
        else:
            role = "assistant"
            content = text

        ts = msg.get("timestamp", 0)
        timestamp = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat() if ts else ""
        all_msgs.append({"role": role, "content": content, "timestamp": timestamp})

    # Pagination: slice from the end (most recent) like get_recent()
    total = len(all_msgs)
    if offset >= total:
        return [], False
    end = total - offset
    start = max(end - limit, 0)
    page = all_msgs[start:end]
    has_more = start > 0
    return page, has_more


@router.get("/chat", response_class=HTMLResponse)
async def chat_page(
    request: Request,
    channel: str = Query(default="web"),
    chat: str = Query(default=""),
) -> Response:
    """Chat page with channel selection and per-user conversation history."""
    user, error = await _require_auth_page(request)
    if error:
        return error
    assert user is not None

    wa_store = getattr(request.app.state, "wa_store", None)
    chat_store = request.app.state.chat_store

    # Fetch session once, reuse for channel resolution and tab visibility
    wa_session = None
    if wa_store:
        wa_session = await wa_store.get_session(user["uid"])

    settings = request.app.state.settings
    signal_phone = settings.signal_phone_number if settings.signal_api_url else ""
    chat_id, readonly = await _resolve_channel(
        user, channel, wa_store, wa_session, signal_phone=signal_phone, chat_store=chat_store, chat_param=chat
    )

    # Sidebar: the user's web chats, with the active one highlighted.
    chats = await chat_store.list_for_user(user["uid"])
    active_chat = chat_id if channel == "web" else ""

    # WhatsApp: fetch from Evolution API (source of truth for WA messages)
    if channel == "whatsapp" and wa_session and wa_session.get("phone_number"):
        whatsapp_action = request.app.state.whatsapp_action
        messages, has_more = await _fetch_wa_history(
            whatsapp_action,
            wa_session["phone_number"],
            wa_session["instance_name"],
            limit=_CHAT_PAGE_SIZE,
        )
    else:
        history = request.app.state.history
        messages = await history.get_recent(chat_id, limit=_CHAT_PAGE_SIZE)
        has_more = len(messages) == _CHAT_PAGE_SIZE

    # Determine available channels. WhatsApp runs in the background but its
    # read-only self-chat log is intentionally not surfaced as a web tab.
    available_channels = [("web", "Web-Chat")]
    if signal_phone:
        available_channels.append(("signal", "Signal"))

    response = templates.TemplateResponse(
        request,
        "chat.html",
        {
            "messages": messages,
            "has_more": has_more,
            "next_offset": _CHAT_PAGE_SIZE,
            "active_page": "chat",
            "user": user,
            "channel": channel if not readonly or channel in ("whatsapp", "signal") else "web",
            "readonly": readonly,
            "chats": chats,
            "active_chat": active_chat,
            "available_channels": available_channels,
            "vikunja_url": settings.vikunja_public_url or "",
            "feature_search": settings.feature_search,
            "feature_notion": settings.feature_notion and bool(getattr(request.app.state, "notion_retriever", None)),
        },
    )
    _ensure_csrf_cookie(request, response)
    return response


@router.get("/api/chat/history", response_class=HTMLResponse)
async def chat_history(
    request: Request,
    offset: int = Query(default=0, ge=0),
    channel: str = Query(default="web"),
    chat: str = Query(default=""),
) -> Response:
    """Load older chat messages (pagination), channel-aware."""
    user = _get_session_user(request)
    if user is None:
        return Response(status_code=401, headers={"HX-Redirect": "/ui/login"})

    wa_store = getattr(request.app.state, "wa_store", None)

    # WhatsApp: fetch from Evolution API with pagination
    if channel == "whatsapp" and wa_store:
        wa_session = await wa_store.get_session(user["uid"])
        if wa_session and wa_session.get("phone_number"):
            whatsapp_action = request.app.state.whatsapp_action
            messages, has_more = await _fetch_wa_history(
                whatsapp_action,
                wa_session["phone_number"],
                wa_session["instance_name"],
                limit=_CHAT_PAGE_SIZE,
                offset=offset,
            )
        else:
            messages, has_more = [], False
    else:
        chat_store = request.app.state.chat_store
        chat_id, _readonly = await _resolve_channel(user, channel, wa_store, chat_store=chat_store, chat_param=chat)
        history = request.app.state.history
        messages = await history.get_recent(chat_id, limit=_CHAT_PAGE_SIZE, offset=offset)
        has_more = len(messages) == _CHAT_PAGE_SIZE
    return templates.TemplateResponse(
        request,
        "fragments/history.html",
        {
            "messages": messages,
            "has_more": has_more,
            "next_offset": offset + _CHAT_PAGE_SIZE,
            "user": user,
            "channel": channel,
            "chat": chat,
        },
    )


@router.post("/api/chat", response_class=HTMLResponse)
async def chat_send(
    request: Request,
    message: str = Form(...),
    web_search: bool = Form(default=True),
    chat: str = Form(default=""),
) -> Response:
    """Process a chat message, return HTML fragment with user + assistant bubbles."""
    user, error = await _require_auth_and_csrf(request)
    if error:
        return error
    assert user is not None

    if len(message) > 2000:
        return Response(status_code=400, content="Nachricht zu lang (max. 2000 Zeichen).")

    chat_store = request.app.state.chat_store
    chat_id = await _resolve_active_chat(chat_store, user, chat)
    await chat_store.maybe_set_title(user["uid"], chat_id, message)
    project_instructions = await request.app.state.project_store.instructions_for_chat(chat_id)
    structlog.contextvars.bind_contextvars(chat_id=chat_id, source="web")
    agent = request.app.state.agent
    # ISO timestamp for client-side local-time formatting
    now = datetime.now(timezone.utc).isoformat()
    event = {
        "type": "web",
        "from": chat_id,
        "content": message,
        "metadata": {
            "web_search": request.app.state.settings.feature_search and web_search,
            "project_instructions": project_instructions,
        },
    }

    try:
        response_text = await agent.process_event(event)
    except Exception:
        logger.exception("Agent error processing web chat message")
        response_text = "Entschuldigung, es ist ein Fehler aufgetreten. Bitte versuche es erneut."

    await chat_store.touch(chat_id)

    return templates.TemplateResponse(
        request,
        "fragments/message.html",
        {
            "user_message": message,
            "assistant_message": response_text,
            "user_timestamp": now,
            "assistant_timestamp": datetime.now(timezone.utc).isoformat(),
            "user": user,
        },
    )


async def _enrich_with_notion_context(message: str, retriever: NotionRetriever) -> str:
    """Prepend Notion RAG context to the user message (or a no-results note)."""
    results = await retriever.search(message, max_results=5)
    if not results:
        return (
            "[Notion-Kontext]\n"
            "Keine relevanten Inhalte im Notion-Wissensspeicher "
            "gefunden. Teile dem Benutzer mit, dass zu seiner Frage "
            "keine passenden Notion-Seiten vorhanden sind.\n\n"
            f"[Frage]\n{message}"
        )

    context_parts = [
        "[Notion-Kontext]\n"
        "Die folgenden Abschnitte stammen aus deinem "
        "Notion-Wissensspeicher (sortiert nach Relevanz). "
        "Nutze sie, um die Frage zu beantworten."
    ]
    for i, r in enumerate(results):
        score = r.get("similarity", 0)
        title = r["page_title"]
        url = r["page_url"]
        chunk = r["chunk_text"]
        # Strip the [breadcrumb > heading] prefix for cleaner presentation.
        heading = ""
        if chunk.startswith("["):
            bracket_end = chunk.find("] ")
            if bracket_end > 0:
                heading = chunk[1:bracket_end]
                chunk = chunk[bracket_end + 2 :]
        source_line = f"Quelle: [{title}]({url})"
        if heading and heading != title:
            source_line += f"\nAbschnitt: {heading}"
        context_parts.append(f"{source_line}\nRelevanz: {score:.0%}\n{chunk}")
        logger.info(
            "Notion RAG result #%d: %s (%.0f%%) — %.80s",
            i + 1,
            title,
            score * 100,
            chunk[:80],
        )
    context_parts.append(f"[Frage]\n{message}")
    return "\n\n".join(context_parts)


@router.post("/api/chat/stream")
async def chat_stream(
    request: Request,
    message: str = Form(...),
    web_search: bool = Form(default=True),
    notion_search: bool = Form(default=False),
    chat: str = Form(default=""),
) -> Response:
    """Process a chat message via SSE streaming.

    Uses fetch+ReadableStream on the client (not EventSource), so native SSE
    reconnect semantics (retry/last-event-id) don't apply.  A dropped
    connection simply ends the stream; the user re-sends if needed.
    """
    user, error = await _require_auth_and_csrf(request)
    if error:
        return error
    assert user is not None

    if len(message) > 2000:
        return Response(status_code=400, content="Nachricht zu lang (max. 2000 Zeichen).")

    # Server-side guard: ignore client flags when features are globally disabled.
    settings = request.app.state.settings
    if not settings.feature_notion:
        notion_search = False

    # Notion context injection (deterministic, bypasses LLM tool selection).
    enriched_message = message
    if notion_search:
        retriever = getattr(request.app.state, "notion_retriever", None)
        if retriever:
            enriched_message = await _enrich_with_notion_context(message, retriever)

    chat_store = request.app.state.chat_store
    chat_id = await _resolve_active_chat(chat_store, user, chat)
    await chat_store.maybe_set_title(user["uid"], chat_id, message)
    project_instructions = await request.app.state.project_store.instructions_for_chat(chat_id)
    structlog.contextvars.bind_contextvars(chat_id=chat_id, source="web")
    agent = request.app.state.agent
    event = {
        "type": "web",
        "from": chat_id,
        "content": enriched_message,
        "metadata": {
            "web_search": settings.feature_search and web_search,
            "notion_search": notion_search,
            "original_message": message,
            "project_instructions": project_instructions,
        },
    }

    async def event_generator() -> AsyncGenerator[str, None]:
        shutdown_event = getattr(request.app.state, "shutdown_event", None)
        ACTIVE_SSE.inc()
        try:
            async for item in agent.process_event_stream(event):
                # Best-effort drain: checked between LLM responses.
                # During active inference (10-30s with local models) the
                # connection stays open until the current chunk completes.
                if shutdown_event and shutdown_event.is_set():
                    yield f"data: {json.dumps({'type': 'done'})}\n\n"
                    return
                data = json.dumps(item, ensure_ascii=False)
                yield f"data: {data}\n\n"
            await chat_store.touch(chat_id)
        except Exception:
            logger.exception("Agent streaming error")
            err = json.dumps({"type": "chunk", "text": "Entschuldigung, ein Fehler ist aufgetreten."})
            yield f"data: {err}\n\n"
            yield f"data: {json.dumps({'type': 'done'})}\n\n"
        finally:
            ACTIVE_SSE.dec()

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache"},
    )


@router.post("/api/chat/clear", response_class=HTMLResponse)
async def chat_clear(request: Request, chat: str = Form(...)) -> Response:
    """Archive the active chat (soft-delete), then reload onto another chat."""
    user, error = await _require_auth_and_csrf(request)
    if error:
        return error
    assert user is not None

    chat_store = request.app.state.chat_store
    await chat_store.archive(user["uid"], chat)
    return HTMLResponse("", headers={"HX-Redirect": "/ui/chat"})


@router.post("/api/chats", response_class=HTMLResponse)
async def chat_create(request: Request, project: str = Form(default="")) -> Response:
    """Create a new empty chat (optionally inside a project) and switch to it."""
    user, error = await _require_auth_and_csrf(request)
    if error:
        return error
    assert user is not None

    chat_store = request.app.state.chat_store
    # Only honor project assignment when the project belongs to the user.
    project_id = None
    if project:
        owned = await request.app.state.project_store.get(user["uid"], project)
        project_id = owned["id"] if owned else None
    chat_id = await chat_store.create(user["uid"], project_id=project_id)
    return HTMLResponse("", headers={"HX-Redirect": f"/ui/chat?chat={chat_id}"})


@router.post("/api/chats/{chat_id}/move", response_class=HTMLResponse)
async def chat_move(request: Request, chat_id: str, project: str = Form(default="")) -> Response:
    """Move a chat into a project (or out, when project is empty)."""
    user, error = await _require_auth_and_csrf(request)
    if error:
        return error
    assert user is not None

    project_id = None
    if project:
        owned = await request.app.state.project_store.get(user["uid"], project)
        if owned is None:
            return Response(status_code=404, content="Projekt nicht gefunden.")
        project_id = owned["id"]
    await request.app.state.chat_store.set_project(user["uid"], chat_id, project_id)
    return HTMLResponse("", headers={"HX-Redirect": "/ui/chat?chat=" + chat_id})


def _render_chat_list(request: Request, user: dict, chats: list, active_chat: str) -> Response:
    """Render the sidebar chat-list fragment."""
    return templates.TemplateResponse(
        request,
        "fragments/chat_list.html",
        {"chats": chats, "active_chat": active_chat, "user": user},
    )


@router.patch("/api/chats/{chat_id}", response_class=HTMLResponse)
async def chat_rename(request: Request, chat_id: str, title: str = Form(...)) -> Response:
    """Rename a chat; returns the refreshed sidebar list."""
    user, error = await _require_auth_and_csrf(request)
    if error:
        return error
    assert user is not None

    chat_store = request.app.state.chat_store
    await chat_store.rename(user["uid"], chat_id, title)
    chats = await chat_store.list_for_user(user["uid"])
    return _render_chat_list(request, user, chats, chat_id)


@router.post("/api/chats/{chat_id}/archive", response_class=HTMLResponse)
async def chat_archive(request: Request, chat_id: str) -> Response:
    """Archive a chat (soft-delete) from the sidebar, then reload."""
    user, error = await _require_auth_and_csrf(request)
    if error:
        return error
    assert user is not None

    chat_store = request.app.state.chat_store
    await chat_store.archive(user["uid"], chat_id)
    return HTMLResponse("", headers={"HX-Redirect": "/ui/chat"})
