"""Make sure ``emoji`` has m6n7o8's image-copy columns.

Before the emoji port, this repository's ``m6n7o8`` and ``n7o8p9`` were the
migrations now named c1a0e7 and c1a0e8. A database upgraded by that code is
stamped ``n7o8p9``, which now means the merge after the emoji ``m6n7o8``, so
alembic counts the emoji columns as added when they never were. This adds any
that are missing, the same guarded way m6n7o8 does; everywhere else it does
nothing.

Revision ID: c1a0e9
Revises: c1a0e8
Create Date: 2026-11-26
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c1a0e9"
down_revision: Union[str, None] = "c1a0e8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# As in m6n7o8_emoji_local_image_copy.
_COLUMNS = (
    ("source_url", lambda: sa.String(length=1024)),
    ("image_storage_key", lambda: sa.String(length=1024)),
    ("image_mime_type", lambda: sa.String(length=32)),
    ("image_sha256", lambda: sa.String(length=64)),
    ("image_fetch_attempted_at", lambda: sa.DateTime(timezone=True)),
    ("image_fetch_error", lambda: sa.String(length=256)),
)


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "emoji" not in set(inspector.get_table_names()):
        return
    existing = {c["name"] for c in inspector.get_columns("emoji")}
    for name, column_type in _COLUMNS:
        if name not in existing:
            op.add_column("emoji", sa.Column(name, column_type(), nullable=True))


def downgrade() -> None:
    # The columns belong to m6n7o8; its downgrade drops them.
    pass
