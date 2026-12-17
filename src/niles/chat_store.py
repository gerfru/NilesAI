# SPDX-License-Identifier: AGPL-3.0-only
"""Named conversation threads (multi-chat) backed by PostgreSQL."""

import logging
import uuid
from typing import cast

import asyncpg

from niles.types import ChatInfo

logger = logging.getLogger(__name__)

_DEFAULT_TITLE = "Neuer Chat"
_TITLE_MAX_WORDS = 6
_TITLE_MAX_CHARS = 60


class ProjectUnavailable(ValueError):
    """The explicitly requested project is not active or not owned."""


def _as_uuid(value: str | None) -> uuid.UUID | None:
    """Parse a UUID string, returning None if missing or malformed."""
    if not value:
        return None
    try:
        return uuid.UUID(value)
    except ValueError, AttributeError:
        return None


def _row_to_chat(row: asyncpg.Record) -> ChatInfo:
    return cast(
        ChatInfo,
        {
            "id": str(row["id"]),
            "chat_id": row["chat_id"],
            "project_id": str(row["project_id"]) if row["project_id"] is not None else None,
            "title": row["title"],
            "updated_at": row["updated_at"],
        },
    )


class ChatStore:
    """Manage named web-chat threads in PostgreSQL.

    All operations are scoped to a ``user_id``; ownership is enforced in SQL
    so one user can never read or mutate another user's chats. The ``chat_id``
    string is the stable key used in the flat ``conversations`` table.
    WhatsApp/Signal self-chats are not stored here (they keep their implicit
    channel keys).
    """

    def __init__(self, pool: asyncpg.Pool):
        self.pool = pool

    async def active_owner(self, chat_id: str) -> int | None:
        """Resolve the owner of an active chat without returning chat contents."""
        return await self.pool.fetchval(
            """
            SELECT c.user_id FROM chats c
            JOIN users u ON u.id = c.user_id
            WHERE c.chat_id = $1 AND c.archived_at IS NULL AND u.is_active
            """,
            chat_id,
        )

    async def list_for_user(self, user_id: int) -> list[ChatInfo]:
        """Return all the user's active chats, newest activity first (any project)."""
        rows = await self.pool.fetch(
            """
            SELECT id, chat_id, project_id, title, updated_at FROM chats
            WHERE user_id = $1 AND archived_at IS NULL
            ORDER BY updated_at DESC, id
            """,
            user_id,
        )
        return [_row_to_chat(row) for row in rows]

    async def list_unassigned(self, user_id: int) -> list[ChatInfo]:
        """Return the user's active chats that are not in any project."""
        rows = await self.pool.fetch(
            """
            SELECT id, chat_id, project_id, title, updated_at FROM chats
            WHERE user_id = $1 AND archived_at IS NULL AND project_id IS NULL
            ORDER BY updated_at DESC, id
            """,
            user_id,
        )
        return [_row_to_chat(row) for row in rows]

    async def list_for_project(self, user_id: int, project_id: str) -> list[ChatInfo]:
        """Return the user's active chats inside a given project."""
        pid = _as_uuid(project_id)
        if pid is None:
            return []
        rows = await self.pool.fetch(
            """
            SELECT id, chat_id, project_id, title, updated_at FROM chats
            WHERE user_id = $1 AND archived_at IS NULL AND project_id = $2
            ORDER BY updated_at DESC, id
            """,
            user_id,
            pid,
        )
        return [_row_to_chat(row) for row in rows]

    async def create(self, user_id: int, title: str = _DEFAULT_TITLE, project_id: str | None = None) -> str:
        """Create a new chat for the user (optionally inside a project). Returns its chat_id."""
        chat_id = f"web-chat-{uuid.uuid4()}"
        pid = _as_uuid(project_id)
        if project_id is not None and pid is None:
            raise ProjectUnavailable
        # FOR SHARE serializes assignment with ProjectStore.archive's UPDATE.
        result = await self.pool.execute(
            """
            INSERT INTO chats (user_id, chat_id, title, project_id)
            SELECT $1::integer, $2, $3, $4::uuid
            WHERE $4::uuid IS NULL OR EXISTS (
                SELECT 1 FROM projects WHERE user_id = $1 AND id = $4 AND archived_at IS NULL FOR SHARE
            )
            """,
            user_id,
            chat_id,
            title,
            pid,
        )
        if result == "INSERT 0 0":
            raise ProjectUnavailable
        return chat_id

    async def set_project(
        self, user_id: int, chat_id: str, project_id: str | None, *, expected: str | None = None
    ) -> bool:
        """Compare and move. 'none' means unassigned; omitted expected supports legacy callers."""
        pid = _as_uuid(project_id)
        previous = _as_uuid(expected)
        if (project_id is not None and pid is None) or (expected not in (None, "none") and previous is None):
            return False
        result = await self.pool.execute(
            """
            UPDATE chats SET project_id = $3::uuid
            WHERE user_id = $1 AND chat_id = $2 AND archived_at IS NULL
              AND ($4 OR project_id IS NOT DISTINCT FROM $5::uuid)
              AND ($3::uuid IS NULL OR EXISTS (
                  SELECT 1 FROM projects WHERE user_id = $1 AND id = $3 AND archived_at IS NULL FOR SHARE
              ))
            """,
            user_id,
            chat_id,
            pid,
            expected is None,
            previous,
        )
        return result != "UPDATE 0"

    async def send_context(self, user_id: int, chat_id: str) -> tuple[str | None, str] | None:
        """Read assignment and instructions from the same database snapshot."""
        row = await self.pool.fetchrow(
            """
            SELECT c.project_id, p.instructions
            FROM chats c
            LEFT JOIN projects p ON p.id = c.project_id AND p.user_id = c.user_id AND p.archived_at IS NULL
            WHERE c.user_id = $1 AND c.chat_id = $2 AND c.archived_at IS NULL
              AND (c.project_id IS NULL OR p.id IS NOT NULL)
            """,
            user_id,
            chat_id,
        )
        if row is None:
            return None
        return (str(row["project_id"]) if row["project_id"] else None, row["instructions"] or "")

    async def get(self, user_id: int, chat_id: str) -> ChatInfo | None:
        """Return a chat if it exists, is active, and belongs to the user."""
        row = await self.pool.fetchrow(
            """
            SELECT id, chat_id, project_id, title, updated_at FROM chats
            WHERE user_id = $1 AND chat_id = $2 AND archived_at IS NULL
            """,
            user_id,
            chat_id,
        )
        if row is None:
            return None
        return _row_to_chat(row)

    async def rename(self, user_id: int, chat_id: str, title: str) -> bool:
        """Rename a chat. Returns True if a row was updated (ownership enforced)."""
        clean = title.strip()[:_TITLE_MAX_CHARS] or _DEFAULT_TITLE
        result = await self.pool.execute(
            "UPDATE chats SET title = $3, updated_at = NOW() WHERE user_id = $1 AND chat_id = $2 AND archived_at IS NULL",
            user_id,
            chat_id,
            clean,
        )
        return result != "UPDATE 0"

    async def archive(self, user_id: int, chat_id: str) -> bool:
        """Soft-delete a chat. Returns True if a row was archived (ownership enforced)."""
        result = await self.pool.execute(
            """
            UPDATE chats SET archived_at = NOW()
            WHERE user_id = $1 AND chat_id = $2 AND archived_at IS NULL
            """,
            user_id,
            chat_id,
        )
        return result != "UPDATE 0"

    async def touch(self, chat_id: str) -> None:
        """Bump updated_at so the chat sorts to the top after new activity."""
        await self.pool.execute(
            "UPDATE chats SET updated_at = NOW() WHERE chat_id = $1",
            chat_id,
        )

    async def maybe_set_title(self, user_id: int, chat_id: str, first_message: str) -> None:
        """Derive a title from the first message, but only if still the default.

        Deterministic (first few words) — no extra LLM call.
        """
        title = _derive_title(first_message)
        if not title:
            return
        await self.pool.execute(
            """
            UPDATE chats SET title = $3
            WHERE user_id = $1 AND chat_id = $2 AND title = $4 AND archived_at IS NULL
            """,
            user_id,
            chat_id,
            title,
            _DEFAULT_TITLE,
        )


def _derive_title(message: str) -> str:
    """First ~6 words of the message, trimmed to a sensible length."""
    words = message.strip().split()
    if not words:
        return ""
    title = " ".join(words[:_TITLE_MAX_WORDS])
    if len(title) > _TITLE_MAX_CHARS:
        title = title[:_TITLE_MAX_CHARS].rstrip()
    return title
