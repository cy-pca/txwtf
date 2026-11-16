"""Add federation_outbox table (durable push-delivery queue).

A locally-originated federatable object (post/reply/reaction/DM) enqueues one
row per subscribed relay target holding the signed base envelope. A leader-
elected background worker drains the queue, advancing + re-signing per peer and
POSTing to each peer's inbox, with exponential-backoff retry until a max
attempt cap. This makes push delivery reliable rather than relying solely on
the anti-entropy pull backstop. See docs/roadmap/FEDERATION.md (gap-analysis
follow-ups: outbound wiring + durable outbox).

Revision ID: c9d0e1
Revises: b8c9d0
Create Date: 2026-06-28
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "c9d0e1"
down_revision: Union[str, None] = "b8c9d0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "federation_outbox" not in tables:
        op.create_table(
            "federation_outbox",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("object_id", sa.String(length=512), nullable=False),
            sa.Column("peer_domain", sa.String(length=253), nullable=False),
            sa.Column("obj_type", sa.String(length=64), nullable=True),
            sa.Column("envelope", sa.Text(), nullable=False),
            sa.Column(
                "status",
                sa.String(length=16),
                nullable=False,
                server_default="pending",
            ),
            sa.Column(
                "attempts",
                sa.Integer(),
                nullable=False,
                server_default="0",
            ),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column(
                "next_attempt_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=True,
            ),
            sa.Column(
                "created_time",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=True,
            ),
            sa.Column("delivered_time", sa.DateTime(timezone=True), nullable=True),
            sa.Column("updated_time", sa.DateTime(timezone=True), nullable=True),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "object_id", "peer_domain", name="uq_federation_outbox_object_peer"
            ),
        )
        op.create_index(
            "ix_federation_outbox_object_id",
            "federation_outbox",
            ["object_id"],
        )
        op.create_index(
            "ix_federation_outbox_peer_domain",
            "federation_outbox",
            ["peer_domain"],
        )
        op.create_index(
            "ix_federation_outbox_obj_type",
            "federation_outbox",
            ["obj_type"],
        )
        op.create_index(
            "ix_federation_outbox_status",
            "federation_outbox",
            ["status"],
        )
        op.create_index(
            "ix_federation_outbox_next_attempt_at",
            "federation_outbox",
            ["next_attempt_at"],
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "federation_outbox" in tables:
        op.drop_index("ix_federation_outbox_next_attempt_at", "federation_outbox")
        op.drop_index("ix_federation_outbox_status", "federation_outbox")
        op.drop_index("ix_federation_outbox_obj_type", "federation_outbox")
        op.drop_index("ix_federation_outbox_peer_domain", "federation_outbox")
        op.drop_index("ix_federation_outbox_object_id", "federation_outbox")
        op.drop_table("federation_outbox")
