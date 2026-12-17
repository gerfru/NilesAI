# SPDX-License-Identifier: AGPL-3.0-only
"""Chat routes: page, history, send, stream, clear."""

import json
import logging
from collections.abc import AsyncGenerator
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Annotated

import structlog
from fastapi import Form, Query, Request, Response
from fastapi.responses import HTMLResponse, PlainTextResponse, StreamingResponse

from ...answer_sources import safe_sources
from ...chat_store import ProjectUnavailable
from ...metrics import ACTIVE_SSE
from ...types import AnswerSource, ConversationMessage
from ..triggers import is_niles_trigger, strip_trigger
from ._core import (
    _CHAT_PAGE_SIZE,
    _ensure_csrf_cookie,
    _get_session_user,
    _mutation_response,
    _require_auth_and_csrf,
    _require_auth_page,
    _resolve_active_chat,
    _resolve_channel,
    _workspace_action,
    _workspace_context,
    router,
    templates,
)
from ._deps import (
    SessionDep,
    ActiveSettings,
    Agent,
    Chats,
    History,
    Projects,
    ShutdownEvent,
    WhatsAppService,
    WhatsAppSessions,
    WorkspaceDep,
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
) -> tuple[list[ConversationMessage], bool]:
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
    all_msgs: list[ConversationMessage] = []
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
    auth: SessionDep,
    workspace: WorkspaceDep,
    history: History,
    wa_store: WhatsAppSessions,
    whatsapp_action: WhatsAppService,
    channel: str = "web",
    chat: str = "",
) -> Response:
    """Chat page with channel selection and per-user conversation history."""
    user, error = await _require_auth_page(request, auth)
    if error:
        return error
    assert user is not None

    # Fetch session once, reuse for channel resolution and tab visibility
    wa_session = None
    if wa_store:
        wa_session = await wa_store.get_session(user["uid"])

    settings = workspace.settings
    signal_phone = settings.signal_phone_number if settings.signal_api_url else ""
    chat_id, readonly = await _resolve_channel(user, channel, wa_store, wa_session, signal_phone=signal_phone)
    context = await _workspace_context(
        workspace,
        user,
        active_chat="" if readonly else chat,
        channel=channel if readonly else "web",
        readonly=readonly,
        select_default=True,
    )
    if not readonly:
        if context["current_chat"] is None:
            return HTMLResponse(
                '<html lang="de"><main><h1>Chat nicht gefunden.</h1><a href="/ui/chat">Zu den Chats</a></main></html>',
                404,
            )
        chat_id = context["active_chat"]

    # WhatsApp: fetch from Evolution API (source of truth for WA messages)
    if channel == "whatsapp" and wa_session and (wa_phone := wa_session.get("phone_number")):
        messages, has_more = await _fetch_wa_history(
            whatsapp_action,
            wa_phone,
            wa_session["instance_name"],
            limit=_CHAT_PAGE_SIZE,
        )
    else:
        messages = await history.get_recent(chat_id, limit=_CHAT_PAGE_SIZE, user_id=None if readonly else user["uid"])
        has_more = len(messages) == _CHAT_PAGE_SIZE

    response = templates.TemplateResponse(
        request,
        "chat.html",
        {
            "messages": messages,
            "has_more": has_more,
            "next_offset": _CHAT_PAGE_SIZE,
            "active_page": "chat",
            **context,
        },
    )
    _ensure_csrf_cookie(request, response)
    return response


