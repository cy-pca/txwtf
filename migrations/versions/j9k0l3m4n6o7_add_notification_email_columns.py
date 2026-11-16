"""Add notification email tracking columns

Revision ID: j9k0l3m4n6o7
Revises: i8j9k0l3m4n5
Create Date: 2026-02-16 05:35:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.engine.reflection import Inspector


# revision identifiers, used by Alembic.
revision: str = "j9k0l3m4n6o7"
down_revision: Union[str, None] = "i8j9k0l3m4n5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _get_user_columns(inspector: Inspector) -> set[str]:
    try:
        return {column["name"] for column in inspector.get_columns("user")}
    except sa.exc.NoSuchTableError:
        return set()


def upgrade() -> None:
    """Ensure notification email bookkeeping columns exist on user."""
    inspector = sa.inspect(op.get_bind())
    user_columns = _get_user_columns(inspector)

    if "last_notification_email_time" not in user_columns:
        op.add_column(
            "user",
            sa.Column("last_notification_email_time", sa.DateTime(timezone=True), nullable=True),
        )

    if "notification_email_enabled" not in user_columns:
        op.add_column(
            "user",
            sa.Column("notification_email_enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    user_columns = _get_user_columns(inspector)

    if "notification_email_enabled" in user_columns:
        op.drop_column("user", "notification_email_enabled")

    if "last_notification_email_time" in user_columns:
        op.drop_column("user", "last_notification_email_time")
