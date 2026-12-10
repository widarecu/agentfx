"""Record a PE session's token totals when it is resumed (AFX-241).

Revision ID: 9d2e41c7b5a3
Revises: 4b3a918cf126
"""

import sqlalchemy as sa
from alembic import op

revision = "9d2e41c7b5a3"
down_revision = "4b3a918cf126"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "agent_workspace_runs",
        sa.Column("session_input_tokens_at_start", sa.Integer(), nullable=True),
    )
    op.add_column(
        "agent_workspace_runs",
        sa.Column("session_output_tokens_at_start", sa.Integer(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("agent_workspace_runs", "session_output_tokens_at_start")
    op.drop_column("agent_workspace_runs", "session_input_tokens_at_start")
