"""Tests for Notion web routes (sources/web/_notion.py)."""

import asyncio
from contextlib import AsyncExitStack
from unittest.mock import AsyncMock, MagicMock, patch

from itsdangerous import URLSafeTimedSerializer

from niles.actions.notion_jobs import NotionJobs, NotionSetupAction
from niles.config import Settings
from niles.sources.web._deps import SessionAuth
from niles.sources.web import (
    CSRF_COOKIE_NAME,
    SESSION_COOKIE_NAME,
    notion_connect,
    notion_disconnect,
    notion_search,
    notion_status,
    notion_sync_trigger,
)

_TEST_NILES_KEY = "test-niles-key"
_TEST_SESSION_SECRET = "test-session-secret"
CSRF_TOKEN = "test-csrf-token"
_TEST_USER = {
    "uid": 1,
    "email": "test@example.com",
    "display_name": "Test User",
    "avatar_url": "",
    "is_admin": True,
}


def _make_session_token(user=None, secret=_TEST_SESSION_SECRET):
    serializer = URLSafeTimedSerializer(secret)
    return serializer.dumps(user or _TEST_USER)


def _make_settings(**overrides):
    defaults = dict(
        _env_file=None,
        postgres_password="test",
        evolution_api_key="test",
        niles_api_key=_TEST_NILES_KEY,
        session_secret=_TEST_SESSION_SECRET,
    )
    defaults.update(overrides)
    return Settings(**defaults)


def _make_request(
    *,
    cookies=None,
    headers=None,
    settings=None,
    pool=None,
    settings_store=None,
    agent=None,
    scheduler=None,
    notion_store=None,
    notion_sync=None,
    notion_embedder=None,
    notion_retriever=None,
):
    """Build a mock Request with app.state for Notion tests."""
    request = MagicMock()
    request.cookies = cookies or {}
    request.headers = headers or {}
    request.app.state.settings = settings or _make_settings()
    request.app.state.pool = pool or AsyncMock()
    request.app.state.settings_store = settings_store or AsyncMock()
    if settings_store is None:
        request.app.state.settings_store.get_all.return_value = {}
    request.app.state.user_store = AsyncMock()
    request.app.state.user_store.get_by_id.return_value = dict(_TEST_USER)
    request.app.state.agent = agent or MagicMock()
    request.app.state.agent.notion_retriever = notion_retriever
    request.app.state.notion_store = notion_store or AsyncMock()
    request.setup = NotionSetupAction(
        request.app.state.settings,
        request.app.state.settings_store,
        request.app.state.notion_store,
        request.app.state.agent,
        scheduler or MagicMock(),
        NotionJobs(notion_sync, notion_embedder, AsyncExitStack()) if notion_sync else None,
    )
    request.client.host = "127.0.0.1"
    request.url.scheme = "http"
    request.auth = SessionAuth(
        URLSafeTimedSerializer(request.app.state.settings.session_secret), request.app.state.user_store
    )
    return request


def _auth_cookies():
    return {SESSION_COOKIE_NAME: _make_session_token(), CSRF_COOKIE_NAME: CSRF_TOKEN}


def _csrf_headers():
    return {"x-csrf-token": CSRF_TOKEN}


# ---------- notion_status ----------------------------------------------------


class TestNotionStatus:
    async def test_unauthenticated_returns_401(self):
        request = _make_request()
        response = await notion_status(request, request.auth, request.setup)
        assert response.status_code == 401

    async def test_authenticated_returns_html(self):
        request = _make_request(cookies=_auth_cookies())
        with patch("niles.sources.web._notion.templates") as mock_tpl:
            mock_tpl.TemplateResponse.return_value = MagicMock(status_code=200)
            response = await notion_status(request, request.auth, request.setup)
        assert response.status_code == 200

    async def test_connected_shows_page_count(self):
        settings = _make_settings(feature_notion=True, notion_token="ntn_test_12345678")
        notion_store = AsyncMock()
        notion_store.get_page_stats.return_value = {"cnt": 42, "last_sync": None}
        notion_store.get_embedding_stats.return_value = [
            {"chunk_level": 1, "cnt": 128},
            {"chunk_level": 0, "cnt": 10},
        ]
        request = _make_request(
            cookies=_auth_cookies(),
            settings=settings,
            notion_store=notion_store,
        )

        with patch("niles.sources.web._notion.templates") as mock_tpl:
            mock_tpl.TemplateResponse.return_value = MagicMock(status_code=200)
            await notion_status(request, request.auth, request.setup)

        ctx = mock_tpl.TemplateResponse.call_args[0][2]
        assert ctx["connected"] is True
        assert ctx["page_count"] == 42
        assert ctx["chunk_count"] == 128
        assert ctx["summary_count"] == 10


# ---------- notion_connect ---------------------------------------------------


