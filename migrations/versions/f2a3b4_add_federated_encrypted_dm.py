"""Add federated_encrypted_message table for cross-domain E2EE DMs.

Phase E4 of mandatory DM end-to-end encryption (see docs/roadmap/E2EE.md).

``federated_encrypted_message`` stores cross-domain encrypted direct messages.
The sending domain records an outbound (``direction="out"``) row and relays a
signed ``EncryptedDM`` envelope to the recipient's home domain, which stores an
inbound (``direction="in"``) row and raises a local notification. Every payload
field (``ciphertext``, ``wrapped_key``, ``header``) is opaque client-encrypted
material, so no domain in the path can read the message.

Revision ID: f2a3b4
Revises: e1f2a3
Create Date: 2026-07-02
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "f2a3b4"
down_revision: Union[str, None] = "e1f2a3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "federated_encrypted_message" not in tables:
        op.create_table(
            "federated_encrypted_message",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("object_id", sa.String(length=512), nullable=False),
            sa.Column("direction", sa.String(length=3), nullable=False),
            sa.Column("sender", sa.String(length=512), nullable=False),
            sa.Column("recipient", sa.String(length=512), nullable=False),
            sa.Column("sender_domain", sa.String(length=253), nullable=False),
            sa.Column("recipient_domain", sa.String(length=253), nullable=False),
            sa.Column("local_user_id", sa.Integer(), nullable=True),
            sa.Column("ciphertext", sa.Text(), nullable=False),
            sa.Column("wrapped_key", sa.Text(), nullable=False),
            sa.Column("header", sa.Text(), nullable=True),
            sa.Column("algorithm", sa.String(length=32), nullable=False),
            sa.Column("conversation_ref", sa.String(length=256), nullable=True),
            sa.Column("read_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=True,
            ),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.ForeignKeyConstraint(["local_user_id"], ["user.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "object_id", name="uq_federated_encrypted_message_object_id"
            ),
        )
        op.create_index(
            op.f("ix_federated_encrypted_message_object_id"),
            "federated_encrypted_message",
            ["object_id"],
            unique=False,
        )
        op.create_index(
            op.f("ix_federated_encrypted_message_direction"),
            "federated_encrypted_message",
            ["direction"],
            unique=False,
        )
        op.create_index(
            op.f("ix_federated_encrypted_message_sender"),
            "federated_encrypted_message",
            ["sender"],
            unique=False,
        )
        op.create_index(
            op.f("ix_federated_encrypted_message_recipient"),
            "federated_encrypted_message",
            ["recipient"],
            unique=False,
        )
        op.create_index(
            op.f("ix_federated_encrypted_message_sender_domain"),
            "federated_encrypted_message",
            ["sender_domain"],
            unique=False,
        )
        op.create_index(
            op.f("ix_federated_encrypted_message_recipient_domain"),
            "federated_encrypted_message",
            ["recipient_domain"],
            unique=False,
        )
        op.create_index(
            op.f("ix_federated_encrypted_message_local_user_id"),
            "federated_encrypted_message",
            ["local_user_id"],
            unique=False,
        )
        op.create_index(
            op.f("ix_federated_encrypted_message_conversation_ref"),
            "federated_encrypted_message",
            ["conversation_ref"],
            unique=False,
        )
        op.create_index(
            op.f("ix_federated_encrypted_message_created_at"),
            "federated_encrypted_message",
            ["created_at"],
            unique=False,
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "federated_encrypted_message" in tables:
        for idx in (
            "ix_federated_encrypted_message_created_at",
            "ix_federated_encrypted_message_conversation_ref",
            "ix_federated_encrypted_message_local_user_id",
            "ix_federated_encrypted_message_recipient_domain",
            "ix_federated_encrypted_message_sender_domain",
            "ix_federated_encrypted_message_recipient",
            "ix_federated_encrypted_message_sender",
            "ix_federated_encrypted_message_direction",
            "ix_federated_encrypted_message_object_id",
        ):
            try:
                op.drop_index(idx, table_name="federated_encrypted_message")
            except Exception:  # noqa: BLE001 - best-effort on partial state
                pass
        op.drop_table("federated_encrypted_message")
