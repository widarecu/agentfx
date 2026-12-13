"""Classify platform funding events for the QA digest.

Revision ID: 8c945dc275eb
Revises: c851027cb467
"""

import sqlalchemy as sa
from alembic import op

revision = "8c945dc275eb"
down_revision = "c851027cb467"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "platform_log_events", sa.Column("kind", sa.String(32), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("platform_log_events", "kind")
