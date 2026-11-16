"""Add OwnershipLedger table and Emoji.pinned_post_id column.

Revision ID: a1b2c3
Revises: w3x4y5
Create Date: 2026-06-07
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "a1b2c3"
down_revision: Union[str, None] = "w3x4y5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Create ownershipledger table
    op.create_table(
        "ownershipledger",
        sa.Column("id", sa.Integer(), nullable=False, autoincrement=True),
        sa.Column("entity_type", sa.String(16), nullable=False),
        sa.Column("entity_id", sa.Integer(), nullable=False),
        sa.Column("action", sa.String(32), nullable=False),
        sa.Column("from_user_id", sa.Integer(), nullable=True),
        sa.Column("from_group_id", sa.Integer(), nullable=True),
        sa.Column("to_user_id", sa.Integer(), nullable=True),
        sa.Column("to_group_id", sa.Integer(), nullable=True),
        sa.Column("performed_by_user_id", sa.Integer(), nullable=False),
        sa.Column("note", sa.String(256), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=True,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["from_user_id"], ["user.id"]),
        sa.ForeignKeyConstraint(["from_group_id"], ["group.id"]),
        sa.ForeignKeyConstraint(["to_user_id"], ["user.id"]),
        sa.ForeignKeyConstraint(["to_group_id"], ["group.id"]),
        sa.ForeignKeyConstraint(["performed_by_user_id"], ["user.id"]),
    )
    op.create_index(
        "ix_ownershipledger_entity_type", "ownershipledger", ["entity_type"]
    )
    op.create_index("ix_ownershipledger_entity_id", "ownershipledger", ["entity_id"])

    # Add pinned_post_id to emoji table
    op.add_column(
        "emoji",
        sa.Column("pinned_post_id", sa.Integer(), nullable=True),
    )
    op.create_foreign_key(
        "fk_emoji_pinned_post_id",
        "emoji",
        "post",
        ["pinned_post_id"],
        ["id"],
    )


def downgrade() -> None:
    op.drop_constraint("fk_emoji_pinned_post_id", "emoji", type_="foreignkey")
    op.drop_column("emoji", "pinned_post_id")
    op.drop_index("ix_ownershipledger_entity_id", table_name="ownershipledger")
    op.drop_index("ix_ownershipledger_entity_type", table_name="ownershipledger")
    op.drop_table("ownershipledger")
