# SPDX-License-Identifier: AGPL-3.0-only
"""Niles agent core – event processing with LLM tool-call loop."""

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import httpx
from openai import AsyncOpenAI, OpenAIError

from ..actions.calendar import CalendarAction
from ..actions.contacts import ContactsAction
from ..actions.notion import NotionRetriever
from ..actions.signal import SignalAction
from ..actions.whatsapp import WhatsAppAction
from ..chat_store import ChatStore
from ..config import Settings
from ..mcp.client import MCPManager
from ..memory.history import ConversationHistory
from ..memory.store import MemoryStore
from ..metrics import LLM_DURATION, LLM_TOKENS, TOOL_CALLS
from ..redaction import redact_tool_args
from ..signal_store import SignalMessageStore
from ..sync.manager import CalendarSourceManager
from ..user_store import UserStore
from ..vikunja_store import VikunjaCredentialStore
from ..whatsapp_store import WhatsAppSessionStore
from .citations import answer_sources, citation_suffix, whatsapp_citations
from .context import WEB_SEARCH, WEB_TOOL_PREFIXES, ContextBuilder, WebContextFull
from .prompts import load_system_prompt
from .text_tool_parser import (
    is_rejected_tool_call,
    synthetic_tool_call,
    try_parse_text_tool_call,
)
from .tool_defs import MAX_TOOL_ROUNDS, TOOLS
from .tools import TOOL_REGISTRY, ToolContext
from .tools.mcp import handle_mcp_tool

logger = logging.getLogger(__name__)
_WEB_CONTEXT_ERROR = "Die Websuche passt nicht ins Kontextfenster. Bitte grenze die Frage ein."
_WEB_TOOL_ERROR = "Ich konnte aus den Suchergebnissen keine abschließende Antwort erstellen."


