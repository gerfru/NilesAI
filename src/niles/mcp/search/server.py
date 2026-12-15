# SPDX-License-Identifier: AGPL-3.0-only
"""SearXNG Web Search MCP server.

Provides one tool:
- web_search: meta-search via a local SearXNG instance

Configuration via environment variables:
  SEARXNG_URL            SearXNG base URL (required, e.g. "http://searxng:8080")
  SEARXNG_RESULT_COUNT   Default max results (default: 10)
  SEARXNG_LANGUAGE       Default language code (default: "de")
  SEARXNG_RERANK_MODEL   Ollama embedding model; empty disables reranking
  SEARXNG_RERANK_URL     Ollama base URL (default: host.docker.internal:11434)
  SEARXNG_BLOCK_DOMAINS  Optional comma-separated host blocklist
"""

import logging
import os
from urllib.parse import urlsplit

import httpx
from mcp.server import MCPServer

from niles.http_retry import retry_http
from niles.sync.ollama_embedder import OllamaEmbedder

logger = logging.getLogger(__name__)
mcp = MCPServer("search")

_DEFAULT_RESULT_COUNT = 10
_DEFAULT_LANGUAGE = "de"
_TIMEOUT = 10

# Query keywords that signal a recency-sensitive request → prefer the news category.
_RECENCY_KEYWORDS = (
    "letzte",
    "letztes",
    "letzten",
    "aktuell",
    "neueste",
    "neuste",
    "heute",
    "gestern",
    "ergebnis",
    "spielstand",
    "news",
    "latest",
    "recent",
    "today",
    "score",
    "result",
)
# Reranking (relevance ordering via embeddings). Enabled when a model is set.
_DEFAULT_RERANK_MODEL = "nomic-embed-text"
_DEFAULT_OLLAMA_URL = "http://host.docker.internal:11434"


def _get_blocked_domains() -> set[str]:
    """Optional host blocklist (env SEARXNG_BLOCK_DOMAINS, comma-separated; default empty)."""
    return {
        d.strip().lower().removeprefix("www.")
        for d in os.environ.get("SEARXNG_BLOCK_DOMAINS", "").split(",")
        if d.strip()
    }


def _is_blocked(r: dict, domains: set[str]) -> bool:
    """True if a result's host is in the blocklist."""
    if not domains:
        return False
    try:
        host = urlsplit(r.get("url") or "").hostname
    except ValueError:
        return False
    host = host.lower().removeprefix("www.") if host else ""
    return bool(host) and any(host == d or host.endswith("." + d) for d in domains)


def _cosine(a: list[float], b: list[float]) -> float:
    """Cosine similarity of two vectors (0.0 if either is degenerate)."""
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    return dot / (na * nb) if na and nb else 0.0


async def _rerank(query: str, results: list[dict], model: str, ollama_url: str) -> list[dict] | None:
    """Reorder *results* by cosine similarity to *query* (nomic task prefixes).

    Returns the reranked list, or None if embedding failed so the caller can
    fall back to the date-based ordering. Query + all documents are embedded in
    two batched calls.
    """
    embedder = OllamaEmbedder(ollama_url, model=model)
    try:
        q_vec = await embedder.embed(query, prefix="search_query: ")
        if q_vec is None:
            return None
        docs = [f"{r.get('title', '')} {r.get('content', '')}".strip() for r in results]
        doc_vecs = await embedder.embed_batch(docs, prefix="search_document: ")
        if doc_vecs is None or len(doc_vecs) != len(results):
            return None
        ranked = sorted(zip(results, doc_vecs), key=lambda rv: _cosine(q_vec, rv[1]), reverse=True)
        return [r for r, _ in ranked]
    except httpx.HTTPError, OSError, ValueError, TypeError, AttributeError, KeyError, IndexError:
        logger.exception("Search result reranking failed; using date-based ordering")
        return None
    finally:
        await embedder.close()


def _get_config() -> tuple[str, int, str]:
    """Read SearXNG config from environment.

    Returns (base_url, result_count, language).
    Raises ValueError if SEARXNG_URL is not set.
    """
    url = os.environ.get("SEARXNG_URL", "")
    if not url:
        raise ValueError("SEARXNG_URL nicht konfiguriert. SearXNG-Instanz-URL muss gesetzt sein.")
    count = int(os.environ.get("SEARXNG_RESULT_COUNT", str(_DEFAULT_RESULT_COUNT)))
    lang = os.environ.get("SEARXNG_LANGUAGE", _DEFAULT_LANGUAGE)
    return url.rstrip("/"), count, lang


