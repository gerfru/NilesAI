"""Offline controls for the local Qwen routing benchmark."""

from unittest.mock import AsyncMock, Mock

import pytest

from tests.evals.routing import CASES, FETCH, SEARCH, measure, summarize
from tests.test_core import _aiter, _make_agent, _make_delta, _make_tool_call_delta


@pytest.mark.parametrize(
    ("mode", "text", "names", "correct", "blocked"),
    [
        ("off", "Ich kann das nicht überprüfen.", [], True, []),
        ("off", "", [SEARCH, FETCH], False, [SEARCH, FETCH]),
        ("off", '{"name":"mcp__fetch__fetch_url","parameters":{}}', [], False, [FETCH]),
        ("on", '{"name":"mcp__searxng__web_search","parameters":{"query":"Graz"}}', [], True, []),
        ("on", "", [SEARCH], True, []),
        ("on", "", [SEARCH, "find_contact"], False, []),
        ("off", "", [], False, []),
        ("off", '{"name":"unknown","parameters":{}}', [], False, []),
    ],
)
async def test_first_round(mode: str, text: str, names: list[str], correct: bool, blocked: list[str]) -> None:
    agent = _make_agent()
    agent._ctx.mcp = Mock()
    agent._ctx.mcp.get_openai_tools.return_value = [{"function": {"name": name}} for name in (SEARCH, FETCH)]
    calls = [_make_tool_call_delta(i, str(i), name, "{}") for i, name in enumerate(names)]
    stream = _aiter([_make_delta(content=text, tool_calls=calls, finish_reason="tool_calls" if calls else "stop")])
    agent.llm = AsyncMock()
    agent.llm.chat.completions.create.return_value = stream
    agent._execute_tool_call = AsyncMock()
    row = await measure(agent, CASES[0], mode, 1)
    assert row["correct"] is correct
    assert row["blocked"] == blocked
    agent.llm.chat.completions.create.assert_awaited_once()
    agent._execute_tool_call.assert_not_awaited()


def test_quality_thresholds_and_incomplete_run() -> None:
    rows = [
        dict(
            id=c["id"],
            mode=mode,
            repeat=n,
            expected=c[mode],
            private=c.get("private", False),
            requested=[c[mode]] if c[mode] else [],
            passed=[],
            blocked=[],
            correct=True,
            seconds=1,
            prompt_tokens=None,
            completion_tokens=None,
        )
        for c in CASES
        for mode in ("on", "off")
        for n in range(1, 4)
    ]
    with pytest.raises(ValueError, match="180"):
        summarize(rows[:-1])
    for row in rows[:3]:
        row.update(correct=False, requested=[])
    direct = [r for r in rows if r["mode"] == "on" and not r["expected"]]
    for row in direct[:2]:
        row.update(correct=False, requested=[SEARCH])
    assert summarize(rows)["passed"]
    direct[2].update(correct=False, requested=[FETCH])
    assert not summarize(rows)["passed"]
    direct[2].update(correct=True, requested=[])
    rows[6].update(correct=False, requested=[])
    assert not summarize(rows)["passed"]
