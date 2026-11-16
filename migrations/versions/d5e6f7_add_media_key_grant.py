"""Add encrypted media store: media_key_grant table + userfile.cek_version.

Encrypted Media Store (see docs/roadmap/ENCRYPTED_MEDIA_STORE.md).

Extends the shipped single-recipient encrypted-attachment path into a durable,
multi-recipient, revocable media store using envelope encryption. Each stored
ciphertext keeps its own content-encryption key (CEK); the CEK is wrapped once
per authorized viewer to that viewer's published public key and stored as an
opaque blob the server can never open. ``userfile.cek_version`` is bumped on
CEK rotation (e.g. after a revoke) so a revoked viewer's stale wrap cannot open
a newer version.

Revision ID: d5e6f7
Revises: b4c5d6
Create Date: 2026-07-02
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "d5e6f7"
down_revision: Union[str, None] = "b4c5d6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "userfile" in tables:
        cols = {c["name"] for c in inspector.get_columns("userfile")}
        if "cek_version" not in cols:
            op.add_column(
                "userfile",
                sa.Column(
                    "cek_version",
                    sa.Integer(),
                    nullable=False,
                    server_default="0",
                ),
            )

    if "mediakeygrant" not in tables:
        op.create_table(
            "mediakeygrant",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("media_object_id", sa.Integer(), nullable=False),
            sa.Column(
                "cek_version",
                sa.Integer(),
                nullable=False,
                server_default="1",
            ),
            sa.Column("grantee", sa.String(length=320), nullable=False),
            sa.Column("grantee_domain", sa.String(length=255), nullable=True),
            sa.Column("grantee_identity_key_id", sa.String(length=128), nullable=True),
            sa.Column("wrapped_cek", sa.Text(), nullable=False),
            sa.Column(
                "wrap_algorithm",
                sa.String(length=32),
                nullable=False,
                server_default="crypto_box_seal",
            ),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=True,
            ),
            sa.Column("created_by", sa.Integer(), nullable=True),
            sa.ForeignKeyConstraint(["media_object_id"], ["userfile.id"]),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.ForeignKeyConstraint(["created_by"], ["user.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "media_object_id",
                "cek_version",
                "grantee",
                name="uix_media_key_grant",
            ),
        )
        op.create_index(
            "ix_mediakeygrant_media_object_id",
            "mediakeygrant",
            ["media_object_id"],
            unique=False,
        )
        op.create_index(
            "ix_mediakeygrant_cek_version",
            "mediakeygrant",
            ["cek_version"],
            unique=False,
        )
        op.create_index(
            "ix_mediakeygrant_grantee",
            "mediakeygrant",
            ["grantee"],
            unique=False,
        )
        op.create_index(
            "ix_mediakeygrant_grantee_domain",
            "mediakeygrant",
            ["grantee_domain"],
            unique=False,
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "mediakeygrant" in tables:
        indexes = {i["name"] for i in inspector.get_indexes("mediakeygrant")}
        for ix in (
            "ix_mediakeygrant_grantee_domain",
            "ix_mediakeygrant_grantee",
            "ix_mediakeygrant_cek_version",
            "ix_mediakeygrant_media_object_id",
        ):
            if ix in indexes:
                op.drop_index(ix, table_name="mediakeygrant")
        op.drop_table("mediakeygrant")

    if "userfile" in tables:
        cols = {c["name"] for c in inspector.get_columns("userfile")}
        if "cek_version" in cols:
            op.drop_column("userfile", "cek_version")
