# SPDX-License-Identifier: AGPL-3.0-only
"""Conversation history backed by PostgreSQL."""

import json
import logging

import asyncpg

from niles.answer_sources import safe_sources
from niles.types import AnswerSource, ConversationMessage

logger = logging.getLogger(__name__)


class ConversationHistory:
    """Per-chat conversation history for context."""

    def __init__(self, pool: asyncpg.Pool):
        self.pool = pool

    async def add_web_turn(self, chat_id: str, question: str, answer: str, sources: list[AnswerSource]) -> None:
        """Persist the whole turn in one statement, including an explicit empty source list."""
        await self.pool.execute(
            """
            INSERT INTO conversations (chat_id, role, content, sources)
            VALUES ($1, 'user', $2, NULL), ($1, 'assistant', $3, $4::jsonb)
            """,
            chat_id,
            question,
            answer,
            json.dumps(safe_sources(sources)),
        )

    async def add_message(self, chat_id: str, role: str, content: str) -> None:
        """Add a message to the conversation history."""
        await self.pool.execute(
            """
            INSERT INTO conversations (chat_id, role, content)
            VALUES ($1, $2, $3)
            """,
            chat_id,
            role,
            content,
        )

    async def get_recent(
        self,
        chat_id: str,
        limit: int = 20,
        offset: int = 0,
        *,
        user_id: int | None = None,
    ) -> list[ConversationMessage]:
        """Get the most recent messages for a chat (with optional offset for pagination)."""
        # Model context and messenger history never need private web link metadata.
        if user_id is None:
            rows = await self.pool.fetch(
                """
                SELECT role, content, created_at FROM conversations
                WHERE chat_id = $1 ORDER BY created_at DESC, id DESC LIMIT $2 OFFSET $3
                """,
                chat_id,
                limit,
                offset,
            )
        else:
            rows = await self.pool.fetch(
                """
                SELECT m.role, m.content, m.created_at, m.sources
                FROM conversations m JOIN chats c ON c.chat_id = m.chat_id
                WHERE m.chat_id = $1 AND c.user_id = $4 AND c.archived_at IS NULL
                ORDER BY m.created_at DESC, m.id DESC LIMIT $2 OFFSET $3
                """,
                chat_id,
                limit,
                offset,
                user_id,
            )
        # Reverse to get chronological order
        messages: list[ConversationMessage] = []
        for row in reversed(rows):
            message: ConversationMessage = {
                "role": row["role"],
                "content": row["content"],
                "timestamp": row["created_at"].isoformat() if row["created_at"] else "",
            }
            if user_id is not None and row["role"] == "assistant" and row["sources"] is not None:
                message["sources"] = safe_sources(json.loads(row["sources"]))
            messages.append(message)
        return messages

    async def clear(self, chat_id: str) -> int:
        """Clear all history for a chat. Returns number of deleted messages."""
        result = await self.pool.execute("DELETE FROM conversations WHERE chat_id = $1", chat_id)
        # Result is like "DELETE 5"
        count = int(result.split()[-1])
        return count

    async def prune(self, retention_days: int = 90) -> int:
        """Delete conversation messages older than retention_days.

        Returns the number of deleted rows.
        """
        result = await self.pool.execute(
            "DELETE FROM conversations WHERE created_at < NOW() - $1 * INTERVAL '1 day'",
            retention_days,
        )
        count = int(result.split()[-1])
        logger.info("Pruned %d conversation messages older than %d days", count, retention_days)
        return count
