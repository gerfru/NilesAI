"""Tests for the Phase B ProjectStore (mocked asyncpg pool)."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from niles.project_store import ProjectStore, _as_uuid

_UID = 1
_PID = "11111111-1111-1111-1111-111111111111"


class TestProjectStore:
    @pytest.fixture
    def pool(self):
        return AsyncMock()

    @pytest.fixture
    def store(self, pool):
        return ProjectStore(pool)

    async def test_list_for_user_scopes_and_counts(self, store, pool):
        pool.fetch.return_value = [
            {"id": _PID, "name": "Steuer", "instructions": "x", "updated_at": None, "chat_count": 3, "is_pinned": True},
        ]
        result = await store.list_for_user(_UID)
        assert len(result) == 1
        assert result[0]["name"] == "Steuer"
        assert result[0]["chat_count"] == 3
        assert result[0]["is_pinned"]
        assert pool.fetch.call_args[0][1] == _UID
        assert "archived_at IS NULL" in pool.fetch.call_args[0][0]

    async def test_create_returns_id(self, store, pool):
        pool.fetchrow.return_value = {"id": _PID}
        pid = await store.create(_UID, "  Steuer 2026  ", "  sei förmlich  ")
        assert pid == _PID
        args = pool.fetchrow.call_args[0]
        assert args[1] == _UID
        assert args[2] == "Steuer 2026"  # trimmed
        assert args[3] == "sei förmlich"  # trimmed

    async def test_create_defaults_blank_name(self, store, pool):
        pool.fetchrow.return_value = {"id": _PID}
        await store.create(_UID, "   ")
        assert pool.fetchrow.call_args[0][2] == "Neues Projekt"

    async def test_get_invalid_uuid_returns_none_without_query(self, store, pool):
        result = await store.get(_UID, "not-a-uuid")
        assert result is None
        pool.fetchrow.assert_not_called()

    async def test_get_returns_project(self, store, pool):
        pool.fetchrow.return_value = {
            "id": _PID,
            "name": "Steuer",
            "is_pinned": False,
            "instructions": "x",
            "updated_at": None,
            "chat_count": 0,
        }
        result = await store.get(_UID, _PID)
        assert result is not None
        assert result["id"] == _PID

    async def test_pin_invalid_or_unavailable(self, store, pool):
        assert not await store.set_pinned(1, "bad", True)
        pool.execute.assert_not_awaited()
        pool.execute.return_value = "UPDATE 0"
        assert not await store.set_pinned(2, _PID, True)

    async def test_update_rejects_invalid_uuid(self, store, pool):
        assert await store.update(_UID, "bad", "n", "i") is False
        pool.execute.assert_not_called()

    async def test_update_returns_true(self, store, pool):
        pool.execute.return_value = "UPDATE 1"
        assert await store.update(_UID, _PID, "Neu", "Instr") is True
        assert "archived_at IS NULL" in pool.execute.call_args[0][0]

    async def test_instructions_for_chat(self, store, pool):
        pool.fetchrow.return_value = {"instructions": "sei knapp"}
        assert await store.instructions_for_chat("web-chat-x") == "sei knapp"

    async def test_instructions_for_chat_none(self, store, pool):
        pool.fetchrow.return_value = None
        assert await store.instructions_for_chat("web-chat-x") == ""


class TestProjectArchive:
    """archive() runs in a transaction: soft-delete project + unassign its chats."""

    def _tx_pool(self):
        pool = AsyncMock()
        conn = AsyncMock()
        acquire_cm = MagicMock()
        acquire_cm.__aenter__ = AsyncMock(return_value=conn)
        acquire_cm.__aexit__ = AsyncMock(return_value=False)
        pool.acquire = MagicMock(return_value=acquire_cm)
        tx_cm = MagicMock()
        tx_cm.__aenter__ = AsyncMock(return_value=None)
        tx_cm.__aexit__ = AsyncMock(return_value=False)
        conn.transaction = MagicMock(return_value=tx_cm)
        return pool, conn

    async def test_archive_unassigns_chats(self):
        pool, conn = self._tx_pool()
        conn.execute.side_effect = ["UPDATE 1", "UPDATE 2"]
        store = ProjectStore(pool)
        assert await store.archive(_UID, _PID) is True
        assert conn.execute.call_count == 2
        assert "project_id = NULL" in conn.execute.call_args_list[1][0][0]

    async def test_archive_not_owned_skips_chat_update(self):
        pool, conn = self._tx_pool()
        conn.execute.side_effect = ["UPDATE 0"]
        store = ProjectStore(pool)
        assert await store.archive(_UID, _PID) is False
        assert conn.execute.call_count == 1

    async def test_archive_invalid_uuid(self):
        pool, _conn = self._tx_pool()
        store = ProjectStore(pool)
        assert await store.archive(_UID, "nope") is False
        pool.acquire.assert_not_called()


class TestAsUuid:
    def test_valid(self):
        assert str(_as_uuid(_PID)) == _PID

    def test_invalid(self):
        assert _as_uuid("nope") is None

    def test_empty(self):
        assert _as_uuid("") is None
        assert _as_uuid(None) is None
