"""Add backchannel_logout_uri to oidcclient (OIDC Back-Channel Logout 1.0).

Logout was previously local to whichever relying party the user clicked in:
/oauth/logout ended the tx.wtf session and revoked that one client's tokens,
but every other RP the user was signed into stayed signed in. This column
records where to POST a logout token so the provider can tell them.

NULL means the client is not notified, which is the correct default -- an RP
that has not published a back-channel endpoint must not be sent one.

Revision ID: d2e3f4
Revises: c1d2e3
Create Date: 2026-08-16
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "d2e3f4"
down_revision: Union[str, None] = "c1d2e3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(table: str, column: str) -> bool:
    """True if ``table.column`` already exists.

    New deployments get their schema from SQLModel metadata rather than by
    replaying migrations, so this column may already be present. Adding it
    twice is a hard error on every backend.
    """
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if table not in inspector.get_table_names():
        return True  # nothing to alter
    return any(c["name"] == column for c in inspector.get_columns(table))


def upgrade() -> None:
    if _has_column("oidcclient", "backchannel_logout_uri"):
        return
    op.add_column(
        "oidcclient",
        sa.Column("backchannel_logout_uri", sa.String(length=512), nullable=True),
    )


def downgrade() -> None:
    if not _has_column("oidcclient", "backchannel_logout_uri"):
        return
    op.drop_column("oidcclient", "backchannel_logout_uri")
