"""Add federation tables (federated_peer, peer_trust_edge).

Introduces the peer registry and transitive-trust edges that the federation
peering protocol and the global-search "federated search" hook build on.
See docs/roadmap/FEDERATION.md.

Revision ID: x4y5z6
Revises: c3d4e5
Create Date: 2026-06-25
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "x4y5z6"
down_revision: Union[str, None] = "c3d4e5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "federated_peer" not in tables:
        op.create_table(
            "federated_peer",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("domain", sa.String(length=253), nullable=False),
            sa.Column(
                "status",
                sa.String(length=32),
                nullable=False,
                server_default="pending",
            ),
            sa.Column(
                "peering_policy",
                sa.String(length=32),
                nullable=False,
                server_default="push+pull",
            ),
            sa.Column("federation_base_url", sa.String(length=1024), nullable=True),
            sa.Column("public_key", sa.Text(), nullable=True),
            sa.Column("public_key_id", sa.String(length=512), nullable=True),
            sa.Column("subscribed_categories", sa.Text(), nullable=True),
            sa.Column(
                "base_trust",
                sa.DECIMAL(precision=5, scale=4),
                nullable=False,
                server_default="0.5",
            ),
            sa.Column(
                "effective_trust",
                sa.DECIMAL(precision=5, scale=4),
                nullable=False,
                server_default="0.5",
            ),
            sa.Column(
                "uptime_ratio",
                sa.DECIMAL(precision=5, scale=4),
                nullable=False,
                server_default="1.0",
            ),
            sa.Column(
                "avg_latency_ms",
                sa.Integer(),
                nullable=False,
                server_default="0",
            ),
            sa.Column(
                "signature_failures",
                sa.Integer(),
                nullable=False,
                server_default="0",
            ),
            sa.Column(
                "abuse_reports",
                sa.Integer(),
                nullable=False,
                server_default="0",
            ),
            sa.Column(
                "rate_violations",
                sa.Integer(),
                nullable=False,
                server_default="0",
            ),
            sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column(
                "last_rate_violation_at",
                sa.DateTime(timezone=True),
                nullable=True,
            ),
            sa.Column(
                "created_time",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=True,
            ),
            sa.Column("modified_time", sa.DateTime(timezone=True), nullable=True),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(
            "ix_federated_peer_domain",
            "federated_peer",
            ["domain"],
            unique=True,
        )
        op.create_index(
            "ix_federated_peer_status",
            "federated_peer",
            ["status"],
        )

    if "peer_trust_edge" not in tables:
        op.create_table(
            "peer_trust_edge",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("from_domain", sa.String(length=253), nullable=False),
            sa.Column("to_domain", sa.String(length=253), nullable=False),
            sa.Column(
                "asserted_trust",
                sa.DECIMAL(precision=5, scale=4),
                nullable=False,
                server_default="0.0",
            ),
            sa.Column(
                "fetched_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=True,
            ),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "from_domain", "to_domain", name="uix_peer_trust_edge_from_to"
            ),
        )
        op.create_index(
            "ix_peer_trust_edge_from_domain",
            "peer_trust_edge",
            ["from_domain"],
        )
        op.create_index(
            "ix_peer_trust_edge_to_domain",
            "peer_trust_edge",
            ["to_domain"],
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "peer_trust_edge" in tables:
        op.drop_index("ix_peer_trust_edge_to_domain", table_name="peer_trust_edge")
        op.drop_index("ix_peer_trust_edge_from_domain", table_name="peer_trust_edge")
        op.drop_table("peer_trust_edge")

    if "federated_peer" in tables:
        op.drop_index("ix_federated_peer_status", table_name="federated_peer")
        op.drop_index("ix_federated_peer_domain", table_name="federated_peer")
        op.drop_table("federated_peer")
