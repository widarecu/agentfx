"""Record the actual walk-forward validation checks (AFX-229).

Revision ID: 4b3a918cf126
Revises: ca82f25d117e
"""

import sqlalchemy as sa
from alembic import op

revision = "4b3a918cf126"
down_revision = "ca82f25d117e"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "strategy_genomes",
        sa.Column("validation_walk_forward", sa.JSON(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("strategy_genomes", "validation_walk_forward")
