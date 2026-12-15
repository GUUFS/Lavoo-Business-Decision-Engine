"""micromodel_practice: practice examples for training the micromodel's own model

The LLM writes founder prompts, the micromodel decides on them, the LLM
grades the decision (decision_engine/practice_examples.py). Training data only.

Revision ID: c4e6a8b0d2f5
Revises: b3d5f7a9c1e4
"""
import sqlalchemy as sa
from alembic import op

revision = "c4e6a8b0d2f5"
down_revision = "b3d5f7a9c1e4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. The practice examples table.
    op.create_table(
        "micromodel_practice",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("batch", sa.String(40), nullable=False),
        sa.Column("industry", sa.String(120), nullable=True),
        sa.Column("country", sa.String(60), nullable=True),
        sa.Column("detail_level", sa.String(20), nullable=True),
        sa.Column("prompt", sa.Text(), nullable=False),
        sa.Column("micromodel_asked", sa.Boolean(), nullable=True),
        sa.Column("micromodel_questions", sa.JSON(), nullable=True),
        sa.Column("should_have_asked", sa.Boolean(), nullable=True),
        sa.Column("question_verdicts", sa.JSON(), nullable=True),
        sa.Column("missing_questions", sa.JSON(), nullable=True),
        sa.Column("agreed", sa.Boolean(), nullable=True),
        sa.Column("model", sa.String(60), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
    )
    # 2. Indexes: by id, newest first, and by run.
    op.create_index("ix_micromodel_practice_id", "micromodel_practice", ["id"])
    op.create_index("ix_micromodel_practice_created_at", "micromodel_practice", ["created_at"])
    op.create_index("ix_micromodel_practice_batch", "micromodel_practice", ["batch"])


def downgrade() -> None:
    op.drop_index("ix_micromodel_practice_batch", table_name="micromodel_practice")
    op.drop_index("ix_micromodel_practice_created_at", table_name="micromodel_practice")
    op.drop_index("ix_micromodel_practice_id", table_name="micromodel_practice")
    op.drop_table("micromodel_practice")
