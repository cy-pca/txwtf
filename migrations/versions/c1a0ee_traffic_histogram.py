"""Add a histogram column to the traffic series tables.

``hist`` keeps the counts per fixed bucket for the series that have a
histogram (``latency_ms``), so p50/p95/p99 survive downsampling. Null for the
others and for points written before this revision.

Revision ID: c1a0ee
Revises: c1a0ed
Create Date: 2026-12-05
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c1a0ee"
down_revision: Union[str, None] = "c1a0ed"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLES = ("traffic_point_10s", "traffic_point_1m", "traffic_point_1h")


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    tables = set(inspector.get_table_names())
    for name in _TABLES:
        if name not in tables:
            continue
        columns = {c["name"] for c in inspector.get_columns(name)}
        if "hist" in columns:
            continue
        op.add_column(name, sa.Column("hist", sa.String(length=256), nullable=True))


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    tables = set(inspector.get_table_names())
    for name in reversed(_TABLES):
        if name not in tables:
            continue
        columns = {c["name"] for c in inspector.get_columns(name)}
        if "hist" in columns:
            with op.batch_alter_table(name) as batch:
                batch.drop_column("hist")
