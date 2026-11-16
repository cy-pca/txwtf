"""Add custom-emoji ownership columns.

Adds ``custom``, ``owner_user_id`` and ``owner_group_id`` to the ``emoji``
table so users can create custom (image-based) emojis, take ownership, and
transfer ownership to another user or a group (mirrors hashtag ownership).

Revision ID: v2w3x4
Revises: u1v2w3
Create Date: 2026-06-01
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "v2w3x4"
down_revision: Union[str, None] = "u1v2w3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    cols = {c["name"] for c in inspector.get_columns("emoji")}

    if "custom" not in cols:
        op.add_column(
            "emoji",
            sa.Column(
                "custom",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            ),
        )

    if "deleted" not in cols:
        op.add_column(
            "emoji",
            sa.Column(
                "deleted",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            ),
        )
        op.create_index(
            "ix_emoji_deleted",
            "emoji",
            ["deleted"],
            if_not_exists=True,
        )

    if "owner_user_id" not in cols:
        op.add_column(
            "emoji",
            sa.Column("owner_user_id", sa.Integer(), nullable=True),
        )
        op.create_foreign_key(
            "fk_emoji_owner_user_id",
            "emoji",
            "user",
            ["owner_user_id"],
            ["id"],
        )
        op.create_index(
            "ix_emoji_owner_user_id",
            "emoji",
            ["owner_user_id"],
            if_not_exists=True,
        )

    if "owner_group_id" not in cols:
        op.add_column(
            "emoji",
            sa.Column("owner_group_id", sa.Integer(), nullable=True),
        )
        op.create_foreign_key(
            "fk_emoji_owner_group_id",
            "emoji",
            "group",
            ["owner_group_id"],
            ["id"],
        )
        op.create_index(
            "ix_emoji_owner_group_id",
            "emoji",
            ["owner_group_id"],
            if_not_exists=True,
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    cols = {c["name"] for c in inspector.get_columns("emoji")}

    if "owner_group_id" in cols:
        try:
            op.drop_index("ix_emoji_owner_group_id", table_name="emoji")
        except Exception:
            pass
        try:
            op.drop_constraint("fk_emoji_owner_group_id", "emoji", type_="foreignkey")
        except Exception:
            pass
        op.drop_column("emoji", "owner_group_id")

    if "owner_user_id" in cols:
        try:
            op.drop_index("ix_emoji_owner_user_id", table_name="emoji")
        except Exception:
            pass
        try:
            op.drop_constraint("fk_emoji_owner_user_id", "emoji", type_="foreignkey")
        except Exception:
            pass
        op.drop_column("emoji", "owner_user_id")

    if "custom" in cols:
        op.drop_column("emoji", "custom")

    if "deleted" in cols:
        try:
            op.drop_index("ix_emoji_deleted", table_name="emoji")
        except Exception:
            pass
        op.drop_column("emoji", "deleted")
