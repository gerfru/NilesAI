"""Add projects table and link chats to projects (Phase B).

Revision ID: 014
Revises: 013
Create Date: 2026-12-17

Introduces per-user projects (Claude-style): a project groups chats and
carries its own custom instructions injected into the agent's system prompt.
The ``chats.project_id`` column already exists (reserved in 013); this
migration activates the foreign key with ON DELETE SET NULL so removing a
project leaves its chats intact (they fall back to "no project").
"""

from alembic import op

revision = "014"
down_revision = "013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. Per-user projects with custom instructions.
    op.execute("""
        CREATE TABLE IF NOT EXISTS projects (
            id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            name          TEXT NOT NULL,
            instructions  TEXT NOT NULL DEFAULT '',
            created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            archived_at   TIMESTAMPTZ
        )
    """)

    # 2. List active projects per user, newest first.
    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_projects_user_active
        ON projects (user_id, updated_at DESC) WHERE archived_at IS NULL
    """)

    # 3. Activate the reserved chats.project_id FK (keep chats on project delete).
    op.execute("DROP INDEX IF EXISTS idx_chats_project")
    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_chats_project
        ON chats (project_id) WHERE project_id IS NOT NULL AND archived_at IS NULL
    """)
    op.execute("ALTER TABLE chats DROP CONSTRAINT IF EXISTS chats_project_fk")
    op.execute("""
        ALTER TABLE chats
        ADD CONSTRAINT chats_project_fk
        FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE SET NULL
    """)


def downgrade() -> None:
    op.execute("ALTER TABLE chats DROP CONSTRAINT IF EXISTS chats_project_fk")
    op.execute("DROP INDEX IF EXISTS idx_chats_project")
    op.execute("DROP TABLE IF EXISTS projects")
