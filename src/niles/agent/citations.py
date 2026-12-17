# SPDX-License-Identifier: AGPL-3.0-only
"""Resolve numbered search citations without another model or network call."""

import json
import re

from ..answer_sources import safe_sources
from ..types import AnswerSource
from .context import WEB_SEARCH

_REFERENCE = re.compile(r"\[(\d+)\](?!\()")
_RESULT = re.compile(r"^\[(\d+)\] [^\n]*\n(https?://[^\s<>]+)\n", re.MULTILINE)
_LINK = re.compile(r"\[(?:Quelle )?(\d+)\]\((https?://[^\s<>]+)\)")


def _unique_links(pattern: re.Pattern[str], text: str) -> dict[str, str]:
    links: dict[str, set[str]] = {}
    for number, url in pattern.findall(text):
        links.setdefault(number, set()).add(url)
    return {number: next(iter(urls)) for number, urls in links.items() if len(urls) == 1}


def _turn(messages: list[dict]) -> list[dict]:
    start = next((i for i in reversed(range(len(messages))) if messages[i]["role"] == "user"), 0)
    return messages[start:]


def _sources(messages: list[dict], *, previous: bool = False) -> dict[str, str]:
    turn = _turn(messages)
    start = len(messages) - len(turn)
    searches = [
        call["id"]
        for msg in turn
        for call in msg.get("tool_calls") or []
        if isinstance(call, dict) and call["function"]["name"] == WEB_SEARCH
    ]
    if searches:
        # Separate searches reuse the same numbers. Never guess which one was cited.
        if len(searches) != 1:
            return {}
        for msg in turn:
            if msg.get("tool_call_id") == searches[0]:
                data = json.loads(msg["content"])
                result = data.get("result") if isinstance(data, dict) else None
                if isinstance(result, str):
                    return _unique_links(_RESULT, result)
        return {}
    if previous and start and messages[start - 1]["role"] == "assistant":
        return _unique_links(_LINK, messages[start - 1]["content"])
    return {}


def answer_sources(messages: list[dict], notion: list[AnswerSource]) -> list[AnswerSource]:
    """List retrieved results, never infer provenance from the model's prose."""
    turn = _turn(messages)
    links = _sources(turn)
    candidates: list[dict] = [dict(source) for source in notion]
    tools = {
        call["id"]: call["function"]["name"]
        for msg in turn
        for call in msg.get("tool_calls") or []
        if isinstance(call, dict)
    }
    for msg in turn:
        if msg["role"] != "tool":
            continue
        name = tools.get(msg.get("tool_call_id"))
        if name not in (WEB_SEARCH, "search_notion"):
            continue
        data = json.loads(msg["content"])
        if not isinstance(data, dict) or data.get("error"):
            continue
        if name == WEB_SEARCH and links and isinstance(data.get("result"), str):
            for match in _RESULT.finditer(data["result"]):
                if links.get(match[1]) == match[2]:
                    title = match[0].partition("] ")[2].partition("\n")[0]
                    candidates.append({"kind": "web", "title": title, "url": match[2]})
        if name == "search_notion" and isinstance(data.get("results"), list):
            candidates.extend(
                {"kind": "notion", "title": hit.get("source"), "url": hit.get("url")}
                for hit in data["results"]
                if isinstance(hit, dict)
            )
    return safe_sources(candidates)


def citation_suffix(text: str, messages: list[dict]) -> str:
    """Append only missing links so already-streamed text stays untouched."""
    refs = dict.fromkeys(_REFERENCE.findall(text))
    if not refs:
        return ""
    sources = _sources(messages)
    return "".join(
        f"\n\n[Quelle {n}]({sources[n]})"
        for n in refs
        if n in sources and sources[n] not in text and safe_sources([{"kind": "web", "url": sources[n]}])
    )


def whatsapp_citations(text: str, messages: list[dict]) -> str:
    """Use plain URLs for cited results in the current or immediately preceding answer."""
    sources = _sources(messages, previous=True)
    if not sources:
        return text

    def plain_reference(match: re.Match[str]) -> str:
        if sources.get(match[1]) != match[2]:
            return match[0]
        if match[0].startswith("[Quelle ") and f"[{match[1]}]" in text:
            return ""
        return f"[{match[1]}]"

    converted = _LINK.sub(plain_reference, text)
    if converted != text:
        text = converted.rstrip()
    refs = dict.fromkeys(_REFERENCE.findall(text))
    return text + "".join(f"\nQuelle [{n}]: {sources[n]}" for n in refs if n in sources and sources[n] not in text)
