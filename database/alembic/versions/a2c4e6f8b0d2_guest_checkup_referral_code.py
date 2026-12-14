"""guest_checkups.referral_code: the referral code a check-up came with

WHY: a creator's link (lavoo.io/c/CODE -> /checkup?ref=CODE) brings a
visitor who runs a check-up and may sign up later, on another device (the
"Email me my check-up" link). The code is kept with the check-up, so when a
new account claims it, the creator who sent them is credited
(api/services/referral_credit.py).

Revision ID: a2c4e6f8b0d2
Revises: f0a2b4c6d8e0
Create Date: 2026-12-14
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "a2c4e6f8b0d2"
down_revision: Union[str, Sequence[str], None] = "f0a2b4c6d8e0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add the column (empty for every existing check-up) and an index for the Creators report."""
    # 1. The code, if the visitor came through a referral link.
    op.add_column("guest_checkups", sa.Column("referral_code", sa.String(length=20), nullable=True))
    # 2. The Creators report counts check-ups per code.
    op.create_index("ix_guest_checkups_referral_code", "guest_checkups", ["referral_code"])


def downgrade() -> None:
    """Remove the index and the column."""
    op.drop_index("ix_guest_checkups_referral_code", table_name="guest_checkups")
    op.drop_column("guest_checkups", "referral_code")
