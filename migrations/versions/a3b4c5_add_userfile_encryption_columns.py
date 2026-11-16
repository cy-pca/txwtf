"""Add media in-transit encryption columns to userfile.

Phase E5 of mandatory DM end-to-end encryption (see docs/roadmap/E2EE.md).

Media shared in private communication is encrypted client-side before upload:
the stored bytes are an opaque ciphertext the server never holds the key for.
``is_encrypted`` flags such blobs so the server never downsamples, previews,
transcodes, or MIME-checks them. ``encryption_algorithm`` and
``encryption_nonce`` are non-secret opaque metadata a recipient needs together
with the wrapped file key it receives over E2EE to decrypt the bytes locally.

Revision ID: a3b4c5
Revises: f2a3b4
Create Date: 2026-07-02
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "a3b4c5"
down_revision: Union[str, None] = "f2a3b4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "userfile" not in set(inspector.get_table_names()):
        return
    cols = {c["name"] for c in inspector.get_columns("userfile")}

    if "is_encrypted" not in cols:
        op.add_column(
            "userfile",
            sa.Column(
                "is_encrypted",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            ),
        )
        op.create_index(
            "ix_userfile_is_encrypted", "userfile", ["is_encrypted"], unique=False
        )
    if "encryption_algorithm" not in cols:
        op.add_column(
            "userfile",
            sa.Column("encryption_algorithm", sa.String(length=32), nullable=True),
        )
    if "encryption_nonce" not in cols:
        op.add_column(
            "userfile",
            sa.Column("encryption_nonce", sa.String(length=64), nullable=True),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "userfile" not in set(inspector.get_table_names()):
        return
    cols = {c["name"] for c in inspector.get_columns("userfile")}
    indexes = {i["name"] for i in inspector.get_indexes("userfile")}

    if "ix_userfile_is_encrypted" in indexes:
        op.drop_index("ix_userfile_is_encrypted", table_name="userfile")
    if "encryption_nonce" in cols:
        op.drop_column("userfile", "encryption_nonce")
    if "encryption_algorithm" in cols:
        op.drop_column("userfile", "encryption_algorithm")
    if "is_encrypted" in cols:
        op.drop_column("userfile", "is_encrypted")