@retry_http
async def _fetch_searxng(base_url: str, params: dict) -> dict:
    """HTTP call to SearXNG API (retryable on transient failures)."""
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        resp = await client.get(f"{base_url}/search", params=params)
        resp.raise_for_status()
        return resp.json()


@mcp.tool()
async def web_search(
    query: str,
    result_count: int = 0,
    categories: list[str] | None = None,
    language: str | None = None,
    time_range: str | None = None,
) -> str:
    """Durchsucht das Web ueber SearXNG (mehrere Suchmaschinen gleichzeitig).

    Rufe dies auf fuer Fragen zu aktuellen Ereignissen, Ergebnissen, News,
    Personen, Preisen oder jedem Fakt, den du nicht sicher weisst oder der nach
    deinem Wissensstand liegen koennte. Behaupte keine aktuellen Fakten aus dem
    Gedaechtnis — suche zuerst. Liefert Treffer mit Titel, URL und Snippet.

    Args:
        query: Suchbegriff
        result_count: Maximale Anzahl Ergebnisse (0 = Standard)
        categories: Kategorien (z.B. ["general"], ["news"], ["images"])
        language: Sprachcode (z.B. "de", "en", "all")
        time_range: Zeitraum-Filter ("day", "week", "month", "year")
    """
    try:
        base_url, default_count, default_lang = _get_config()
    except ValueError as e:
        return str(e)

    if result_count <= 0:
        result_count = default_count

    # Recency-sensitive query without explicit categories → prefer news (dated results).
    if not categories and any(kw in query.lower() for kw in _RECENCY_KEYWORDS):
        categories = ["news"]

    params: dict[str, str] = {
        "q": query,
        "format": "json",
        "language": language or default_lang,
    }
    if categories:
        params["categories"] = ",".join(categories)
    if time_range:
        params["time_range"] = time_range

    try:
        data = await _fetch_searxng(base_url, params)
    except httpx.HTTPError as e:
        return f"Fehler bei der Websuche: {e}"

    results = data.get("results", [])
    if not results:
        return f"Keine Ergebnisse fuer '{query}' gefunden."

    # Deduplicate by URL (SearXNG aggregates engines → duplicate hits) and drop
    # blocked hosts and entries without a usable URL.
    blocked_domains = _get_blocked_domains()
    seen_urls: set[str] = set()
    deduped = []
    for r in results:
        url = (r.get("url") or "").strip()
        if not url or url in seen_urls or _is_blocked(r, blocked_domains):
            continue
        seen_urls.add(url)
        deduped.append(r)
    results = deduped
    if not results:
        return f"Keine Ergebnisse fuer '{query}' gefunden."

    def _pub(r: dict) -> str:
        p = r.get("publishedDate")
        return p if isinstance(p, str) else ""

    # Primary ordering: relevance via embedding rerank (Perplexica-style). On any
    # embedding failure, fall back to date-based ordering (newest dated first).
    rerank_model = os.environ.get("SEARXNG_RERANK_MODEL", _DEFAULT_RERANK_MODEL).strip()
    ollama_url = os.environ.get("SEARXNG_RERANK_URL") or os.environ.get("OLLAMA_URL") or _DEFAULT_OLLAMA_URL
    ranked = await _rerank(query, results, rerank_model, ollama_url) if rerank_model else None
    if ranked is not None:
        results = ranked[:result_count]
    else:
        dated = sorted((r for r in results if _pub(r)), key=_pub, reverse=True)
        undated = [r for r in results if not _pub(r)]
        results = (dated + undated)[:result_count]

    lines = []
    for i, r in enumerate(results, 1):
        title = r.get("title", "Ohne Titel")
        url = r.get("url", "")
        content = r.get("content", "")
        if content and len(content) > 200:
            content = content[:200] + "..."
        published = _pub(r)
        date_str = f" (Datum: {published[:10]})" if published else " (Kein Datum)"
        lines.append(f"{i}. [{title}]({url}){date_str}\n   {content}")

    out = "\n\n".join(lines)
    # Recency guard: if nothing carries a date, tell the model so it does not
    # present an arbitrary hit as "the latest" without evidence.
    if not any(_pub(r) for r in results):
        out += "\n\n(Hinweis: Keine Treffer mit Veroeffentlichungsdatum — Aktualitaet nicht gesichert.)"
    return out
