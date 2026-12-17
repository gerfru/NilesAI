"""Tests for the health endpoint."""

from unittest.mock import AsyncMock, MagicMock, patch

import asyncpg
import pytest
from fastapi.testclient import TestClient

from niles.main import app
from niles.startup import expected_heads, setup_database


def _make_mock_pool():
    """Create a mock pool with sync pool-info methods and async DB methods."""
    pool = MagicMock()
    pool.execute = AsyncMock()
    pool.fetch = AsyncMock(side_effect=lambda sql, *args: _versions() if "alembic_version" in sql else [])
    pool.fetchrow = AsyncMock(return_value=None)
    pool.fetchval = AsyncMock(return_value=0)
    pool.close = AsyncMock()
    pool.get_size.return_value = 2
    pool.get_idle_size.return_value = 2
    pool.get_min_size.return_value = 2
    pool.get_max_size.return_value = 10
    return pool


def _versions():
    return [{"version_num": version} for version in expected_heads()]


@pytest.mark.parametrize("rows", [[], [{"version_num": "001"}], [*_versions(), {"version_num": "extra"}]])
async def test_start_rejects_schema_mismatch(rows):
    pool = _make_mock_pool()
    pool.fetch.side_effect = None
    pool.fetch.return_value = rows
    with patch("niles.startup.asyncpg.create_pool", AsyncMock(return_value=pool)):
        with pytest.raises(RuntimeError, match="schema mismatch"):
            await setup_database(MagicMock())
    pool.close.assert_awaited_once()


@patch("niles.startup.asyncpg.create_pool", new_callable=AsyncMock)
def test_health_returns_ok(mock_create_pool):
    """GET /health returns status ok (no pool stats exposed)."""
    mock_create_pool.return_value = _make_mock_pool()

    with TestClient(app) as client:
        response = client.get("/health")
        assert response.status_code == 200
        data = response.json()
        assert data == {"status": "ok"}
        pool = mock_create_pool.return_value
        pool.fetch.side_effect = [
            [{"version_num": "unknown"}],
            TimeoutError("private detail"),
            asyncpg.UndefinedTableError("private detail"),
            _versions(),
        ]
        for _ in range(3):
            response = client.get("/ready")
            assert response.status_code == 503
            assert response.json()["status"] == "not_ready"
            assert "private detail" not in response.text
            assert client.get("/health").status_code == 200
        assert client.get("/ready").json() == {"status": "ready"}
