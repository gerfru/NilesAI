"""Tests for the context-window budget (W9): history trim, num_ctx, MCP cap."""

import json
from unittest.mock import AsyncMock, Mock, patch

import pytest

from niles.agent.context import WEB_SEARCH, ContextBuilder, WebContextFull
from niles.agent.core import NilesAgent
from niles.agent.prompts import wrap_untrusted
from niles.config import Settings
from niles.tokens import count_tokens


def _settings(**overrides):
    defaults = dict(
        _env_file=None,
        postgres_password="test",  # pragma: allowlist secret
        evolution_api_key="test",  # pragma: allowlist secret
        niles_api_key="test",  # pragma: allowlist secret
    )
    defaults.update(overrides)
    return Settings(**defaults)


def _ctx(config):
    return ContextBuilder(
        config=config,
        contacts=AsyncMock(),
        whatsapp=AsyncMock(),
        memory=AsyncMock(),
        history=AsyncMock(),
        base_prompt="Du bist Niles.",
    )


class TestHistoryBudget:
    async def test_trims_history_to_token_budget(self):
        ctx = _ctx(_settings(llm_num_ctx=1500, llm_max_tokens=1000))
        ctx.memory.list_all = AsyncMock(return_value=[])
        ctx.get_calendar_source_names = AsyncMock(return_value=[])
        history = [{"role": "user", "content": "lange nachricht " * 30} for _ in range(40)]
        ctx.history.get_recent = AsyncMock(return_value=history)

        _, messages, _ = await ctx.prepare_messages({"from": "web-user-1", "content": "hi"}, [])

        non_system = [m for m in messages if m["role"] != "system"]
        # final current message + a heavily trimmed history (far below 40)
        assert messages[0]["role"] == "system"
        assert non_system[-1] == {"role": "user", "content": "hi"}
        assert len(non_system) - 1 < 40

    async def test_keeps_history_when_budget_large(self):
        ctx = _ctx(_settings(llm_num_ctx=32000, llm_max_tokens=1000))
        ctx.memory.list_all = AsyncMock(return_value=[])
        ctx.get_calendar_source_names = AsyncMock(return_value=[])
        history = [{"role": "user", "content": "kurz"} for _ in range(5)]
        ctx.history.get_recent = AsyncMock(return_value=history)

        _, messages, _ = await ctx.prepare_messages({"from": "web-user-1", "content": "hi"}, [])

        non_system = [m for m in messages if m["role"] != "system"]
        assert len(non_system) - 1 == 5


class TestWebBudget:
    def _turn(self, args):
        call = {"id": "s", "function": {"name": WEB_SEARCH, "arguments": json.dumps(args)}}
        result = wrap_untrusted("web", 'Tabelle "Zeile"\n' * 900)
        return [
            {"role": "system", "content": "Privater Kontext"},
            {"role": "user", "content": "Frage"},
            {"role": "assistant", "tool_calls": [call]},
            {"role": "tool", "tool_call_id": "s", "content": json.dumps({"result": result})},
        ]

    @pytest.mark.parametrize("args", [{}, {"follow_up": False}, {"follow_up": "unknown"}, {"follow_up": "find_event"}])
    def test_unclear_or_follow_up_preserves_tools_and_limits_serialized_results(self, args):
        ctx = _ctx(_settings(llm_num_ctx=4096))
        messages = self._turn(args)
        tools = [{"function": {"name": WEB_SEARCH}}]
        prompt, offered, limit = ctx.prepare_web_round(messages, tools)
        assert offered == tools
        assert prompt[0]["content"].startswith(messages[0]["content"])
        assert prompt[1] == messages[1]
        assert "follow_up" not in prompt[2]["tool_calls"][0]["function"]["arguments"]
        assert prompt[3]["tool_call_id"] == prompt[2]["tool_calls"][0]["id"]
        assert "[truncated]" not in messages[-1]["content"]
        assert count_tokens(json.dumps([*prompt, tools], ensure_ascii=False)) + limit + 256 <= 4096

    def test_multiple_tools_prevent_compact_answer(self):
        ctx = _ctx(_settings())
        messages = self._turn({"follow_up": "none"})
        messages[2]["tool_calls"].append({"id": "c", "function": {"name": "find_contact"}})
        messages.append({"role": "tool", "tool_call_id": "c", "content": "{}"})
        tools = [{"function": {"name": "find_contact"}}]
        prompt, offered, _ = ctx.prepare_web_round(messages, tools)
        assert offered == tools and prompt[-1] == messages[-1]

    def test_recent_history_only_kept_for_continuation(self):
        ctx = _ctx(_settings(llm_num_ctx=4096))
        for hint in ("none", "unknown"):
            messages = self._turn({"follow_up": hint})
            messages.insert(1, {"role": "user", "content": "Empfänger ist Anna."})
            messages[-1]["content"] = json.dumps({"result": wrap_untrusted("web", "Quelle")})
            prompt, _, _ = ctx.prepare_web_round(messages, [{"function": {"name": WEB_SEARCH}}])
            assert ("Anna" in str(prompt)) == (hint == "unknown")
            assert ("Privater Kontext" in str(prompt)) == (hint == "unknown")

    def test_no_space_for_evidence_stops_instead_of_dropping_the_question(self):
        ctx = _ctx(_settings(llm_num_ctx=1024))
        messages = self._turn({"follow_up": "none"})
        messages[1]["content"] = "Frage " * 2000
        with pytest.raises(WebContextFull):
            ctx.prepare_web_round(messages, [])


