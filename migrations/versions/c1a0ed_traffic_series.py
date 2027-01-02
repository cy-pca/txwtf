"""Add the traffic series tables (TA2 of docs/roadmap/TRAFFIC_ANALYTICS.md).

``traffic_point_10s``, ``traffic_point_1m`` and ``traffic_point_1h``: one row
per series, label set and time bucket, with count, sum, min and max. Each
node appends 10-second rows; a leader-only job rolls them up into minutes and
the minutes into hours. Retention keeps each tier for its own window
(``traffic_10s``, ``traffic_1m``, ``traffic_1h``).

Revision ID: c1a0ed
Revises: c1a0ec
Create Date: 2026-12-04
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c1a0ed"
down_revision: Union[str, None] = "c1a0ec"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLES = ("traffic_point_10s", "traffic_point_1m", "traffic_point_1h")


def upgrade() -> None:
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    for name in _TABLES:
        if name in tables:
            continue
        op.create_table(
            name,
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("series", sa.String(length=64), nullable=False),
            sa.Column("labels", sa.String(length=256), nullable=False),
            sa.Column("bucket_start", sa.DateTime(timezone=True), nullable=False),
            sa.Column("count", sa.BigInteger(), nullable=False),
            sa.Column("sum", sa.Float(), nullable=False),
            sa.Column("min", sa.Float(), nullable=True),
            sa.Column("max", sa.Float(), nullable=True),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(op.f(f"ix_{name}_series"), name, ["series"], unique=False)
        op.create_index(
            op.f(f"ix_{name}_bucket_start"), name, ["bucket_start"], unique=False
        )


def downgrade() -> None:
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    for name in reversed(_TABLES):
        if name not in tables:
            continue
        op.drop_index(op.f(f"ix_{name}_bucket_start"), table_name=name)
        op.drop_index(op.f(f"ix_{name}_series"), table_name=name)
        op.drop_table(name)
