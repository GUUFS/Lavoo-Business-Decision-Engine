"""clarity_grades: the LLM's grade for the questions in every check-up

Each finished check-up's micromodel decision is graded once by the LLM
(decision_engine/question_grader.py): should it have asked, was each question
useful, what was missing. See database/pg_models.py ClarityGrade.

Revision ID: b3d5f7a9c1e4
Revises: a2c4e6f8b0d2
"""
import sqlalchemy as sa
from alembic import op

revision = "b3d5f7a9c1e4"
down_revision = "a2c4e6f8b0d2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. The grades table (one grade per micromodel decision).
    op.create_table(
        "clarity_grades",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("corpus_id", sa.Integer(), sa.ForeignKey("clarity_corpus.id", ondelete="CASCADE"), nullable=False),
        sa.Column("analysis_id", sa.Integer(), sa.ForeignKey("business_analyses.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("micromodel_asked", sa.Boolean(), nullable=True),
        sa.Column("should_have_asked", sa.Boolean(), nullable=True),
        sa.Column("question_verdicts", sa.JSON(), nullable=True),
        sa.Column("missing_questions", sa.JSON(), nullable=True),
        sa.Column("answers_changed_diagnosis", sa.Boolean(), nullable=True),
        sa.Column("agreed", sa.Boolean(), nullable=True),
        sa.Column("example_id", sa.Integer(), sa.ForeignKey("clarity_corpus.id", ondelete="SET NULL"), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("model", sa.String(60), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.UniqueConstraint("corpus_id", name="uq_clarity_grades_corpus_id"),
    )
    # 2. Indexes for the admin page (newest first) and lookups.
    op.create_index("ix_clarity_grades_id", "clarity_grades", ["id"])
    op.create_index("ix_clarity_grades_created_at", "clarity_grades", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_clarity_grades_created_at", table_name="clarity_grades")
    op.drop_index("ix_clarity_grades_id", table_name="clarity_grades")
    op.drop_table("clarity_grades")
