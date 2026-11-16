"""Add federation lazy-cache fields to federated_object (Phase 7).

Adds the cache-management columns the lazy-caching layer uses for remote
objects: a TTL expiry, last-access / access-count retention signals, a stale
marker (served past expiry on origin outage), and a delete tombstone. Local
(authoritative) rows leave these NULL/default. See docs/roadmap/FEDERATION.md
(Phase 7).

Revision ID: z6a7b8
Revises: y5z6a7
Create Date: 2026-06-26
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "z6a7b8"
down_revision: Union[str, None] = "y5z6a7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "federated_object" not in set(inspector.get_table_names()):
        return
    columns = {c["name"] for c in inspector.get_columns("federated_object")}
    indexes = {i["name"] for i in inspector.get_indexes("federated_object")}

    if "cache_expires_at" not in columns:
        op.add_column(
            "federated_object",
            sa.Column("cache_expires_at", sa.DateTime(timezone=True), nullable=True),
        )
    if "last_accessed_at" not in columns:
        op.add_column(
            "federated_object",
            sa.Column("last_accessed_at", sa.DateTime(timezone=True), nullable=True),
        )
    if "access_count" not in columns:
        op.add_column(
            "federated_object",
            sa.Column("access_count", sa.Integer(), nullable=False, server_default="0"),
        )
    if "is_stale" not in columns:
        op.add_column(
            "federated_object",
            sa.Column(
                "is_stale", sa.Boolean(), nullable=False, server_default=sa.false()
            ),
        )
    if "is_deleted" not in columns:
        op.add_column(
            "federated_object",
            sa.Column(
                "is_deleted", sa.Boolean(), nullable=False, server_default=sa.false()
            ),
        )

    if "ix_federated_object_is_stale" not in indexes:
        op.create_index(
            "ix_federated_object_is_stale", "federated_object", ["is_stale"]
        )
    if "ix_federated_object_is_deleted" not in indexes:
        op.create_index(
            "ix_federated_object_is_deleted", "federated_object", ["is_deleted"]
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "federated_object" not in set(inspector.get_table_names()):
        return
    columns = {c["name"] for c in inspector.get_columns("federated_object")}
    indexes = {i["name"] for i in inspector.get_indexes("federated_object")}

    if "ix_federated_object_is_deleted" in indexes:
        op.drop_index("ix_federated_object_is_deleted", table_name="federated_object")
    if "ix_federated_object_is_stale" in indexes:
        op.drop_index("ix_federated_object_is_stale", table_name="federated_object")

    for col in (
        "is_deleted",
        "is_stale",
        "access_count",
        "last_accessed_at",
        "cache_expires_at",
    ):
        if col in columns:
            op.drop_column("federated_object", col)
