"""Guest accounts: ``user.is_guest``, ``user.guest_key`` and ``user.guest_seen``.

C1a of docs/roadmap/CALLS_AND_GUESTS.md. A guest is a ``user`` row made for a
client that proves it holds an Ed25519 device key (or for a sublevels hub's
client), with no usable password:

- ``is_guest``: true for such a row; false (the default) for every account.
- ``guest_key``: the device key, base64url, or ``hub:<client id>``. Unique, so
  one key is always the same guest.
- ``guest_seen``: the guest's last sign-in, which the idle-removal job reads.

Guarded like the other column additions: fresh deployments get their schema
from SQLModel metadata (``txwtf init-db``), so the columns may already exist.

Revision ID: d21c1a
Revises: d21c1e
Create Date: 2026-12-09
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d21c1a"
down_revision: Union[str, None] = "d21c1e"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_TABLE = "user"


def _columns(inspector, table: str) -> set:
    try:
        return {c["name"] for c in inspector.get_columns(table)}
    except Exception:  # noqa: BLE001 -- table absent on a fresh database
        return set()


def _indexes(inspector, table: str) -> set:
    try:
        return {i["name"] for i in inspector.get_indexes(table)}
    except Exception:  # noqa: BLE001
        return set()


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if _TABLE not in set(inspector.get_table_names()):
        return
    columns = _columns(inspector, _TABLE)
    if "is_guest" not in columns:
        op.add_column(
            _TABLE,
            sa.Column(
                "is_guest", sa.Boolean(), nullable=False, server_default=sa.false()
            ),
        )
    if "guest_key" not in columns:
        op.add_column(_TABLE, sa.Column("guest_key", sa.String(160), nullable=True))
    if "guest_seen" not in columns:
        op.add_column(
            _TABLE,
            sa.Column("guest_seen", sa.DateTime(timezone=True), nullable=True),
        )
    indexes = _indexes(sa.inspect(op.get_bind()), _TABLE)
    if "ix_user_is_guest" not in indexes:
        op.create_index("ix_user_is_guest", _TABLE, ["is_guest"])
    if "ix_user_guest_key" not in indexes:
        op.create_index("ix_user_guest_key", _TABLE, ["guest_key"], unique=True)


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    indexes = _indexes(inspector, _TABLE)
    for name in ("ix_user_guest_key", "ix_user_is_guest"):
        if name in indexes:
            op.drop_index(name, table_name=_TABLE)
    columns = _columns(inspector, _TABLE)
    with op.batch_alter_table(_TABLE) as batch:
        for name in ("guest_seen", "guest_key", "is_guest"):
            if name in columns:
                batch.drop_column(name)
