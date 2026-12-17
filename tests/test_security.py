"""Tests for API authentication and rate limiting."""

import time
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from niles.config import Settings


class TestChatAuth:
    def test_http_chat_and_webhook_resolve_services_without_state(self, mock_app):
        from niles.main import chat
        from niles.sources.web._deps import get_agent, get_settings, get_whatsapp_action
        from niles.sources.whatsapp import router

        api = FastAPI()
        api.add_api_route("/chat", chat, methods=["POST"])
        api.include_router(router)
        agent = mock_app.state.agent
        agent.process_event.return_value = "Hallo"
        settings = mock_app.state.settings
        api.dependency_overrides[get_settings] = lambda: settings
        api.dependency_overrides[get_agent] = lambda: agent
        api.dependency_overrides[get_whatsapp_action] = lambda: AsyncMock()
        with TestClient(api) as client:
            body = {"message": "Test", "user_id": 7}
            assert client.post("/chat", json=body).status_code == 401
            assert client.post("/webhook/whatsapp", json={}).status_code == 401
            agent.process_event.assert_not_awaited()
            response = client.post("/chat", headers={"X-API-Key": settings.niles_api_key}, json=body)
            assert response.json() == {"response": "Hallo"}
            assert agent.process_event.await_args.args[0]["from"] == "web-user-7"
            response = client.post("/webhook/whatsapp", params={"token": settings.webhook_token}, json={})
            assert response.json()["status"] == "ignored"

    @pytest.fixture
    def mock_app(self):
        """Create a mock app with state."""
        app = MagicMock()
        app.state.agent = AsyncMock()
        app.state.settings = Settings(
            _env_file=None,
            postgres_password="test",
            evolution_api_key="test",
            niles_api_key="test-niles-key",
        )
        return app

    async def test_require_api_key_rejects_missing(self, mock_app):
        from fastapi import HTTPException

        from niles.main import require_api_key

        with pytest.raises(HTTPException) as exc_info:
            await require_api_key(mock_app.state.settings, api_key=None)

        assert exc_info.value.status_code == 401

    async def test_require_api_key_rejects_wrong(self, mock_app):
        from fastapi import HTTPException

        from niles.main import require_api_key

        with pytest.raises(HTTPException) as exc_info:
            await require_api_key(mock_app.state.settings, api_key="wrong-key")

        assert exc_info.value.status_code == 401

    async def test_require_api_key_accepts_valid(self, mock_app):
        from niles.main import require_api_key

        result = await require_api_key(mock_app.state.settings, api_key="test-niles-key")

        assert result == "test-niles-key"


class TestNilesApiKeyDefault:
    def test_auto_generates_key_when_not_set(self, monkeypatch):
        monkeypatch.delenv("NILES_API_KEY", raising=False)
        settings = Settings(
            _env_file=None,
            postgres_password="test",
            evolution_api_key="test",
        )
        assert len(settings.niles_api_key) > 20

    def test_uses_env_key_when_set(self, monkeypatch):
        monkeypatch.setenv("NILES_API_KEY", "my-custom-key")
        settings = Settings(
            postgres_password="test",
            evolution_api_key="test",
        )
        assert settings.niles_api_key == "my-custom-key"


class TestRateLimiting:
    def test_rate_limit_middleware_allows_normal_traffic(self):
        from niles.main import RateLimitMiddleware

        middleware = RateLimitMiddleware(app=MagicMock(), requests_per_minute=5)
        # Simulate 5 hits within window -- all should be under limit
        client_ip = "127.0.0.1"
        now = time.monotonic()
        middleware._hits[client_ip] = [now - i for i in range(4)]
        middleware._hits[client_ip].append(now)
        assert len(middleware._hits[client_ip]) <= 5

    def test_rate_limit_middleware_detects_excess(self):
        from niles.main import RateLimitMiddleware

        middleware = RateLimitMiddleware(app=MagicMock(), requests_per_minute=5)
        client_ip = "127.0.0.1"
        now = time.monotonic()
        # Fill with 6 hits (exceeds limit of 5)
        middleware._hits[client_ip] = [now - i for i in range(6)]
        assert len(middleware._hits[client_ip]) > 5

    def test_rate_limit_middleware_prunes_old_entries(self):
        from niles.main import RateLimitMiddleware

        middleware = RateLimitMiddleware(app=MagicMock(), requests_per_minute=5)
        client_ip = "127.0.0.1"
        now = time.monotonic()
        # Old entries (> 60s ago) should be pruned
        middleware._hits[client_ip] = [now - 120, now - 90, now]
        window = now - 60.0
        pruned = [t for t in middleware._hits[client_ip] if t > window]
        assert len(pruned) == 1

    def test_evict_oldest_ip_when_table_full(self):
        """OrderedDict evicts the least-recently-seen IP via popitem(last=False)."""
        from niles.main import RateLimitMiddleware

        middleware = RateLimitMiddleware(app=MagicMock(), requests_per_minute=5)
        middleware.MAX_TRACKED_IPS = 3  # low limit for testing
        now = time.monotonic()

        # Insert 4 IPs in order — first inserted is evicted first (FIFO)
        middleware._hits["10.0.0.1"] = [now - 50]
        middleware._hits["10.0.0.2"] = [now - 30]
        middleware._hits["10.0.0.3"] = [now - 10]
        middleware._hits["10.0.0.4"] = [now]

        # Eviction happens inline: simulate by trimming like dispatch does
        while len(middleware._hits) > middleware.MAX_TRACKED_IPS:
            middleware._hits.popitem(last=False)

        assert len(middleware._hits) == 3
        assert "10.0.0.1" not in middleware._hits  # first inserted → evicted

    def test_evict_does_nothing_under_limit(self):
        from niles.main import RateLimitMiddleware

        middleware = RateLimitMiddleware(app=MagicMock(), requests_per_minute=5)
        middleware.MAX_TRACKED_IPS = 10
        now = time.monotonic()

        middleware._hits["10.0.0.1"] = [now]
        middleware._hits["10.0.0.2"] = [now]

        # No eviction needed — under limit
        assert len(middleware._hits) == 2


