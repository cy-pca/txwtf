"""Index userfile.storage_key and userfile.preview_storage_key.

The /uploads mount now looks up the file record behind each request path, to
refuse private files without a signed URL, so both key columns need an index.

Guarded like the other additions: fresh deployments get their schema from
SQLModel metadata (``txwtf init-db``), so the indexes may already exist.

This was ``n7o8p9`` until the emoji port (see c1a0e7).

Revision ID: c1a0e8
Revises: c1a0e7
Create Date: 2026-11-16
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c1a0e8"
down_revision: Union[str, None] = "c1a0e7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_TABLE = "userfile"
_INDEXES = (
    ("ix_userfile_storage_key", "storage_key"),
    ("ix_userfile_preview_storage_key", "preview_storage_key"),
)


def _indexes(inspector, table: str) -> set:
    try:
        return {i["name"] for i in inspector.get_indexes(table)}
    except Exception:  # noqa: BLE001 -- table absent on a fresh database
        return set()


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if _TABLE not in set(inspector.get_table_names()):
        return
    existing = _indexes(inspector, _TABLE)
    for name, column in _INDEXES:
        if name not in existing:
            op.create_index(name, _TABLE, [column])


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    existing = _indexes(inspector, _TABLE)
    for name, _column in _INDEXES:
        if name in existing:
            op.drop_index(name, table_name=_TABLE)