@router.get("/api/chat/history", response_class=HTMLResponse)
async def chat_history(
    request: Request,
    auth: SessionDep,
    settings: ActiveSettings,
    chat_store: Chats,
    history: History,
    wa_store: WhatsAppSessions,
    whatsapp_action: WhatsAppService,
    offset: Annotated[int, Query(ge=0)] = 0,
    channel: str = "web",
    chat: str = "",
) -> Response:
    """Load older chat messages (pagination), channel-aware."""
    user = _get_session_user(request, auth)
    if user is None:
        return Response(status_code=401, headers={"HX-Redirect": "/ui/login"})

    # WhatsApp: fetch from Evolution API with pagination
    if channel == "whatsapp" and wa_store:
        wa_session = await wa_store.get_session(user["uid"])
        if wa_session and (wa_phone := wa_session.get("phone_number")):
            messages, has_more = await _fetch_wa_history(
                whatsapp_action,
                wa_phone,
                wa_session["instance_name"],
                limit=_CHAT_PAGE_SIZE,
                offset=offset,
            )
        else:
            messages, has_more = [], False
    else:
        phone = settings.signal_phone_number if settings.signal_api_url else ""
        chat_id, _readonly = await _resolve_channel(
            user, channel, wa_store, signal_phone=phone, chat_store=chat_store, chat_param=chat
        )
        if not chat_id:
            return PlainTextResponse("Chat nicht gefunden.", 404)
        messages = await history.get_recent(
            chat_id, limit=_CHAT_PAGE_SIZE, offset=offset, user_id=None if _readonly else user["uid"]
        )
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


async def _prepare_send(
    request: Request, store: Chats, user: dict, message: str, chat: str, expected: str, project: str = ""
) -> tuple[str, str] | Response:
    if not message.strip() or len(message) > 2000:
        return PlainTextResponse("Bitte eine Nachricht mit maximal 2000 Zeichen eingeben.", 400)
    form = await request.form()
    if "project" in form and not project:
        return PlainTextResponse("Projekt nicht gefunden.", 404)
    if "expected" in form and not expected:
        return PlainTextResponse("Bitte die Projektzuordnung bestätigen.", 409)
    if any(len(form.getlist(key)) > 1 for key in ("chat", "project", "expected")):
        return PlainTextResponse("Bitte nur ein Ziel auswählen.", 400)
    if (chat and project) or (expected and not chat) or (_workspace_action(request) and not (project or expected)):
        return PlainTextResponse("Bitte ein eindeutiges Ziel auswählen.", 400)

    uid = user["uid"]
    if project:
        try:
            chat = await store.create(uid, project_id=project)
        except ProjectUnavailable:
            return PlainTextResponse("Projekt nicht gefunden.", 404)
        expected = project
    elif not chat:
        chat = await _resolve_active_chat(store, user, None)
    context = await store.send_context(uid, chat)
    headers = {"X-Chat-ID": chat} if project else {}
    if context is None:
        return PlainTextResponse("Chat oder Projekt nicht gefunden.", 404, headers=headers)
    assigned, instructions = context
    if expected and expected != (assigned or "none"):
        return PlainTextResponse("Projektzuordnung geändert. Bitte Ziel erneut wählen.", 409, headers=headers)
    await store.maybe_set_title(uid, chat, message)
    return chat, instructions


@router.post("/api/chat", response_class=HTMLResponse)
async def chat_send(
    request: Request,
    auth: SessionDep,
    chat_store: Chats,
    agent: Agent,
    settings: ActiveSettings,
    message: Annotated[str, Form()] = "",
    web_search: Annotated[bool, Form()] = True,
    chat: Annotated[str, Form()] = "",
    expected: Annotated[str, Form()] = "",
    project: Annotated[str, Form()] = "",
) -> Response:
    """Process a chat message, return HTML fragment with user + assistant bubbles."""
    user, error = await _require_auth_and_csrf(request, auth)
    if error:
        return error
    assert user is not None

    if project:
        return PlainTextResponse("Neue Projektchats bitte im Projekt starten.", 400)
    prepared = await _prepare_send(request, chat_store, user, message, chat, expected)
    if isinstance(prepared, Response):
        return prepared
    chat_id, project_instructions = prepared
    structlog.contextvars.bind_contextvars(chat_id=chat_id, source="web")
    # ISO timestamp for client-side local-time formatting
    now = datetime.now(timezone.utc).isoformat()
    event = {
        "type": "web",
        "from": chat_id,
        "content": message,
        "metadata": {
            "web_search": settings.feature_search and web_search,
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
            "sources": event.get("response_sources"),
            "user_timestamp": now,
            "assistant_timestamp": datetime.now(timezone.utc).isoformat(),
            "user": user,
        },
    )


