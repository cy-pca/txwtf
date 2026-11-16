"""Add end-to-end-encrypted DM tables + conversation.is_encrypted flag.

Phase E2 of mandatory DM end-to-end encryption (see docs/roadmap/E2EE.md).

- ``conversation.is_encrypted`` — once true, new messages are stored as
  opaque ``encrypted_message`` rows and legacy plaintext history is hidden.
- ``encrypted_message`` — opaque AEAD ciphertext of a DM body (zero-knowledge
  server storage); parity fields for paid/disappearing messages.
- ``encrypted_message_key`` — one per recipient: the content key wrapped to the
  recipient's Double Ratchet session + opaque ratchet header, with a
  ``released`` gate for paid content.

Revision ID: e1f2a3
Revises: d0e1f2
Create Date: 2026-07-02
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "e1f2a3"
down_revision: Union[str, None] = "d0e1f2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    # conversation.is_encrypted (idempotent: skip if the column already exists).
    if "conversation" in tables:
        cols = {c["name"] for c in inspector.get_columns("conversation")}
        if "is_encrypted" not in cols:
            op.add_column(
                "conversation",
                sa.Column(
                    "is_encrypted",
                    sa.Boolean(),
                    nullable=False,
                    server_default=sa.false(),
                ),
            )
            op.create_index(
                op.f("ix_conversation_is_encrypted"),
                "conversation",
                ["is_encrypted"],
                unique=False,
            )

    if "encrypted_message" not in tables:
        op.create_table(
            "encrypted_message",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("conversation_id", sa.Integer(), nullable=False),
            sa.Column("sender_id", sa.Integer(), nullable=False),
            sa.Column("ciphertext", sa.Text(), nullable=False),
            sa.Column("algorithm", sa.String(length=32), nullable=False),
            sa.Column("envelope", sa.Text(), nullable=True),
            sa.Column("is_paid_content", sa.Boolean(), nullable=False),
            sa.Column("price_scrip", sa.DECIMAL(precision=28, scale=10), nullable=True),
            sa.Column("unlock_count", sa.Integer(), nullable=False),
            sa.Column(
                "revenue_scrip", sa.DECIMAL(precision=28, scale=10), nullable=False
            ),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("is_ephemeral", sa.Boolean(), nullable=False),
            sa.Column("reaction_count", sa.Integer(), nullable=False),
            sa.Column("deleted", sa.Boolean(), nullable=False),
            sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=True,
            ),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.ForeignKeyConstraint(["conversation_id"], ["conversation.id"]),
            sa.ForeignKeyConstraint(["sender_id"], ["user.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(
            op.f("ix_encrypted_message_conversation_id"),
            "encrypted_message",
            ["conversation_id"],
            unique=False,
        )
        op.create_index(
            op.f("ix_encrypted_message_sender_id"),
            "encrypted_message",
            ["sender_id"],
            unique=False,
        )
        op.create_index(
            op.f("ix_encrypted_message_is_paid_content"),
            "encrypted_message",
            ["is_paid_content"],
            unique=False,
        )
        op.create_index(
            op.f("ix_encrypted_message_expires_at"),
            "encrypted_message",
            ["expires_at"],
            unique=False,
        )
        op.create_index(
            op.f("ix_encrypted_message_is_ephemeral"),
            "encrypted_message",
            ["is_ephemeral"],
            unique=False,
        )
        op.create_index(
            op.f("ix_encrypted_message_created_at"),
            "encrypted_message",
            ["created_at"],
            unique=False,
        )

    if "encrypted_message_key" not in tables:
        op.create_table(
            "encrypted_message_key",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("encrypted_message_id", sa.Integer(), nullable=False),
            sa.Column("recipient_id", sa.Integer(), nullable=False),
            sa.Column("wrapped_key", sa.Text(), nullable=False),
            sa.Column("header", sa.Text(), nullable=True),
            sa.Column("released", sa.Boolean(), nullable=False),
            sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("read_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=True,
            ),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.ForeignKeyConstraint(["encrypted_message_id"], ["encrypted_message.id"]),
            sa.ForeignKeyConstraint(["recipient_id"], ["user.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "encrypted_message_id",
                "recipient_id",
                name="uq_encrypted_message_key_msg_recipient",
            ),
        )
        op.create_index(
            op.f("ix_encrypted_message_key_encrypted_message_id"),
            "encrypted_message_key",
            ["encrypted_message_id"],
            unique=False,
        )
        op.create_index(
            op.f("ix_encrypted_message_key_recipient_id"),
            "encrypted_message_key",
            ["recipient_id"],
            unique=False,
        )
        op.create_index(
            op.f("ix_encrypted_message_key_released"),
            "encrypted_message_key",
            ["released"],
            unique=False,
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "encrypted_message_key" in tables:
        op.drop_index(
            op.f("ix_encrypted_message_key_released"),
            table_name="encrypted_message_key",
        )
        op.drop_index(
            op.f("ix_encrypted_message_key_recipient_id"),
            table_name="encrypted_message_key",
        )
        op.drop_index(
            op.f("ix_encrypted_message_key_encrypted_message_id"),
            table_name="encrypted_message_key",
        )
        op.drop_table("encrypted_message_key")

    if "encrypted_message" in tables:
        for idx in (
            "ix_encrypted_message_created_at",
            "ix_encrypted_message_is_ephemeral",
            "ix_encrypted_message_expires_at",
            "ix_encrypted_message_is_paid_content",
            "ix_encrypted_message_sender_id",
            "ix_encrypted_message_conversation_id",
        ):
            op.drop_index(op.f(idx), table_name="encrypted_message")
        op.drop_table("encrypted_message")

    if "conversation" in tables:
        cols = {c["name"] for c in inspector.get_columns("conversation")}
        if "is_encrypted" in cols:
            op.drop_index(
                op.f("ix_conversation_is_encrypted"), table_name="conversation"
            )
            op.drop_column("conversation", "is_encrypted")
