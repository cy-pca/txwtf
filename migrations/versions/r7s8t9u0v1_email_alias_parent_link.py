"""Add parent_address_id to emailaddress so aliases can be linked to a
parent mailbox. The link is required for transfer-cascade (when a
mailbox is sold or transferred, all its aliases follow) and for
permission gating on user-facing alias create / delete.

Revision ID: r7s8t9u0v1
Revises: q6r7s8t9u0
Create Date: 2026-05-11
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "r7s8t9u0v1"
down_revision: Union[str, None] = "q6r7s8t9u0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    cols = {c["name"] for c in inspector.get_columns("emailaddress")}

    if "parent_address_id" not in cols:
        op.add_column(
            "emailaddress",
            sa.Column("parent_address_id", sa.Integer(), nullable=True),
        )
        # Self-referential FK with ON DELETE SET NULL so deleting a
        # mailbox does not cascade-delete its aliases (an admin may
        # want to keep them and re-target).
        op.create_foreign_key(
            "fk_emailaddress_parent_address_id",
            "emailaddress",
            "emailaddress",
            ["parent_address_id"],
            ["id"],
            ondelete="SET NULL",
        )
        op.create_index(
            "ix_emailaddress_parent_address_id",
            "emailaddress",
            ["parent_address_id"],
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    cols = {c["name"] for c in inspector.get_columns("emailaddress")}

    if "parent_address_id" in cols:
        try:
            op.drop_index(
                "ix_emailaddress_parent_address_id", table_name="emailaddress"
            )
        except Exception:  # pragma: no cover - sqlite shape differences
            pass
        try:
            op.drop_constraint(
                "fk_emailaddress_parent_address_id",
                "emailaddress",
                type_="foreignkey",
            )
        except Exception:
            pass
        op.drop_column("emailaddress", "parent_address_id")
