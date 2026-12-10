"""Store warning-level backend log events for the QA digest (AFX-239).

Revision ID: 5a9a50548af7
Revises: 9d2e41c7b5a3
"""

import sqlalchemy as sa
from alembic import op

revision = "5a9a50548af7"
down_revision = "9d2e41c7b5a3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "platform_log_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("incomplete", sa.Boolean(), nullable=False),
    )
    op.create_index(
        "ix_platform_log_events_created_at", "platform_log_events", ["created_at"]
    )
    op.execute(
        "INSERT INTO platform_log_events (created_at, incomplete) "
        "VALUES (CURRENT_TIMESTAMP, TRUE)"
    )


def downgrade() -> None:
    op.drop_table("platform_log_events")
