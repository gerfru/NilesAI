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

    async def list_for_user(self, user_id: int) -> list[ChatInfo]:
        """Return the user's active (non-archived) chats, newest activity first."""
        rows = await self.pool.fetch(
            """
            SELECT id, chat_id, title, updated_at FROM chats
            WHERE user_id = $1 AND archived_at IS NULL
            ORDER BY updated_at DESC
            """,
            user_id,
        )
        return [
            cast(
                ChatInfo,
                {
                    "id": str(row["id"]),
                    "chat_id": row["chat_id"],
                    "title": row["title"],
                    "updated_at": row["updated_at"],
                },
            )
            for row in rows
        ]

    async def create(self, user_id: int, title: str = _DEFAULT_TITLE) -> str:
        """Create a new chat for the user. Returns its chat_id."""
        chat_id = f"web-chat-{uuid.uuid4()}"
        await self.pool.execute(
            "INSERT INTO chats (user_id, chat_id, title) VALUES ($1, $2, $3)",
            user_id,
            chat_id,
            title,
        )
        return chat_id

    async def get(self, user_id: int, chat_id: str) -> ChatInfo | None:
        """Return a chat if it exists, is active, and belongs to the user."""
        row = await self.pool.fetchrow(
            """
            SELECT id, chat_id, title, updated_at FROM chats
            WHERE user_id = $1 AND chat_id = $2 AND archived_at IS NULL
            """,
            user_id,
            chat_id,
        )
        if row is None:
            return None
        return cast(
            ChatInfo,
            {
                "id": str(row["id"]),
                "chat_id": row["chat_id"],
                "title": row["title"],
                "updated_at": row["updated_at"],
            },
        )

    async def rename(self, user_id: int, chat_id: str, title: str) -> bool:
        """Rename a chat. Returns True if a row was updated (ownership enforced)."""
        clean = title.strip()[:_TITLE_MAX_CHARS] or _DEFAULT_TITLE
        result = await self.pool.execute(
            "UPDATE chats SET title = $3, updated_at = NOW() WHERE user_id = $1 AND chat_id = $2",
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
            WHERE user_id = $1 AND chat_id = $2 AND title = $4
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
