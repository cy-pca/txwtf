"""Each user's call and DM rules: the ``call_policy`` table.

C1b of docs/roadmap/CALLS_AND_GUESTS.md (section 4): one row per user who set
anything, with ``ring_from`` (the spec's ``from``), ``anonymous``,
``countries_mode``, ``countries``, ``in_call`` and ``dms_guests``
(``dms.guests``). No row means every default.

Guarded like the other table additions: fresh deployments get their schema
from SQLModel metadata (``txwtf init-db``), so the table may already exist.

Revision ID: d21c1b
Revises: d21c1a
Create Date: 2026-12-09
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d21c1b"
down_revision: Union[str, None] = "d21c1a"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_TABLE = "call_policy"


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if _TABLE in set(inspector.get_table_names()):
        return
    op.create_table(
        _TABLE,
        sa.Column(
            "user_id", sa.Integer(), sa.ForeignKey("user.id"), primary_key=True
        ),
        sa.Column("ring_from", sa.String(16), nullable=False),
        sa.Column("anonymous", sa.String(8), nullable=False),
        sa.Column("countries_mode", sa.String(8), nullable=False),
        sa.Column("countries", sa.Text(), nullable=False),
        sa.Column("in_call", sa.String(8), nullable=False),
        sa.Column("dms_guests", sa.String(8), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if _TABLE in set(inspector.get_table_names()):
        op.drop_table(_TABLE)
