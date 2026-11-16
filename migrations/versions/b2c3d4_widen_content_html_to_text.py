"""Widen content_html columns from VARCHAR(8192) to TEXT.

Server-rendered HTML with emoji spans and hashtag links can inflate
3-4x beyond the raw content length, exceeding the 8192-char limit.

Revision ID: b2c3d4
Revises: a1b2c3
Create Date: 2026-06-07
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "b2c3d4"
down_revision: Union[str, None] = "a1b2c3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column(
        "post",
        "content_html",
        existing_type=sa.String(8192),
        type_=sa.Text(),
        existing_nullable=True,
    )
    op.alter_column(
        "directmessage",
        "content_html",
        existing_type=sa.String(8192),
        type_=sa.Text(),
        existing_nullable=True,
    )


def downgrade() -> None:
    op.alter_column(
        "directmessage",
        "content_html",
        existing_type=sa.Text(),
        type_=sa.String(8192),
        existing_nullable=True,
    )
    op.alter_column(
        "post",
        "content_html",
        existing_type=sa.Text(),
        type_=sa.String(8192),
        existing_nullable=True,
    )
