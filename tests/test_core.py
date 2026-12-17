"""Tests for NilesAgent.process_event_stream (SSE streaming pipeline)."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest

from niles.agent.citations import answer_sources, citation_suffix, whatsapp_citations
from niles.agent.core import MAX_TOOL_ROUNDS, NilesAgent
from niles.agent.prompts import load_system_prompt
from niles.config import Settings


def test_installed_agent_uses_deployed_prompt(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "config"
    config.mkdir()
    (config / "soul.md").write_text("Deployment prompt", encoding="utf-8")
    assert load_system_prompt() == "Deployment prompt"


def test_whatsapp_converts_copied_links_once_and_ignores_unrelated_history():
    url = "https://example.org/report"
    answer = f"Ergebnis [1].\n\n[Quelle 1]({url})"
    messages = [{"role": "assistant", "content": answer}, {"role": "user", "content": "Weiterleiten"}]
    expected = f"Ergebnis [1].\nQuelle [1]: {url}"
    assert whatsapp_citations(answer, messages) == expected
    assert whatsapp_citations(f"Ergebnis [1]({url}).", messages) == expected
    assert whatsapp_citations(expected, messages) == expected
    assert whatsapp_citations("Text [2]", messages) == "Text [2]"
    messages.extend([{"role": "assistant", "content": "Hallo"}, {"role": "user", "content": "Senden"}])
    assert whatsapp_citations("Text [1]", messages) == "Text [1]"


def test_same_turn_citations_do_not_guess_between_searches():
    call = {"id": "s", "function": {"name": "mcp__search__web_search"}}
    data = {"result": "[1] Bericht\nhttps://example.org/report\nText"}
    messages = [
        {"role": "user", "content": "Suche und sende"},
        {"role": "assistant", "tool_calls": [call]},
        {"role": "tool", "tool_call_id": "s", "content": json.dumps(data)},
    ]
    assert whatsapp_citations("Text [1]", messages) == "Text [1]\nQuelle [1]: https://example.org/report"
    assert citation_suffix("Text [1](https://example.org/report)", messages) == ""
    messages.append({"role": "assistant", "tool_calls": [{**call, "id": "other"}]})
    assert citation_suffix("Text [1]", messages) == ""
    assert whatsapp_citations("Text [1]", messages) == "Text [1]"
    assert answer_sources(messages, []) == []


def test_sources_only_include_retrieved_current_turn_metadata():
    messages = [
        {"role": "assistant", "content": "[1](https://old.example)"},
        {"role": "user", "content": "https://question.example"},
        {"role": "assistant", "tool_calls": [{"id": "n", "function": {"name": "search_notion"}}]},
        {
            "role": "tool",
            "tool_call_id": "n",
            "content": json.dumps(
                {"results": [{"source": "Seite", "url": "https://notion.so/id", "content": "private"}] * 2}
            ),
        },
    ]
    assert answer_sources(messages, []) == [{"kind": "notion", "title": "Seite", "url": "https://notion.so/id"}]
    messages.append({"role": "user", "content": "Noch einmal"})
    assert answer_sources(messages, []) == []


# --- Helpers ---


def _make_settings(**overrides):
    defaults = dict(
        _env_file=None,
        postgres_password="test",
        evolution_api_key="test",
        niles_api_key="test",
    )
    defaults.update(overrides)
    return Settings(**defaults)


def _make_delta(content=None, tool_calls=None, finish_reason=None):
    """Build a mock streaming chunk (ChatCompletionChunk)."""
    delta = SimpleNamespace(content=content, tool_calls=tool_calls)
    choice = SimpleNamespace(delta=delta, finish_reason=finish_reason)
    return SimpleNamespace(choices=[choice])


def _make_tool_call_delta(index, tc_id=None, name=None, arguments=None):
    """Build a mock tool-call delta fragment."""
    func = None
    if name is not None or arguments is not None:
        func = SimpleNamespace(name=name, arguments=arguments)
    return SimpleNamespace(index=index, id=tc_id, function=func)


async def _aiter(items):
    """Turn a list into an async iterator (simulates streaming response)."""
    for item in items:
        yield item


def _make_agent(history=None, memory=None):
    """Build a NilesAgent with mocked dependencies."""
    config = _make_settings()
    contacts = AsyncMock()
    whatsapp = AsyncMock()
    mem = memory or AsyncMock()
    mem.list_all = AsyncMock(return_value={})
    hist = history or AsyncMock()
    hist.get_recent = AsyncMock(return_value=[])
    hist.add_message = AsyncMock()

    with patch("niles.agent.core.load_system_prompt", return_value="system prompt"):
        agent = NilesAgent(
            config=config,
            contacts=contacts,
            whatsapp=whatsapp,
            memory=mem,
            history=hist,
        )
    return agent


async def _collect(async_gen):
    """Collect all items from an async generator."""
    items = []
    async for item in async_gen:
        items.append(item)
    return items


# --- Tests ---


class TestProcessEventStream:
    """Unit tests for NilesAgent.process_event_stream."""

    async def test_no_sources_published_on_failed_turn(self):
        agent = _make_agent()
        agent.history.add_web_turn.side_effect = RuntimeError("schema mismatch")
        event = _event("context", original_message="Frage")
        event["notion_sources"] = [{"kind": "notion", "title": "Seite", "url": "https://notion.so/1"}]
        agent.llm.chat.completions.create = AsyncMock(
            return_value=_aiter([_make_delta(content="Antwort"), _make_delta(finish_reason="stop")])
        )
        with pytest.raises(RuntimeError, match="schema mismatch"):
            await _collect(agent.process_event_stream(event))
        agent.history.add_web_turn.assert_awaited_once_with("web-user-1", "Frage", "Antwort", event["notion_sources"])
        agent.history.add_message.assert_not_awaited()
        assert "response_sources" not in event

    async def test_simple_text_response(self):
        """Simple query with no tool calls yields chunks + done."""
        agent = _make_agent()

        chunks = [
            _make_delta(content="Hello "),
            _make_delta(content="world!"),
            _make_delta(finish_reason="stop"),
        ]
        agent.llm = AsyncMock()
        agent.llm.chat.completions.create = AsyncMock(return_value=_aiter(chunks))

        event = {"type": "web", "from": "test-chat", "content": "Hi"}
        events = await _collect(agent.process_event_stream(event))

        # Should yield two chunks + done
        assert events[0] == {"type": "chunk", "text": "Hello "}
        assert events[1] == {"type": "chunk", "text": "world!"}
        assert events[-1] == {"type": "done"}

    async def test_saves_messages_on_success(self):
        """Both user and assistant messages saved after successful response."""
        history = AsyncMock()
        history.get_recent = AsyncMock(return_value=[])
        history.add_message = AsyncMock()
        agent = _make_agent(history=history)

        chunks = [
            _make_delta(content="Response"),
            _make_delta(finish_reason="stop"),
        ]
        agent.llm = AsyncMock()
        agent.llm.chat.completions.create = AsyncMock(return_value=_aiter(chunks))

        event = {"type": "web", "from": "test-chat", "content": "Hello"}
        await _collect(agent.process_event_stream(event))

        # User and assistant messages saved together
        history.add_web_turn.assert_awaited_once_with("test-chat", "Hello", "Response", [])
        assert event["response_sources"] == []

    async def test_empty_response_yields_fallback(self):
        """Fallback chunk yielded and no history saved when LLM returns empty."""
        history = AsyncMock()
        history.get_recent = AsyncMock(return_value=[])
        history.add_message = AsyncMock()
        agent = _make_agent(history=history)

        chunks = [
            _make_delta(finish_reason="stop"),
        ]
        agent.llm = AsyncMock()
        agent.llm.chat.completions.create = AsyncMock(return_value=_aiter(chunks))

        event = {"type": "web", "from": "test-chat", "content": "Hello"}
        events = await _collect(agent.process_event_stream(event))

        assert any("keine Antwort" in e.get("text", "") for e in events)
        assert events[-1] == {"type": "done"}
        history.add_message.assert_not_called()

    async def test_no_save_on_llm_error(self):
        """No orphaned messages when LLM call fails."""
        history = AsyncMock()
        history.get_recent = AsyncMock(return_value=[])
        history.add_message = AsyncMock()
        agent = _make_agent(history=history)

        agent.llm = AsyncMock()
        agent.llm.chat.completions.create = AsyncMock(
            side_effect=httpx.ConnectError("LLM down"),
        )

        event = {"type": "web", "from": "test-chat", "content": "Hello"}
        events = await _collect(agent.process_event_stream(event))

        # Should yield error chunk + done
        assert any("Entschuldigung" in e.get("text", "") for e in events)
        assert events[-1] == {"type": "done"}
        history.add_message.assert_not_called()

    async def test_tool_call_reassembly(self):
        """Tool-call deltas are reassembled and executed correctly."""
        agent = _make_agent()

        # First LLM call: returns tool call in fragments
        tool_chunks = [
            _make_delta(
                tool_calls=[_make_tool_call_delta(0, tc_id="call_1", name="recall")],
            ),
            _make_delta(
                tool_calls=[_make_tool_call_delta(0, arguments='{"ke')],
            ),
            _make_delta(
                tool_calls=[_make_tool_call_delta(0, arguments='y": "foo"}')],
            ),
            _make_delta(finish_reason="tool_calls"),
        ]

        # Second LLM call: returns text response
        text_chunks = [
            _make_delta(content="The value is bar"),
            _make_delta(finish_reason="stop"),
        ]

        create_mock = AsyncMock(side_effect=[_aiter(tool_chunks), _aiter(text_chunks)])
        agent.llm = AsyncMock()
        agent.llm.chat.completions.create = create_mock

        # Mock the tool execution
        agent.memory.get = AsyncMock(return_value="bar")

        event = {"type": "web", "from": "test-chat", "content": "What is foo?"}
        events = await _collect(agent.process_event_stream(event))

        # Should have status event for recall, then text chunks, then done
        assert any(e.get("type") == "status" and "recall" in e.get("text", "") for e in events)
        assert any(e.get("type") == "chunk" and "bar" in e.get("text", "") for e in events)
        assert events[-1] == {"type": "done"}

        # LLM called twice (tool round + final response)
        assert create_mock.call_count == 2

        # Both user and assistant messages saved after tool resolution
        agent.history.add_web_turn.assert_awaited_once_with("test-chat", "What is foo?", "The value is bar", [])

    async def test_max_tool_rounds_reached(self):
        """Yields error when MAX_TOOL_ROUNDS is exhausted."""
        agent = _make_agent()

        # Every LLM call returns a tool call (infinite loop scenario)
        def make_tool_stream():
            return _aiter(
                [
                    _make_delta(
                        tool_calls=[_make_tool_call_delta(0, tc_id="call_x", name="recall")],
                    ),
                    _make_delta(
                        tool_calls=[_make_tool_call_delta(0, arguments='{"key": "x"}')],
                    ),
                    _make_delta(finish_reason="tool_calls"),
                ]
            )

        agent.llm = AsyncMock()
        agent.llm.chat.completions.create = AsyncMock(side_effect=[make_tool_stream() for _ in range(MAX_TOOL_ROUNDS)])
        agent.memory.get = AsyncMock(return_value="val")

        event = {"type": "web", "from": "test-chat", "content": "loop"}
        events = await _collect(agent.process_event_stream(event))

        # Should end with error message + done
        assert any("nicht abschliessen" in e.get("text", "") for e in events)
        assert events[-1] == {"type": "done"}


class TestTextToolCallParsing:
    """Unit tests for _try_parse_text_tool_call (local LLM fallback)."""

    _TOOLS = frozenset(["create_task", "list_tasks", "find_contact", "recall"])

    def test_valid_tool_call(self):
        text = '{"name": "create_task", "parameters": {"title": "Alice", "due_date": "2026-02-24"}}'
        result = NilesAgent._try_parse_text_tool_call(text, self._TOOLS)
        assert result is not None
        assert result["name"] == "create_task"
        args = json.loads(result["arguments"])
        assert args["title"] == "Alice"
        assert args["due_date"] == "2026-02-24"

    def test_valid_with_code_fence(self):
        text = '```json\n{"name": "list_tasks", "parameters": {}}\n```'
        result = NilesAgent._try_parse_text_tool_call(text, self._TOOLS)
        assert result is not None
        assert result["name"] == "list_tasks"

    def test_valid_with_plain_code_fence(self):
        text = '```\n{"name": "recall", "parameters": {"key": "foo"}}\n```'
        result = NilesAgent._try_parse_text_tool_call(text, self._TOOLS)
        assert result is not None
        assert result["name"] == "recall"

    def test_arguments_key_instead_of_parameters(self):
        text = '{"name": "create_task", "arguments": {"title": "Test"}}'
        result = NilesAgent._try_parse_text_tool_call(text, self._TOOLS)
        assert result is not None
        assert result["name"] == "create_task"

    def test_unknown_tool_returns_none(self):
        text = '{"name": "hack_the_planet", "parameters": {}}'
        result = NilesAgent._try_parse_text_tool_call(text, self._TOOLS)
        assert result is None

    def test_regular_text_returns_none(self):
        text = "Ich habe die Aufgabe erstellt."
        result = NilesAgent._try_parse_text_tool_call(text, self._TOOLS)
        assert result is None

    def test_partial_json_repaired_by_json_repair(self):
        """Partial JSON is completed by json-repair (title defaults to empty)."""
        text = '{"name": "create_task", "parameters": {"title":'
        result = NilesAgent._try_parse_text_tool_call(text, self._TOOLS)
        assert result is not None
        assert result["name"] == "create_task"

    def test_empty_string_returns_none(self):
        result = NilesAgent._try_parse_text_tool_call("", self._TOOLS)
        assert result is None

    def test_json_without_name_returns_none(self):
        text = '{"title": "Alice", "due_date": "2026-02-24"}'
        result = NilesAgent._try_parse_text_tool_call(text, self._TOOLS)
        assert result is None

    def test_no_parameters_uses_empty_dict(self):
        text = '{"name": "list_tasks"}'
        result = NilesAgent._try_parse_text_tool_call(text, self._TOOLS)
        assert result is not None
        assert json.loads(result["arguments"]) == {}

    def test_whitespace_around_json(self):
        text = '  \n  {"name": "recall", "parameters": {"key": "test"}}  \n  '
        result = NilesAgent._try_parse_text_tool_call(text, self._TOOLS)
        assert result is not None
        assert result["name"] == "recall"

    def test_uses_default_tool_names(self):
        """Without explicit known_tools, uses TOOLS from module."""
        text = '{"name": "find_contact", "parameters": {"name": "Mama"}}'
        result = NilesAgent._try_parse_text_tool_call(text)
        assert result is not None
        assert result["name"] == "find_contact"

    def test_mcp_tool_recognized_when_in_known_tools(self):
        """MCP tools like mcp__search__web_search are recognized when passed in known_tools."""
        tools_with_mcp = frozenset([*self._TOOLS, "mcp__search__web_search", "mcp__fetch__fetch_url"])
        text = '{"type":"function","name":"mcp__search__web_search","parameters":{"query":"Geschichte Wien"}}'
        result = NilesAgent._try_parse_text_tool_call(text, tools_with_mcp)
        assert result is not None
        assert result["name"] == "mcp__search__web_search"
        args = json.loads(result["arguments"])
        assert args["query"] == "Geschichte Wien"

    def test_mcp_tool_rejected_when_not_in_known_tools(self):
        """MCP tools are NOT recognized when only built-in tools are in known_tools."""
        text = '{"name":"mcp__search__web_search","parameters":{"query":"test"}}'
        result = NilesAgent._try_parse_text_tool_call(text, self._TOOLS)
        assert result is None

    # --- Fuzzy matching for MCP tools ---

    def test_mcp_fuzzy_match_corrects_wrong_name(self):
        """LLM hallucinates mcp__search__search → corrected to mcp__search__web_search."""
        tools_with_mcp = frozenset([*self._TOOLS, "mcp__search__web_search"])
        text = '{"name":"mcp__search__search","parameters":{"query":"Graz"}}'
        result = NilesAgent._try_parse_text_tool_call(text, tools_with_mcp)
        assert result is not None
        assert result["name"] == "mcp__search__web_search"
        args = json.loads(result["arguments"])
        assert args["query"] == "Graz"

    def test_mcp_fuzzy_match_skips_when_multiple_candidates(self):
        """Fuzzy match does NOT guess when multiple tools share the same server prefix."""
        tools_with_two = frozenset([*self._TOOLS, "mcp__myserver__tool_a", "mcp__myserver__tool_b"])
        text = '{"name":"mcp__myserver__wrong","parameters":{"x":1}}'
        result = NilesAgent._try_parse_text_tool_call(text, tools_with_two)
        assert result is None

    def test_mcp_fuzzy_match_no_candidates(self):
        """Fuzzy match returns None when no tools share the MCP server prefix."""
        text = '{"name":"mcp__unknown__tool","parameters":{"x":1}}'
        result = NilesAgent._try_parse_text_tool_call(text, self._TOOLS)
        assert result is None

    def test_malformed_parameters_brace_repaired(self):
        """llama3.1 merges key and brace: 'parameters{' → repaired to 'parameters':{."""
        tools_with_mcp = frozenset([*self._TOOLS, "mcp__search__web_search"])
        text = '{"type":"function","name":"mcp__search__web_search","parameters{"query":"Schlossberg Graz"}}'
        result = NilesAgent._try_parse_text_tool_call(text, tools_with_mcp)
        assert result is not None
        assert result["name"] == "mcp__search__web_search"
        args = json.loads(result["arguments"])
        assert args["query"] == "Schlossberg Graz"

    def test_malformed_arguments_brace_repaired(self):
        """Same repair works for 'arguments{' variant."""
        text = '{"name":"create_task","arguments{"title":"Test"}}'
        result = NilesAgent._try_parse_text_tool_call(text, self._TOOLS)
        assert result is not None
        assert result["name"] == "create_task"
        args = json.loads(result["arguments"])
        assert args["title"] == "Test"

    def test_malformed_parameters_gt_brace_repaired(self):
        """llama3.1 variant: 'parameters>{'."""
        tools_with_mcp = frozenset([*self._TOOLS, "mcp__search__web_search"])
        text = '{"type":"function","name":"mcp__search__web_search", "parameters>{"query": "Graz im 15. Jahrhundert"}}'
        result = NilesAgent._try_parse_text_tool_call(text, tools_with_mcp)
        assert result is not None
        assert result["name"] == "mcp__search__web_search"
        args = json.loads(result["arguments"])
        assert args["query"] == "Graz im 15. Jahrhundert"

    def test_malformed_parameters_colon_brace_repaired(self):
        """llama3.1 variant: 'parameters:{'."""
        text = '{"name":"create_task","parameters:{"title":"Test"}}'
        result = NilesAgent._try_parse_text_tool_call(text, self._TOOLS)
        assert result is not None
        assert result["name"] == "create_task"

    # --- Text-with-prefix detection ---

    def test_text_prefix_before_json(self):
        """LLM outputs explanation text before JSON tool call."""
        text = 'Ich rufe find_contact auf, um die Telefonnummer von Mama zu finden.\n\n{"name": "find_contact", "parameters": {"query":"Mama"}}'
        result = NilesAgent._try_parse_text_tool_call(text, self._TOOLS)
        assert result is not None
        assert result["name"] == "find_contact"
        args = json.loads(result["arguments"])
        assert args["query"] == "Mama"

    def test_text_prefix_with_inline_json(self):
        """LLM outputs explanation and JSON on same line."""
        text = 'Suche nach Kontakt: {"name": "find_contact", "parameters": {"name":"Papa"}}'
        result = NilesAgent._try_parse_text_tool_call(text, self._TOOLS)
        assert result is not None
        assert result["name"] == "find_contact"

    def test_text_prefix_no_json_returns_none(self):
        """Pure text without any JSON returns None."""
        text = "Ich suche nach Mama in den Kontakten, aber es gibt kein JSON."
        result = NilesAgent._try_parse_text_tool_call(text, self._TOOLS)
        assert result is None

    def test_text_prefix_with_curly_brace_in_text(self):
        """Text with a '{' that is NOT a valid tool call returns None."""
        text = "Die Formel ist {x + y} = z"
        result = NilesAgent._try_parse_text_tool_call(text, self._TOOLS)
        assert result is None

    # --- json-repair fallback ---

    def test_json_repair_trailing_comma(self):
        """Trailing comma in JSON is repaired."""
        text = '{"name":"create_task","parameters":{"title":"Test",}}'
        result = NilesAgent._try_parse_text_tool_call(text, self._TOOLS)
        assert result is not None
        assert result["name"] == "create_task"

    def test_json_repair_single_quotes(self):
        """Single-quoted JSON is repaired."""
        text = "{'name':'create_task','parameters':{'title':'Test'}}"
        result = NilesAgent._try_parse_text_tool_call(text, self._TOOLS)
        assert result is not None
        assert result["name"] == "create_task"

    def test_json_repair_still_rejects_nonsense(self):
        """Complete nonsense is not repaired into a valid tool call."""
        text = "{hello world this is not json}"
        result = NilesAgent._try_parse_text_tool_call(text, self._TOOLS)
        assert result is None


class TestIsRejectedToolCall:
    """Tests for is_rejected_tool_call (filtered/unavailable tool detection)."""

    def test_search_tool_detected(self):
        from niles.agent.text_tool_parser import is_rejected_tool_call

        text = '{"name": "mcp__search__search", "parameters": {"q": "Graz"}}'
        assert is_rejected_tool_call(text) == "mcp__search__search"

    def test_fetch_tool_detected(self):
        from niles.agent.text_tool_parser import is_rejected_tool_call

        text = '{"name": "mcp__fetch__fetch_url", "parameters": {"url": "https://example.com"}}'
        assert is_rejected_tool_call(text) == "mcp__fetch__fetch_url"

    def test_tool_with_arguments_key_detected(self):
        from niles.agent.text_tool_parser import is_rejected_tool_call

        text = '{"name": "some_tool", "arguments": {"key": "val"}}'
        assert is_rejected_tool_call(text) == "some_tool"

    def test_regular_json_not_detected(self):
        from niles.agent.text_tool_parser import is_rejected_tool_call

        text = '{"some": "random json"}'
        assert is_rejected_tool_call(text) is None

    def test_regular_text_not_detected(self):
        from niles.agent.text_tool_parser import is_rejected_tool_call

        text = "Ich habe die Aufgabe erstellt."
        assert is_rejected_tool_call(text) is None

    def test_json_with_name_but_no_params_not_detected(self):
        from niles.agent.text_tool_parser import is_rejected_tool_call

        text = '{"name": "some_tool"}'
        assert is_rejected_tool_call(text) is None

    def test_code_fenced_tool_call_detected(self):
        from niles.agent.text_tool_parser import is_rejected_tool_call

        text = '```json\n{"name": "mcp__search__search", "parameters": {"q": "test"}}\n```'
        assert is_rejected_tool_call(text) == "mcp__search__search"

    def test_empty_string_not_detected(self):
        from niles.agent.text_tool_parser import is_rejected_tool_call

        assert is_rejected_tool_call("") is None


class TestTextToolCallStreamIntegration:
    """Integration test: text-based tool call in streaming pipeline."""

    async def test_stream_text_tool_call_executes(self):
        """LLM outputs JSON text → detected, tool executed, response generated."""
        agent = _make_agent()

        # First LLM call: outputs tool call as text (no function calling)
        json_chunks = [
            _make_delta(content='{"name": "recall", "parameters": {"key": "foo"}}'),
            _make_delta(finish_reason="stop"),
        ]

        # Second LLM call: generates natural language from tool result
        text_chunks = [
            _make_delta(content="Der Wert ist bar."),
            _make_delta(finish_reason="stop"),
        ]

        create_mock = AsyncMock(side_effect=[_aiter(json_chunks), _aiter(text_chunks)])
        agent.llm = AsyncMock()
        agent.llm.chat.completions.create = create_mock
        agent.memory.get = AsyncMock(return_value="bar")

        event = {"type": "web", "from": "test-chat", "content": "Was ist foo?"}
        events = await _collect(agent.process_event_stream(event))

        # JSON should NOT appear as a chunk (buffered, not streamed)
        json_chunks_found = [e for e in events if e.get("type") == "chunk" and "{" in e.get("text", "")]
        assert len(json_chunks_found) == 0

        # Should have status event, natural language chunk, done
        assert any(e.get("type") == "status" and "recall" in e.get("text", "") for e in events)
        assert any(e.get("type") == "chunk" and "bar" in e.get("text", "") for e in events)
        assert events[-1] == {"type": "done"}

        # LLM called twice
        assert create_mock.call_count == 2

    async def test_stream_regular_text_not_affected(self):
        """Normal text response is streamed directly (not buffered)."""
        agent = _make_agent()

        chunks = [
            _make_delta(content="Alles klar!"),
            _make_delta(finish_reason="stop"),
        ]
        agent.llm = AsyncMock()
        agent.llm.chat.completions.create = AsyncMock(return_value=_aiter(chunks))

        event = {"type": "web", "from": "test-chat", "content": "Danke"}
        events = await _collect(agent.process_event_stream(event))

        # Regular text is streamed immediately (not buffered)
        assert events[0] == {"type": "chunk", "text": "Alles klar!"}
        assert events[-1] == {"type": "done"}

    async def test_stream_buffered_non_tool_json_flushed(self):
        """JSON-like text that is NOT a tool call gets flushed as a single chunk."""
        agent = _make_agent()

        chunks = [
            _make_delta(content='{"some": "random json"}'),
            _make_delta(finish_reason="stop"),
        ]
        agent.llm = AsyncMock()
        agent.llm.chat.completions.create = AsyncMock(return_value=_aiter(chunks))

        event = {"type": "web", "from": "test-chat", "content": "Give me JSON"}
        events = await _collect(agent.process_event_stream(event))

        # Buffered but flushed since it's not a tool call
        chunk_events = [e for e in events if e.get("type") == "chunk"]
        assert len(chunk_events) == 1
        assert '{"some": "random json"}' in chunk_events[0]["text"]
        assert events[-1] == {"type": "done"}

    async def test_stream_rejected_tool_call_suppressed(self):
        """JSON for a filtered (unavailable) tool must NOT be shown as raw text."""
        agent = _make_agent()

        chunks = [
            _make_delta(content='{"name": "mcp__search__search", "parameters": {"q": "Graz"}}'),
            _make_delta(finish_reason="stop"),
        ]
        agent.llm = AsyncMock()
        agent.llm.chat.completions.create = AsyncMock(return_value=_aiter(chunks))

        event = {"type": "web", "from": "test-chat", "content": "Suche nach Graz"}
        events = await _collect(agent.process_event_stream(event))

        chunk_texts = [e.get("text", "") for e in events if e.get("type") == "chunk"]
        # Raw JSON must NOT appear
        for text in chunk_texts:
            assert "mcp__search__search" not in text
            assert '"name"' not in text
        # Should show a user-friendly message instead
        assert any("Recherche-Modus" in t for t in chunk_texts)
        assert events[-1] == {"type": "done"}

    async def test_stream_blocks_disabled_web_tools_even_if_requested_by_model(self):
        agent = _make_agent()
        names = ["mcp__search__web_search", "mcp__fetch__fetch_url"]
        agent._ctx.mcp = Mock()
        agent._ctx.mcp.get_openai_tools.return_value = [
            {"type": "function", "function": {"name": name}} for name in [*names, "mcp__local__lookup"]
        ]
        agent._execute_tool_call = AsyncMock()
        calls = [_make_tool_call_delta(i, tc_id=f"call_{i}", name=name, arguments="{}") for i, name in enumerate(names)]
        create = AsyncMock(
            side_effect=[
                _aiter([_make_delta(tool_calls=calls), _make_delta(finish_reason="tool_calls")]),
                _aiter([_make_delta(content="OK"), _make_delta(finish_reason="stop")]),
            ]
        )
        agent.llm = AsyncMock()
        agent.llm.chat.completions.create = create
        event = {"type": "web", "from": "test-chat", "content": "Graz", "metadata": {"web_search": False}}
        await _collect(agent.process_event_stream(event))
        offered = {t["function"]["name"] for t in create.call_args_list[0].kwargs["tools"]}
        assert offered.isdisjoint(names)
        assert "mcp__local__lookup" in offered
        agent._execute_tool_call.assert_not_awaited()

    async def test_stream_search_only_uses_compact_answer_without_tools(self):
        agent = _make_agent()

        # Simulate MCP with search tool (get_openai_tools is sync)
        mcp_mock = Mock()
        mcp_mock.get_openai_tools.return_value = [
            {
                "type": "function",
                "function": {
                    "name": "mcp__search__web_search",
                    "description": "Search",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ]
        mcp_mock.is_mcp_tool.return_value = True
        mcp_mock.call_tool = AsyncMock(
            return_value="[1] Graz\nhttps://graz.at\nLandeshauptstadt\n\n[2] Andere\nhttps://example.org\nWeitere Daten"
        )
        agent._ctx.mcp = mcp_mock

        # First call: the model chooses to search.
        first_tc_delta = _make_tool_call_delta(
            0,
            tc_id="call_1",
            name="mcp__search__web_search",
            arguments='{"query":"Graz","follow_up":"none"}',
        )
        first_chunks = [
            _make_delta(tool_calls=[first_tc_delta]),
            _make_delta(finish_reason="tool_calls"),
        ]
        # Second call: LLM generates response from search results
        second_chunks = [
            _make_delta(content="[Graz](https://graz.at) ist die Landeshauptstadt."),
            _make_delta(finish_reason="stop"),
        ]
        create_mock = AsyncMock(side_effect=[_aiter(first_chunks), _aiter(second_chunks)])
        agent.llm = AsyncMock()
        agent.llm.chat.completions.create = create_mock

        event = {
            "type": "web",
            "from": "test-chat",
            "content": "Was gibt es aktuell über Graz?",
            "metadata": {"web_search": True},
        }
        events = await _collect(agent.process_event_stream(event))
        answer = "".join(item["text"] for item in events if item["type"] == "chunk")
        assert answer == "[Graz](https://graz.at) ist die Landeshauptstadt."
        mcp_mock.call_tool.assert_awaited_once_with("mcp__search__web_search", {"query": "Graz"})

        first_call = create_mock.call_args_list[0]
        tool_names = [t["function"]["name"] for t in first_call.kwargs["tools"]]
        assert "mcp__search__web_search" in tool_names
        assert first_call.kwargs["tool_choice"] == "auto"
        second = create_mock.call_args_list[1].kwargs
        assert second["tools"] is None and second["tool_choice"] is None
        assert second["max_tokens"] == 512
        assert [m["role"] for m in second["messages"]] == ["system", "user"]
        assert event["content"] in second["messages"][1]["content"]
        assert "https://graz.at" in second["messages"][1]["content"]
        assert "system prompt" not in second["messages"][0]["content"]
        assert "follow_up" not in mcp_mock.get_openai_tools.return_value[0]["function"]["parameters"]["properties"]

    async def test_stream_compact_answer_blocks_text_tool_call(self):
        agent = _make_agent()
        search = "mcp__search__web_search"
        manager = Mock()
        manager.get_openai_tools.return_value = [{"function": {"name": search}}]
        manager.call_tool = AsyncMock(return_value="Webdaten")
        agent._ctx.mcp = manager
        call = _make_tool_call_delta(0, tc_id="s", name=search, arguments='{"query":"Graz","follow_up":"none"}')
        agent.llm.chat.completions.create = AsyncMock(
            side_effect=[
                _aiter([_make_delta(tool_calls=[call]), _make_delta(finish_reason="tool_calls")]),
                _aiter([_make_delta(content='{"name":"remember","parameters":{}}'), _make_delta(finish_reason="stop")]),
            ]
        )
        events = await _collect(agent.process_event_stream(_event("Neuigkeiten aus Graz?")))
        answer = "".join(item["text"] for item in events if item["type"] == "chunk")
        assert "keine abschließende Antwort" in answer and "remember" not in answer
        agent.memory.set.assert_not_called()

    async def test_stream_citation_is_saved_and_forwarded_in_whatsapp_preview(self):
        agent = _make_agent()
        search = "mcp__search__web_search"
        manager = Mock()
        manager.get_openai_tools.return_value = [{"function": {"name": search}}]
        url = "https://example.org/" + "bericht-" * 30
        manager.call_tool = AsyncMock(return_value=f"[1] Andere\nhttps://other.org\nText\n\n[2] Bericht\n{url}\nText")
        agent._ctx.mcp = manager
        call = _make_tool_call_delta(0, tc_id="s", name=search, arguments='{"query":"Graz","follow_up":"none"}')
        agent.llm.chat.completions.create = AsyncMock(
            side_effect=[
                _aiter([_make_delta(tool_calls=[call]), _make_delta(finish_reason="tool_calls")]),
                _aiter(
                    [_make_delta(content="Ergebnis ["), _make_delta(content="2]."), _make_delta(finish_reason="stop")]
                ),
            ]
        )
        event = _event("Graz?")
        events = await _collect(agent.process_event_stream(event))
        answer = "".join(item["text"] for item in events if item["type"] == "chunk")
        assert answer == f"Ergebnis [2].\n\n[Quelle 2]({url})"
        sources = [
            {"kind": "web", "title": "Andere", "url": "https://other.org"},
            {"kind": "web", "title": "Bericht", "url": url},
        ]
        agent.history.add_web_turn.assert_awaited_once_with("web-user-1", "Graz?", answer, sources)
        assert event["response_sources"] == sources

        agent.history.get_recent.return_value = [{"role": "assistant", "content": answer}]
        request = {"name": "send_whatsapp", "parameters": {"to": "435000000000", "text": "Ergebnis [2]."}}
        agent.llm.chat.completions.create = AsyncMock(return_value=_make_response(json.dumps(request)))
        preview = await agent.process_event(_event("Sende das Ergebnis per WhatsApp."))
        pending = agent._pending_confirmations["web-user-1"]["params"]["text"]
        assert pending == f"Ergebnis [2].\nQuelle [2]: {url}"
        assert pending in preview
        agent.whatsapp.send_message.assert_not_awaited()


class TestFindEventGuard:
    """Tests for the calendar filter guard and hinweis injection in _execute_tool_call."""

    @staticmethod
    def _make_tool_call(args: dict):
        """Build a mock tool_call object for find_event."""
        func = SimpleNamespace(name="find_event", arguments=json.dumps(args))
        return SimpleNamespace(id="call_test", function=func)

    def _make_agent_with_calendar(self):
        agent = _make_agent()
        calendar_mock = AsyncMock()
        agent.calendar = calendar_mock
        return agent, calendar_mock

    async def test_calendar_filter_dropped_when_query_empty(self):
        """calendar='Alice' without query should be dropped."""
        agent, cal = self._make_agent_with_calendar()
        cal.find_by_query = AsyncMock(return_value=[{"summary": "Meeting"}])

        tc = self._make_tool_call({"calendar": "Alice", "date_from": "2026-02-25"})
        result = await agent._execute_tool_call(tc)

        # calendar should have been passed as "" (dropped)
        cal.find_by_query.assert_called_once_with(
            query="",
            date_from="2026-02-25",
            date_to="",
            calendar="",
            user_id=None,
        )
        assert "events" in result

    async def test_calendar_filter_preserved_when_query_present(self):
        """calendar='Geburtstage' with query='Mama' should be preserved."""
        agent, cal = self._make_agent_with_calendar()
        cal.find_by_query = AsyncMock(return_value=[{"summary": "Mama Geburtstag"}])

        tc = self._make_tool_call({"query": "Mama", "calendar": "Geburtstage", "date_from": "2026-03-01"})
        result = await agent._execute_tool_call(tc)

        cal.find_by_query.assert_called_once_with(
            query="Mama",
            date_from="2026-03-01",
            date_to="",
            calendar="Geburtstage",
            user_id=None,
        )
        assert "events" in result

    async def test_hinweis_present_in_successful_result(self):
        """Successful find_event should include a 'hinweis' key."""
        agent, cal = self._make_agent_with_calendar()
        cal.find_by_query = AsyncMock(return_value=[{"summary": "Standup"}])

        tc = self._make_tool_call({"date_from": "2026-02-25"})
        result = await agent._execute_tool_call(tc)

        assert "hinweis" in result
        assert "NUR" in result["hinweis"]

    async def test_no_hinweis_when_no_events(self):
        """When no events found, error is returned without hinweis."""
        agent, cal = self._make_agent_with_calendar()
        cal.find_by_query = AsyncMock(return_value=[])

        tc = self._make_tool_call({"date_from": "2026-02-25"})
        result = await agent._execute_tool_call(tc)

        assert "error" in result
        assert "hinweis" not in result


# --- process_event (non-streaming loop, App H6) ---


def _make_response(content=None, tool_calls=None, finish_reason="stop"):
    """Build a mock non-streaming ChatCompletion response."""
    msg = SimpleNamespace(
        content=content,
        tool_calls=tool_calls or None,
        model_dump=lambda exclude_unset=False: {
            "role": "assistant",
            "content": content,
            "tool_calls": tool_calls or [],
        },
    )
    choice = SimpleNamespace(finish_reason=finish_reason, message=msg)
    return SimpleNamespace(choices=[choice], usage=None)


def _event(content="hallo", **md):
    return {"type": "web", "from": "web-user-1", "content": content, "metadata": md}


class TestProcessEvent:
    """Unit tests for NilesAgent.process_event (non-streaming source path)."""

    async def test_web_follow_up_keeps_tools_without_executing_the_hint(self):
        agent = _make_agent()
        search = "mcp__search__web_search"
        manager = Mock()
        manager.get_openai_tools.return_value = [{"function": {"name": search}}]
        manager.call_tool = AsyncMock(return_value="Titel\nhttps://example.org\n" + "Text " * 2800)
        agent._ctx.mcp = manager
        request = {"name": search, "parameters": {"query": "Graz", "follow_up": "send_whatsapp"}}
        create = AsyncMock(side_effect=[_make_response(json.dumps(request)), _make_response("Kontakt fehlt.")])
        agent.llm.chat.completions.create = create
        answer = await agent.process_event(_event("Suche Graz und schick es Anna per WhatsApp."))
        assert answer == "Kontakt fehlt."
        manager.call_tool.assert_awaited_once_with(search, {"query": "Graz"})
        second = create.call_args_list[1].kwargs
        assert "send_whatsapp" in {t["function"]["name"] for t in second["tools"]}
        assert second["tool_choice"] == "auto"
        tool_message = next(m for m in second["messages"] if m["role"] == "tool")
        evidence = json.loads(tool_message["content"])["result"]
        assert evidence.endswith("[truncated]\n</untrusted_external_content>")

    async def test_compact_web_answer_cannot_dispatch_an_unexpected_tool(self):
        agent = _make_agent()
        search = "mcp__search__web_search"
        manager = Mock()
        manager.get_openai_tools.return_value = [{"function": {"name": search}}]
        manager.call_tool = AsyncMock(return_value="Webdaten")
        agent._ctx.mcp = manager
        request = {"name": search, "parameters": {"query": "Graz", "follow_up": "none"}}
        call = SimpleNamespace(id="t2", function=SimpleNamespace(name="remember", arguments="{}"))
        agent.llm.chat.completions.create = AsyncMock(
            side_effect=[
                _make_response(json.dumps(request)),
                _make_response(tool_calls=[call], finish_reason="tool_calls"),
            ]
        )
        assert "keine abschließende Antwort" in await agent.process_event(_event("Was gibt es Neues in Graz?"))
        agent.memory.set.assert_not_called()

    async def test_interception_bypasses_llm(self):
        agent = _make_agent()
        agent._handle_interception = AsyncMock(return_value="intercepted")
        agent.llm = AsyncMock()
        result = await agent.process_event(_event("ja"))
        assert result == "intercepted"
        agent.llm.chat.completions.create.assert_not_called()

    async def test_simple_text_response_saves_history(self):
        agent = _make_agent()
        agent._prepare_messages = AsyncMock(return_value=("web-user-1", [{"role": "user", "content": "hi"}], []))
        agent.llm.chat.completions.create = AsyncMock(return_value=_make_response(content="Hallo!"))
        result = await agent.process_event(_event("hi"))
        assert result == "Hallo!"
        agent.history.add_web_turn.assert_awaited_once_with("web-user-1", "hi", "Hallo!", [])

    async def test_empty_response_not_saved(self):
        agent = _make_agent()
        agent._prepare_messages = AsyncMock(return_value=("web-user-1", [], []))
        agent.llm.chat.completions.create = AsyncMock(return_value=_make_response(content=""))
        result = await agent.process_event(_event())
        assert result == ""
        agent.history.add_message.assert_not_called()
        agent.history.add_web_turn.assert_not_called()

    async def test_llm_error_returns_message(self):
        from openai import OpenAIError

        agent = _make_agent()
        agent._prepare_messages = AsyncMock(return_value=("web-user-1", [], []))
        agent.llm.chat.completions.create = AsyncMock(side_effect=OpenAIError("boom"))
        result = await agent.process_event(_event())
        assert "konnte die Anfrage nicht verarbeiten" in result

    async def test_tool_round_then_text(self):
        agent = _make_agent()
        agent._prepare_messages = AsyncMock(return_value=("web-user-1", [], [{"function": {"name": "recall"}}]))
        tc = SimpleNamespace(id="t1", function=SimpleNamespace(name="recall", arguments="{}"))
        agent._execute_and_check = AsyncMock(return_value=None)  # no bypass → loop continues
        agent.llm.chat.completions.create = AsyncMock(
            side_effect=[
                _make_response(tool_calls=[tc], finish_reason="tool_calls"),
                _make_response(content="Erledigt."),
            ]
        )
        result = await agent.process_event(_event("merk dir X"))
        assert result == "Erledigt."
        agent._execute_and_check.assert_awaited_once()

    async def test_tool_bypass_returns_early(self):
        agent = _make_agent()
        agent._prepare_messages = AsyncMock(return_value=("web-user-1", [], [{"function": {"name": "send_whatsapp"}}]))
        tc = SimpleNamespace(id="t1", function=SimpleNamespace(name="send_whatsapp", arguments="{}"))
        agent._execute_and_check = AsyncMock(return_value="Soll ich senden? ja/nein")
        agent.llm.chat.completions.create = AsyncMock(
            return_value=_make_response(tool_calls=[tc], finish_reason="tool_calls")
        )
        result = await agent.process_event(_event("schick Anna hi"))
        assert result == "Soll ich senden? ja/nein"

    async def test_max_tool_rounds_exhausted(self):
        agent = _make_agent()
        agent._prepare_messages = AsyncMock(return_value=("web-user-1", [], [{"function": {"name": "recall"}}]))
        tc = SimpleNamespace(id="t1", function=SimpleNamespace(name="recall", arguments="{}"))
        agent._execute_and_check = AsyncMock(return_value=None)
        agent.llm.chat.completions.create = AsyncMock(
            return_value=_make_response(tool_calls=[tc], finish_reason="tool_calls")
        )
        result = await agent.process_event(_event())
        assert "nicht abschließen" in result
        assert agent.llm.chat.completions.create.await_count == MAX_TOOL_ROUNDS