class TestNumCtx:
    async def test_num_ctx_passed_via_extra_body(self):
        with (
            patch("niles.agent.core.AsyncOpenAI"),
            patch("niles.agent.core.load_system_prompt", return_value="sp"),
        ):
            agent = NilesAgent(
                config=_settings(llm_num_ctx=4242),
                contacts=AsyncMock(),
                whatsapp=AsyncMock(),
                memory=AsyncMock(),
                history=AsyncMock(),
            )
        agent.llm = Mock()
        agent.llm.chat.completions.create = AsyncMock(return_value="ok")
        await agent._llm_create(model="m", messages=[])
        kwargs = agent.llm.chat.completions.create.call_args.kwargs
        assert kwargs["extra_body"]["options"]["num_ctx"] == 4242


class TestThinking:
    def _agent(self, **overrides):
        with (
            patch("niles.agent.core.AsyncOpenAI"),
            patch("niles.agent.core.load_system_prompt", return_value="sp"),
        ):
            agent = NilesAgent(
                config=_settings(**overrides),
                contacts=AsyncMock(),
                whatsapp=AsyncMock(),
                memory=AsyncMock(),
                history=AsyncMock(),
            )
        agent.llm = Mock()
        agent.llm.chat.completions.create = AsyncMock(return_value="ok")
        return agent

    async def test_thinking_off_injects_reasoning_effort_none(self):
        agent = self._agent(llm_thinking=False)
        await agent._llm_create(model="m", messages=[])
        kwargs = agent.llm.chat.completions.create.call_args.kwargs
        assert kwargs["extra_body"]["reasoning_effort"] == "none"

    async def test_thinking_on_omits_reasoning_effort(self):
        agent = self._agent(llm_thinking=True)
        await agent._llm_create(model="m", messages=[])
        kwargs = agent.llm.chat.completions.create.call_args.kwargs
        assert "reasoning_effort" not in kwargs["extra_body"]

    async def test_update_llm_toggles_thinking_live(self):
        agent = self._agent(llm_thinking=False)
        await agent.update_llm(thinking=True)
        assert agent.llm_thinking is True
        await agent._llm_create(model="m", messages=[])
        kwargs = agent.llm.chat.completions.create.call_args.kwargs
        assert "reasoning_effort" not in kwargs["extra_body"]


class TestMcpTokenCap:
    async def test_large_result_truncated_to_token_cap(self):
        from niles.agent.tools.mcp import handle_mcp_tool

        ctx = Mock()
        ctx.config.mcp_max_result_tokens = 5
        ctx.mcp.is_mcp_tool.return_value = True
        ctx.mcp.call_tool = AsyncMock(return_value="wort " * 200)
        out = await handle_mcp_tool("mcp__weather__forecast", {}, ctx)
        assert "[truncated]" in out["result"]
        body = out["result"].split("\n...[truncated]")[0]
        assert count_tokens(body) <= 5
