"""Durable blob backend: userfile purpose/metadata/updated_at + userfiletag.

Turns the file/blob store into a durable, organizable blob backend for bot
memory and general use (see docs/BLOB_STORE.md). Adds organizable metadata to
``userfile`` — a coarse ``purpose`` category, an open JSON key/value bag
(``blob_metadata``), and an ``updated_at`` timestamp bumped on in-place bytes/
metadata updates — plus a normalized ``userfiletag`` table so free-form tags can
be filtered efficiently and portably across SQLite/Postgres/MySQL.

Revision ID: b9c0d1
Revises: g8h9i0
Create Date: 2026-09-07
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "b9c0d1"
down_revision: Union[str, None] = "g8h9i0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "userfile" in tables:
        cols = {c["name"] for c in inspector.get_columns("userfile")}
        indexes = {i["name"] for i in inspector.get_indexes("userfile")}

        if "purpose" not in cols:
            op.add_column(
                "userfile",
                sa.Column("purpose", sa.String(length=128), nullable=True),
            )
        if "ix_userfile_purpose" not in indexes:
            op.create_index(
                "ix_userfile_purpose", "userfile", ["purpose"], unique=False
            )
        if "blob_metadata" not in cols:
            op.add_column(
                "userfile",
                sa.Column("blob_metadata", sa.Text(), nullable=True),
            )
        if "updated_at" not in cols:
            op.add_column(
                "userfile",
                sa.Column(
                    "updated_at",
                    sa.DateTime(timezone=True),
                    server_default=sa.func.now(),
                    nullable=True,
                ),
            )

    if "userfiletag" not in tables:
        op.create_table(
            "userfiletag",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("user_file_id", sa.Integer(), nullable=False),
            sa.Column("owner_user_id", sa.Integer(), nullable=False),
            sa.Column("tag", sa.String(length=128), nullable=False),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=True,
            ),
            sa.ForeignKeyConstraint(["user_file_id"], ["userfile.id"]),
            sa.ForeignKeyConstraint(["owner_user_id"], ["user.id"]),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("user_file_id", "tag", name="uix_userfile_tag"),
        )
        op.create_index(
            "ix_userfiletag_user_file_id",
            "userfiletag",
            ["user_file_id"],
            unique=False,
        )
        op.create_index(
            "ix_userfiletag_owner_user_id",
            "userfiletag",
            ["owner_user_id"],
            unique=False,
        )
        op.create_index("ix_userfiletag_tag", "userfiletag", ["tag"], unique=False)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "userfiletag" in tables:
        indexes = {i["name"] for i in inspector.get_indexes("userfiletag")}
        for ix in (
            "ix_userfiletag_tag",
            "ix_userfiletag_owner_user_id",
            "ix_userfiletag_user_file_id",
        ):
            if ix in indexes:
                op.drop_index(ix, table_name="userfiletag")
        op.drop_table("userfiletag")

    if "userfile" in tables:
        cols = {c["name"] for c in inspector.get_columns("userfile")}
        indexes = {i["name"] for i in inspector.get_indexes("userfile")}
        if "ix_userfile_purpose" in indexes:
            op.drop_index("ix_userfile_purpose", table_name="userfile")
        if "updated_at" in cols:
            op.drop_column("userfile", "updated_at")
        if "blob_metadata" in cols:
            op.drop_column("userfile", "blob_metadata")
        if "purpose" in cols:
            op.drop_column("userfile", "purpose")
