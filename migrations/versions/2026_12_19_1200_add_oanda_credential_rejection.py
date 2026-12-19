"""Persist OANDA credential rejection incidents.

Revision ID: 2ae14fcb7c62
Revises: 8c945dc275eb
"""

import sqlalchemy as sa
from alembic import op

revision = "2ae14fcb7c62"
down_revision = "8c945dc275eb"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "user_oanda_credentials",
        sa.Column("auth_rejected_at", sa.DateTime(timezone=True)),
    )
    op.add_column(
        "user_oanda_credentials", sa.Column("auth_rejected_reason", sa.String(500))
    )
    op.add_column(
        "user_oanda_credentials",
        sa.Column("auth_rejected_notified_at", sa.DateTime(timezone=True)),
    )


def downgrade() -> None:
    op.drop_column("user_oanda_credentials", "auth_rejected_notified_at")
    op.drop_column("user_oanda_credentials", "auth_rejected_reason")
    op.drop_column("user_oanda_credentials", "auth_rejected_at")
