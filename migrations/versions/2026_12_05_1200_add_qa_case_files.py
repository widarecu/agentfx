"""Persist the Quant Analyst's derived case files.

Revision ID: f0a5c79a4219
Revises: b7f26ec8190d
"""

import sqlalchemy as sa
from alembic import op

revision = "f0a5c79a4219"
down_revision = "b7f26ec8190d"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "qa_case_files",
        sa.Column("issue_id", sa.String(), primary_key=True),
        sa.Column("identifier", sa.String(), nullable=False),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column("url", sa.String(), nullable=False),
        sa.Column("state_name", sa.String(), nullable=False),
        sa.Column("state_type", sa.String(), nullable=False),
        sa.Column("outcome", sa.String(), nullable=False),
        sa.Column("duplicate_of_identifier", sa.String()),
        sa.Column("duplicate_of_issue_id", sa.String()),
        sa.Column("effective_at", sa.DateTime(timezone=True)),
        sa.Column("linear_updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("summary_source_hash", sa.String(), nullable=False),
        sa.Column("archived_at", sa.DateTime(timezone=True)),
        sa.Column("labels", sa.JSON(), nullable=False),
        sa.Column("linked_prs", sa.JSON(), nullable=False),
        sa.Column("related_tickets", sa.JSON(), nullable=False),
        sa.Column("identifiers", sa.JSON(), nullable=False),
        sa.Column("wilson_comments", sa.JSON(), nullable=False),
        sa.Column("recent_comments", sa.JSON(), nullable=False),
        sa.Column("summary_claimed", sa.Text(), nullable=False),
        sa.Column("summary_cause", sa.Text(), nullable=False),
        sa.Column("summary_changed", sa.Text(), nullable=False),
        sa.Column("summary_evidence_distinction", sa.Text(), nullable=False),
        sa.Column(
            "seen_since_closed_count", sa.Integer(), server_default="0", nullable=False
        ),
        sa.Column("last_seen_at", sa.DateTime(timezone=True)),
        sa.Column("seen_cost_pnl", sa.Float()),
        sa.Column("synced_at", sa.DateTime(timezone=True), nullable=False),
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
    )
    op.create_index(
        "ix_qa_case_files_identifier", "qa_case_files", ["identifier"], unique=True
    )


def downgrade() -> None:
    op.drop_table("qa_case_files")
