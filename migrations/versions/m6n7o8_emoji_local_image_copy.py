"""Custom emojis keep this instance's own copy of their image.

Adds to ``emoji``:

* ``source_url`` -- where the image came from (a Slack export's
  emoji.slack-edge.com URL, or the URL the owner gave);
* ``image_storage_key``, ``image_mime_type``, ``image_sha256`` -- the copy in
  the storage backend that GET /social/emojis/{id}/image now serves;
* ``image_fetch_attempted_at``, ``image_fetch_error`` -- the last copy attempt
  and why it failed.

Schema only. Existing emojis are copied by ``txwtf copy-emoji-images`` (or
one by one on their first image request); a migration makes no downloads.

It revises ``k4l5m6``, not master's newer ``l5m6n7``, so the same file can
ship to ``prod`` (whose head is ``k4l5m6``) ahead of the rest of master.
``n7o8p9`` joins the two branches on master; a database that already ran this
one on prod runs ``l5m6n7`` and the merge when master reaches it.

Revision ID: m6n7o8
Revises: k4l5m6
Create Date: 2026-11-21
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "m6n7o8"
down_revision: Union[str, None] = "k4l5m6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_COLUMNS = (
    ("source_url", lambda: sa.String(length=1024)),
    ("image_storage_key", lambda: sa.String(length=1024)),
    ("image_mime_type", lambda: sa.String(length=32)),
    ("image_sha256", lambda: sa.String(length=64)),
    ("image_fetch_attempted_at", lambda: sa.DateTime(timezone=True)),
    ("image_fetch_error", lambda: sa.String(length=256)),
)


def _columns(inspector, table: str) -> set:
    try:
        return {c["name"] for c in inspector.get_columns(table)}
    except Exception:  # noqa: BLE001 -- table absent on a fresh database
        return set()


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "emoji" not in set(inspector.get_table_names()):
        return

    # New deployments get their schema from SQLModel metadata rather than by
    # replaying migrations, so the columns may already exist.
    existing = _columns(inspector, "emoji")
    for name, column_type in _COLUMNS:
        if name not in existing:
            op.add_column("emoji", sa.Column(name, column_type(), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = _columns(inspector, "emoji")
    for name, _column_type in reversed(_COLUMNS):
        if name in existing:
            op.drop_column("emoji", name)
