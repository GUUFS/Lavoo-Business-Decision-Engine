"""Chops ledger and ad check-up finish time, 8 December 2026:
- chops_awards: one row per award of chops (sign-up, referral, each month of
  a paid plan, a referral's payment), so a refund takes back exactly what
  that payment gave and Engine Health can check the totals;
- guest_checkups.finished_at: when an ad check-up completed or failed, so
  Engine Health can show how long each one took.

Revision ID: e9f1a3b5c7d9
Revises: d8e0f2a4b6c8
"""
from collections.abc import Sequence

from alembic import op

revision: str = "e9f1a3b5c7d9"
down_revision: str | Sequence[str] | None = "d8e0f2a4b6c8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 1. The ledger. The unique key stops one payment's month being given twice
    #    (rows without a payment have NULLs there, which never clash).
    op.execute("""
        CREATE TABLE IF NOT EXISTS chops_awards (
            id SERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            amount INTEGER NOT NULL,
            reason VARCHAR(40) NOT NULL,
            subscription_id INTEGER REFERENCES subscriptions(id) ON DELETE SET NULL,
            month_number INTEGER,
            note TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            reversed_at TIMESTAMPTZ,
            reversed_reason VARCHAR(40),
            CONSTRAINT uq_chops_award_payment_month UNIQUE (subscription_id, reason, month_number)
        );
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_chops_awards_user_id ON chops_awards (user_id);")
    op.execute("CREATE INDEX IF NOT EXISTS ix_chops_awards_reason ON chops_awards (reason);")
    op.execute("CREATE INDEX IF NOT EXISTS ix_chops_awards_subscription_id ON chops_awards (subscription_id);")
    op.execute("CREATE INDEX IF NOT EXISTS ix_chops_awards_created_at ON chops_awards (created_at);")
    # 2. When each ad check-up ended.
    op.execute("ALTER TABLE guest_checkups ADD COLUMN IF NOT EXISTS finished_at TIMESTAMPTZ;")


def downgrade() -> None:
    op.execute("ALTER TABLE guest_checkups DROP COLUMN IF EXISTS finished_at;")
    op.execute("DROP TABLE IF EXISTS chops_awards;")
