"""UX review, 5 December 2026:
- business_analyses.based_on: what each check-up was based on, shown on its
  result ("Based on: what you told us and your page (example.com).");
- guest_checkups.contact_email / emailed_count: "Email me my check-up" on the
  ad check-up's result (the address, and how many times; at most 3).

Revision ID: d8e0f2a4b6c8
Revises: c7d9e1a3f5b2
"""
from collections.abc import Sequence

from alembic import op

revision: str = "d8e0f2a4b6c8"
down_revision: str | Sequence[str] | None = "c7d9e1a3f5b2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # One line of plain text; empty for check-ups made before this existed.
    op.execute("ALTER TABLE business_analyses ADD COLUMN IF NOT EXISTS based_on TEXT;")
    op.execute("ALTER TABLE guest_checkups ADD COLUMN IF NOT EXISTS contact_email VARCHAR(255);")
    op.execute("ALTER TABLE guest_checkups ADD COLUMN IF NOT EXISTS emailed_count INTEGER NOT NULL DEFAULT 0;")


def downgrade() -> None:
    op.execute("ALTER TABLE guest_checkups DROP COLUMN IF EXISTS emailed_count;")
    op.execute("ALTER TABLE guest_checkups DROP COLUMN IF EXISTS contact_email;")
    op.execute("ALTER TABLE business_analyses DROP COLUMN IF EXISTS based_on;")
