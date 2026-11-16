"""Merge divergent heads s8t9u0v1w2 and s8t9u0v2.

Both s8t9u0v1w2 (add notification enum values) and s8t9u0v2 (user.description
to TEXT) descend from r7s8t9u0v1 in parallel, producing two heads. This is
an empty merge migration that re-converges the revision graph so
``alembic upgrade head`` works without ``--head <id>``.

Revision ID: t9u0v3
Revises: s8t9u0v1w2, s8t9u0v2
Create Date: 2026-05-19
"""

from typing import Sequence, Union


# revision identifiers, used by Alembic.
revision: str = "t9u0v3"
down_revision: Union[str, Sequence[str], None] = ("s8t9u0v1w2", "s8t9u0v2")
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
