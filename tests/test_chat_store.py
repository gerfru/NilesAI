"""Tests for the multi-chat ChatStore (mocked asyncpg pool)."""

from unittest.mock import AsyncMock

import pytest

import uuid

from niles.chat_store import ChatStore, ProjectUnavailable, _as_uuid, _derive_title

_UID = 1


class TestChatStore:
    @pytest.fixture
    def pool(self):
        return AsyncMock()

    @pytest.fixture
    def store(self, pool):
        return ChatStore(pool)

    async def test_list_for_user_scopes_and_filters_archived(self, store, pool):
        pool.fetch.return_value = [
            {
                "id": "11111111-1111-1111-1111-111111111111",
                "chat_id": "web-chat-a",
                "title": "A",
                "updated_at": None,
                "project_id": uuid.UUID(_PID),
            },
        ]
        result = await store.list_for_user(_UID)
        assert len(result) == 1
        assert result[0]["chat_id"] == "web-chat-a"
        assert result[0]["project_id"] == _PID
        assert result[0]["id"] == "11111111-1111-1111-1111-111111111111"
        sql = pool.fetch.call_args[0][0]
        assert "archived_at IS NULL" in sql
        assert pool.fetch.call_args[0][1] == _UID

    async def test_create_returns_prefixed_chat_id(self, store, pool):
        chat_id = await store.create(_UID)
        assert chat_id.startswith("web-chat-")
        args = pool.execute.call_args[0]
        assert args[1] == _UID
        assert args[2] == chat_id

    async def test_get_returns_none_when_not_owned(self, store, pool):
        pool.fetchrow.return_value = None
        result = await store.get(_UID, "web-chat-x")
        assert result is None
        # ownership is enforced in SQL (user_id + chat_id both bound)
        args = pool.fetchrow.call_args[0]
        assert args[1] == _UID
        assert args[2] == "web-chat-x"

    async def test_get_returns_chat(self, store, pool):
        pool.fetchrow.return_value = {
            "id": "22222222-2222-2222-2222-222222222222",
            "chat_id": "web-chat-b",
            "project_id": None,
            "title": "B",
            "updated_at": None,
        }
        result = await store.get(_UID, "web-chat-b")
        assert result is not None
        assert result["title"] == "B"

    async def test_rename_returns_true_on_update(self, store, pool):
        pool.execute.return_value = "UPDATE 1"
        assert await store.rename(_UID, "web-chat-b", "Neuer Titel") is True

    async def test_rename_returns_false_when_not_owned(self, store, pool):
        pool.execute.return_value = "UPDATE 0"
        assert await store.rename(_UID, "web-chat-b", "x") is False

    async def test_rename_falls_back_to_default_for_blank(self, store, pool):
        pool.execute.return_value = "UPDATE 1"
        await store.rename(_UID, "web-chat-b", "   ")
        assert pool.execute.call_args[0][3] == "Neuer Chat"

    async def test_archive_only_hits_active_rows(self, store, pool):
        pool.execute.return_value = "UPDATE 1"
        assert await store.archive(_UID, "web-chat-b") is True
        sql = pool.execute.call_args[0][0]
        assert "archived_at = NOW()" in sql
        assert "archived_at IS NULL" in sql

    async def test_touch_bumps_updated_at(self, store, pool):
        await store.touch("web-chat-b")
        sql = pool.execute.call_args[0][0]
        assert "updated_at = NOW()" in sql
        assert pool.execute.call_args[0][1] == "web-chat-b"

    async def test_maybe_set_title_guards_on_default(self, store, pool):
        await store.maybe_set_title(_UID, "web-chat-b", "Wie wird das Wetter morgen?")
        args = pool.execute.call_args[0]
        # title param derived, and the WHERE clause only updates the default title
        assert args[3] == "Wie wird das Wetter morgen?"
        assert args[4] == "Neuer Chat"

    async def test_maybe_set_title_ignores_empty_message(self, store, pool):
        await store.maybe_set_title(_UID, "web-chat-b", "   ")
        pool.execute.assert_not_called()


class TestDeriveTitle:
    def test_truncates_to_six_words(self):
        title = _derive_title("one two three four five six seven eight")
        assert title == "one two three four five six"

    def test_empty_message_returns_empty(self):
        assert _derive_title("   ") == ""

    def test_caps_length(self):
        title = _derive_title("x" * 200)
        assert len(title) <= 60


_PID = "22222222-2222-2222-2222-222222222222"


class TestChatStoreProjects:
    @pytest.fixture
    def pool(self):
        return AsyncMock()

    @pytest.fixture
    def store(self, pool):
        return ChatStore(pool)

    async def test_list_unassigned_filters_project_null(self, store, pool):
        pool.fetch.return_value = []
        await store.list_unassigned(1)
        assert "project_id IS NULL" in pool.fetch.call_args[0][0]

    async def test_list_for_project_valid(self, store, pool):
        pool.fetch.return_value = []
        await store.list_for_project(1, _PID)
        args = pool.fetch.call_args[0]
        assert "project_id = $2" in args[0]
        assert args[2] == uuid.UUID(_PID)

    async def test_list_for_project_invalid_uuid_short_circuits(self, store, pool):
        result = await store.list_for_project(1, "nope")
        assert result == []
        pool.fetch.assert_not_called()

    async def test_create_in_project_passes_uuid(self, store, pool):
        chat_id = await store.create(1, project_id=_PID)
        assert chat_id.startswith("web-chat-")
        assert pool.execute.call_args[0][4] == uuid.UUID(_PID)

    async def test_create_without_project_passes_none(self, store, pool):
        await store.create(1)
        assert pool.execute.call_args[0][4] is None

    async def test_missing_project_never_creates_unassigned(self, store, pool):
        with pytest.raises(ProjectUnavailable):
            await store.create(1, project_id="invalid")
        pool.execute.assert_not_awaited()
        pool.execute.return_value = "INSERT 0 0"
        with pytest.raises(ProjectUnavailable):
            await store.create(1, project_id=_PID)

    async def test_move_rejects_invalid_targets_and_conflicts(self, store, pool):
        assert not await store.set_project(1, "chat", "invalid")
        assert not await store.set_project(1, "chat", None, expected="invalid")
        pool.execute.assert_not_awaited()
        pool.execute.return_value = "UPDATE 0"
        assert not await store.set_project(1, "chat", None, expected=_PID)

    async def test_send_context(self, store, pool):
        pool.fetchrow.side_effect = [
            None,
            {"project_id": None, "instructions": None},
            {"project_id": uuid.UUID(_PID), "instructions": "Kurz"},
        ]
        assert await store.send_context(1, "missing") is None
        assert await store.send_context(1, "free") == (None, "")
        assert await store.send_context(1, "owned") == (_PID, "Kurz")

    async def test_set_project_move_in(self, store, pool):
        pool.execute.return_value = "UPDATE 1"
        assert await store.set_project(1, "web-chat-x", _PID) is True
        assert pool.execute.call_args[0][3] == uuid.UUID(_PID)

    async def test_set_project_move_out(self, store, pool):
        pool.execute.return_value = "UPDATE 1"
        await store.set_project(1, "web-chat-x", None)
        assert pool.execute.call_args[0][3] is None


class TestChatAsUuid:
    def test_valid(self):
        assert str(_as_uuid(_PID)) == _PID

    def test_invalid_and_empty(self):
        assert _as_uuid("nope") is None
        assert _as_uuid("") is None
        assert _as_uuid(None) is None
