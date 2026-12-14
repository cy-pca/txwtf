"""Bridged conversations: ``conversation.bridged_at``.

When a participant marked a direct-message conversation as reaching a Direct
Connect hub (``POST /social/dm/conversations/{id}/bridged``), whose users
read it in plaintext. Such a conversation can't be end-to-end encrypted
(docs/ENCRYPTED_MESSAGING.md, "Bridged conversations"). Null for every
existing conversation: one with an active hub guest is bridged without it.

Guarded like the other column additions: fresh deployments get their schema
from SQLModel metadata (``txwtf init-db``), so the column may already exist.

Revision ID: dm3c4a
Revises: lc2b
Create Date: 2026-12-14
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "dm3c4a"
down_revision: Union[str, None] = "lc2b"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_TABLE = "conversation"


def _columns(inspector, table: str) -> set:
    try:
        return {c["name"] for c in inspector.get_columns(table)}
    except Exception:  # noqa: BLE001 -- table absent on a fresh database
        return set()


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if _TABLE not in set(inspector.get_table_names()):
        return
    if "bridged_at" not in _columns(inspector, _TABLE):
        op.add_column(
            _TABLE,
            sa.Column("bridged_at", sa.DateTime(timezone=True), nullable=True),
        )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "bridged_at" in _columns(inspector, _TABLE):
        with op.batch_alter_table(_TABLE) as batch:
            batch.drop_column("bridged_at")
