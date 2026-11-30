"""Persist signup source and deduplicated check-up funnel events.

Revision ID: c7d9e1a3f5b2
Revises: a5c7e9b1d3f4
"""
from collections.abc import Sequence

from alembic import op

revision: str = "c7d9e1a3f5b2"
down_revision: str | Sequence[str] | None = "a5c7e9b1d3f4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS acquisition_source VARCHAR(32) NOT NULL DEFAULT 'normal_signup';")
    op.execute("ALTER TABLE pending_signups ADD COLUMN IF NOT EXISTS utm_source VARCHAR(100);")
    op.execute("ALTER TABLE pending_signups ADD COLUMN IF NOT EXISTS utm_campaign VARCHAR(150);")

    # Preserve the best source already available for existing accounts.
    op.execute("""
        UPDATE users u
        SET acquisition_source = 'referral'
        WHERE u.acquisition_source = 'normal_signup'
          AND EXISTS (
            SELECT 1 FROM referrals r
            WHERE r.referred_user_id = u.id AND COALESCE(r.via_staff_pool, FALSE) = FALSE
          );
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS acquisition_events (
            id SERIAL PRIMARY KEY,
            event_id VARCHAR(100) NOT NULL UNIQUE,
            event_name VARCHAR(40) NOT NULL,
            visitor_id VARCHAR(64),
            user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
            campaign VARCHAR(150),
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        );
    """)
    op.execute("""
        UPDATE users
        SET acquisition_source = 'facebook_ad'
        WHERE acquisition_source = 'normal_signup'
          AND LOWER(COALESCE(utm_source, '')) IN ('facebook', 'fb', 'meta', 'instagram', 'ig');
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_acquisition_events_event_name ON acquisition_events (event_name);")
    op.execute("CREATE INDEX IF NOT EXISTS ix_acquisition_events_visitor_id ON acquisition_events (visitor_id);")
    op.execute("CREATE INDEX IF NOT EXISTS ix_acquisition_events_user_id ON acquisition_events (user_id);")
    op.execute("CREATE INDEX IF NOT EXISTS ix_acquisition_events_campaign ON acquisition_events (campaign);")
    op.execute("CREATE INDEX IF NOT EXISTS ix_acquisition_events_created_at ON acquisition_events (created_at);")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS acquisition_events;")
    op.execute("ALTER TABLE pending_signups DROP COLUMN IF EXISTS utm_campaign;")
    op.execute("ALTER TABLE pending_signups DROP COLUMN IF EXISTS utm_source;")
    op.execute("ALTER TABLE users DROP COLUMN IF EXISTS acquisition_source;")
