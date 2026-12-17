"""Store optional source metadata on the answer itself; leave legacy rows untouched."""

from alembic import op

revision = "016"
down_revision = "015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE conversations ADD COLUMN sources JSONB")


def downgrade() -> None:
    op.execute("ALTER TABLE conversations DROP COLUMN sources")