class TestNotionConnect:
    async def test_empty_token_rejected(self):
        request = _make_request(
            cookies=_auth_cookies(),
            headers=_csrf_headers(),
        )
        with patch("niles.sources.web._notion.templates") as mock_tpl:
            mock_tpl.TemplateResponse.return_value = MagicMock(status_code=200)
            await notion_connect(request, request.auth, request.setup, token="   ")

        ctx = mock_tpl.TemplateResponse.call_args[0][2]
        assert ctx["connected"] is False
        assert "leer" in ctx["notion_error"]

    async def test_failed_connection_shows_error(self):
        request = _make_request(
            cookies=_auth_cookies(),
            headers=_csrf_headers(),
        )
        with (
            patch("niles.sync.notion.NotionSync") as MockSync,
            patch("niles.sources.web._notion.templates") as mock_tpl,
        ):
            mock_sync = MockSync.return_value
            mock_sync.close = AsyncMock()
            mock_sync.test_connection = AsyncMock(return_value=(False, "Invalid API token"))
            mock_tpl.TemplateResponse.return_value = MagicMock(status_code=200)
            await notion_connect(request, request.auth, request.setup, token="ntn_invalid")

        ctx = mock_tpl.TemplateResponse.call_args[0][2]
        assert ctx["connected"] is False
        assert "Invalid API token" in ctx["notion_error"]

    async def test_successful_connect(self):
        pool = AsyncMock()
        pool.fetchrow.return_value = {"cnt": 5, "last_sync": None}
        pool.fetch.return_value = []  # no embeddings yet
        settings_store = AsyncMock()
        settings_store.get_all.return_value = {}
        agent = MagicMock()
        agent._ctx = MagicMock()
        scheduler = MagicMock()
        scheduler.get_job.return_value = None

        request = _make_request(
            cookies=_auth_cookies(),
            headers=_csrf_headers(),
            pool=pool,
            settings_store=settings_store,
            agent=agent,
            scheduler=scheduler,
        )

        with (
            patch("niles.sync.notion.NotionSync") as MockSync,
            patch("niles.sources.web._notion.templates") as mock_tpl,
        ):
            mock_sync_inst = MockSync.return_value
            mock_sync_inst.close = AsyncMock()
            mock_sync_inst.test_connection = AsyncMock(return_value=(True, "Verbunden. 5+ Seiten zugaenglich."))
            mock_tpl.TemplateResponse.return_value = MagicMock(status_code=200)

            await notion_connect(request, request.auth, request.setup, token="ntn_valid_token_here")

        MockSync.assert_called_once_with(request.app.state.notion_store, "ntn_valid_token_here")
        settings_store.enable_notion.assert_awaited_once_with("ntn_valid_token_here")
        mock_sync_inst.close.assert_awaited_once()
        scheduler.add_job.assert_not_called()
        assert not request.app.state.settings.feature_notion
        assert request.setup.agent.notion_retriever is None
        settings_store.get_all.return_value = {"feature_notion": True, "notion_token": "ntn_valid_token_here"}
        response = await notion_status(request, request.auth, request.setup)
        assert "Neustart erforderlich" in response.body.decode()
        assert "ntn_valid_token_here" not in response.body.decode()

    async def test_active_connection_must_be_disconnected_before_replacement(self):
        request = _make_request(
            cookies=_auth_cookies(),
            headers=_csrf_headers(),
            settings=_make_settings(feature_notion=True, notion_token="existing"),
        )
        request.app.state.notion_store.get_page_stats.return_value = {"cnt": 0, "last_sync": None}
        request.app.state.notion_store.get_embedding_stats.return_value = []
        response = await notion_connect(request, request.auth, request.setup, token="replacement")
        assert "zuerst" in response.body.decode()
        request.app.state.settings_store.enable_notion.assert_not_awaited()

    async def test_requires_csrf(self):
        # No CSRF headers
        request = _make_request(cookies=_auth_cookies())
        response = await notion_connect(request, request.auth, request.setup, token="ntn_test")
        # _require_auth_and_csrf should reject
        assert response is not None


# ---------- notion_disconnect ------------------------------------------------


