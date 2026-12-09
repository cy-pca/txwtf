"""Call signing keys: ``oidc_signing_key.purpose`` and ``not_before``.

C1e of docs/roadmap/CALLS_AND_GUESTS.md. Call tokens are signed with Ed25519
keys of their own, kept in the same table as the OIDC keys:

- ``purpose``: ``oidc`` (every existing row, and the default) or ``calls``.
- ``not_before``: when a key may start signing. NULL means from creation. A
  rotated calls key is published an hour before it signs, so a relay's key file
  has it first.

Guarded like the other column additions: fresh deployments get their schema
from SQLModel metadata (``txwtf init-db``), so the columns may already exist.

Revision ID: d21c1e
Revises: c1a0f1
Create Date: 2026-12-09
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d21c1e"
down_revision: Union[str, None] = "c1a0f1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_TABLE = "oidc_signing_key"
_INDEX = "ix_oidc_signing_key_purpose"


def _columns(inspector, table: str) -> set:
    try:
        return {c["name"] for c in inspector.get_columns(table)}
    except Exception:  # noqa: BLE001 -- table absent on a fresh database
        return set()


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if _TABLE not in set(inspector.get_table_names()):
        return
    columns = _columns(inspector, _TABLE)
    if "purpose" not in columns:
        op.add_column(
            _TABLE,
            sa.Column(
                "purpose", sa.String(16), nullable=False, server_default="oidc"
            ),
        )
    if "not_before" not in columns:
        op.add_column(
            _TABLE,
            sa.Column("not_before", sa.DateTime(timezone=True), nullable=True),
        )
    indexes = {i["name"] for i in sa.inspect(op.get_bind()).get_indexes(_TABLE)}
    if _INDEX not in indexes:
        op.create_index(_INDEX, _TABLE, ["purpose"])


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if _TABLE not in set(inspector.get_table_names()):
        return
    if _INDEX in {i["name"] for i in inspector.get_indexes(_TABLE)}:
        op.drop_index(_INDEX, table_name=_TABLE)
    columns = _columns(inspector, _TABLE)
    with op.batch_alter_table(_TABLE) as batch:
        for name in ("not_before", "purpose"):
            if name in columns:
                batch.drop_column(name)
