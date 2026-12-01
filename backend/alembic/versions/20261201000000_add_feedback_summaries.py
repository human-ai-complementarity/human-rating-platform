"""add feedback summaries

The AI summaries shown at the top of an experiment's feedback page, one row
per summary an admin asked for; the page shows the latest.

Revision ID: 20261201000000
Revises: 20261130000000
Create Date: 2026-12-01 00:00:00.000000
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "20261201000000"
down_revision: Union[str, Sequence[str], None] = "20261130000000"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "feedback_summaries",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "experiment_id",
            sa.Integer(),
            sa.ForeignKey("experiments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("overview", sa.Text(), nullable=False),
        sa.Column("themes", sa.Text(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column("response_count", sa.Integer(), nullable=False),
        sa.Column("fingerprint", sa.String(length=64), nullable=False),
        sa.Column("model", sa.String(length=128), nullable=False),
        sa.Column("requested_by", sa.String(length=255), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
    )
    op.create_index("ix_feedback_summaries_experiment_id", "feedback_summaries", ["experiment_id"])


def downgrade() -> None:
    op.drop_index("ix_feedback_summaries_experiment_id", table_name="feedback_summaries")
    op.drop_table("feedback_summaries")
