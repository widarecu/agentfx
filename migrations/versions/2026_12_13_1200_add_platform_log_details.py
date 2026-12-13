"""Store sanitized backend log details for evidence (AFX-255)."""

import sqlalchemy as sa
from alembic import op

revision = "c851027cb467"
down_revision = "d0a75fe9c124"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("platform_log_events", sa.Column("level", sa.Integer()))
    op.add_column("platform_log_events", sa.Column("component", sa.String(160)))
    op.add_column("platform_log_events", sa.Column("message", sa.String(2048)))


def downgrade() -> None:
    op.execute("DELETE FROM platform_log_events WHERE level < 30")
    op.drop_column("platform_log_events", "message")
    op.drop_column("platform_log_events", "component")
    op.drop_column("platform_log_events", "level")
