"""Add cross-domain value tables (federated_transfer, swap_rate) — Phase 9.

Introduces the audit/reconciliation record for cross-domain scrip/currency
transfers and the published currency-swap-rate table. Reserve/correspondent
balances themselves live in the existing bank ledger under
``__fed_reserve__:<peer>:<currency>`` accounts (a naming convention, no new
table). See docs/roadmap/FEDERATION.md (Phase 9, Part IV).

Revision ID: a7b8c9
Revises: z6a7b8
Create Date: 2026-06-27
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "a7b8c9"
down_revision: Union[str, None] = "z6a7b8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "federated_transfer" not in tables:
        op.create_table(
            "federated_transfer",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("object_id", sa.String(length=512), nullable=False),
            sa.Column("direction", sa.String(length=8), nullable=False),
            sa.Column(
                "status",
                sa.String(length=16),
                nullable=False,
                server_default="pending",
            ),
            sa.Column("sender", sa.String(length=512), nullable=False),
            sa.Column("recipient", sa.String(length=512), nullable=False),
            sa.Column("sender_domain", sa.String(length=253), nullable=False),
            sa.Column("recipient_domain", sa.String(length=253), nullable=False),
            sa.Column("currency", sa.String(length=16), nullable=False),
            sa.Column(
                "amount",
                sa.DECIMAL(precision=28, scale=10),
                nullable=False,
                server_default="0",
            ),
            sa.Column("credited_currency", sa.String(length=16), nullable=True),
            sa.Column(
                "credited_amount",
                sa.DECIMAL(precision=28, scale=10),
                nullable=True,
            ),
            sa.Column(
                "swap_rate",
                sa.DECIMAL(precision=28, scale=10),
                nullable=True,
            ),
            sa.Column("memo", sa.Text(), nullable=True),
            sa.Column("receipt_id", sa.String(length=512), nullable=True),
            sa.Column("error", sa.Text(), nullable=True),
            sa.Column(
                "created_time",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=True,
            ),
            sa.Column("settled_time", sa.DateTime(timezone=True), nullable=True),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(
            "ix_federated_transfer_object_id",
            "federated_transfer",
            ["object_id"],
            unique=True,
        )
        op.create_index(
            "ix_federated_transfer_direction",
            "federated_transfer",
            ["direction"],
        )
        op.create_index(
            "ix_federated_transfer_status",
            "federated_transfer",
            ["status"],
        )
        op.create_index(
            "ix_federated_transfer_sender_domain",
            "federated_transfer",
            ["sender_domain"],
        )
        op.create_index(
            "ix_federated_transfer_recipient_domain",
            "federated_transfer",
            ["recipient_domain"],
        )

    if "swap_rate" not in tables:
        op.create_table(
            "swap_rate",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("from_currency", sa.String(length=16), nullable=False),
            sa.Column("to_currency", sa.String(length=16), nullable=False),
            sa.Column(
                "rate",
                sa.DECIMAL(precision=28, scale=10),
                nullable=False,
                server_default="0",
            ),
            sa.Column(
                "spread",
                sa.DECIMAL(precision=9, scale=6),
                nullable=False,
                server_default="0",
            ),
            sa.Column(
                "enabled",
                sa.Boolean(),
                nullable=False,
                server_default=sa.true(),
            ),
            sa.Column(
                "effective_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=True,
            ),
            sa.Column("modified_time", sa.DateTime(timezone=True), nullable=True),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "from_currency", "to_currency", name="uix_swap_rate_from_to"
            ),
        )
        op.create_index(
            "ix_swap_rate_from_currency",
            "swap_rate",
            ["from_currency"],
        )
        op.create_index(
            "ix_swap_rate_to_currency",
            "swap_rate",
            ["to_currency"],
        )
        op.create_index(
            "ix_swap_rate_enabled",
            "swap_rate",
            ["enabled"],
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "swap_rate" in tables:
        op.drop_index("ix_swap_rate_enabled", table_name="swap_rate")
        op.drop_index("ix_swap_rate_to_currency", table_name="swap_rate")
        op.drop_index("ix_swap_rate_from_currency", table_name="swap_rate")
        op.drop_table("swap_rate")

    if "federated_transfer" in tables:
        op.drop_index(
            "ix_federated_transfer_recipient_domain",
            table_name="federated_transfer",
        )
        op.drop_index(
            "ix_federated_transfer_sender_domain",
            table_name="federated_transfer",
        )
        op.drop_index("ix_federated_transfer_status", table_name="federated_transfer")
        op.drop_index(
            "ix_federated_transfer_direction", table_name="federated_transfer"
        )
        op.drop_index(
            "ix_federated_transfer_object_id", table_name="federated_transfer"
        )
        op.drop_table("federated_transfer")