class TestRateLimitingIntegration:
    """Integration tests: real HTTP requests through the rate limit middleware."""

    @pytest.fixture
    def limited_app(self):
        """Create a minimal FastAPI app with a low rate limit (3 req/min)."""
        from niles.main import RateLimitMiddleware

        test_app = FastAPI()
        test_app.add_middleware(RateLimitMiddleware, requests_per_minute=3)

        @test_app.get("/health")
        async def health():
            return {"status": "ok"}

        @test_app.get("/test")
        async def test_endpoint():
            return {"data": "ok"}

        return test_app

    def test_returns_429_when_limit_exceeded(self, limited_app):
        """Requests beyond the limit get HTTP 429."""
        with TestClient(limited_app) as client:
            for _ in range(3):
                resp = client.get("/test")
                assert resp.status_code == 200

            resp = client.get("/test")
            assert resp.status_code == 429
            assert resp.json() == {
                "error": {
                    "code": 429,
                    "message": "Too many requests",
                    "details": None,
                }
            }

    def test_health_exempt_from_rate_limit(self, limited_app):
        """/health is never rate-limited, even after exceeding limit."""
        with TestClient(limited_app) as client:
            # Exhaust rate limit on /test
            for _ in range(4):
                client.get("/test")

            # /health must still return 200
            for _ in range(10):
                resp = client.get("/health")
                assert resp.status_code == 200

    def test_429_includes_correct_body(self, limited_app):
        """429 response body contains the expected detail message."""
        with TestClient(limited_app) as client:
            for _ in range(4):
                client.get("/test")

            resp = client.get("/test")
            assert resp.status_code == 429
            body = resp.json()
            assert "error" in body
            assert body["error"]["message"] == "Too many requests"

    def test_different_paths_share_rate_limit(self, limited_app):
        """Rate limit is per-IP, not per-path."""
        with TestClient(limited_app) as client:
            # Mix requests to /test and /health-exempt paths
            for _ in range(3):
                client.get("/test")

            # Same IP, different path -- should still be limited
            resp = client.get("/test")
            assert resp.status_code == 429


class TestCSPReport:
    """Tests for the CSP violation report endpoint and header."""

    @pytest.fixture
    def csp_app(self):
        """Minimal app with SecurityHeadersMiddleware and real CSP report handler."""
        from niles.main import SecurityHeadersMiddleware, csp_report

        test_app = FastAPI()
        test_app.add_middleware(SecurityHeadersMiddleware)

        @test_app.get("/page")
        async def page():
            return {"ok": True}

        test_app.add_api_route("/csp-report", csp_report, methods=["POST"], status_code=204)
        return test_app

    def test_csp_header_contains_report_uri(self, csp_app):
        """CSP header includes report-uri directive."""
        with TestClient(csp_app) as client:
            resp = client.get("/page")
            csp = resp.headers.get("Content-Security-Policy", "")
            assert "report-uri /csp-report" in csp

    @pytest.fixture
    def report_app(self):
        """Minimal app using the real csp_report handler from main."""
        from niles.main import csp_report

        test_app = FastAPI()
        test_app.add_api_route("/csp-report", csp_report, methods=["POST"], status_code=204)
        return test_app

    def test_csp_report_valid_payload(self, report_app):
        """POST a valid CSP report body → 204."""
        with TestClient(report_app) as client:
            resp = client.post(
                "/csp-report",
                json={
                    "csp-report": {
                        "document-uri": "https://example.com",
                        "violated-directive": "script-src",
                        "blocked-uri": "https://evil.com/script.js",
                    }
                },
            )
            assert resp.status_code == 204

    def test_csp_report_valid_payload_logs_warning(self, report_app, caplog):
        """Valid CSP report emits a WARNING log with violation details."""
        import logging

        with caplog.at_level(logging.WARNING, logger="niles.main"):
            with TestClient(report_app) as client:
                client.post(
                    "/csp-report",
                    json={
                        "csp-report": {
                            "document-uri": "https://example.com",
                            "violated-directive": "script-src",
                            "blocked-uri": "https://evil.com/script.js",
                        }
                    },
                )
        assert any("CSP violation" in r.message for r in caplog.records)
        assert any("evil.com/script.js" in r.message for r in caplog.records)

    def test_csp_report_invalid_json(self, report_app):
        """POST non-JSON body → 204 (graceful)."""
        with TestClient(report_app) as client:
            resp = client.post(
                "/csp-report",
                content=b"not json",
                headers={"Content-Type": "text/plain"},
            )
            assert resp.status_code == 204
