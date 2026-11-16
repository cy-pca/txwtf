"""Convert user.description from VARCHAR(10240) to TEXT.

Under MySQL with utf8mb4 the VARCHAR(10240) column reserves up to ~40KB
of inline row space, which combined with the other wide VARCHAR columns
on the ``user`` table pushes ``CREATE TABLE`` past InnoDB's 65535-byte
row size limit (error 1118). Switching to TEXT stores the value off-row
and resolves the limit; the change is a no-op for SQLite/PostgreSQL.

Revision ID: s8t9u0v2
Revises: r7s8t9u0v1
Create Date: 2026-05-18
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "s8t9u0v2"
down_revision: Union[str, None] = "r7s8t9u0v1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("user") as batch_op:
        batch_op.alter_column(
            "description",
            existing_type=sa.String(length=10240),
            type_=sa.Text(),
            existing_nullable=True,
        )


def downgrade() -> None:
    with op.batch_alter_table("user") as batch_op:
        batch_op.alter_column(
            "description",
            existing_type=sa.Text(),
            type_=sa.String(length=10240),
            existing_nullable=True,
        )
