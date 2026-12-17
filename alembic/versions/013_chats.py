"""Add chats table for multi-chat (named conversation threads).

Revision ID: 013
Revises: 012
Create Date: 2026-12-17

Introduces named, per-user conversation threads (ChatGPT/Claude-style).
The flat ``conversations`` table stays unchanged; ``chats`` references it
loosely via the ``chat_id`` string key. Existing web history
(``web-user-{uid}``) is backfilled as each user's first chat so no data
is lost. ``project_id`` is reserved (always NULL) for a later phase that
groups chats into projects.
"""

from alembic import op

revision = "013"
down_revision = "012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. Named conversation threads, scoped per user.
    op.execute("""
        CREATE TABLE IF NOT EXISTS chats (
            id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            chat_id     TEXT NOT NULL UNIQUE,
            title       TEXT NOT NULL DEFAULT 'Neuer Chat',
            project_id  UUID,
            created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            archived_at TIMESTAMPTZ
        )
    """)

    # 2. List active chats per user, newest first.
    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_chats_user_active
        ON chats (user_id, updated_at DESC) WHERE archived_at IS NULL
    """)

    # 3. Lossless backfill: each existing web-user-{uid} thread becomes that
    #    user's first chat. WhatsApp/Signal keys intentionally get no row.
    op.execute(r"""
        INSERT INTO chats (user_id, chat_id, title, created_at, updated_at)
        SELECT CAST(substring(c.chat_id FROM 'web-user-(\d+)') AS INTEGER),
               c.chat_id, 'Chat', MIN(c.created_at), MAX(c.created_at)
        FROM conversations c
        WHERE c.chat_id ~ '^web-user-\d+$'
        GROUP BY c.chat_id
        ON CONFLICT (chat_id) DO NOTHING
    """)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS chats")
