"""Add feed sync state to federated_peer.

``subscribed_at`` records when a peer last accepted our feed subscription,
``pull_watermark`` and ``last_pulled_at`` track the anti-entropy pull, and
``last_sync_error`` holds the last subscribe or pull failure for admins
(docs/FEDERATION.md#subscriptions-and-the-federated-timeline).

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

_TABLE = "federated_peer"


def _columns():
    return (
        sa.Column("subscribed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("pull_watermark", sa.String(length=64), nullable=True),
        sa.Column("last_pulled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_sync_error", sa.Text(), nullable=True),
    )


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if _TABLE not in set(inspector.get_table_names()):
        return
    have = {c["name"] for c in inspector.get_columns(_TABLE)}
    for column in _columns():
        if column.name not in have:
            op.add_column(_TABLE, column)


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if _TABLE not in set(inspector.get_table_names()):
        return
    have = {c["name"] for c in inspector.get_columns(_TABLE)}
    for column in reversed(_columns()):
        if column.name in have:
            op.drop_column(_TABLE, column.name)