class NilesAgent:
    """Thin orchestrator: LLM call loop + streaming pipeline.

    Context assembly is delegated to ``ContextBuilder`` (context.py).
    Text tool-call parsing is delegated to ``text_tool_parser`` module.
    """

    # Backward-compatible static method wrapper for synthetic tool calls.
    _synthetic_tool_call = staticmethod(synthetic_tool_call)

    @staticmethod
    def _try_parse_text_tool_call(
        text: str,
        known_tools: frozenset[str] | None = None,
    ) -> dict | None:
        """Detect a tool call embedded as JSON in the LLM text response.

        When *known_tools* is ``None``, defaults to the module-level TOOLS list.
        """
        if known_tools is None:
            known_tools = NilesAgent._TOOL_NAMES
        return try_parse_text_tool_call(text, known_tools)

    def __init__(
        self,
        config: Settings,
        contacts: ContactsAction,
        whatsapp: WhatsAppAction,
        memory: MemoryStore,
        history: ConversationHistory,
        mcp_manager: MCPManager | None = None,
        calendar: CalendarAction | None = None,
        calendar_manager: CalendarSourceManager | None = None,
        wa_store: WhatsAppSessionStore | None = None,
        vikunja_store: VikunjaCredentialStore | None = None,
        signal: SignalAction | None = None,
        signal_store: SignalMessageStore | None = None,
        user_store: UserStore | None = None,
        http_client: httpx.AsyncClient | None = None,
        chat_store: ChatStore | None = None,
    ):
        self.notion_retriever: NotionRetriever | None = None
        self._llm_lock = asyncio.Lock()
        self._OpenAI = AsyncOpenAI
        if config.langfuse_host and config.langfuse_public_key and config.langfuse_secret_key:
            try:
                import os as _os

                _os.environ.setdefault("LANGFUSE_HOST", config.langfuse_host)
                _os.environ.setdefault("LANGFUSE_PUBLIC_KEY", config.langfuse_public_key)
                _os.environ.setdefault("LANGFUSE_SECRET_KEY", config.langfuse_secret_key)
                from langfuse.openai import AsyncOpenAI as _TracedOpenAI  # type: ignore[import]

                self._OpenAI = _TracedOpenAI
                logger.info("LLM tracing enabled via Langfuse (%s)", config.langfuse_host)
            except ImportError:
                logger.warning("langfuse package not installed; LLM tracing disabled. Install: uv sync --extra tracing")
        self.llm_timeout = config.llm_timeout
        self.llm = self._OpenAI(base_url=config.llm_base_url, api_key="not-needed", timeout=self.llm_timeout)
        self.model = config.llm_model
        self.llm_temperature_tools = config.llm_temperature_tools
        self.llm_temperature_chat = config.llm_temperature_chat
        self.llm_max_tokens = config.llm_max_tokens
        self.llm_num_ctx = config.llm_num_ctx
        self.llm_thinking = config.llm_thinking
        self._ctx = ContextBuilder(
            config=config,
            contacts=contacts,
            whatsapp=whatsapp,
            memory=memory,
            history=history,
            base_prompt=load_system_prompt(),
            mcp=mcp_manager,
            calendar=calendar,
            calendar_manager=calendar_manager,
            wa_store=wa_store,
            vikunja_store=vikunja_store,
            signal=signal,
            signal_store=signal_store,
            user_store=user_store,
            http_client=http_client,
            chat_store=chat_store,
        )

    def set_notion_retriever(self, retriever: NotionRetriever | None) -> None:
        self.notion_retriever = retriever
        self._ctx.notion_retriever = retriever

    async def update_llm(
        self, *, base_url: str | None = None, model: str | None = None, thinking: bool | None = None
    ) -> None:
        """Atomically update LLM client, model and/or thinking flag under lock.

        Prevents concurrent LLM calls from seeing inconsistent state
        when settings are hot-reloaded.
        """
        async with self._llm_lock:
            if base_url is not None:
                self.llm = self._OpenAI(base_url=base_url, api_key="not-needed", timeout=self.llm_timeout)
            if model is not None:
                self.model = model
            if thinking is not None:
                self.llm_thinking = thinking
                logger.info("LLM thinking set to %s", thinking)

    async def _llm_create(self, **kwargs: Any) -> Any:
        """Call self.llm.chat.completions.create with retry on transient errors.

        Retries ConnectError / TimeoutException (Ollama restart, momentary lag)
        twice with short backoff.  Auth / rate-limit errors raise immediately.
        """
        # Some OpenAI-compatible servers ignore num_ctx; match the server's actual window.
        extra_body = {**kwargs.pop("extra_body", {}), "options": {"num_ctx": self.llm_num_ctx}}
        if not self.llm_thinking:
            # Disable the model's chain-of-thought (e.g. qwen3's <think>) for speed and
            # token savings. Standard OpenAI param, honored by Ollama's /v1 for reasoning
            # models and ignored by non-reasoning ones (verified: llama3.1, mistral).
            extra_body["reasoning_effort"] = "none"
        delays = (0.5, 2.0)
        for i, delay in enumerate((*delays, None)):
            try:
                return await self.llm.chat.completions.create(extra_body=extra_body, **kwargs)
            except (httpx.ConnectError, httpx.TimeoutException) as e:
                if delay is None:
                    raise
                logger.warning("LLM call failed (attempt %d), retrying in %.1fs: %s", i + 1, delay, e)
                await asyncio.sleep(delay)

    def __getattr__(self, name: str) -> Any:
        """Delegate attribute access to ContextBuilder for backward compat.

        Only called when normal attribute lookup fails, so ``self.llm``
        and ``self.model`` are resolved directly with zero overhead.
        """
        if name == "_ctx":
            raise AttributeError("_ctx not yet initialized")
        try:
            return getattr(self._ctx, name)
        except AttributeError:
            raise AttributeError(  # noqa: B904
                f"'{type(self).__name__}' has no attribute '{name}'"
            )

    _TOOL_NAMES = frozenset(t["function"]["name"] for t in TOOLS)

    async def _prepare_messages(self, event: dict) -> tuple[str, list[dict], list]:
        """Delegate to ContextBuilder.prepare_messages."""
        return await self._ctx.prepare_messages(event, TOOLS)

    async def _handle_phone_choice(self, chat_id: str, content: str) -> str | None:
        """Delegate to ContextBuilder.handle_phone_choice."""
        return await self._ctx.handle_phone_choice(chat_id, content)

    async def _handle_interception(
        self,
        chat_id: str,
        history_content: str,
    ) -> str | None:
        """Check for pending phone choice or confirmation and save to history.

        Returns the reply text if intercepted, or None to proceed normally.
        """
        for handler in (
            self._handle_phone_choice,
            self._ctx.handle_confirmation,
        ):
            reply = await handler(chat_id, history_content)
            if reply is not None:
                await self.history.add_message(chat_id, "user", history_content)
                await self.history.add_message(chat_id, "assistant", reply)
                return reply
        return None

    async def _execute_and_check(
        self,
        tool_call: Any,
        chat_id: str,
        messages: list,
        history_content: str,
        all_tools: list,
    ) -> str | None:
        """Execute a tool call, record metrics, and check for bypass signals.

        If the tool result contains ``choose_phone`` or ``confirm``, saves to
        history and returns the bypass text.  Otherwise appends the tool
        result to *messages* and returns ``None``.
        """
        name = tool_call.function.name
        if name.startswith(WEB_TOOL_PREFIXES) and not any(t["function"]["name"] == name for t in all_tools):
            logger.info("Blocked unavailable web tool: %s", name)
            result = {"error": "Websuche oder Seitenabruf nicht verfügbar."}
        elif name.startswith("mcp__") and not any(t["function"]["name"] == name for t in all_tools):
            result = {"error": "MCP-Tool nicht verfügbar oder nicht freigegeben."}
        elif name == "send_whatsapp":
            result = await self._execute_tool_call(tool_call, chat_id, messages=messages)
        else:
            result = await self._execute_tool_call(tool_call, chat_id)

        _success = result.get("error") is None if isinstance(result, dict) else True
        TOOL_CALLS.labels(tool_name=name, success=str(_success).lower()).inc()
        # Redact: tool results may contain PII (message text, phone numbers, names).
        if isinstance(result, dict):
            logger.info("Tool result [%s]: keys=%s", tool_call.id, sorted(result))
            if not name.startswith("mcp__"):
                logger.debug("Tool result [%s]: %s", tool_call.id, redact_tool_args(result))
        else:
            logger.info("Tool result [%s]: %d chars", tool_call.id, len(str(result)))

        if isinstance(result, dict):
            for key in ("choose_phone", "confirm"):
                if key in result:
                    text = result[key]
                    await self.history.add_message(chat_id, "user", history_content)
                    await self.history.add_message(chat_id, "assistant", text)
                    return text

        messages.append(
            {
                "role": "tool",
                "tool_call_id": tool_call.id,
                "content": json.dumps(result, ensure_ascii=False),
            }
        )
        return None

    async def process_event_stream(self, event: dict) -> AsyncIterator[dict]:
        """Async generator: yields status updates + streamed text chunks.

        Every LLM call uses stream=True so even simple queries (no tool calls)
        are delivered word-by-word.  When the LLM requests tool calls, the
        streamed deltas are accumulated, tools executed, and the loop repeats.

        Yields dicts with:
          {"type": "status", "text": "find_contact..."}
          {"type": "chunk",  "text": "partial text"}
          {"type": "done"}
        """
        chat_id = event["from"]
        # Store original user message in history (without injected Notion context)
        _history_content = event.get("metadata", {}).get("original_message") or event["content"]

        # Intercept pending phone choice / confirmation (bypass LLM entirely)
        reply = await self._handle_interception(chat_id, _history_content)
        if reply is not None:
            yield {"type": "chunk", "text": reply}
            yield {"type": "done"}
            return

        chat_id, messages, all_tools = await self._prepare_messages(event)
        _temperature = self.llm_temperature_chat if not all_tools else self.llm_temperature_tools

        for _round in range(MAX_TOOL_ROUNDS):
            try:
                prompt, offered, limit = self._ctx.prepare_web_round(messages, all_tools)
                _llm_start = time.monotonic()
                stream = await self._llm_create(
                    model=self.model,
                    messages=prompt,
                    tools=offered or None,
                    tool_choice="auto" if offered else None,
                    temperature=0 if all_tools and not offered else _temperature,
                    max_tokens=limit,
                    stream=True,
                    stream_options={"include_usage": True},
                )
            except WebContextFull:
                logger.warning("Insufficient context for web evidence")
                yield {"type": "chunk", "text": _WEB_CONTEXT_ERROR}
                yield {"type": "done"}
                return
            except (httpx.HTTPError, OpenAIError) as e:
                LLM_DURATION.observe(time.monotonic() - _llm_start)
                logger.error("LLM call failed: %s", e)
                yield {
                    "type": "chunk",
                    "text": "Entschuldigung, ich konnte die Anfrage nicht verarbeiten.",
                }
                yield {"type": "done"}
                return

            # Consume the stream live (yields text chunks); accumulated state
            # (content / tool_calls / finish_reason / buffering) is returned via dict.
            _stream_state: dict = {}
            try:
                async for item in self._consume_stream(stream, _stream_state):
                    yield item
            finally:
                LLM_DURATION.observe(time.monotonic() - _llm_start)
            full_content = _stream_state["content"]
            tool_calls_by_idx = _stream_state["tool_calls"]
            finish_reason = _stream_state["finish_reason"]
            _buffering = _stream_state["buffering"]

            if all_tools and not offered and (tool_calls_by_idx or is_rejected_tool_call(full_content)):
                logger.warning("Blocked tool call in web answer phase")
                yield {"type": "chunk", "text": _WEB_TOOL_ERROR}
                yield {"type": "done"}
                return

            # No tool calls → check for text-based tool call fallback
            if finish_reason != "tool_calls" or not tool_calls_by_idx:
                _all_names = frozenset(t["function"]["name"] for t in offered)
                parsed = self._try_parse_text_tool_call(full_content, _all_names) if full_content else None
                if parsed:
                    logger.info("Detected text-based tool call (stream): %s", parsed["name"])
                    tc_dict, _ = self._synthetic_tool_call(parsed)
                    tool_calls_by_idx = {0: tc_dict}
                    full_content = ""  # Don't pass JSON as assistant content
                    # Don't save or return — fall through to tool execution below
                else:
                    if event.get("type") == "web" and not is_rejected_tool_call(full_content):
                        suffix = citation_suffix(full_content, messages)
                        if suffix and not _buffering:
                            yield {"type": "chunk", "text": suffix}
                        full_content += suffix
                    async for item in self._finalize_text_response(
                        chat_id,
                        full_content,
                        _buffering,
                        _history_content,
                        event,
                        messages,
                    ):
                        yield item
                    return

            # Tool calls detected → build assistant message and execute tools
            assistant_msg = self._build_assistant_message(full_content, tool_calls_by_idx)
            messages.append(assistant_msg)

            for tc_dict in assistant_msg["tool_calls"]:
                yield {"type": "status", "text": f"{tc_dict['function']['name']}..."}
                tool_call = SimpleNamespace(
                    id=tc_dict["id"],
                    function=SimpleNamespace(
                        name=tc_dict["function"]["name"],
                        arguments=tc_dict["function"]["arguments"],
                    ),
                )
                bypass = await self._execute_and_check(
                    tool_call,
                    chat_id,
                    messages,
                    _history_content,
                    all_tools,
                )
                if bypass is not None:
                    yield {"type": "chunk", "text": bypass}
                    yield {"type": "done"}
                    return
        else:
            yield {
                "type": "chunk",
                "text": "Ich konnte die Anfrage nicht abschliessen.",
            }

        yield {"type": "done"}

    @staticmethod
    def _accumulate_tool_call_delta(tool_calls_by_idx: dict[int, dict], tc_delta: Any) -> None:
        """Merge a streamed tool-call delta fragment into the accumulator."""
        idx = tc_delta.index
        if idx not in tool_calls_by_idx:
            tool_calls_by_idx[idx] = {"id": "", "name": "", "arguments": ""}
        if tc_delta.id:
            tool_calls_by_idx[idx]["id"] = tc_delta.id
        if tc_delta.function:
            if tc_delta.function.name:
                tool_calls_by_idx[idx]["name"] += tc_delta.function.name
            if tc_delta.function.arguments:
                tool_calls_by_idx[idx]["arguments"] += tc_delta.function.arguments

    async def _consume_stream(self, stream: Any, state: dict) -> AsyncIterator[dict]:
        """Consume an LLM stream: yield live text chunks; fill *state* with the
        accumulated content / tool_calls / finish_reason / buffering flag.

        Content that begins like a JSON or code-fenced tool call is buffered
        (not streamed) so raw JSON never reaches the user.
        """
        full_content = ""
        tool_calls_by_idx: dict[int, dict] = {}
        finish_reason = None
        buffering = False
        try:
            async for chunk in stream:
                # Final chunk with usage data has empty choices
                if not chunk.choices:
                    if chunk.usage:
                        LLM_TOKENS.labels(type="prompt").inc(chunk.usage.prompt_tokens)
                        LLM_TOKENS.labels(type="completion").inc(chunk.usage.completion_tokens)
                    continue
                choice = chunk.choices[0]
                finish_reason = choice.finish_reason or finish_reason

                if choice.delta.content:
                    full_content += choice.delta.content
                    stripped = full_content.lstrip()
                    if not buffering and (stripped.startswith("{") or stripped.startswith("```")):
                        buffering = True
                    if not buffering:
                        yield {"type": "chunk", "text": choice.delta.content}

                if choice.delta.tool_calls:
                    for tc_delta in choice.delta.tool_calls:
                        self._accumulate_tool_call_delta(tool_calls_by_idx, tc_delta)
        finally:
            state["content"] = full_content
            state["tool_calls"] = tool_calls_by_idx
            state["finish_reason"] = finish_reason
            state["buffering"] = buffering

    @staticmethod
    def _build_assistant_message(full_content: str, tool_calls_by_idx: dict[int, dict]) -> dict:
        """Build the assistant message dict carrying the requested tool calls."""
        return {
            "role": "assistant",
            "content": full_content or None,
            "tool_calls": [
                {
                    "id": tc["id"],
                    "type": "function",
                    "function": {"name": tc["name"], "arguments": tc["arguments"]},
                }
                for tc in (tool_calls_by_idx[i] for i in sorted(tool_calls_by_idx))
            ],
        }

    async def _save_response(self, chat_id: str, question: str, answer: str, event: dict, messages: list[dict]) -> None:
        if event.get("type") == "web":
            sources = answer_sources(messages, event.get("notion_sources", []))
            await self.history.add_web_turn(chat_id, question, answer, sources)
            # Request-local output for both web transports, only after commit.
            event["response_sources"] = sources
        else:
            await self.history.add_message(chat_id, "user", question)
            await self.history.add_message(chat_id, "assistant", answer)

    async def _finalize_text_response(
        self,
        chat_id: str,
        full_content: str,
        buffering: bool,
        history_content: str,
        event: dict,
        messages: list[dict],
    ) -> AsyncIterator[dict]:
        """Emit the final text answer (flushing buffered content), persist the
        user+assistant turn, and yield the terminating done event."""
        if buffering and full_content:
            rejected_name = is_rejected_tool_call(full_content)
            if rejected_name:
                logger.info("Suppressed rejected tool call: %s", rejected_name)
                full_content = (
                    "Ich kann diese Anfrage mit den aktuell "
                    "verfügbaren Funktionen nicht beantworten. "
                    "Bitte aktiviere den Recherche-Modus."
                )
            yield {"type": "chunk", "text": full_content}
        if full_content:
            await self._save_response(chat_id, history_content, full_content, event, messages)
        else:
            logger.warning(
                "LLM returned empty streaming response for event: %s",
                event.get("content", "")[:100],
            )
            yield {"type": "chunk", "text": "Entschuldigung, ich habe keine Antwort erhalten."}
        yield {"type": "done"}

    async def process_event(self, event: dict) -> str:
        """
        Main entry point for all events.

        Args:
            event: {"type": str, "from": str, "content": str, "metadata": dict}

        Returns:
            Response text
        """
        chat_id = event["from"]
        # Store original user message in history (without injected Notion context)
        _history_content = event.get("metadata", {}).get("original_message") or event["content"]

        # Intercept pending phone choice / confirmation (bypass LLM entirely)
        reply = await self._handle_interception(chat_id, _history_content)
        if reply is not None:
            return reply

        chat_id, messages, all_tools = await self._prepare_messages(event)
        _temperature = self.llm_temperature_chat if not all_tools else self.llm_temperature_tools

        # Tool-call loop: LLM may request multiple rounds of tool calls
        for _round in range(MAX_TOOL_ROUNDS):
            try:
                prompt, offered, limit = self._ctx.prepare_web_round(messages, all_tools)
                _llm_start = time.monotonic()
                response = await self._llm_create(
                    model=self.model,
                    messages=prompt,
                    tools=offered or None,
                    tool_choice="auto" if offered else None,
                    temperature=0 if all_tools and not offered else _temperature,
                    max_tokens=limit,
                )
                LLM_DURATION.observe(time.monotonic() - _llm_start)
            except WebContextFull:
                logger.warning("Insufficient context for web evidence")
                return _WEB_CONTEXT_ERROR
            except (httpx.HTTPError, OpenAIError) as e:
                LLM_DURATION.observe(time.monotonic() - _llm_start)
                logger.error("LLM call failed: %s", e)
                return "Entschuldigung, ich konnte die Anfrage nicht verarbeiten."

            choice = response.choices[0]
            if (
                all_tools
                and not offered
                and (choice.message.tool_calls or is_rejected_tool_call(choice.message.content or ""))
            ):
                logger.warning("Blocked tool call in web answer phase")
                return _WEB_TOOL_ERROR

            # Record token usage if available
            if response.usage:
                LLM_TOKENS.labels(type="prompt").inc(response.usage.prompt_tokens)
                LLM_TOKENS.labels(type="completion").inc(response.usage.completion_tokens)

            # No tool calls – check for text-based tool call fallback, else finalize
            if choice.finish_reason != "tool_calls" or not choice.message.tool_calls:
                content = choice.message.content or ""
                action, bypass = await self._handle_text_tool_call(
                    content, offered, messages, chat_id, _history_content
                )
                if action == "bypass":
                    return bypass
                if action == "continue":
                    continue  # text tool call executed → next round for the answer
                if event.get("type") == "web" and not is_rejected_tool_call(content):
                    content += citation_suffix(content, messages)
                return await self._finalize_event_text(chat_id, content, _history_content, event, messages)

            # Append assistant message with tool calls (serialize to dict)
            messages.append(choice.message.model_dump(exclude_unset=True))

            # Execute each tool call and append results
            for tool_call in choice.message.tool_calls:
                bypass = await self._execute_and_check(
                    tool_call,
                    chat_id,
                    messages,
                    _history_content,
                    all_tools,
                )
                if bypass is not None:
                    return bypass

        logger.warning("Max tool rounds reached")
        return "Ich konnte die Anfrage nicht abschließen."

    async def _handle_text_tool_call(
        self,
        content: str,
        all_tools: list,
        messages: list,
        chat_id: str,
        history_content: str,
    ) -> tuple[str, Any]:
        """Handle a text-encoded tool call (llama emits JSON as content).

        Returns ("bypass", text) when execution produced a bypass result (caller
        returns text), ("continue", None) when executed normally (caller loops
        for the natural-language answer), or ("none", None) when *content* is not
        a tool call (caller finalizes it as the response).
        """
        _all_names = frozenset(t["function"]["name"] for t in all_tools)
        parsed = self._try_parse_text_tool_call(content, _all_names) if content else None
        if not parsed:
            return ("none", None)
        logger.info("Detected text-based tool call: %s", parsed["name"])
        tc_dict, assistant_msg = self._synthetic_tool_call(parsed)
        messages.append(assistant_msg)
        tc = SimpleNamespace(
            id=tc_dict["id"],
            function=SimpleNamespace(name=tc_dict["name"], arguments=tc_dict["arguments"]),
        )
        bypass = await self._execute_and_check(tc, chat_id, messages, history_content, all_tools)
        if bypass is not None:
            return ("bypass", bypass)
        return ("continue", None)

    async def _finalize_event_text(
        self,
        chat_id: str,
        content: str,
        history_content: str,
        event: dict,
        messages: list[dict],
    ) -> str:
        """Suppress rejected raw-JSON tool calls, persist the turn, return the text."""
        if content:
            rejected_name = is_rejected_tool_call(content)
            if rejected_name:
                logger.info("Suppressed rejected tool call: %s", rejected_name)
                content = (
                    "Ich kann diese Anfrage mit den aktuell "
                    "verfügbaren Funktionen nicht beantworten. "
                    "Bitte aktiviere den Recherche-Modus."
                )
        if not content:
            logger.warning("LLM returned empty response for event: %s", event.get("content", "")[:100])
        # Save both messages together to avoid orphaned records
        if content:
            await self._save_response(chat_id, history_content, content, event, messages)
        return content

    def _tool_context(self, user_id: int | None = None) -> ToolContext:
        """Build a ToolContext from the agent's dependencies.

        Uses ``self.X`` (not ``self._ctx.X``) for data attributes so that
        tests can override them on the agent instance directly.
        """
        return ToolContext(
            config=self.config,
            contacts=self.contacts,
            whatsapp=self.whatsapp,
            signal=self.signal,
            signal_store=self.signal_store,
            memory=self.memory,
            calendar=self.calendar,
            calendar_manager=self.calendar_manager,
            vikunja_store=self.vikunja_store,
            wa_store=self.wa_store,
            mcp=self.mcp,
            user_id=user_id,
            resolve_contact_phone=self._resolve_contact_phone,
            resolve_wa_instance=self._resolve_wa_instance,
            resolve_vikunja=self._resolve_vikunja_tasks,
            get_own_phone_number=self._get_own_phone_number,
            pending_phone_choices=self._pending_phone_choices,
            pending_confirmations=self._pending_confirmations,
            notion_retriever=getattr(self, "notion_retriever", None),
        )

    async def _execute_tool_call(
        self, tool_call: Any, chat_id: str = "", *, messages: list[dict] | None = None
    ) -> dict:
        """Execute a single tool call and return the result."""
        name = tool_call.function.name
        try:
            args = json.loads(tool_call.function.arguments)
        except json.JSONDecodeError:
            TOOL_CALLS.labels(tool_name=name, success="false").inc()
            return {"error": "Invalid arguments"}

        if name == WEB_SEARCH and isinstance(args, dict):
            args.pop("follow_up", None)
        if name == "send_whatsapp" and messages and isinstance(args, dict) and isinstance(args.get("text"), str):
            args["text"] = whatsapp_citations(args["text"], messages)

        # Redact: argument values may contain PII (recipients, message text, names).
        if name.startswith("mcp__"):
            logger.info("Tool call [%s]: %s", tool_call.id, name)
        else:
            logger.info(
                "Tool call [%s]: %s(keys=%s)",
                tool_call.id,
                name,
                sorted(args) if isinstance(args, dict) else "<non-dict>",
            )
            logger.debug("Tool call args [%s]: %s", tool_call.id, redact_tool_args(args))

        # Resolve user_id for per-user MCP tool routing
        user_id = await self._ctx.resolve_user_id(chat_id) if chat_id else None
        ctx = self._tool_context(user_id=user_id)

        # Registry lookup for built-in tools
        handler = TOOL_REGISTRY.get(name)
        if handler:
            try:
                return await handler(args, chat_id, ctx)
            except KeyError as exc:
                logger.warning("Missing required argument in %s: %s", name, exc)
                return {"error": f"Missing required argument: {exc}"}

        # MCP fallback for tools not in the registry
        return await handle_mcp_tool(name, args, ctx, chat_id)
