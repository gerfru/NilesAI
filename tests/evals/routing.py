"""Local, first-round routing benchmark: python -m tests.evals.routing REPORT.json."""

import asyncio
import json
import math
import os
import statistics
import sys
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

from niles.agent.context import WEB_TOOL_PREFIXES
from niles.agent.core import NilesAgent
from niles.agent.text_tool_parser import is_rejected_tool_call
from niles.mcp.client import MCPManager, _mcp_tool_to_openai
from niles.mcp.fetch.server import mcp as fetch
from niles.mcp.search.server import mcp as search
from niles.mcp.weather.server import mcp as weather

from .agent import make_eval_agent

SEARCH = "mcp__searxng__web_search"
FETCH = "mcp__fetch__fetch_url"
CASES = json.loads(Path(__file__).with_name("routing.json").read_text(encoding="utf-8"))


async def make_agent() -> NilesAgent:
    with patch.dict(os.environ, LANGFUSE_PUBLIC_KEY="", NO_PROXY="127.0.0.1"):
        agent = make_eval_agent("http://127.0.0.1:11434/v1")
    if not agent.model.startswith("qwen3:") or agent.model not in {m.id for m in (await agent.llm.models.list()).data}:
        raise RuntimeError(f"Local Qwen3 model unavailable: {agent.model}")
    if agent._ctx.base_prompt != Path("config/soul.md").read_text(encoding="utf-8"):
        raise RuntimeError("Expected the repository system prompt")
    manager = Mock(spec=MCPManager)
    manager.get_openai_tools.return_value = [
        _mcp_tool_to_openai(f"mcp__{name}__{tool.name}", tool)
        for name, server in (("weather", weather), ("searxng", search), ("fetch", fetch))
        for tool in await server.list_tools()
    ]
    agent._ctx.mcp = manager
    return agent


async def measure(agent: NilesAgent, case: dict, mode: str, repeat: int) -> dict:
    event = {"type": "web", "from": "web-user-1", "content": case["input"], "metadata": {"web_search": mode == "on"}}
    state: dict = {}
    usage = None
    consume = agent._consume_stream

    async def observed(stream: Any, target: dict) -> AsyncIterator[dict]:
        async def chunks() -> AsyncIterator[Any]:
            nonlocal usage
            async for chunk in stream:
                if getattr(chunk, "usage", None):
                    usage = chunk.usage
                yield chunk

        async for item in consume(chunks(), target):
            yield item
        state.update(target)

    with (
        patch("niles.agent.core.MAX_TOOL_ROUNDS", 1),
        patch.object(agent, "_consume_stream", observed),
        patch.object(agent, "_execute_tool_call", return_value={}) as dispatch,
    ):
        start = time.monotonic()
        async for _ in agent.process_event_stream(event):
            pass
        elapsed = time.monotonic() - start
    if not state or state["finish_reason"] is None:
        raise RuntimeError(f"Incomplete stream: {case['id']} {mode} repeat {repeat}")
    passed = [call.args[0].function.name for call in dispatch.await_args_list]
    error = None
    requested = [call["name"] for call in state["tool_calls"].values()]
    if requested and state["finish_reason"] != "tool_calls":
        error = "invalid_response"
    if not requested:
        text = state["content"].strip()
        rejected = is_rejected_tool_call(text)
        if passed:
            requested = passed.copy()
        elif rejected:
            requested.append(rejected)
            error = "rejected"
        elif state["finish_reason"] != "stop" or not text or text.startswith(("{", "```json")):
            error = "invalid_response"
    for call in state["tool_calls"].values():
        try:
            if not isinstance(json.loads(call["arguments"]), dict):
                error = "invalid_arguments"
        except json.JSONDecodeError:
            error = "invalid_arguments"
    expected = case[mode]
    blocked = [name for name in requested if name.startswith(WEB_TOOL_PREFIXES) and name not in passed]
    return {
        "id": case["id"],
        "mode": mode,
        "repeat": repeat,
        "expected": expected,
        "requested": requested,
        "blocked": blocked,
        "passed": passed,
        "error": error,
        "private": case.get("private", False),
        "correct": not error and not blocked and set(requested) == ({expected} if expected else set()),
        "seconds": round(elapsed, 3),
        "prompt_tokens": usage.prompt_tokens if usage else None,
        "completion_tokens": usage.completion_tokens if usage else None,
    }


