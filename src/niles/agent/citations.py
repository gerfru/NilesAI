# SPDX-License-Identifier: AGPL-3.0-only
"""Resolve numbered search citations without another model or network call."""

import json
import re

from .context import WEB_SEARCH

_REFERENCE = re.compile(r"\[(\d+)\](?!\()")
_RESULT = re.compile(r"^\[(\d+)\] [^\n]*\n(https?://[^\s<>]+)\n", re.MULTILINE)
_LINK = re.compile(r"\[(?:Quelle )?(\d+)\]\((https?://[^\s<>]+)\)")


def _unique_links(pattern: re.Pattern[str], text: str) -> dict[str, str]:
    links: dict[str, set[str]] = {}
    for number, url in pattern.findall(text):
        links.setdefault(number, set()).add(url)
    return {number: next(iter(urls)) for number, urls in links.items() if len(urls) == 1}


def _sources(messages: list[dict], *, previous: bool = False) -> dict[str, str]:
    start = next((i for i in reversed(range(len(messages))) if messages[i]["role"] == "user"), 0)
    searches = [
        call["id"]
        for msg in messages[start:]
        for call in msg.get("tool_calls") or []
        if isinstance(call, dict) and call["function"]["name"] == WEB_SEARCH
    ]
    if searches:
        # Separate searches reuse the same numbers. Never guess which one was cited.
        if len(searches) != 1:
            return {}
        for msg in messages[start:]:
            if msg.get("tool_call_id") == searches[0]:
                data = json.loads(msg["content"])
                result = data.get("result") if isinstance(data, dict) else None
                if isinstance(result, str):
                    return _unique_links(_RESULT, result)
        return {}
    if previous and start and messages[start - 1]["role"] == "assistant":
        return _unique_links(_LINK, messages[start - 1]["content"])
    return {}


def citation_suffix(text: str, messages: list[dict]) -> str:
    """Append only missing links so already-streamed text stays untouched."""
    refs = dict.fromkeys(_REFERENCE.findall(text))
    if not refs:
        return ""
    sources = _sources(messages)
    return "".join(f"\n\n[Quelle {n}]({sources[n]})" for n in refs if n in sources and sources[n] not in text)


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
