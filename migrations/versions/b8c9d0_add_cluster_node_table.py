"""Add cluster_node table (Part I — clustering / HA node registry).

A lightweight registry of cluster member nodes for observability: node id,
region, version, role flags, leader flag, coarse status, and heartbeat
timestamps. Live liveness is tracked in Redis with a TTL; this row is for
history/observability so the admin dashboard can show cluster health. See
docs/roadmap/FEDERATION.md (Part I, Phase 3, item 8).

Revision ID: b8c9d0
Revises: a7b8c9
Create Date: 2026-06-27
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "b8c9d0"
down_revision: Union[str, None] = "a7b8c9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "cluster_node" not in tables:
        op.create_table(
            "cluster_node",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("node_id", sa.String(length=256), nullable=False),
            sa.Column("region", sa.String(length=128), nullable=True),
            sa.Column("version", sa.String(length=128), nullable=True),
            sa.Column("role_flags", sa.String(length=256), nullable=True),
            sa.Column(
                "is_leader",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            ),
            sa.Column(
                "status",
                sa.String(length=32),
                nullable=False,
                server_default="online",
            ),
            sa.Column(
                "first_seen",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=True,
            ),
            sa.Column("last_heartbeat", sa.DateTime(timezone=True), nullable=True),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("node_id", name="uq_cluster_node_node_id"),
        )
        op.create_index(
            "ix_cluster_node_node_id",
            "cluster_node",
            ["node_id"],
            unique=True,
        )
        op.create_index(
            "ix_cluster_node_status",
            "cluster_node",
            ["status"],
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "cluster_node" in tables:
        op.drop_index("ix_cluster_node_status", table_name="cluster_node")
        op.drop_index("ix_cluster_node_node_id", table_name="cluster_node")
        op.drop_table("cluster_node")
