"""Brave Search contract tests. No live API calls."""

from unittest.mock import patch

import httpx
import pytest

from niles.mcp.search.server import web_search


@pytest.fixture
def brave(monkeypatch):
    monkeypatch.setenv("BRAVE_SEARCH_API_KEY", "unit-test")
    with patch.object(httpx.AsyncClient, "get") as get:
        yield get


def _response(body, status=200):
    return httpx.Response(status, json=body, request=httpx.Request("GET", "https://api.search.brave.com"))


async def test_search_keeps_brave_order_and_limits_unique_web_results(brave):
    hits = [
        {"title": f"Title {i}", "url": f"https://example.org/{i}", "snippets": ["A &amp; B " + "x" * 300, "More"]}
        for i in range(6)
    ]
    invalid = [{"title": "bad", "url": "file:///a", "snippets": ["bad"]}, {**hits[1], "snippets": [" "]}]
    brave.return_value = _response({"grounding": {"generic": [*invalid, hits[0], *hits]}})
    result = await web_search("  aktuelles Ergebnis  ")
    brave.assert_awaited_once_with(
        "https://api.search.brave.com/res/v1/llm/context",
        headers={"X-Subscription-Token": "unit-test", "Accept": "application/json"},
        params={"q": "aktuelles Ergebnis", "count": 5, "maximum_number_of_urls": 5, "maximum_number_of_tokens": 2048},
    )
    assert [line for line in result.splitlines() if line.startswith("https:")] == [
        f"https://example.org/{i}" for i in range(5)
    ]
    assert "[2] Title 1\nhttps://example.org/1\nA & B " + "x" * 300 + "\nMore" in result
    assert "file:" not in result


async def test_search_filters_by_publication_window_only_when_requested(brave):
    brave.return_value = _response({"grounding": {"generic": []}})
    await web_search("Fahrplan", freshness="pw")
    assert brave.await_args.kwargs["params"]["freshness"] == "pw"


async def test_invalid_input_never_sends_request(brave, monkeypatch):
    for query in (" ", "x" * 401, "a " * 51):
        assert (await web_search(query)).startswith("Fehler:")
    monkeypatch.delenv("BRAVE_SEARCH_API_KEY")
    assert "nicht konfiguriert" in await web_search("example")
    brave.assert_not_awaited()


@pytest.mark.parametrize(
    "status,expected", [(401, "abgelehnt"), (403, "abgelehnt"), (429, "Anfragelimit"), (503, "503")]
)
async def test_provider_errors_are_sanitized_without_retries(brave, status, expected, caplog):
    brave.return_value = _response({"message": "private-response"}, status)
    result = await web_search("private-query")
    assert expected in result
    for secret in ("unit-test", "private-response", "private-query"):
        assert secret not in result + caplog.text
    brave.assert_awaited_once()


async def test_empty_invalid_and_failed_requests_are_distinct(brave):
    brave.return_value = _response({"grounding": {"generic": []}})
    assert "Keine Ergebnisse" in await web_search("test")
    brave.return_value = _response({"type": "ErrorResponse"})
    assert "Ungültige Antwort" in await web_search("test")
    brave.return_value = _response({"grounding": {"generic": "broken"}})
    assert "Ungültige Antwort" in await web_search("test")
    brave.side_effect = httpx.ReadTimeout("timeout")
    assert "nicht erreichbar" in await web_search("test")
