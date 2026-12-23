"""fold experiment block_copy_paste into forbid_outside_tools

`forbid_outside_tools` now also blocks copy and paste on the rating screen, so
an experiment that had only `block_copy_paste` on gets `forbid_outside_tools`
on and keeps its copy block.

The `block_copy_paste` column stays, unread: the release before this one still
selects it, and this runs while that release is serving. A later migration
drops it.

Downgrading turns `block_copy_paste` on wherever `forbid_outside_tools` is on,
so the older release keeps blocking copy and paste for those experiments. It
cannot tell which experiments had only one of the two on before the upgrade.

Revision ID: 20261130000000
Revises: 20261120000000
Create Date: 2026-11-30 00:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "20261130000000"
down_revision: Union[str, Sequence[str], None] = "20261120000000"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def fold_block_copy_paste(conn: sa.Connection) -> int:
    """Turn `forbid_outside_tools` on where only `block_copy_paste` was; the
    number of experiments changed."""
    return conn.execute(
        sa.text(
            "UPDATE experiments SET forbid_outside_tools = true "
            "WHERE block_copy_paste AND NOT forbid_outside_tools"
        )
    ).rowcount


def restore_block_copy_paste(conn: sa.Connection) -> int:
    return conn.execute(
        sa.text(
            "UPDATE experiments SET block_copy_paste = true "
            "WHERE forbid_outside_tools AND NOT block_copy_paste"
        )
    ).rowcount


def upgrade() -> None:
    fold_block_copy_paste(op.get_bind())


def downgrade() -> None:
    restore_block_copy_paste(op.get_bind())
