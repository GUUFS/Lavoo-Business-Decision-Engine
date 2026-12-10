"""Ad check-up's early result, 8 December 2026:
guest_checkups.teaser holds what the visitor was shown the moment it was
shown, so "Email me my check-up" and the resume link work even while the
rest of the analysis is still being saved (or if the server restarted).

Revision ID: f0a2b4c6d8e0
Revises: e9f1a3b5c7d9
"""
from collections.abc import Sequence

from alembic import op

revision: str = "f0a2b4c6d8e0"
down_revision: str | Sequence[str] | None = "e9f1a3b5c7d9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE guest_checkups ADD COLUMN IF NOT EXISTS teaser JSONB;")


def downgrade() -> None:
    op.execute("ALTER TABLE guest_checkups DROP COLUMN IF EXISTS teaser;")
