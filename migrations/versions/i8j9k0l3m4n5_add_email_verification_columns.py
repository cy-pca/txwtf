"""Add email verification columns to user table

Revision ID: i8j9k0l3m4n5
Revises: h7i8j9k0l2
Create Date: 2026-02-16 05:28:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.engine.reflection import Inspector


# revision identifiers, used by Alembic.
revision: str = "i8j9k0l3m4n5"
down_revision: Union[str, None] = "h7i8j9k0l2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _get_user_columns(inspector: Inspector) -> set[str]:
    try:
        return {column["name"] for column in inspector.get_columns("user")}
    except sa.exc.NoSuchTableError:
        return set()


def upgrade() -> None:
    """Add missing email verification columns if they are absent."""
    inspector = sa.inspect(op.get_bind())
    user_columns = _get_user_columns(inspector)

    if "email_verification_code" not in user_columns:
        op.add_column(
            "user",
            sa.Column("email_verification_code", sa.String(length=32), nullable=True),
        )

    if "email_verification_code_expires" not in user_columns:
        op.add_column(
            "user",
            sa.Column("email_verification_code_expires", sa.DateTime(timezone=True), nullable=True),
        )


def downgrade() -> None:
    """Remove email verification columns if they exist."""
    inspector = sa.inspect(op.get_bind())
    user_columns = _get_user_columns(inspector)

    if "email_verification_code_expires" in user_columns:
        op.drop_column("user", "email_verification_code_expires")

    if "email_verification_code" in user_columns:
        op.drop_column("user", "email_verification_code")