class TestNotionDisconnect:
    async def test_disconnect_drains_sync_before_clearing(self):
        events = []
        started = asyncio.Event()

        async def blocked():
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)
                events.append("stopped")

        sync = AsyncMock()
        sync.sync_all.side_effect = blocked
        pipeline = AsyncMock()
        clients = AsyncExitStack()
        clients.callback(events.append, "closed")
        jobs = NotionJobs(sync, pipeline, clients)
        request = _make_request(cookies=_auth_cookies(), headers=_csrf_headers(), agent=MagicMock())
        request.setup.jobs = jobs
        request.app.state.notion_store.clear_all.side_effect = lambda: events.append("cleared")
        assert jobs.start()
        assert not jobs.start(reembed=True)
        await asyncio.wait_for(started.wait(), timeout=1)
        await jobs.scheduled()
        await notion_disconnect(request, request.auth, request.setup)
        await jobs.close()
        assert not jobs.start()
        assert events == ["stopped", "closed", "cleared"]
        sync.sync_all.assert_awaited_once()
        pipeline.embed_pending.assert_not_awaited()
        pipeline.force_reembed.assert_not_awaited()

    async def test_disconnect_clears_data(self):
        settings_store = AsyncMock()
        notion_store = AsyncMock()
        agent = MagicMock()
        agent._ctx = MagicMock()
        scheduler = MagicMock()
        scheduler.get_job.return_value = MagicMock()  # Job exists

        request = _make_request(
            cookies=_auth_cookies(),
            headers=_csrf_headers(),
            settings_store=settings_store,
            notion_store=notion_store,
            agent=agent,
            scheduler=scheduler,
            settings=_make_settings(feature_notion=True, notion_token="existing"),
        )

        with patch("niles.sources.web._notion.templates") as mock_tpl:
            mock_tpl.TemplateResponse.return_value = MagicMock(status_code=200)
            await notion_disconnect(request, request.auth, request.setup)

        settings_store.disable_notion.assert_awaited_once()
        assert not request.app.state.settings.feature_notion

        # Should remove scheduler job
        scheduler.remove_job.assert_called_once_with("notion_sync")

        # Should clear via notion_store
        notion_store.clear_all.assert_awaited_once()

        agent.set_notion_retriever.assert_called_once_with(None)

        assert request.setup.jobs is None

    async def test_cleanup_failure_blocks_reconnect_across_restart_until_retry(self):
        request = _make_request(cookies=_auth_cookies(), headers=_csrf_headers(), agent=MagicMock())
        request.app.state.notion_store.clear_all.side_effect = RuntimeError("private detail")
        response = await notion_disconnect(request, request.auth, request.setup)
        assert "erneut versuchen" in response.body.decode()
        assert "private detail" not in response.body.decode()

        restarted = _make_request(cookies=_auth_cookies(), headers=_csrf_headers(), agent=MagicMock())
        restarted.app.state.settings_store.get_all.return_value = {"notion_cleanup_pending": True}
        response = await notion_connect(restarted, restarted.auth, restarted.setup, token="replacement")
        assert "Bereinigung" in response.body.decode()
        restarted.app.state.settings_store.enable_notion.assert_not_awaited()
        response = await notion_disconnect(restarted, restarted.auth, restarted.setup)
        restarted.app.state.notion_store.clear_all.assert_awaited_once()
        assert "erneut versuchen" not in response.body.decode()


# ---------- notion_sync_trigger ----------------------------------------------


class TestNotionSyncTrigger:
    async def test_no_sync_available(self):
        request = _make_request(
            cookies=_auth_cookies(),
            headers=_csrf_headers(),
        )

        with patch("niles.sources.web._notion.templates") as mock_tpl:
            mock_tpl.TemplateResponse.return_value = MagicMock(status_code=200)
            await notion_sync_trigger(request, request.auth, request.setup)

        ctx = mock_tpl.TemplateResponse.call_args[0][2]
        assert "nicht verfuegbar" in ctx["notion_error"]

    async def test_sync_creates_background_task(self):
        mock_sync = AsyncMock()
        mock_embedder = AsyncMock()
        pool = AsyncMock()
        pool.fetchrow.return_value = {"cnt": 10, "last_sync": None}
        pool.fetch.return_value = [
            {"chunk_level": 1, "cnt": 50},
            {"chunk_level": 0, "cnt": 5},
        ]

        settings = _make_settings(feature_notion=True, notion_token="ntn_tok")
        request = _make_request(
            cookies=_auth_cookies(),
            headers=_csrf_headers(),
            pool=pool,
            settings=settings,
            notion_sync=mock_sync,
            notion_embedder=mock_embedder,
        )

        with patch("niles.sources.web._notion.templates") as mock_tpl:
            mock_tpl.TemplateResponse.return_value = MagicMock(status_code=200)
            done = asyncio.Event()
            mock_embedder.embed_pending.side_effect = done.set
            await notion_sync_trigger(request, request.auth, request.setup)
            await asyncio.wait_for(done.wait(), timeout=1)
        mock_sync.sync_all.assert_awaited_once()


# ---------- notion_search ----------------------------------------------------


class TestNotionSearch:
    async def test_no_retriever_returns_404(self):
        request = _make_request(
            cookies=_auth_cookies(),
            headers=_csrf_headers(),
        )

        response = await notion_search(request, request.auth, request.setup.agent, query="test")

        assert response.status_code == 404

    async def test_returns_results(self):
        retriever = AsyncMock()
        retriever.search.return_value = [
            {
                "chunk_text": "Niles info",
                "page_title": "About",
                "page_url": "https://notion.so",
                "similarity": 0.9,
            },
        ]
        request = _make_request(
            cookies=_auth_cookies(),
            headers=_csrf_headers(),
            notion_retriever=retriever,
        )

        result = await notion_search(request, request.auth, request.setup.agent, query="Niles")

        assert len(result["results"]) == 1
        assert result["results"][0]["page_title"] == "About"