async def _enrich_with_notion_context(message: str, retriever: NotionRetriever) -> tuple[str, list[AnswerSource]]:
    """Prepend Notion RAG context to the user message (or a no-results note)."""
    results = await retriever.search(message, max_results=5)
    if not results:
        return (
            "[Notion-Kontext]\n"
            "Keine relevanten Inhalte im Notion-Wissensspeicher "
            "gefunden. Teile dem Benutzer mit, dass zu seiner Frage "
            "keine passenden Notion-Seiten vorhanden sind.\n\n"
            f"[Frage]\n{message}",
            [],
        )

    context_parts = [
        "[Notion-Kontext]\n"
        "Die folgenden Abschnitte stammen aus deinem "
        "Notion-Wissensspeicher (sortiert nach Relevanz). "
        "Nutze sie, um die Frage zu beantworten."
    ]
    for r in results:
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
    context_parts.append(f"[Frage]\n{message}")
    sources = safe_sources([{"kind": "notion", "title": r["page_title"], "url": r["page_url"]} for r in results])
    return "\n\n".join(context_parts), sources


@router.post("/api/chat/stream")
async def chat_stream(
    request: Request,
    auth: SessionDep,
    chat_store: Chats,
    agent: Agent,
    settings: ActiveSettings,
    history: History,
    shutdown_event: ShutdownEvent,
    message: Annotated[str, Form()] = "",
    web_search: Annotated[bool, Form()] = True,
    notion_search: Annotated[bool, Form()] = False,
    chat: Annotated[str, Form()] = "",
    expected: Annotated[str, Form()] = "",
    project: Annotated[str, Form()] = "",
) -> Response:
    """Process a chat message via SSE streaming.

    Uses fetch+ReadableStream on the client (not EventSource), so native SSE
    reconnect semantics (retry/last-event-id) don't apply.  A dropped
    connection simply ends the stream; the user re-sends if needed.
    """
    user, error = await _require_auth_and_csrf(request, auth)
    if error:
        return error
    assert user is not None

    prepared = await _prepare_send(request, chat_store, user, message, chat, expected, project)
    if isinstance(prepared, Response):
        return prepared
    chat_id, project_instructions = prepared

    # Server-side guard: ignore client flags when features are globally disabled.
    if not settings.feature_notion:
        notion_search = False

    structlog.contextvars.bind_contextvars(chat_id=chat_id, source="web")
    event: dict = {
        "type": "web",
        "from": chat_id,
        "content": message,
        "metadata": {
            "web_search": settings.feature_search and web_search,
            "notion_search": notion_search,
            "original_message": message,
            "project_instructions": project_instructions,
        },
    }

    async def event_generator() -> AsyncGenerator[str, None]:
        interrupted = 'data: {"type":"error"}\n\n' if project else 'data: {"type":"done","saved":false}\n\n'
        ACTIVE_SSE.inc()
        try:
            retriever = agent.notion_retriever
            if notion_search and retriever:
                event["content"], event["notion_sources"] = await _enrich_with_notion_context(message, retriever)
            async for item in agent.process_event_stream(event):
                # Best-effort drain: checked between LLM responses.
                # During active inference (10-30s with local models) the
                # connection stays open until the current chunk completes.
                if shutdown_event.is_set():
                    yield interrupted
                    return
                if item["type"] == "done" and "response_sources" in event:
                    item = {**item, "sources": event["response_sources"]}
                elif project and item["type"] == "done":
                    # The agent also emits done on model failures without persisting a turn.
                    recent = await history.get_recent(chat_id, limit=2, user_id=user["uid"])
                    if (
                        len(recent) != 2
                        or recent[0]["role"] != "user"
                        or recent[0]["content"] != message
                        or recent[1]["role"] != "assistant"
                    ):
                        yield interrupted
                        return
                data = json.dumps(item, ensure_ascii=False)
                yield f"data: {data}\n\n"
            await chat_store.touch(chat_id)
        except Exception:
            logger.exception("Agent streaming error")
            err = json.dumps({"type": "chunk", "text": "Entschuldigung, ein Fehler ist aufgetreten."})
            yield f"data: {err}\n\n"
            yield interrupted
        finally:
            ACTIVE_SSE.dec()

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache", "X-Chat-ID": chat_id},
    )