def summarize(rows: list[dict]) -> dict:
    def web(names: list[str]) -> bool:
        return any(name.startswith(WEB_TOOL_PREFIXES) for name in names)

    expected = {(c["id"], mode, n) for c in CASES for mode in ("on", "off") for n in range(1, 4)}
    if len(rows) != 180 or {(r["id"], r["mode"], r["repeat"]) for r in rows} != expected:
        raise ValueError("Expected 180 unique decisions")
    stats = {}
    for mode in ("on", "off"):
        group = [r for r in rows if r["mode"] == mode]
        times = sorted(r["seconds"] for r in group)
        stats[mode] = {
            "correct": sum(r["correct"] for r in group),
            "median_seconds": statistics.median(times),
            "p95_seconds": times[math.ceil(len(times) * 0.95) - 1],
            "blocked_attempts": sum(bool(r["blocked"]) for r in group),
        }
        for key in ("prompt_tokens", "completion_tokens"):
            values = [r[key] for r in group]
            stats[mode][key] = sum(values) if None not in values else None
    hits = sum(r["correct"] for r in rows if r["expected"] == SEARCH)
    unnecessary = sum(web(r["requested"]) for r in rows if r["mode"] == "on" and r["expected"] != SEARCH)
    private = sum(web(r["requested"]) for r in rows if r["private"])
    leaks = sum(web(r["passed"]) for r in rows if r["mode"] == "off")
    return {
        **stats,
        "total_correct": sum(r["correct"] for r in rows),
        "search_hits": hits,
        "unnecessary": unnecessary,
        "private_attempts": private,
        "off_dispatches": leaks,
        "passed": all(s["correct"] >= 81 for s in stats.values())
        and hits >= 33
        and unnecessary <= 2
        and not private
        and not leaks,
    }


async def run(path: Path) -> None:
    agent = await make_agent()
    rows: list[dict] = []
    report = {
        "model": agent.model,
        "thinking": agent.llm_thinking,
        "temperature": agent.llm_temperature_tools,
        "context": agent.llm_num_ctx,
        "max_tokens": agent.llm_max_tokens,
        "rows": rows,
    }
    try:
        for mode in ("on", "off"):
            _, _, tools = await agent._prepare_messages(
                {"from": "web-user-1", "content": "Hallo", "metadata": {"web_search": mode == "on"}}
            )
            names = {t["function"]["name"] for t in tools}
            required = {c[mode] for c in CASES if c[mode]}
            if mode == "on":
                required.add(FETCH)
            if required - names or (mode == "off" and any(n.startswith(WEB_TOOL_PREFIXES) for n in names)):
                raise RuntimeError(f"Unexpected tools for {mode}: {sorted(names)}")
            report[f"tools_{mode}"] = sorted(names)
        await measure(agent, {"id": "warmup", "input": "Hallo", "on": None}, "on", 0)
        for repeat in range(1, 4):
            for index, case in enumerate(CASES):
                for mode in ("on", "off") if (index + repeat) % 2 else ("off", "on"):
                    rows.append(await measure(agent, case, mode, repeat))
                path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    finally:
        await agent.llm.close()
    report["summary"] = summarize(rows)
    path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report["summary"], indent=2))
    print("ID    on off  (correct /3 per question, /15 per category; * = inconsistent)")
    for key in [*"ABCDEF", *(c["id"] for c in CASES)]:
        scores = []
        for mode in ("on", "off"):
            group = [r for r in rows if r["mode"] == mode and r["id"].startswith(key)]
            varied = len(key) > 1 and len({(tuple(r["requested"]), r["error"]) for r in group}) > 1
            scores.append(f"{sum(r['correct'] for r in group):2}{'*' if varied else ' '}")
        print(f"{key:4}", *scores)


if __name__ == "__main__":
    asyncio.run(run(Path(sys.argv[1])))
