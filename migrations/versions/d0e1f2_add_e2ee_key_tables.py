"""Add end-to-end-encryption key tables (zero-knowledge key directory + backup).

Mandatory E2EE for direct messages (Signal-style X3DH + Double Ratchet). The
server is zero-knowledge: it stores only *public* key material and an opaque,
passphrase-wrapped private-key backup blob it can never decrypt.

Tables:
* ``user_identity_key`` — per-user public identity keys (Ed25519 sign +
  X25519 DH) and a registration id.
* ``user_signed_prekey`` — the user's signed prekey (SPK) + identity signature.
* ``user_one_time_prekey`` — replenishable pool of single-use prekeys (OPK);
  a bundle fetch consumes exactly one.
* ``user_key_backup`` — passphrase-wrapped private key bundle (ciphertext +
  KDF params + nonce), decryptable only by the end user.

See docs/roadmap/E2EE.md.

Revision ID: d0e1f2
Revises: c9d0e1
Create Date: 2026-06-28
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "d0e1f2"
down_revision: Union[str, None] = "c9d0e1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "user_identity_key" not in tables:
        op.create_table(
            "user_identity_key",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("identity_key_ed25519", sa.String(length=128), nullable=False),
            sa.Column("identity_key_x25519", sa.String(length=128), nullable=False),
            sa.Column("registration_id", sa.Integer(), nullable=False),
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
            sa.UniqueConstraint("user_id", name="uq_user_identity_key_user"),
        )
        op.create_index(
            op.f("ix_user_identity_key_user_id"),
            "user_identity_key",
            ["user_id"],
            unique=False,
        )

    if "user_signed_prekey" not in tables:
        op.create_table(
            "user_signed_prekey",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("key_id", sa.Integer(), nullable=False),
            sa.Column("public_key", sa.String(length=128), nullable=False),
            sa.Column("signature", sa.String(length=256), nullable=False),
            sa.Column("active", sa.Boolean(), nullable=False),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.ForeignKeyConstraint(["user_id"], ["user.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "user_id", "key_id", name="uq_user_signed_prekey_user_key"
            ),
        )
        op.create_index(
            op.f("ix_user_signed_prekey_user_id"),
            "user_signed_prekey",
            ["user_id"],
            unique=False,
        )
        op.create_index(
            op.f("ix_user_signed_prekey_active"),
            "user_signed_prekey",
            ["active"],
            unique=False,
        )

    if "user_one_time_prekey" not in tables:
        op.create_table(
            "user_one_time_prekey",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("key_id", sa.Integer(), nullable=False),
            sa.Column("public_key", sa.String(length=128), nullable=False),
            sa.Column("consumed", sa.Boolean(), nullable=False),
            sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.ForeignKeyConstraint(["user_id"], ["user.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "user_id", "key_id", name="uq_user_one_time_prekey_user_key"
            ),
        )
        op.create_index(
            op.f("ix_user_one_time_prekey_user_id"),
            "user_one_time_prekey",
            ["user_id"],
            unique=False,
        )
        op.create_index(
            op.f("ix_user_one_time_prekey_consumed"),
            "user_one_time_prekey",
            ["consumed"],
            unique=False,
        )

    if "user_key_backup" not in tables:
        op.create_table(
            "user_key_backup",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("ciphertext", sa.Text(), nullable=False),
            sa.Column("kdf", sa.String(length=32), nullable=False),
            sa.Column("kdf_salt", sa.String(length=128), nullable=False),
            sa.Column("kdf_params", sa.Text(), nullable=False),
            sa.Column("nonce", sa.String(length=128), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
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
            sa.UniqueConstraint("user_id", name="uq_user_key_backup_user"),
        )
        op.create_index(
            op.f("ix_user_key_backup_user_id"),
            "user_key_backup",
            ["user_id"],
            unique=False,
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "user_key_backup" in tables:
        op.drop_index(op.f("ix_user_key_backup_user_id"), table_name="user_key_backup")
        op.drop_table("user_key_backup")

    if "user_one_time_prekey" in tables:
        op.drop_index(
            op.f("ix_user_one_time_prekey_consumed"),
            table_name="user_one_time_prekey",
        )
        op.drop_index(
            op.f("ix_user_one_time_prekey_user_id"),
            table_name="user_one_time_prekey",
        )
        op.drop_table("user_one_time_prekey")

    if "user_signed_prekey" in tables:
        op.drop_index(
            op.f("ix_user_signed_prekey_active"), table_name="user_signed_prekey"
        )
        op.drop_index(
            op.f("ix_user_signed_prekey_user_id"), table_name="user_signed_prekey"
        )
        op.drop_table("user_signed_prekey")

    if "user_identity_key" in tables:
        op.drop_index(
            op.f("ix_user_identity_key_user_id"), table_name="user_identity_key"
        )
        op.drop_table("user_identity_key")
