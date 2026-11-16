"""Add logo_uri to oidcclient (RFC 7591 client metadata).

The authorize-flow pages (login / 2FA / consent) are where a relying party's
user lands to authenticate, and until now they identified the requester only
by name -- and on the login page not at all. This column records the RP's
logo so those pages can say, visibly, whose sign-in this is: users bounced
here from another site should not have to wonder why they are on tx.wtf.

https-only, enforced in core validation at every write path (CLI, admin API,
dynamic registration), because the value is rendered into an <img src> on the
page where the user types a password. NULL means no logo; the pages fall back
to name-only. The design doc (OIDC_PROVIDER_DESIGN.md) always described the
client record as holding "name/logo" -- the logo half is only now landing.

Revision ID: i2j3k4
Revises: h1i2j3
Create Date: 2026-09-10
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "i2j3k4"
down_revision: Union[str, None] = "h1i2j3"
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
    if _has_column("oidcclient", "logo_uri"):
        return
    op.add_column(
        "oidcclient",
        sa.Column("logo_uri", sa.String(length=512), nullable=True),
    )


def downgrade() -> None:
    if not _has_column("oidcclient", "logo_uri"):
        return
    with op.batch_alter_table("oidcclient") as batch_op:
        batch_op.drop_column("logo_uri")
