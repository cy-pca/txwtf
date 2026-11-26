"""Merge the emoji image copy branch (m6n7o8) with l5m6n7.

m6n7o8 (custom emojis keep their own image copy) revises k4l5m6 rather than
l5m6n7, so it can ship to prod, whose head is k4l5m6, without the rest of
master. That leaves master with two heads; this empty merge migration joins
them again so ``alembic upgrade head`` needs no ``--head <id>``.

Revision ID: n7o8p9
Revises: l5m6n7, m6n7o8
Create Date: 2026-11-21
"""

from typing import Sequence, Union

# revision identifiers, used by Alembic.
revision: str = "n7o8p9"
down_revision: Union[str, Sequence[str], None] = ("l5m6n7", "m6n7o8")
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
