"""Record evidence reads separately from fleet decisions (AFX-217).

Revision ID: ca82f25d117e
Revises: f0a5c79a4219
"""

import sqlalchemy as sa
from alembic import op

revision = "ca82f25d117e"
down_revision = "f0a5c79a4219"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "evidence_calls",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("agent", sa.String(32), nullable=False),
        sa.Column("question", sa.JSON(), nullable=False),
        sa.Column("run_id", sa.String(120)),
        sa.Column("item_count", sa.Integer(), nullable=False),
        sa.Column("evidence_ids", sa.JSON(), nullable=False),
        sa.Column("result", sa.String(16), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "result IN ('ok', 'not_found', 'refused')", name="ck_evidence_call_result"
        ),
    )


def downgrade() -> None:
    op.drop_table("evidence_calls")
