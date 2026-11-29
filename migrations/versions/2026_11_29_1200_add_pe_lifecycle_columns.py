"""add PE session lifecycle columns to agent_workspace_runs (AFX-183)

Adds elicitation tracking and bounded CI-failure retry state so a PE
session's waiting state and CI-fix rounds survive backend deploys.

Revision ID: e8f4b2a91c3d
Revises: d5f2a8c6e913
Create Date: 2026-11-29 12:00:00.000000
"""

import sqlalchemy as sa
from alembic import op

revision = "e8f4b2a91c3d"
down_revision = "d5f2a8c6e913"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "agent_workspace_runs",
        sa.Column("elicitation_sent_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "agent_workspace_runs",
        sa.Column("ci_fix_attempts", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "agent_workspace_runs",
        sa.Column("last_ci_failure_sha", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "agent_workspace_runs",
        sa.Column(
            "ci_watch_done",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )


def downgrade() -> None:
    op.drop_column("agent_workspace_runs", "ci_watch_done")
    op.drop_column("agent_workspace_runs", "last_ci_failure_sha")
    op.drop_column("agent_workspace_runs", "ci_fix_attempts")
    op.drop_column("agent_workspace_runs", "elicitation_sent_at")
