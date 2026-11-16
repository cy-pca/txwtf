"""Add federation_route table (BGP-inspired path-vector RIB).

Introduces the routing information base used by the path-vector routing layer:
each row is one candidate next-hop route to a destination domain, learned from
a neighbor's route advertisement. Multiple rows per destination provide
multi-homing / failover, and ``is_best`` marks the selected winner. See
docs/roadmap/FEDERATION.md (multi-hop transit routing).

Revision ID: b4c5d6
Revises: a3b4c5
Create Date: 2026-07-02
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "b4c5d6"
down_revision: Union[str, None] = "a3b4c5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "federation_route" not in tables:
        op.create_table(
            "federation_route",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("dest_domain", sa.String(length=253), nullable=False),
            sa.Column("next_hop", sa.String(length=253), nullable=False),
            sa.Column("learned_from", sa.String(length=253), nullable=False),
            sa.Column("as_path", sa.Text(), nullable=False),
            sa.Column("origin_domain", sa.String(length=253), nullable=False),
            sa.Column("path_length", sa.Integer(), nullable=False, server_default="1"),
            sa.Column(
                "local_pref",
                sa.DECIMAL(precision=5, scale=4),
                nullable=False,
                server_default="0.5",
            ),
            sa.Column(
                "is_best",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            ),
            sa.Column(
                "withdrawn",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            ),
            sa.Column(
                "last_updated_at",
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
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "dest_domain", "next_hop", name="uix_federation_route_dest_next"
            ),
        )
        op.create_index(
            "ix_federation_route_dest_domain",
            "federation_route",
            ["dest_domain"],
        )
        op.create_index(
            "ix_federation_route_next_hop",
            "federation_route",
            ["next_hop"],
        )
        op.create_index(
            "ix_federation_route_is_best",
            "federation_route",
            ["is_best"],
        )
        op.create_index(
            "ix_federation_route_withdrawn",
            "federation_route",
            ["withdrawn"],
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "federation_route" in tables:
        op.drop_index("ix_federation_route_withdrawn", table_name="federation_route")
        op.drop_index("ix_federation_route_is_best", table_name="federation_route")
        op.drop_index("ix_federation_route_next_hop", table_name="federation_route")
        op.drop_index("ix_federation_route_dest_domain", table_name="federation_route")
        op.drop_table("federation_route")
