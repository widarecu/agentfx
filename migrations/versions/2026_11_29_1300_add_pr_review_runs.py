"""Persist independent pipeline PR reviews (AFX-189).

Revision ID: b7f26ec8190d
Revises: e8f4b2a91c3d
"""

import sqlalchemy as sa
from alembic import op

revision = "b7f26ec8190d"
down_revision = "e8f4b2a91c3d"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "pr_review_runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("pr_number", sa.Integer(), nullable=False),
        sa.Column("head_sha", sa.String(64), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("last_error", sa.Text()),
        sa.Column("cost_usd", sa.Float(), nullable=False),
        sa.Column("model", sa.String(100), nullable=False),
        sa.Column("attempt_day", sa.Date()),
        sa.Column("daily_attempts", sa.Integer(), nullable=False),
        sa.Column("daily_cost_usd", sa.Float(), nullable=False),
        sa.Column("pause_day", sa.Date()),
        sa.Column("verdict", sa.String(24)),
        sa.Column("review_body", sa.Text()),
        sa.Column("pause_notified", sa.Boolean(), nullable=False),
        sa.Column("feedback_notified", sa.Boolean(), nullable=False),
        sa.Column("feedback_attempts", sa.Integer(), nullable=False),
        sa.Column("feedback_linear_sent", sa.Boolean(), nullable=False),
        sa.Column("feedback_session_done", sa.Boolean(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint("pr_number", "head_sha"),
    )
    op.create_index("ix_pr_review_runs_attempt_day", "pr_review_runs", ["attempt_day"])
    op.create_index("ix_pr_review_runs_pause_day", "pr_review_runs", ["pause_day"])


def downgrade() -> None:
    op.drop_table("pr_review_runs")
