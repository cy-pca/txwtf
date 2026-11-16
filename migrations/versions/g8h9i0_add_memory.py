"""Add per-account bot memory table.

Durable, queryable, audience-scoped semantic memory for bot accounts — backs
atxcf-catx's RegistryDurableStore (docs/roadmap/durable-bot-memory.md). Each
row is owned by ``user_id`` (per-account isolation); recall filters by
``audience`` (public|user:<id>|group:<convo>) so DM-learned memory never
surfaces publicly. Optional ``embedding`` (JSON text) enables cosine recall.

Revision ID: g8h9i0
Revises: f7a8b9
Create Date: 2026-09-08
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "g8h9i0"
down_revision: Union[str, None] = "d2e3f4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "memory" not in tables:
        op.create_table(
            "memory",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("subject_type", sa.String(length=16), nullable=False),
            sa.Column("subject_id", sa.String(length=128), nullable=False),
            sa.Column("slot", sa.String(length=96), nullable=False),
            sa.Column("kind", sa.String(length=16), nullable=False),
            sa.Column("content", sa.Text(), nullable=False),
            sa.Column("audience", sa.String(length=160), nullable=False),
            sa.Column("salience", sa.Float(), nullable=False),
            sa.Column("source_ref", sa.String(length=160), nullable=True),
            sa.Column("embedding", sa.Text(), nullable=True),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=True,
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=True,
            ),
            sa.ForeignKeyConstraint(["user_id"], ["user.id"]),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "user_id",
                "subject_type",
                "subject_id",
                "slot",
                name="uix_memory_leaf",
            ),
        )
        op.create_index("ix_memory_user_id", "memory", ["user_id"], unique=False)
        op.create_index(
            "ix_memory_subject_type", "memory", ["subject_type"], unique=False
        )
        op.create_index("ix_memory_subject_id", "memory", ["subject_id"], unique=False)
        op.create_index("ix_memory_kind", "memory", ["kind"], unique=False)
        op.create_index("ix_memory_audience", "memory", ["audience"], unique=False)
        op.create_index("ix_memory_expires_at", "memory", ["expires_at"], unique=False)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "memory" in tables:
        indexes = {i["name"] for i in inspector.get_indexes("memory")}
        for ix in (
            "ix_memory_expires_at",
            "ix_memory_audience",
            "ix_memory_kind",
            "ix_memory_subject_id",
            "ix_memory_subject_type",
            "ix_memory_user_id",
        ):
            if ix in indexes:
                op.drop_index(ix, table_name="memory")
        op.drop_table("memory")
