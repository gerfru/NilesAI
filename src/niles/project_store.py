# SPDX-License-Identifier: AGPL-3.0-only
"""Projects (chat groups with custom instructions) backed by PostgreSQL."""

import logging
import uuid
from typing import cast

import asyncpg

from niles.types import ProjectInfo

logger = logging.getLogger(__name__)

_NAME_MAX_CHARS = 120
_INSTRUCTIONS_MAX_CHARS = 4000
_ACTIVE_PROJECTS = """
    SELECT p.id, p.name, p.instructions, p.is_pinned,
           GREATEST(p.updated_at, MAX(c.updated_at)) AS updated_at,
           COUNT(c.id) AS chat_count
    FROM projects p
    LEFT JOIN chats c ON c.project_id = p.id AND c.user_id = p.user_id AND c.archived_at IS NULL
    WHERE p.user_id = $1 AND p.archived_at IS NULL
"""


def _as_uuid(value: str | None) -> uuid.UUID | None:
    """Parse a UUID string, returning None if missing or malformed."""
    if not value:
        return None
    try:
        return uuid.UUID(value)
    except ValueError, AttributeError, TypeError:
        return None


class ProjectStore:
    """Manage per-user projects in PostgreSQL.

    A project groups chats (``chats.project_id``) and carries custom
    instructions that are injected into the agent's system prompt for chats
    inside it. All operations are ownership-scoped; soft-delete via
    ``archived_at``. Archiving a project unassigns its chats (they survive and
    fall back to "no project").
    """

    def __init__(self, pool: asyncpg.Pool):
        self.pool = pool

    async def list_for_user(self, user_id: int) -> list[ProjectInfo]:
        """Return the user's active projects with their active-chat counts."""
        rows = await self.pool.fetch(
            _ACTIVE_PROJECTS + " GROUP BY p.id ORDER BY p.is_pinned DESC, updated_at DESC, p.id",
            user_id,
        )
        return [_row_to_info(row) for row in rows]

    async def create(self, user_id: int, name: str, instructions: str = "") -> str:
        """Create a project. Returns its id (UUID string)."""
        clean_name = name.strip()[:_NAME_MAX_CHARS] or "Neues Projekt"
        clean_instructions = instructions.strip()[:_INSTRUCTIONS_MAX_CHARS]
        row = await self.pool.fetchrow(
            "INSERT INTO projects (user_id, name, instructions) VALUES ($1, $2, $3) RETURNING id",
            user_id,
            clean_name,
            clean_instructions,
        )
        return str(row["id"])

    async def get(self, user_id: int, project_id: str) -> ProjectInfo | None:
        """Return a project if it exists, is active, and belongs to the user."""
        pid = _as_uuid(project_id)
        if pid is None:
            return None
        row = await self.pool.fetchrow(
            _ACTIVE_PROJECTS + " AND p.id = $2 GROUP BY p.id",
            user_id,
            pid,
        )
        return _row_to_info(row) if row else None

    async def set_pinned(self, user_id: int, project_id: str, pinned: bool) -> bool:
        pid = _as_uuid(project_id)
        if pid is None:
            return False
        result = await self.pool.execute(
            "UPDATE projects SET is_pinned = $3 WHERE user_id = $1 AND id = $2 AND archived_at IS NULL",
            user_id,
            pid,
            pinned,
        )
        return result == "UPDATE 1"

    async def update(self, user_id: int, project_id: str, name: str, instructions: str) -> bool:
        """Update name + instructions. Returns True if a row was updated."""
        pid = _as_uuid(project_id)
        if pid is None:
            return False
        clean_name = name.strip()[:_NAME_MAX_CHARS] or "Neues Projekt"
        clean_instructions = instructions.strip()[:_INSTRUCTIONS_MAX_CHARS]
        result = await self.pool.execute(
            """
            UPDATE projects SET name = $3, instructions = $4, updated_at = NOW()
            WHERE user_id = $1 AND id = $2 AND archived_at IS NULL
            """,
            user_id,
            pid,
            clean_name,
            clean_instructions,
        )
        return result != "UPDATE 0"

    async def archive(self, user_id: int, project_id: str) -> bool:
        """Soft-delete a project and unassign its chats. Returns True on success."""
        pid = _as_uuid(project_id)
        if pid is None:
            return False
        async with self.pool.acquire() as conn, conn.transaction():
            result = await conn.execute(
                """
                UPDATE projects SET archived_at = NOW()
                WHERE user_id = $1 AND id = $2 AND archived_at IS NULL
                """,
                user_id,
                pid,
            )
            if result == "UPDATE 0":
                return False
            # Keep the chats: move them back to "no project".
            await conn.execute(
                "UPDATE chats SET project_id = NULL WHERE project_id = $1 AND user_id = $2", pid, user_id
            )
        return True

    async def instructions_for_chat(self, chat_id: str) -> str:
        """Return the (active) project's instructions for a chat, or '' if none.

        Caller is responsible for chat ownership (routes resolve the chat first).
        """
        row = await self.pool.fetchrow(
            """
            SELECT p.instructions
            FROM chats c
            JOIN projects p ON p.id = c.project_id AND p.user_id = c.user_id
            WHERE c.chat_id = $1 AND p.archived_at IS NULL AND c.archived_at IS NULL
            """,
            chat_id,
        )
        return row["instructions"] if row and row["instructions"] else ""


def _row_to_info(row: asyncpg.Record) -> ProjectInfo:
    return cast(
        ProjectInfo,
        {
            "id": str(row["id"]),
            "name": row["name"],
            "instructions": row["instructions"],
            "is_pinned": row["is_pinned"],
            "chat_count": row["chat_count"] or 0,
            "updated_at": row["updated_at"],
        },
    )
