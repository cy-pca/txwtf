"""Add bounded per-client theming to oidcclient (background + colors).

Extends the RFC 7591 ``logo_uri`` branding (migration i2j3k4) with a small,
safe set of theming fields so each relying party gets its own branded
authorize-flow sign-in page:

  * background_uri        -- https image rendered as the CSS page background
  * background_video_uri  -- https looping <video> background
  * bg_color / accent_color -- a strict hex/rgb(a) colour token

Deliberately NOT a free-form CSS column: the authorize page is where users
type their password, so arbitrary client CSS would be a phishing / UI-redress
vector. Colours are validated against a strict pattern in core so they cannot
break out of the CSS context; URLs are https-only.

Revision ID: j3k4l5
Revises: i2j3k4
Create Date: 2026-09-11
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "j3k4l5"
down_revision: Union[str, None] = "i2j3k4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_COLUMNS = (
    ("background_uri", sa.String(length=512)),
    ("background_video_uri", sa.String(length=512)),
    ("bg_color", sa.String(length=32)),
    ("accent_color", sa.String(length=32)),
)


def _has_column(table: str, column: str) -> bool:
    """True if ``table.column`` already exists.

    New deployments get their schema from SQLModel metadata rather than by
    replaying migrations, so a column may already be present. Adding it twice
    is a hard error on every backend.
    """
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if table not in inspector.get_table_names():
        return True  # nothing to alter
    return any(c["name"] == column for c in inspector.get_columns(table))


def upgrade() -> None:
    for name, coltype in _COLUMNS:
        if not _has_column("oidcclient", name):
            op.add_column("oidcclient", sa.Column(name, coltype, nullable=True))


def downgrade() -> None:
    # batch_alter_table so the column drop is SQLite-safe.
    with op.batch_alter_table("oidcclient") as batch_op:
        for name, _ in reversed(_COLUMNS):
            if _has_column("oidcclient", name):
                batch_op.drop_column(name)
