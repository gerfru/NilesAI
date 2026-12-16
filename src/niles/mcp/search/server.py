# SPDX-License-Identifier: AGPL-3.0-only
"""Brave LLM Context MCP server."""

import logging
import os
from html import unescape
from typing import Literal
from urllib.parse import urlsplit

import httpx
from mcp.server import MCPServer
from pydantic import BaseModel, ValidationError

logger = logging.getLogger(__name__)
mcp = MCPServer("search")
_ENDPOINT = "https://api.search.brave.com/res/v1/llm/context"
_LIMIT = 5


class _Hit(BaseModel):
    url: str
    title: str
    snippets: list[str]


class _Grounding(BaseModel):
    generic: list[_Hit]


class _Response(BaseModel):
    grounding: _Grounding


@mcp.tool()
async def web_search(query: str, freshness: Literal["pd", "pw", "pm"] | None = None) -> str:
    """Websuche: kurze öffentliche Stichworte, nie private Daten.

    Zeitfilter nur bei Bedarf: pd Tag, pw Woche (jüngste Ereignisse), pm Monat.
    """
    key = os.environ.get("BRAVE_SEARCH_API_KEY", "").strip()
    if not key:
        return "Fehler: BRAVE_SEARCH_API_KEY nicht konfiguriert."
    query = query.strip()
    if not query or len(query) > 400 or len(query.split()) > 50:
        return "Fehler: Bitte 1 bis 50 Suchbegriffe mit maximal 400 Zeichen eingeben."
    params: dict[str, str | int] = {
        "q": query,
        "count": _LIMIT,
        "maximum_number_of_urls": _LIMIT,
        "maximum_number_of_tokens": 2048,
    }
    if freshness:
        params["freshness"] = freshness
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.get(
                _ENDPOINT,
                headers={"X-Subscription-Token": key, "Accept": "application/json"},
                params=params,
            )
        response.raise_for_status()
        data = _Response.model_validate_json(response.content)
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        logger.warning("Brave Search HTTP %d", status)
        if status == 429:
            return "Fehler: Anfragelimit der Websuche erreicht. Bitte später erneut versuchen."
        if status in (401, 403):
            return "Fehler: Zugriff auf Brave Search abgelehnt. API-Schlüssel prüfen."
        return f"Fehler bei der Websuche (HTTP {status})."
    except httpx.HTTPError:
        logger.warning("Brave Search request failed")
        return "Fehler: Brave Search ist derzeit nicht erreichbar."
    except ValidationError:
        logger.warning("Invalid Brave Search response")
        return "Fehler: Ungültige Antwort von Brave Search."

    lines: list[str] = []
    seen: set[str] = set()
    for hit in data.grounding.generic:
        url = hit.url.strip()
        try:
            parsed = urlsplit(url)
        except ValueError:
            continue
        if parsed.scheme not in ("http", "https") or not parsed.hostname or url in seen:
            continue
        snippets = "\n".join(unescape(text.strip()) for text in hit.snippets if text.strip())
        if not snippets:
            continue
        seen.add(url)
        title = " ".join(unescape(hit.title).split())
        lines.append(f"[{len(lines) + 1}] {title}\n{url}\n{snippets}")
        if len(lines) == _LIMIT:
            break
    return "\n\n".join(lines) or "Keine Ergebnisse gefunden."
