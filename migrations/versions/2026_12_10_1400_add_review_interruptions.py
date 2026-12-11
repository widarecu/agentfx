"""Track deployments that interrupted a PR review (AFX-250).

Revision ID: d0a75fe9c124
Revises: 5a9a50548af7
"""

import sqlalchemy as sa
from alembic import op

revision = "d0a75fe9c124"
down_revision = "5a9a50548af7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "pr_review_runs",
        sa.Column("interruptions", sa.Integer(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    op.drop_column("pr_review_runs", "interruptions")
