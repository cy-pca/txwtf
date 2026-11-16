"""Promote UserFile.file_size from INTEGER to BIGINT

Revision ID: q6r7s8t9u0
Revises: p5q6r7s8t9
Create Date: 2026-05-04 00:00:00.000000

The 32-bit ``INTEGER`` ceiling (2,147,483,647 \u2248 2 GB) is no longer
sufficient now that ``UserFile`` is the persistence layer for mailbox
exports, archive bundles, and the cloud-drive style attachment-quota
feature. Individual file rows can routinely exceed that threshold.

This migration alters ``userfile.file_size`` to ``BIGINT``. On
PostgreSQL this is a metadata-only change for non-negative values;
SQLite is type-affinity based and accepts the same column type
declaration without table rewrite.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "q6r7s8t9u0"
down_revision: Union[str, None] = "p5q6r7s8t9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        # SQLite uses dynamic typing; ALTER COLUMN TYPE is a no-op
        # logically but newer alembic batch_alter_table works:
        with op.batch_alter_table("userfile") as batch_op:
            batch_op.alter_column(
                "file_size",
                existing_type=sa.Integer(),
                type_=sa.BigInteger(),
                existing_nullable=False,
            )
    else:
        op.alter_column(
            "userfile",
            "file_size",
            existing_type=sa.Integer(),
            type_=sa.BigInteger(),
            existing_nullable=False,
        )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        with op.batch_alter_table("userfile") as batch_op:
            batch_op.alter_column(
                "file_size",
                existing_type=sa.BigInteger(),
                type_=sa.Integer(),
                existing_nullable=False,
            )
    else:
        # NOTE: any rows currently storing a value > 2^31-1 will be
        # rejected by Postgres on downgrade; that's intentional \u2014 the
        # operator must clean those up first.
        op.alter_column(
            "userfile",
            "file_size",
            existing_type=sa.BigInteger(),
            type_=sa.Integer(),
            existing_nullable=False,
        )
