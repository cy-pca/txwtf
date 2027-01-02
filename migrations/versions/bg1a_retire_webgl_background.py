"""Retire the ``webgl`` background mode: a site set to it serves the default.

The WebGL backgrounds are gone (the SPA's default is its CSS gradient, the
``theme`` mode). This deletes, as ``txwtf.core.settings.delete`` does, leaving
a tombstone so each path's rev only goes up:

- ``background.mode`` when it is ``webgl``, so the site reads the default,
  ``theme``;
- ``background.webgl`` and everything under it (``background.webgl.type``),
  which nothing reads any more.

A running backend picks the change up at its next reconcile (the table's
revision sum moves). ``get_background_mode`` also reads any mode it doesn't
know as the default, so this is tidying, not what keeps a site working.

The downgrade changes nothing: the old code reads a missing mode as ``theme``
and a missing WebGL type as ``earth``, its defaults.

Revision ID: bg1a
Revises: dm3c4a
Create Date: 2026-12-19
"""

from datetime import datetime, timezone
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "bg1a"
down_revision: Union[str, None] = "dm3c4a"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_TABLE = "state_node"
_GONE = "gone"  # txwtf.core.settings_schema.GONE: a deleted setting's row

_NODE = sa.table(
    _TABLE,
    sa.column("path", sa.String),
    sa.column("value", sa.Text),
    sa.column("type", sa.String),
    sa.column("secret", sa.Boolean),
    sa.column("rev", sa.BigInteger),
    sa.column("modified_time", sa.DateTime(timezone=True)),
)


def upgrade() -> None:
    bind = op.get_bind()
    if _TABLE not in set(sa.inspect(bind).get_table_names()):
        return
    t = _NODE
    tombstone = dict(
        value=None,
        type=_GONE,
        secret=False,
        rev=t.c.rev + 1,
        modified_time=datetime.now(timezone.utc),
    )
    live = t.c.type != _GONE
    bind.execute(
        t.update()
        .where(t.c.path == "background.mode", t.c.value == "webgl", live)
        .values(**tombstone)
    )
    bind.execute(
        t.update()
        .where(
            sa.or_(
                t.c.path == "background.webgl",
                t.c.path.like("background.webgl.%"),
            ),
            live,
        )
        .values(**tombstone)
    )


def downgrade() -> None:
    pass