@router.post("/api/chat/clear", response_class=HTMLResponse)
async def chat_clear(request: Request, auth: SessionDep, chat_store: Chats, chat: str = Form(...)) -> Response:
    """Archive the active chat (soft-delete), then reload onto another chat."""
    user, error = await _require_auth_and_csrf(request, auth)
    if error:
        return error
    assert user is not None

    if not await chat_store.archive(user["uid"], chat):
        return PlainTextResponse("Chat nicht gefunden.", 404)
    return _mutation_response(request, "/ui/chat")


@router.post("/api/chats", response_class=HTMLResponse)
async def chat_create(
    request: Request, auth: SessionDep, chat_store: Chats, project: Annotated[str, Form()] = ""
) -> Response:
    """Create a new empty chat (optionally inside a project) and switch to it."""
    user, error = await _require_auth_and_csrf(request, auth)
    if error:
        return error
    assert user is not None

    form = await request.form()
    if "project" in form and (not project or len(form.getlist("project")) != 1):
        return PlainTextResponse("Projekt nicht gefunden.", 404)
    try:
        chat_id = await chat_store.create(user["uid"], project_id=project or None)
    except ProjectUnavailable:
        return PlainTextResponse("Projekt nicht gefunden.", 404)
    return HTMLResponse("", headers={"HX-Redirect": f"/ui/chat?chat={chat_id}"})


@router.post("/api/chats/{chat_id}/move", response_class=HTMLResponse)
async def chat_move(
    request: Request,
    auth: SessionDep,
    chat_id: str,
    store: Chats,
    projects: Projects,
    project: Annotated[str, Form()] = "",
    expected: Annotated[str, Form()] = "",
) -> Response:
    """Move a chat into a project (or out, when project is empty)."""
    user, error = await _require_auth_and_csrf(request, auth)
    if error:
        return error
    assert user is not None

    if _workspace_action(request):
        form = await request.form()
        if not expected or len(form.getlist("project")) != 1 or len(form.getlist("expected")) != 1:
            return PlainTextResponse("Bitte Ausgangs- und Zielprojekt angeben.", 400)
    current = await store.get(user["uid"], chat_id)
    if current is None:
        return PlainTextResponse("Chat nicht gefunden.", 404)
    previous = current["project_id"] or "none"
    if expected and expected != previous:
        return PlainTextResponse("Projektzuordnung wurde bereits geändert.", 409)
    if project:
        owned = await projects.get(user["uid"], project)
        if owned is None:
            return PlainTextResponse("Projekt nicht gefunden.", 404)
    if not await store.set_project(user["uid"], chat_id, project or None, expected=previous):
        return PlainTextResponse("Chat oder Projekt wurde bereits geändert.", 409)
    return _mutation_response(request, "/ui/chat?chat=" + chat_id)


@router.patch("/api/chats/{chat_id}", response_class=HTMLResponse)
async def chat_rename(
    request: Request, auth: SessionDep, chat_id: str, workspace: WorkspaceDep, title: Annotated[str, Form()] = ""
) -> Response:
    """Rename a chat; returns the refreshed sidebar list."""
    user, error = await _require_auth_and_csrf(request, auth)
    if error:
        return error
    assert user is not None

    if not title.strip() or len(title) > 60:
        return PlainTextResponse("Bitte einen Titel mit maximal 60 Zeichen eingeben.", 400)
    if not await workspace.chats.rename(user["uid"], chat_id, title):
        return PlainTextResponse("Chat nicht gefunden.", 404)
    if _workspace_action(request):
        return Response(status_code=204)
    context = await _workspace_context(workspace, user, active_chat=chat_id)
    return templates.TemplateResponse(request, "fragments/chat_list.html", context)


@router.post("/api/chats/{chat_id}/archive", response_class=HTMLResponse)
async def chat_archive(request: Request, auth: SessionDep, chat_id: str, chat_store: Chats) -> Response:
    """Archive a chat (soft-delete) from the sidebar, then reload."""
    return await chat_clear(request, auth, chat_store, chat_id)
