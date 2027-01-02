"""Add E2EE account keys, signed device lists and device-to-device messages.

Phase S2 of docs/roadmap/MULTI_DEVICE_E2EE.md (section 3.1):

* ``user_account_key`` (new, one row per user): the account key (AK), the
  account box key (ABK), the signed device list as sent with its signature
  and version, and the signed AK rotations.
* ``e2ee_device_message`` (new, short-lived): opaque blobs for one of an
  account's own devices, used to link a device; deleted once fetched or
  after a day.

No existing rows change: an account has no AK until a client uploads one.

Revision ID: c1a0eb
Revises: c1a0ea
Create Date: 2026-11-29
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c1a0eb"
down_revision: Union[str, None] = "c1a0ea"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())

    if "user_account_key" not in tables:
        op.create_table(
            "user_account_key",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("account_key_ed25519", sa.String(length=128), nullable=False),
            sa.Column("account_box_x25519", sa.String(length=128), nullable=False),
            sa.Column("device_list", sa.Text(), nullable=False),
            sa.Column("device_list_signature", sa.String(length=256), nullable=False),
            sa.Column("device_list_version", sa.Integer(), nullable=False),
            sa.Column("rotations", sa.Text(), nullable=False),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.ForeignKeyConstraint(["user_id"], ["user.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("user_id", name="uq_user_account_key_user"),
        )
        op.create_index(
            op.f("ix_user_account_key_user_id"),
            "user_account_key",
            ["user_id"],
            unique=False,
        )

    if "e2ee_device_message" not in tables:
        op.create_table(
            "e2ee_device_message",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("device_id", sa.Integer(), nullable=False),
            sa.Column("sender_device_id", sa.Integer(), nullable=True),
            sa.Column("body", sa.Text(), nullable=False),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=True,
            ),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.ForeignKeyConstraint(["user_id"], ["user.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(
            op.f("ix_e2ee_device_message_user_id"),
            "e2ee_device_message",
            ["user_id"],
            unique=False,
        )
        op.create_index(
            op.f("ix_e2ee_device_message_created_at"),
            "e2ee_device_message",
            ["created_at"],
            unique=False,
        )


def downgrade() -> None:
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())

    if "e2ee_device_message" in tables:
        op.drop_index(
            op.f("ix_e2ee_device_message_created_at"),
            table_name="e2ee_device_message",
        )
        op.drop_index(
            op.f("ix_e2ee_device_message_user_id"), table_name="e2ee_device_message"
        )
        op.drop_table("e2ee_device_message")

    if "user_account_key" in tables:
        op.drop_index(
            op.f("ix_user_account_key_user_id"), table_name="user_account_key"
        )
        op.drop_table("user_account_key")
