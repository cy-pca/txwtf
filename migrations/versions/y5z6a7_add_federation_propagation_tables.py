"""Add federation propagation tables (federated_object, federated_subscription).

Introduces the Usenet-style seen-set / lazy-cache index (federated_object) and
per-peer feed subscriptions (federated_subscription) that the server-to-server
propagation engine uses for dedup, loop control, relay filtering, pull, and
anti-entropy. See docs/roadmap/FEDERATION.md (Phase 6).

Revision ID: y5z6a7
Revises: x4y5z6
Create Date: 2026-06-25
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "y5z6a7"
down_revision: Union[str, None] = "x4y5z6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "federated_object" not in tables:
        op.create_table(
            "federated_object",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("object_id", sa.String(length=512), nullable=False),
            sa.Column("origin_domain", sa.String(length=253), nullable=False),
            sa.Column("obj_type", sa.String(length=64), nullable=False),
            sa.Column("activity", sa.String(length=32), nullable=False),
            sa.Column("actor", sa.String(length=512), nullable=True),
            sa.Column("ref", sa.String(length=512), nullable=True),
            sa.Column("digest", sa.String(length=128), nullable=True),
            sa.Column("audience", sa.Text(), nullable=True),
            sa.Column("payload", sa.Text(), nullable=True),
            sa.Column("envelope", sa.Text(), nullable=True),
            sa.Column(
                "is_local",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            ),
            sa.Column("hops", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("origin_created_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column(
                "received_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=True,
            ),
            sa.Column("last_relayed_at", sa.DateTime(timezone=True), nullable=True),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(
            "ix_federated_object_object_id",
            "federated_object",
            ["object_id"],
            unique=True,
        )
        op.create_index(
            "ix_federated_object_origin_domain",
            "federated_object",
            ["origin_domain"],
        )
        op.create_index(
            "ix_federated_object_obj_type",
            "federated_object",
            ["obj_type"],
        )
        op.create_index(
            "ix_federated_object_ref",
            "federated_object",
            ["ref"],
        )
        op.create_index(
            "ix_federated_object_is_local",
            "federated_object",
            ["is_local"],
        )

    if "federated_subscription" not in tables:
        op.create_table(
            "federated_subscription",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("peer_domain", sa.String(length=253), nullable=False),
            sa.Column("categories", sa.Text(), nullable=True),
            sa.Column(
                "active",
                sa.Boolean(),
                nullable=False,
                server_default=sa.true(),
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
            "ix_federated_subscription_peer_domain",
            "federated_subscription",
            ["peer_domain"],
            unique=True,
        )
        op.create_index(
            "ix_federated_subscription_active",
            "federated_subscription",
            ["active"],
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "federated_subscription" in tables:
        op.drop_index(
            "ix_federated_subscription_active",
            table_name="federated_subscription",
        )
        op.drop_index(
            "ix_federated_subscription_peer_domain",
            table_name="federated_subscription",
        )
        op.drop_table("federated_subscription")

    if "federated_object" in tables:
        op.drop_index("ix_federated_object_is_local", table_name="federated_object")
        op.drop_index("ix_federated_object_ref", table_name="federated_object")
        op.drop_index("ix_federated_object_obj_type", table_name="federated_object")
        op.drop_index(
            "ix_federated_object_origin_domain", table_name="federated_object"
        )
        op.drop_index("ix_federated_object_object_id", table_name="federated_object")
        op.drop_table("federated_object")
