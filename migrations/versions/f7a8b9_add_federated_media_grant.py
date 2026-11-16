"""Add federated_media_grant table (encrypted media store M4 — federation).

Cross-domain wrapped-CEK grants for encrypted media (see
docs/roadmap/ENCRYPTED_MEDIA_STORE.md). When an owner grants a federated actor
``@bob@peer`` access to an encrypted media object, the origin domain relays a
signed ``EncryptedMediaGrant`` envelope to the grantee's home domain, which
stores an inbound row here so the remote user can discover the object, pull the
ciphertext from the origin over the signed S2S transport, and decrypt locally
with their own opaque ``wrapped_cek``. The origin keeps a symmetric outbound
row. No domain or relay ever holds the CEK or the plaintext.

Revision ID: f7a8b9
Revises: d5e6f7
Create Date: 2026-07-02
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "f7a8b9"
down_revision: Union[str, None] = "d5e6f7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "federated_media_grant" not in tables:
        op.create_table(
            "federated_media_grant",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("object_id", sa.String(length=512), nullable=False),
            sa.Column("direction", sa.String(length=3), nullable=False),
            sa.Column("origin_domain", sa.String(length=253), nullable=False),
            sa.Column("media_object_id", sa.Integer(), nullable=False),
            sa.Column("cek_version", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("owner", sa.String(length=512), nullable=False),
            sa.Column("grantee", sa.String(length=512), nullable=False),
            sa.Column("grantee_domain", sa.String(length=253), nullable=False),
            sa.Column("local_user_id", sa.Integer(), nullable=True),
            sa.Column("wrapped_cek", sa.Text(), nullable=False),
            sa.Column(
                "wrap_algorithm",
                sa.String(length=32),
                nullable=False,
                server_default="crypto_box_seal",
            ),
            sa.Column("grantee_identity_key_id", sa.String(length=128), nullable=True),
            sa.Column("encryption_algorithm", sa.String(length=64), nullable=True),
            sa.Column("encryption_nonce", sa.String(length=128), nullable=True),
            sa.Column("checksum_sha256", sa.String(length=128), nullable=True),
            sa.Column("file_size", sa.Integer(), nullable=True),
            sa.Column("original_name", sa.String(length=512), nullable=True),
            sa.Column("mime_type", sa.String(length=255), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=True,
            ),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.ForeignKeyConstraint(["local_user_id"], ["user.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("object_id", name="uq_federated_media_grant_object_id"),
        )
        for col in (
            "object_id",
            "direction",
            "origin_domain",
            "media_object_id",
            "cek_version",
            "owner",
            "grantee",
            "grantee_domain",
            "local_user_id",
            "created_at",
        ):
            op.create_index(
                f"ix_federated_media_grant_{col}",
                "federated_media_grant",
                [col],
                unique=False,
            )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "federated_media_grant" in tables:
        for col in (
            "object_id",
            "direction",
            "origin_domain",
            "media_object_id",
            "cek_version",
            "owner",
            "grantee",
            "grantee_domain",
            "local_user_id",
            "created_at",
        ):
            try:
                op.drop_index(
                    f"ix_federated_media_grant_{col}",
                    table_name="federated_media_grant",
                )
            except Exception:
                pass
        op.drop_table("federated_media_grant")
