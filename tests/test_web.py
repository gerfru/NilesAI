"""Tests for web GUI router."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from itsdangerous import URLSafeTimedSerializer
from starlette.datastructures import FormData

from niles.actions.settings import SettingsAction
from niles.chat_store import ProjectUnavailable
from niles.config import Settings, apply_overrides
from argon2.exceptions import VerifyMismatchError

from niles.sources.web import (
    CSRF_COOKIE_NAME,
    SESSION_COOKIE_NAME,
    _get_session_user,
    _require_admin,
    _require_auth_and_csrf,
    admin_create_user,
    admin_deactivate_user,
    admin_reset_password,
    chat_clear,
    chat_page,
    chat_send,
    chat_stream,
    login_submit,
    logout,
    ollama_models,
    router,
    settings_page,
    update_setting,
)
from niles.sources.web._auth import _login_attempts, _record_login_attempt
from niles.sources.web._chat import _CHAT_PAGE_SIZE
from niles.sources.web._core import _verify_csrf, _workspace_context
from niles.sources.web._deps import (
    SessionAuth,
    Workspace,
    get_chats,
    get_notion_setup,
    get_settings_action,
    get_signal_action,
)

CSRF_TOKEN = "test-csrf-token"
_TEST_NILES_KEY = "test-niles-key"
_TEST_SESSION_SECRET = "test-session-secret"
_TEST_USER = {
    "uid": 1,
    "email": "test@example.com",
    "display_name": "Test User",
    "avatar_url": "",
    "is_admin": True,
}
_TEST_USER_NON_ADMIN = {
    "uid": 2,
    "email": "user@example.com",
    "display_name": "Regular User",
    "avatar_url": "",
    "is_admin": False,
}


def _make_session_token(user=None, secret=_TEST_SESSION_SECRET):
    """Create a signed session token for testing."""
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
    settings=None,
    agent=None,
    history=None,
    chat_store=None,
    settings_store=None,
    settings_action=None,
    admin_action=None,
    user_store=None,
    wa_store=None,
    headers=None,
    client_ip="127.0.0.1",
    http_clients=None,
):
    """Build a mock Request with app.state."""
    request = MagicMock()
    request.form = AsyncMock(return_value=FormData())
    request.cookies = cookies or {}
    request.headers = headers or {}
    request.app.state.settings = settings or _make_settings()
    request.app.state.agent = agent or AsyncMock()
    request.app.state.history = history or AsyncMock()
    if chat_store is None:
        # Default: a single backfilled chat so _resolve_active_chat yields "web-user-1".
        chat_store = AsyncMock()
        chat_store.list_for_user.return_value = [
            {
                "id": "00000000-0000-0000-0000-000000000001",
                "chat_id": "web-user-1",
                "title": "Chat",
                "updated_at": None,
                "project_id": None,
            }
        ]
        chat_store.get.return_value = None
        chat_store.create.return_value = "web-chat-new"
        chat_store.send_context.return_value = (None, "")
    request.app.state.chat_store = chat_store
    project_store = AsyncMock()
    project_store.list_for_user.return_value = []
    project_store.instructions_for_chat.return_value = ""
    request.app.state.project_store = project_store
    request.app.state.settings_store = settings_store or AsyncMock()
    request.app.state.settings_action = settings_action or AsyncMock()
    request.app.state.admin_action = admin_action or AsyncMock()
    request.app.state.user_store = user_store or AsyncMock()
    if user_store is None:
        request.app.state.user_store.get_by_id.return_value = _TEST_USER
    request.app.state.wa_store = wa_store
    request.app.state.vikunja_provisioner = None
    request.app.state.shutdown_event = asyncio.Event()
    request.app.state.http_clients = http_clients or MagicMock()
    request.client.host = client_ip
    request.url.scheme = "http"
    request.auth = SessionAuth(
        URLSafeTimedSerializer(request.app.state.settings.session_secret), request.app.state.user_store
    )
    return request


async def _login(request, email, password):
    state = request.app.state
    return await login_submit(request, request.auth, state.settings, state.vikunja_provisioner, email, password)


def _navigation(state):
    return Workspace(state.chat_store, state.project_store, state.settings, bool(state.agent.notion_retriever))


async def _chat_page(request):
    state = request.app.state
    return await chat_page(
        request, request.auth, _navigation(state), state.history, state.wa_store, state.whatsapp_action
    )


async def _send(request, message):
    state = request.app.state
    return await chat_send(request, request.auth, state.chat_store, state.agent, state.settings, message)


async def _stream(request, message):
    state = request.app.state
    return await chat_stream(
        request,
        request.auth,
        state.chat_store,
        state.agent,
        state.settings,
        state.history,
        state.shutdown_event,
        message,
    )


def _auth_cookies():
    """Cookies for an authenticated request with signed session + CSRF token."""
    return {SESSION_COOKIE_NAME: _make_session_token(), CSRF_COOKIE_NAME: CSRF_TOKEN}


def _session_only_cookies():
    """Cookies with only the session (no CSRF)."""
    return {SESSION_COOKIE_NAME: _make_session_token()}


def _csrf_headers():
    """Headers with CSRF token."""
    return {"x-csrf-token": CSRF_TOKEN}


class TestWebAuth:
    def test_get_session_user_valid(self):
        request = _make_request(cookies={SESSION_COOKIE_NAME: _make_session_token()})
        user = _get_session_user(request, request.auth)
        assert user is not None
        assert user["uid"] == 1
        assert user["email"] == "test@example.com"

    def test_get_session_user_invalid(self):
        request = _make_request(cookies={SESSION_COOKIE_NAME: "invalid-token"})
        assert _get_session_user(request, request.auth) is None

    def test_get_session_user_missing(self):
        request = _make_request(cookies={})
        assert _get_session_user(request, request.auth) is None

    def test_get_session_user_too_long(self):
        request = _make_request(cookies={SESSION_COOKIE_NAME: "x" * 5000})
        assert _get_session_user(request, request.auth) is None

    def test_get_session_user_wrong_secret(self):
        token = _make_session_token(secret="wrong-secret")
        request = _make_request(cookies={SESSION_COOKIE_NAME: token})
        assert _get_session_user(request, request.auth) is None

    def test_verify_csrf_valid(self):
        request = _make_request(
            cookies={CSRF_COOKIE_NAME: CSRF_TOKEN},
            headers={"x-csrf-token": CSRF_TOKEN},
        )
        assert _verify_csrf(request) is True

    def test_verify_csrf_missing_header(self):
        request = _make_request(cookies={CSRF_COOKIE_NAME: CSRF_TOKEN})
        assert _verify_csrf(request) is False

    def test_verify_csrf_missing_cookie(self):
        request = _make_request(headers={"x-csrf-token": CSRF_TOKEN})
        assert _verify_csrf(request) is False

    def test_verify_csrf_mismatch(self):
        request = _make_request(
            cookies={CSRF_COOKIE_NAME: "token-a"},
            headers={"x-csrf-token": "token-b"},
        )
        assert _verify_csrf(request) is False

    async def test_login_submit_valid_password(self):
        """Correct email + password → redirect to Today."""
        user_store = AsyncMock()
        user_store.has_password_users.return_value = True
        user_store.get_with_hash.return_value = {
            "id": 1,
            "email": "test@example.com",
            "display_name": "Test User",
            "avatar_url": None,
            "password_hash": "hashed",
            "auth_method": "password",
            "is_admin": True,
        }
        user_store.pool = AsyncMock()
        request = _make_request(user_store=user_store, client_ip="10.1.0.1")
        _login_attempts.clear()
        with patch("niles.sources.web._auth._ph") as mock_ph:
            mock_ph.verify.return_value = True
            response = await _login(request, email="test@example.com", password="correct")
        assert response.status_code == 303
        assert response.headers["location"] == "/ui/today"
        _login_attempts.clear()

    async def test_login_submit_wrong_password(self):
        """Wrong password → 401."""
        user_store = AsyncMock()
        user_store.has_password_users.return_value = True
        user_store.get_with_hash.return_value = {
            "id": 1,
            "email": "test@example.com",
            "display_name": "Test User",
            "avatar_url": None,
            "password_hash": "hashed",
            "auth_method": "password",
            "is_admin": False,
        }
        request = _make_request(user_store=user_store, client_ip="10.1.0.2")
        _login_attempts.clear()
        with patch("niles.sources.web._auth._ph") as mock_ph:
            mock_ph.verify.side_effect = VerifyMismatchError()
            response = await _login(request, email="test@example.com", password="wrong")
        assert response.status_code == 401
        _login_attempts.clear()

    async def test_login_submit_unknown_email(self):
        """Non-existent email → 401 (same error as wrong password)."""
        user_store = AsyncMock()
        user_store.has_password_users.return_value = True
        user_store.get_with_hash.return_value = None
        request = _make_request(user_store=user_store, client_ip="10.1.0.3")
        _login_attempts.clear()
        with patch("niles.sources.web._auth._ph") as mock_ph:
            response = await _login(request, email="nobody@test.com", password="test")
        assert response.status_code == 401
        # Dummy hash called for timing defense
        mock_ph.hash.assert_called_once()
        _login_attempts.clear()

    async def test_login_submit_google_user_rejected(self):
        """Google OAuth user cannot login with password form → 401."""
        user_store = AsyncMock()
        user_store.has_password_users.return_value = True
        user_store.get_with_hash.return_value = {
            "id": 1,
            "email": "google@example.com",
            "display_name": "Google User",
            "avatar_url": None,
            "password_hash": None,
            "auth_method": "google",
            "is_admin": False,
        }
        request = _make_request(user_store=user_store, client_ip="10.1.0.4")
        _login_attempts.clear()
        with patch("niles.sources.web._auth._ph"):
            response = await _login(request, email="google@example.com", password="test")
        assert response.status_code == 401
        _login_attempts.clear()

    async def test_login_rate_limiting(self):
        """Login blocks after too many attempts from same IP."""
        _login_attempts.clear()
        user_store = AsyncMock()
        user_store.has_password_users.return_value = True
        user_store.get_with_hash.return_value = None
        request = _make_request(user_store=user_store, client_ip="10.0.0.99")
        with patch("niles.sources.web._auth._ph"):
            # 5 failed attempts should exhaust the limit
            for _ in range(5):
                await _login(request, email="x@x.com", password="wrong")
            # 6th attempt should be rate-limited
            response = await _login(request, email="x@x.com", password="wrong")
        assert response.status_code == 429
        _login_attempts.clear()

    def test_login_rate_limiter_evicts_oldest_ips(self):
        """Eviction removes oldest IPs when cap is exceeded."""
        _login_attempts.clear()
        with patch("niles.sources.web._auth._MAX_LOGIN_IPS", 3):
            for i in range(5):
                _record_login_attempt(f"10.0.0.{i}")
            # Only the last 3 IPs should remain
            assert len(_login_attempts) == 3
            assert "10.0.0.0" not in _login_attempts
            assert "10.0.0.1" not in _login_attempts
            assert "10.0.0.4" in _login_attempts
        _login_attempts.clear()

    async def test_logout_redirects_via_htmx(self):
        request = _make_request(headers={"hx-request": "true"})
        response = await logout(request)
        assert response.status_code == 200
        assert response.headers.get("HX-Redirect") == "/ui/login"

    async def test_logout_redirects_without_htmx(self):
        request = _make_request()
        response = await logout(request)
        assert response.status_code == 303
        assert response.headers["location"] == "/ui/login"

    async def test_chat_page_redirects_without_cookie(self):
        request = _make_request(cookies={})
        response = await _chat_page(request)
        assert response.status_code == 303
        assert response.headers["location"] == "/ui/login"

    async def test_settings_page_redirects_without_cookie(self):
        request = _make_request(cookies={})
        response = await settings_page(
            request, request.auth, _navigation(request.app.state), request.app.state.settings_action
        )
        assert response.status_code == 303
        assert response.headers["location"] == "/ui/login"

    async def test_stale_session_returns_401(self):
        """Session cookie valid but user row deleted from DB → 401 + cookie cleared."""
        user_store = AsyncMock()
        user_store.get_by_id.return_value = None  # user not in DB
        request = _make_request(
            cookies=_auth_cookies(),
            headers=_csrf_headers(),
            user_store=user_store,
        )
        user, error = await _require_auth_and_csrf(request, request.auth)
        assert user is None
        assert error is not None
        assert error.status_code == 401
        assert error.headers.get("HX-Redirect") == "/ui/login"
        user_store.get_by_id.assert_awaited_once_with(1)

    async def test_valid_session_with_existing_user_passes(self):
        """Session cookie valid and user exists in DB → returns user dict."""
        user_store = AsyncMock()
        user_store.get_by_id.return_value = {
            "id": 1,
            "email": "test@example.com",
            "is_admin": True,
        }
        request = _make_request(
            cookies=_auth_cookies(),
            headers=_csrf_headers(),
            user_store=user_store,
        )
        user, error = await _require_auth_and_csrf(request, request.auth)
        assert error is None
        assert user is not None
        assert user["uid"] == 1
        assert user["is_admin"] is True

    async def test_is_admin_synced_from_db(self):
        """is_admin in session cookie is overridden by DB value."""
        user_store = AsyncMock()
        # DB says admin=True, but session cookie has admin=False
        user_store.get_by_id.return_value = {
            "id": 2,
            "email": "user@example.com",
            "is_admin": True,
        }
        request = _make_request(
            cookies={
                SESSION_COOKIE_NAME: _make_session_token(_TEST_USER_NON_ADMIN),
                CSRF_COOKIE_NAME: CSRF_TOKEN,
            },
            headers=_csrf_headers(),
            user_store=user_store,
        )
        user, error = await _require_auth_and_csrf(request, request.auth)
        assert error is None
        assert user["is_admin"] is True


_A = "11111111-1111-1111-1111-111111111111"
_B = "22222222-2222-2222-2222-222222222222"


@pytest.fixture
async def workspace():
    app = FastAPI()
    app.include_router(router)
    state = SimpleNamespace(
        settings=_make_settings(feature_notion=True),
        wa_store=None,
        whatsapp_action=AsyncMock(),
        shutdown_event=asyncio.Event(),
    )
    state.user_store = AsyncMock()
    state.user_store.get_by_id.return_value = _TEST_USER
    app.state.ctx = state
    state.chat_store = AsyncMock()
    state.chat_store.get.return_value = {"project_id": _A}
    state.chat_store.create.return_value = "web-chat-new"
    state.chat_store.send_context.return_value = (_A, "Kurz antworten.")
    state.project_store = AsyncMock()
    state.project_store.create.return_value = _B
    state.agent = AsyncMock()
    state.agent.notion_retriever = AsyncMock()
    state.history = AsyncMock()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test/ui/api/",
        cookies=_auth_cookies(),
        headers={**_csrf_headers(), "X-Workspace": "1"},
    ) as client:
        yield client, state


class TestWorkspace:
    @pytest.mark.parametrize("admin", [False, True])
    async def test_settings_and_admin_keep_owner_navigation_without_creating_chat(self, workspace, admin):
        client, state = workspace
        state.user_store.get_by_id.return_value = {**_TEST_USER, "is_admin": admin}
        state.settings_action = AsyncMock()
        state.settings_action.pending_changes.return_value = {}
        state.admin_action = AsyncMock()
        state.admin_action.list_users.return_value = []
        state.chat_store.list_for_user.return_value = []
        state.project_store.list_for_user.return_value = []

        settings = await client.get("http://test/ui/settings")
        assert settings.status_code == 200
        assert 'id="chat-sidebar"' in settings.text and 'href="/ui/today"' in settings.text
        assert 'href="#planning"' in settings.text and 'id="planning"' in settings.text
        assert ('id="system"' in settings.text) == admin
        assert ('href="/ui/admin/users"' in settings.text) == admin
        state.chat_store.list_for_user.assert_awaited_once_with(1)

        users = await client.get("http://test/ui/admin/users")
        if admin:
            assert users.status_code == 200
            assert 'id="chat-sidebar"' in users.text and 'id="admin-users"' in users.text
        else:
            assert users.status_code == 303
            state.admin_action.list_users.assert_not_awaited()
            state.chat_store.list_for_user.assert_awaited_once_with(1)
        state.chat_store.create.assert_not_awaited()

    async def test_notion_metadata_stream_and_owned_history_rendering(self, workspace):
        client, state = workspace
        hit = {"page_url": "https://notion.so/1", "page_title": "<b>Seite</b>", "chunk_text": "private snippet"}
        state.agent.notion_retriever.search.return_value = [hit, hit, {**hit, "page_url": "javascript:alert(1)"}]

        async def stream(event):
            assert "private snippet" in event["content"]
            event["response_sources"] = event["notion_sources"]
            yield {"type": "chunk", "text": "Antwort"}
            yield {"type": "done"}

        state.agent.process_event_stream = stream
        response = await client.post(
            "chat/stream", data={"message": "Frage", "chat": "old", "expected": _A, "notion_search": "true"}
        )
        done = json.loads(response.text.strip().split("\n\n")[-1].removeprefix("data: "))
        sources = [{"kind": "notion", "title": "<b>Seite</b>", "url": "https://notion.so/1"}]
        assert done == {"type": "done", "sources": sources}
        state.chat_store.get.return_value = {"chat_id": "old", "project_id": None}
        state.chat_store.list_for_user.return_value = [{"chat_id": "old", "title": "Alt", "project_id": None}]
        state.project_store.list_for_user.return_value = []
        state.history.get_recent.return_value = [
            {"role": "assistant", "content": "Alt"},
            {"role": "assistant", "content": "Neu", "sources": []},
            {"role": "assistant", "content": "Antwort", "sources": sources},
        ]
        for path in ("http://test/ui/chat?chat=old", "chat/history?chat=old&offset=20"):
            page = await client.get(path)
            assert page.status_code == 200
            assert page.text.count('class="chat-sources"') == 2
            assert page.text.count("Keine Quellenangaben verfügbar") == 1
            assert "Herangezogene Quellen" in page.text and 'href="https://notion.so/1"' in page.text
            assert "&lt;b&gt;Seite&lt;/b&gt;" in page.text
            assert state.history.get_recent.await_args.kwargs["user_id"] == 1

    async def test_today_page_shows_user_scoped_calendar(self, workspace):
        from niles.actions.briefing import BriefingGenerator
        from niles.jobs.briefing import BriefingDelivery

        client, state = workspace
        store = AsyncMock()
        store.sync_status_for_user.return_value = None
        state.http_clients = SimpleNamespace(general=AsyncMock())
        generator = BriefingGenerator(store, weather_client=AsyncMock(), vikunja_client=state.http_clients.general)
        state.briefing = BriefingDelivery(state.settings, generator, state.wa_store, state.whatsapp_action)
        state.project_store.list_for_user.return_value = []
        state.chat_store.list_for_user.return_value = []

        page = await client.get("http://test/ui/today")

        assert page.status_code == 200
        assert 'hx-get="/ui/api/today/calendar"' in page.text
        assert 'hx-get="/ui/api/today/tasks"' in page.text
        assert page.headers["cache-control"] == "no-store"
        store.sync_status_for_user.assert_not_awaited()

        calendar = await client.get("today/calendar?uid=99")
        assert "Kein aktiver Kalender eingerichtet." in calendar.text
        assert calendar.headers["cache-control"] == "no-store"
        store.sync_status_for_user.assert_awaited_once_with(1)
        assert "Aufgaben sind nicht eingerichtet." in (await client.get("today/tasks")).text
        store.sync_status_for_user.side_effect = TimeoutError("private details")
        calendar = await client.get("today/calendar")
        assert "Termine konnten nicht geladen werden." in calendar.text
        assert "private details" not in calendar.text
        client.cookies.clear()
        assert (await client.get("today/tasks")).status_code == 401
        assert (await client.get("today/calendar")).status_code == 401

    async def test_today_fragments_show_more_and_escape_external_data(self, workspace):
        from datetime import UTC, datetime

        from httpx import Request, Response

        client, state = workspace
        events = AsyncMock()
        now = datetime.now(UTC)
        events.sync_status_for_user.return_value = {"oldest_sync": now, "incomplete": False}
        events.overlapping_for_user.return_value = [
            {
                "summary": "<private>",
                "all_day": True,
                "dtstart": now,
                "calendar_name": "https://calendar.example.org/private-calendar-path",
                "finished": False,
            }
        ]
        credentials = AsyncMock()
        credentials.get_credentials.return_value = {"api_url": "https://tasks.example", "api_token": "secret-token"}
        state.briefing = SimpleNamespace(briefing_generator=SimpleNamespace(store=events, vikunja_store=credentials))
        state.http_clients = SimpleNamespace(general=AsyncMock())
        state.http_clients.general.get.return_value = Response(
            200,
            request=Request("GET", "https://tasks.example/tasks"),
            headers={"X-Pagination-Total-Pages": "2"},
            json=[{"title": "<task>", "due_date": now.isoformat()}],
        )
        tasks = await client.get("today/tasks")
        assert "Mehr Aufgaben" in tasks.text and "today/tasks?page=2" in tasks.text
        assert "&lt;task&gt;" in tasks.text and "secret-token" not in tasks.text
        events.sync_status_for_user.assert_not_awaited()
        calendar = await client.get("today/calendar")
        assert "Synchronisiert" in calendar.text and "Ganztägig" in calendar.text
        assert "&lt;private&gt;" in calendar.text
        assert "private-calendar-path" not in calendar.text
        assert (await client.get("today/tasks?page=0")).status_code == 422

    async def test_archive_uses_injected_store_and_signed_owner(self):
        app = FastAPI()
        app.include_router(router)
        app.state.ctx = SimpleNamespace(settings=_make_settings(), user_store=AsyncMock())
        app.state.ctx.user_store.get_by_id.return_value = _TEST_USER
        chats = AsyncMock()
        chats.archive.return_value = False
        app.dependency_overrides[get_chats] = lambda: chats
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test/ui/api/", cookies=_auth_cookies()
        ) as client:
            assert (await client.post("chats/foreign/archive")).status_code == 403
            chats.archive.assert_not_awaited()
            response = await client.post("chats/foreign/archive", headers=_csrf_headers(), data={"uid": "2"})
        assert response.status_code == 404
        chats.archive.assert_awaited_once_with(1, "foreign")

    async def test_project_entry_and_chat_keep_same_navigation_and_context(self, workspace):
        client, state = workspace
        state.project_store.list_for_user.return_value = [
            {"id": _A, "name": "Steuer", "instructions": "Kurz", "chat_count": 1, "is_pinned": True}
        ]
        state.chat_store.list_for_user.return_value = [
            {"chat_id": "assigned", "title": "Belege", "project_id": _A},
            {"chat_id": "free", "title": "Garten", "project_id": None},
        ]
        state.history.get_recent.return_value = []
        for path in (f"projects/{_A}", "chat?chat=assigned", "projects", "chat?chat=free"):
            page = await client.get(f"http://test/ui/{path}")
            assert page.status_code == 200
            sidebar = page.text.split('id="chat-list"', 1)[1].split("</nav>", 1)[0]
            grouped, free = sidebar.split("Chats ohne Projekt")
            assert "Belege" in grouped and "Garten" not in grouped
            assert "Garten" in free and "Belege" not in free
            contextual = path in (f"projects/{_A}", "chat?chat=assigned")
            assert ("Projektanweisungen aktiv" in page.text) == contextual
            assert page.text.count('id="chat-form"') == int(path != "projects")
        state.chat_store.create.assert_not_awaited()

    async def test_chat_explains_enabled_search_options(self, workspace):
        client, state = workspace
        state.settings.feature_search = True
        state.chat_store.list_for_user.return_value = [{"chat_id": "free", "title": "Garten", "project_id": None}]
        state.project_store.list_for_user.return_value = []
        state.history.get_recent.return_value = []

        page = await client.get("http://test/ui/chat?chat=free")

        assert page.status_code == 200
        assert "Websuche an – Suchbegriffe können an Brave gesendet werden." in page.text
        assert "Notion-Suche aus" in page.text
        assert 'aria-pressed="true" data-search-toggle' in page.text
        assert 'aria-pressed="false" data-notion-toggle' in page.text

    async def test_missing_links_never_resolve_to_a_different_chat(self, workspace):
        client, state = workspace
        state.chat_store.list_for_user.return_value = [{"chat_id": "other", "project_id": None}]
        state.chat_store.get.return_value = None
        state.project_store.list_for_user.return_value = []
        for path in ("/ui/chat?chat=old", "/ui/api/chat/history?chat=old", f"/ui/projects/{_A}"):
            response = await client.get(f"http://test{path}")
            assert response.status_code == 404
        assert "/ui/projects" in response.text
        state.history.get_recent.assert_not_awaited()
        state.chat_store.create.assert_not_awaited()

    async def test_grouping_and_selection(self):
        request = _make_request()
        state = request.app.state
        state.project_store.list_for_user.return_value = [{"id": _A}, {"id": _B}]
        chats = [
            {"chat_id": str(i), "title": "Gleich", "project_id": pid} for i, pid in enumerate([_A, None, _A, "missing"])
        ]
        state.chat_store.list_for_user.return_value = chats
        ctx = await _workspace_context(_navigation(state), _TEST_USER, active_chat="2")
        assert ctx["groups"] == {_A: [chats[0], chats[2]], _B: [], "": [chats[1]]}
        assert ctx["chats"] == chats[:3]
        assert ctx["current_chat"] == chats[2] and ctx["project"]["id"] == _A
        state.chat_store.list_for_user.assert_awaited_once_with(1)
        state.project_store.list_for_user.assert_awaited_once_with(1)

    @pytest.mark.parametrize("path", ["chat", "chat/stream"])
    @pytest.mark.parametrize("context,code", [(None, 404), ((_B, "Nicht verwenden"), 409), ((None, ""), 409)])
    async def test_stale_send_stops_before_side_effects(self, workspace, path, context, code):
        client, state = workspace
        state.chat_store.send_context.return_value = context
        response = await client.post(
            path, data={"message": "Hallo", "chat": "old", "expected": _A, "notion_search": "true"}
        )
        assert response.status_code == code
        state.chat_store.create.assert_not_awaited()
        state.chat_store.maybe_set_title.assert_not_awaited()
        state.agent.notion_retriever.search.assert_not_awaited()
        state.agent.process_event.assert_not_awaited()
        state.agent.process_event_stream.assert_not_called()

    @pytest.mark.parametrize("target", [{"chat": "old", "expected": _A}, {"project": _A, "chat": ""}])
    async def test_send_uses_server_context(self, workspace, target):
        client, state = workspace
        events = []

        async def stream(event):
            events.append(event)
            yield {"type": "done"}

        state.agent.process_event_stream = stream
        state.history.get_recent.return_value = [
            {"role": "user", "content": "Hallo"},
            {"role": "assistant", "content": "Hi"},
        ]
        response = await client.post("chat/stream", data={"message": "Hallo", **target})
        chat = target["chat"] or "web-chat-new"
        assert response.headers["X-Chat-ID"] == chat
        assert json.loads(response.text.removeprefix("data: ")) == {"type": "done"}
        assert len(events) == 1 and events[0]["from"] == chat
        assert events[0]["metadata"]["project_instructions"] == "Kurz antworten."
        if target["chat"]:
            state.chat_store.create.assert_not_awaited()
        else:
            state.chat_store.create.assert_awaited_once_with(1, project_id=_A)

    async def test_shutdown_interrupts_stream_without_touching_chat(self, workspace):
        client, state = workspace

        async def stream(event):
            state.shutdown_event.set()
            yield {"type": "chunk", "text": "late"}

        state.agent.process_event_stream = stream
        response = await client.post("chat/stream", data={"message": "Hallo", "chat": "old", "expected": _A})
        assert json.loads(response.text.removeprefix("data: ")) == {"type": "done", "saved": False}
        state.chat_store.touch.assert_not_awaited()

    async def test_unpersisted_project_reply_is_not_complete(self, workspace):
        client, state = workspace

        async def stream(event):
            yield {"type": "done"}

        state.agent.process_event_stream = stream
        state.history.get_recent.return_value = []
        response = await client.post("chat/stream", data={"message": "Hallo", "project": _A})
        assert response.headers["X-Chat-ID"] == "web-chat-new"
        assert json.loads(response.text.removeprefix("data: "))["type"] == "error"

    async def test_invalid_start(self, workspace):
        client, state = workspace
        for extra in [{"message": "  "}, {"message": "x" * 2001}, {"chat": "existing"}, {"expected": "none"}]:
            response = await client.post("chat/stream", data={"message": "Hallo", "project": _A, **extra})
            assert response.status_code == 400
        state.chat_store.create.assert_not_awaited()
        state.chat_store.create.side_effect = ProjectUnavailable
        for endpoint in ["chat/stream", "chats"]:
            assert (await client.post(endpoint, data={"message": "Hallo", "project": _A})).status_code == 404
        state.agent.process_event_stream.assert_not_called()

    @pytest.mark.parametrize("source,dest", [(_A, _B), (_B, _A), (_A, None), (None, _A)])
    async def test_move_and_reverse(self, workspace, source, dest):
        client, state = workspace
        state.chat_store.get.return_value = {"project_id": source}
        response = await client.post("chats/c/move", data={"project": dest or "", "expected": source or "none"})
        assert response.status_code == 204 and "HX-Redirect" not in response.headers
        state.chat_store.set_project.assert_awaited_once_with(1, "c", dest, expected=source or "none")

    async def test_move_conflict(self, workspace):
        client, state = workspace
        path = "chats/c/move"
        assert (await client.post(path, data={"project": "", "expected": "none"})).status_code == 409
        state.project_store.get.return_value = None
        assert (await client.post(path, data={"project": _B, "expected": _A})).status_code == 404
        state.chat_store.set_project.assert_not_awaited()
        state.chat_store.set_project.return_value = False
        assert (await client.post(path, data={"project": "", "expected": _A})).status_code == 409

    async def test_local_and_legacy_mutations(self, workspace):
        client, state = workspace
        assert (await client.post("projects", data={"name": "  "})).status_code == 400
        response = await client.post("projects", data={"name": "Steuer"})
        assert response.status_code == 204 and response.headers["X-Project-ID"] == _B
        path = f"projects/{_B}/pin"
        for _ in range(2):
            assert (await client.post(path, data={"pinned": "true"})).status_code == 204
            state.project_store.set_pinned.assert_awaited_with(1, _B, True)
        assert (await client.post(path, data={"pinned": "toggle"})).status_code == 400
        assert (await client.post(path, data={"pinned": "false"}, headers={"x-csrf-token": ""})).status_code == 403
        assert (await client.patch("chats/c", data={"title": "Neu"})).status_code == 204
        assert (await client.post("chats/c/archive")).status_code == 204
        del client.headers["X-Workspace"]
        response = await client.post("projects", data={"name": "Steuer"})
        assert response.headers["HX-Redirect"] == f"/ui/projects/{_B}"
        response = await client.post("chats")
        assert response.headers["HX-Redirect"] == "/ui/chat?chat=web-chat-new"
        state.chat_store.create.assert_awaited_once_with(1, project_id=None)


class TestChatEndpoints:
    async def test_chat_send_returns_fragment(self):
        agent = AsyncMock()
        agent.process_event.return_value = "Hello from Niles"
        request = _make_request(
            cookies=_auth_cookies(),
            headers=_csrf_headers(),
            agent=agent,
        )

        await _send(request, message="Hi there")

        agent.process_event.assert_called_once()
        event = agent.process_event.call_args[0][0]
        assert event["type"] == "web"
        assert event["from"] == "web-user-1"
        assert event["content"] == "Hi there"

    async def test_chat_send_rejects_without_cookie(self):
        request = _make_request(cookies={})
        response = await _send(request, message="test")
        assert response.status_code == 401
        assert response.headers.get("HX-Redirect") == "/ui/login"

    async def test_chat_send_rejects_without_csrf(self):
        request = _make_request(cookies=_session_only_cookies())
        response = await _send(request, message="test")
        assert response.status_code == 403

    async def test_chat_send_handles_agent_error(self):
        agent = AsyncMock()
        agent.process_event.side_effect = RuntimeError("LLM down")
        request = _make_request(
            cookies=_auth_cookies(),
            headers=_csrf_headers(),
            agent=agent,
        )
        response = await _send(request, message="hello")
        body = response.body.decode()
        assert "Fehler" in body

    async def test_chat_clear_archives_chat(self):
        chat_store = AsyncMock()
        request = _make_request(
            cookies=_auth_cookies(),
            headers=_csrf_headers(),
            chat_store=chat_store,
        )

        response = await chat_clear(request, request.auth, request.app.state.chat_store, chat="web-user-1")

        chat_store.archive.assert_called_once_with(1, "web-user-1")
        assert response.headers.get("HX-Redirect") == "/ui/chat"

    async def test_chat_clear_rejects_without_cookie(self):
        request = _make_request(cookies={})
        response = await chat_clear(request, request.auth, request.app.state.chat_store, chat="web-user-1")
        assert response.status_code == 401

    async def test_chat_clear_rejects_without_csrf(self):
        request = _make_request(cookies=_session_only_cookies())
        response = await chat_clear(request, request.auth, request.app.state.chat_store, chat="web-user-1")
        assert response.status_code == 403

    async def test_chat_page_loads_history_paginated(self):
        history = AsyncMock()
        history.get_recent.return_value = [
            {"role": "user", "content": "Hello"},
            {"role": "assistant", "content": "Hi there"},
        ]
        request = _make_request(
            cookies={SESSION_COOKIE_NAME: _make_session_token()},
            history=history,
        )

        await _chat_page(request)

        history.get_recent.assert_called_once_with("web-user-1", limit=_CHAT_PAGE_SIZE, user_id=1)


async def _update(request, key, value):
    state = request.app.state
    return await update_setting(request, request.auth, state.settings, state.settings_action, state.agent, key, value)


class TestSettingsEndpoints:
    async def test_integration_routes_resolve_dependencies(self):
        app = FastAPI()
        app.include_router(router)
        app.state.ctx = MagicMock()
        app.state.ctx.settings = _make_settings()
        app.state.ctx.user_store = AsyncMock()
        app.state.ctx.user_store.get_by_id.return_value = _TEST_USER
        app.state.ctx.agent.notion_retriever = None
        action = AsyncMock()
        action.list_ollama_models.return_value = [{"name": "local-model", "selected": True}]
        setup = MagicMock()
        setup.settings = _make_settings(feature_notion=False)
        setup.settings_store.get_all = AsyncMock(return_value={"notion_cleanup_pending": True})
        app.dependency_overrides[get_settings_action] = lambda: action
        app.dependency_overrides[get_notion_setup] = lambda: setup
        app.dependency_overrides[get_signal_action] = lambda: None
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test/ui/api/", cookies=_auth_cookies()
        ) as client:
            assert "local-model" in (await client.get("settings/ollama_models")).text
            assert "Bereinigung" in (await client.get("notion/status")).text
            assert (await client.get("signal/qrcode")).status_code == 404
            assert (await client.post("notion/search", data={"query": "test"})).status_code == 403
            response = await client.post("notion/search", headers=_csrf_headers(), data={"query": "test"})
            assert response.status_code == 404

    async def test_pending_search_survives_reload_and_live_change_until_reverted_or_restarted(self):
        active = _make_settings(feature_search=False, brave_search_api_key="test")
        stored = {}
        store = AsyncMock()
        store.set.side_effect = stored.__setitem__
        store.get_all.return_value = stored
        action = SettingsAction(store, http_client=AsyncMock())
        request = _make_request(
            cookies=_auth_cookies(), headers=_csrf_headers(), settings=active, settings_action=action
        )
        response = await _update(request, key="feature_search", value="true")
        assert "Neustart erforderlich" in response.body.decode()
        await _update(request, key="llm_model", value="new-model")
        assert not active.feature_search and active.llm_model == "new-model"
        assert (
            "Neustart erforderlich"
            in (await settings_page(request, request.auth, _navigation(request.app.state), action)).body.decode()
        )
        restarted = apply_overrides(active, stored)
        assert restarted.feature_search
        assert not await action.pending_changes(restarted)
        await _update(request, key="feature_search", value="false")
        assert (
            "Neustart erforderlich"
            not in (await settings_page(request, request.auth, _navigation(request.app.state), action)).body.decode()
        )

    async def test_update_feature_flag(self):
        settings = _make_settings()
        updated = _make_settings(feature_whatsapp_send_others=False)
        settings_action = AsyncMock()
        settings_action.update.return_value = updated
        request = _make_request(
            cookies=_auth_cookies(),
            headers=_csrf_headers(),
            settings=settings,
            settings_action=settings_action,
        )

        await _update(request, key="feature_whatsapp_send_others", value="false")

        settings_action.update.assert_called_once_with("feature_whatsapp_send_others", "false", settings)
        assert request.app.state.settings is settings
        assert settings.feature_whatsapp_send_others is False

    async def test_update_text_setting(self):
        settings = _make_settings()
        updated = _make_settings(llm_model="new-model")
        settings_action = AsyncMock()
        settings_action.update.return_value = updated
        request = _make_request(
            cookies=_auth_cookies(),
            headers=_csrf_headers(),
            settings=settings,
            settings_action=settings_action,
        )

        await _update(request, key="llm_model", value="new-model")

        settings_action.update.assert_called_once_with("llm_model", "new-model", settings)
        assert request.app.state.settings is settings
        assert settings.llm_model == "new-model"

    async def test_update_llm_model_propagates_to_agent(self):
        agent = AsyncMock()
        updated = _make_settings(llm_model="llama3.1:8b")
        settings_action = AsyncMock()
        settings_action.update.return_value = updated
        request = _make_request(
            cookies=_auth_cookies(),
            headers=_csrf_headers(),
            settings_action=settings_action,
            agent=agent,
        )

        await _update(request, key="llm_model", value="llama3.1:8b")

        agent.update_llm.assert_called_once_with(model="llama3.1:8b")

    async def test_update_llm_base_url_propagates_to_agent(self):
        agent = AsyncMock()
        updated = _make_settings(llm_base_url="http://localhost:9999/v1")
        settings_action = AsyncMock()
        settings_action.update.return_value = updated
        request = _make_request(
            cookies=_auth_cookies(),
            headers=_csrf_headers(),
            settings_action=settings_action,
            agent=agent,
        )

        await _update(request, key="llm_base_url", value="http://localhost:9999/v1")

        agent.update_llm.assert_called_once_with(base_url="http://localhost:9999/v1")

    async def test_update_llm_thinking_propagates_to_agent(self):
        agent = AsyncMock()
        updated = _make_settings(llm_thinking=True)
        settings_action = AsyncMock()
        settings_action.update.return_value = updated
        request = _make_request(
            cookies=_auth_cookies(),
            headers=_csrf_headers(),
            settings_action=settings_action,
            agent=agent,
        )

        await _update(request, key="llm_thinking", value="true")

        agent.update_llm.assert_called_once_with(thinking=True)

    async def test_update_action_error_returns_toast(self):
        settings_action = AsyncMock()
        settings_action.update.side_effect = ValueError("Unbekannte Einstellung: 'postgres_password'")
        request = _make_request(
            cookies=_auth_cookies(),
            headers=_csrf_headers(),
            settings_action=settings_action,
        )

        response = await _update(request, key="postgres_password", value="hacked")

        # Should return error toast, not crash
        assert response.status_code == 200  # toast fragment always returns 200

    async def test_update_rejects_without_cookie(self):
        request = _make_request(cookies={})
        response = await _update(request, key="llm_model", value="test")
        assert response.status_code == 401

    async def test_update_rejects_without_csrf(self):
        request = _make_request(cookies=_session_only_cookies())
        response = await _update(request, key="llm_model", value="test")
        assert response.status_code == 403

    async def test_settings_page_masks_passwords(self):
        settings = _make_settings(carddav_password="secret123", caldav_password="secret456")
        settings.caldav_url = "https://dav.example.org/private-path"
        request = _make_request(
            cookies={SESSION_COOKIE_NAME: _make_session_token()},
            settings=settings,
        )

        response = await settings_page(
            request, request.auth, _navigation(request.app.state), request.app.state.settings_action
        )

        body = response.body.decode()
        assert "secret123" not in body
        assert "secret456" not in body
        assert "dav.example.org" in body and "private-path" not in body
        assert "********" in body

    async def test_settings_page_shows_not_set_for_empty_passwords(self):
        settings = _make_settings(carddav_password="", caldav_password="")
        request = _make_request(
            cookies={SESSION_COOKIE_NAME: _make_session_token()},
            settings=settings,
        )

        response = await settings_page(
            request, request.auth, _navigation(request.app.state), request.app.state.settings_action
        )

        body = response.body.decode()
        assert "(nicht gesetzt)" in body


class TestOllamaModelsEndpoint:
    def _admin_user_store(self):
        """User store that returns an admin user for get_by_id."""
        store = AsyncMock()
        store.get_by_id.return_value = {"is_admin": True}
        return store

    async def test_returns_options_from_ollama(self):
        settings = _make_settings(llm_model="llama3.1:8b")
        settings_action = AsyncMock()
        settings_action.list_ollama_models.return_value = [
            {"name": "llama3.1:8b", "selected": True},
            {"name": "mistral:7b", "selected": False},
            {"name": "qwen2.5:7b", "selected": False},
        ]

        request = _make_request(
            cookies=_auth_cookies(),
            settings=settings,
            user_store=self._admin_user_store(),
            settings_action=settings_action,
        )

        response = await ollama_models(
            request, request.auth, request.app.state.settings, request.app.state.settings_action
        )

        body = response.body.decode()
        assert "llama3.1:8b" in body
        assert "mistral:7b" in body
        assert "qwen2.5:7b" in body
        assert "selected" in body  # current model should be selected

    async def test_returns_current_model_when_ollama_unreachable(self):
        settings = _make_settings(llm_model="llama3.1:8b")
        settings_action = AsyncMock()
        settings_action.list_ollama_models.side_effect = Exception("Connection refused")

        request = _make_request(
            cookies=_auth_cookies(),
            settings=settings,
            user_store=self._admin_user_store(),
            settings_action=settings_action,
        )

        response = await ollama_models(
            request, request.auth, request.app.state.settings, request.app.state.settings_action
        )

        body = response.body.decode()
        assert "llama3.1:8b" in body
        assert "nicht erreichbar" in body

    async def test_rejects_unauthenticated(self):
        request = _make_request(cookies={})
        response = await ollama_models(
            request, request.auth, request.app.state.settings, request.app.state.settings_action
        )
        assert response.status_code == 303  # redirect to login


class TestChatStreamEndpoint:
    async def test_stream_returns_sse_response(self):
        async def fake_stream(event):
            yield {"type": "chunk", "text": "Hello"}
            yield {"type": "done"}

        agent = AsyncMock()
        agent.process_event_stream = fake_stream
        request = _make_request(
            cookies=_auth_cookies(),
            headers=_csrf_headers(),
            agent=agent,
        )

        response = await _stream(request, message="Hi")

        assert response.media_type == "text/event-stream"
        assert response.headers.get("X-Accel-Buffering") == "no"

        # Collect SSE body
        body = b""
        async for chunk in response.body_iterator:
            body += chunk.encode() if isinstance(chunk, str) else chunk

        lines = body.decode().strip().split("\n\n")
        events = [json.loads(line.removeprefix("data: ")) for line in lines]
        assert events[0] == {"type": "chunk", "text": "Hello"}
        assert events[1] == {"type": "done"}

    async def test_stream_rejects_without_auth(self):
        request = _make_request(cookies={})
        response = await _stream(request, message="test")
        assert response.status_code == 401

    async def test_stream_rejects_without_csrf(self):
        request = _make_request(cookies=_session_only_cookies())
        response = await _stream(request, message="test")
        assert response.status_code == 403

    async def test_stream_rejects_long_message(self):
        request = _make_request(
            cookies=_auth_cookies(),
            headers=_csrf_headers(),
        )
        response = await _stream(request, message="x" * 2001)
        assert response.status_code == 400

    async def test_stream_handles_agent_error(self):
        async def failing_stream(event):
            raise RuntimeError("LLM down")
            yield  # make it a generator  # noqa: E303

        agent = AsyncMock()
        agent.process_event_stream = failing_stream
        request = _make_request(
            cookies=_auth_cookies(),
            headers=_csrf_headers(),
            agent=agent,
        )

        response = await _stream(request, message="hello")

        body = b""
        async for chunk in response.body_iterator:
            body += chunk.encode() if isinstance(chunk, str) else chunk

        events = [json.loads(line.removeprefix("data: ")) for line in body.decode().strip().split("\n\n")]
        # Should contain error message and done event
        assert any("Fehler" in e.get("text", "") for e in events)
        assert events[-1]["type"] == "done"


def _admin_cookies():
    """Session cookies for an admin user."""
    return {
        SESSION_COOKIE_NAME: _make_session_token(_TEST_USER),
        CSRF_COOKIE_NAME: CSRF_TOKEN,
    }


def _non_admin_cookies():
    """Session cookies for a non-admin user."""
    return {
        SESSION_COOKIE_NAME: _make_session_token(_TEST_USER_NON_ADMIN),
        CSRF_COOKIE_NAME: CSRF_TOKEN,
    }


class TestAdminEndpoints:
    """Tests for admin user-management endpoints."""

    async def test_require_admin_passes_for_admin(self):
        user_store = AsyncMock()
        user_store.get_by_id.return_value = {
            "id": 1,
            "email": "test@example.com",
            "is_admin": True,
        }
        request = _make_request(
            cookies=_admin_cookies(),
            headers=_csrf_headers(),
            user_store=user_store,
        )
        user, error = await _require_admin(request, request.auth)
        assert error is None
        assert user is not None
        assert user["is_admin"] is True

    async def test_require_admin_rejects_non_admin(self):
        user_store = AsyncMock()
        user_store.get_by_id.return_value = {
            "id": 2,
            "email": "user@example.com",
            "is_admin": False,
        }
        request = _make_request(
            cookies=_non_admin_cookies(),
            headers=_csrf_headers(),
            user_store=user_store,
        )
        user, error = await _require_admin(request, request.auth)
        assert user is None
        assert error is not None
        assert error.status_code == 403

    async def test_admin_create_user_success(self):
        user_store = AsyncMock()
        user_store.get_by_id.return_value = {
            "id": 1,
            "email": "admin@test.com",
            "is_admin": True,
        }
        admin_action = AsyncMock()
        admin_action.create_user.return_value = {
            "id": 3,
            "email": "new@test.com",
            "display_name": "New User",
        }
        admin_action.list_users.return_value = []
        request = _make_request(
            cookies=_admin_cookies(),
            headers=_csrf_headers(),
            user_store=user_store,
            admin_action=admin_action,
        )
        response = await admin_create_user(
            request,
            request.auth,
            request.app.state.admin_action,
            _navigation(request.app.state),
            email="new@test.com",
            display_name="New User",
            password="secure1234",
        )
        assert response.status_code == 200
        assert 'id="admin-users"' in response.body.decode() and 'id="chat-sidebar"' in response.body.decode()
        admin_action.create_user.assert_awaited_once_with("new@test.com", "New User", "secure1234")

    async def test_admin_create_user_short_password(self):
        user_store = AsyncMock()
        user_store.get_by_id.return_value = {
            "id": 1,
            "email": "admin@test.com",
            "is_admin": True,
        }
        admin_action = AsyncMock()
        admin_action.create_user.side_effect = ValueError("Passwort muss mindestens 12 Zeichen lang sein.")
        admin_action.list_users.return_value = []
        request = _make_request(
            cookies=_admin_cookies(),
            headers=_csrf_headers(),
            user_store=user_store,
            admin_action=admin_action,
        )
        response = await admin_create_user(
            request,
            request.auth,
            request.app.state.admin_action,
            _navigation(request.app.state),
            email="x@test.com",
            display_name="X",
            password="short",
        )
        assert response.status_code == 400
        assert 'id="chat-sidebar"' in response.body.decode() and "mindestens 12 Zeichen" in response.body.decode()

    async def test_admin_create_user_duplicate_email(self):
        user_store = AsyncMock()
        user_store.get_by_id.return_value = {
            "id": 1,
            "email": "admin@test.com",
            "is_admin": True,
        }
        admin_action = AsyncMock()
        from niles.actions.admin import DuplicateEmailError

        admin_action.create_user.side_effect = DuplicateEmailError("E-Mail 'dup@test.com' ist bereits vergeben.")
        admin_action.list_users.return_value = []
        request = _make_request(
            cookies=_admin_cookies(),
            headers=_csrf_headers(),
            user_store=user_store,
            admin_action=admin_action,
        )
        response = await admin_create_user(
            request,
            request.auth,
            request.app.state.admin_action,
            _navigation(request.app.state),
            email="dup@test.com",
            display_name="Dup",
            password="secure1234",
        )
        assert response.status_code == 409
        assert 'id="chat-sidebar"' in response.body.decode() and "bereits vergeben" in response.body.decode()

    async def test_admin_create_user_rejects_non_admin(self):
        user_store = AsyncMock()
        user_store.get_by_id.return_value = {
            "id": 2,
            "email": "user@test.com",
            "is_admin": False,
        }
        request = _make_request(
            cookies=_non_admin_cookies(),
            headers=_csrf_headers(),
            user_store=user_store,
        )
        response = await admin_create_user(
            request,
            request.auth,
            request.app.state.admin_action,
            _navigation(request.app.state),
            email="x@test.com",
            display_name="X",
            password="secure1234",
        )
        assert response.status_code == 403

    async def test_admin_deactivate_user_success(self):
        user_store = AsyncMock()
        user_store.get_by_id.return_value = {
            "id": 1,
            "email": "admin@test.com",
            "is_admin": True,
        }
        admin_action = AsyncMock()
        request = _make_request(
            cookies=_admin_cookies(),
            headers=_csrf_headers(),
            user_store=user_store,
            admin_action=admin_action,
        )
        response = await admin_deactivate_user(request, request.auth, request.app.state.admin_action, user_id=5)
        assert response.status_code == 200
        admin_action.deactivate_user.assert_awaited_once_with(5, 1)

    async def test_admin_deactivate_self_rejected(self):
        user_store = AsyncMock()
        user_store.get_by_id.return_value = {
            "id": 1,
            "email": "admin@test.com",
            "is_admin": True,
        }
        admin_action = AsyncMock()
        admin_action.deactivate_user.side_effect = ValueError("Eigenen Account kann man nicht deaktivieren.")
        request = _make_request(
            cookies=_admin_cookies(),
            headers=_csrf_headers(),
            user_store=user_store,
            admin_action=admin_action,
        )
        response = await admin_deactivate_user(request, request.auth, request.app.state.admin_action, user_id=1)
        assert response.status_code == 400

    async def test_admin_reset_password_success(self):
        user_store = AsyncMock()
        user_store.get_by_id.return_value = {
            "id": 1,
            "email": "admin@test.com",
            "is_admin": True,
        }
        admin_action = AsyncMock()
        request = _make_request(
            cookies=_admin_cookies(),
            headers=_csrf_headers(),
            user_store=user_store,
            admin_action=admin_action,
        )
        response = await admin_reset_password(
            request, request.auth, request.app.state.admin_action, user_id=5, password="newpassword123"
        )
        assert response.status_code == 200
        admin_action.reset_password.assert_awaited_once_with(5, "newpassword123")

    async def test_admin_reset_password_short(self):
        user_store = AsyncMock()
        user_store.get_by_id.return_value = {
            "id": 1,
            "email": "admin@test.com",
            "is_admin": True,
        }
        admin_action = AsyncMock()
        admin_action.reset_password.side_effect = ValueError("Passwort muss mindestens 12 Zeichen lang sein.")
        request = _make_request(
            cookies=_admin_cookies(),
            headers=_csrf_headers(),
            user_store=user_store,
            admin_action=admin_action,
        )
        response = await admin_reset_password(
            request, request.auth, request.app.state.admin_action, user_id=5, password="short"
        )
        assert response.status_code == 400
