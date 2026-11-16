"""Merge the memory / blob-store / login-2FA migration heads.

Three feature branches (per-account bot memory `g8h9i0`, durable blob-store
metadata `b9c0d1`, login email 2FA `e3f4g5`) each added a migration off the
same parent, leaving multiple alembic heads. This no-op merge unifies them so
`alembic upgrade head` resolves to a single head again.

Revision ID: h1i2j3
Revises: b9c0d1, e3f4g5
Create Date: 2026-09-08
"""

from typing import Sequence, Union

from alembic import op  # noqa: F401
import sqlalchemy as sa  # noqa: F401


# revision identifiers, used by Alembic.
revision: str = "h1i2j3"
down_revision: Union[str, Sequence[str], None] = ("b9c0d1", "e3f4g5")
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
