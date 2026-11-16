"""Add invite tracking column to user table

Revision ID: k0l3m4n7p8q9
Revises: j9k0l3m4n6o7
Create Date: 2026-02-16 06:45:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.engine.reflection import Inspector


# revision identifiers, used by Alembic.
revision: str = "k0l3m4n7p8q9"
down_revision: Union[str, None] = "j9k0l3m4n6o7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _get_user_columns(inspector: Inspector) -> set[str]:
    try:
        return {column["name"] for column in inspector.get_columns("user")}
    except sa.exc.NoSuchTableError:
        return set()


def _index_exists(inspector: Inspector, table: str, name: str) -> bool:
    try:
        return any(index["name"] == name for index in inspector.get_indexes(table))
    except sa.exc.NoSuchTableError:
        return False


def _fk_exists(inspector: Inspector, table: str, name: str) -> bool:
    try:
        return any(fk["name"] == name for fk in inspector.get_foreign_keys(table))
    except sa.exc.NoSuchTableError:
        return False


def upgrade() -> None:
    """Ensure invited_by_code_id exists and links to invitecode."""
    inspector = sa.inspect(op.get_bind())
    user_columns = _get_user_columns(inspector)

    if "invited_by_code_id" not in user_columns:
        op.add_column("user", sa.Column("invited_by_code_id", sa.Integer(), nullable=True))

    op.create_index(
        "ix_user_invited_by_code_id",
        "user",
        ["invited_by_code_id"],
        unique=False,
        if_not_exists=True,
    )

    if not _fk_exists(inspector, "user", "fk_user_invited_by_code_id"):
        op.create_foreign_key(
            "fk_user_invited_by_code_id",
            "user",
            "invitecode",
            ["invited_by_code_id"],
            ["id"],
        )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    user_columns = _get_user_columns(inspector)

    if _fk_exists(inspector, "user", "fk_user_invited_by_code_id"):
        op.drop_constraint("fk_user_invited_by_code_id", "user", type_="foreignkey")

    if _index_exists(inspector, "user", "ix_user_invited_by_code_id"):
        op.drop_index("ix_user_invited_by_code_id", table_name="user")

    if "invited_by_code_id" in user_columns:
        op.drop_column("user", "invited_by_code_id")
