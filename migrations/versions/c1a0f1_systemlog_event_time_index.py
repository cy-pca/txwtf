"""Index systemlog.event_time.

The system log is read newest first and, from now on, in time windows
(GET /log/?from=...&to=...). With no index each read sorted the whole table:
5.1 million rows on tx.wtf. On PostgreSQL the index is built CONCURRENTLY, so
log writes are not blocked while it builds.

Revision ID: c1a0f1
Revises: c1a0f0
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c1a0f1"
down_revision: Union[str, None] = "c1a0f0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

INDEX = "ix_systemlog_event_time"


def _has_index(bind) -> bool:
    return any(ix["name"] == INDEX for ix in sa.inspect(bind).get_indexes("systemlog"))


def upgrade() -> None:
    bind = op.get_bind()
    if _has_index(bind):
        return
    if bind.dialect.name == "postgresql":
        with op.get_context().autocommit_block():
            op.create_index(
                INDEX, "systemlog", ["event_time"], postgresql_concurrently=True
            )
    else:
        op.create_index(INDEX, "systemlog", ["event_time"])


def downgrade() -> None:
    bind = op.get_bind()
    if not _has_index(bind):
        return
    if bind.dialect.name == "postgresql":
        with op.get_context().autocommit_block():
            op.drop_index(INDEX, table_name="systemlog", postgresql_concurrently=True)
    else:
        op.drop_index(INDEX, table_name="systemlog")
