"""Add wallet endpoint table for redundant RPC connections

Revision ID: l1m2n3o4p6
Revises: k0l3m4n7p8q9
Create Date: 2026-02-18 05:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "l1m2n3o4p6"
down_revision: Union[str, None] = "k0l3m4n7p8q9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _table_exists(bind, table_name: str) -> bool:
    return sa.inspect(bind).has_table(table_name)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if not inspector.has_table("walletendpoint"):
        op.create_table(
            "walletendpoint",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("wallet_config_id", sa.Integer(), nullable=False),
            sa.Column("label", sa.String(length=64), nullable=True),
            sa.Column("rpc_host", sa.String(length=256), nullable=False, server_default="127.0.0.1"),
            sa.Column("rpc_port", sa.Integer(), nullable=False, server_default="8332"),
            sa.Column("rpc_user", sa.String(length=256), nullable=False, server_default=""),
            sa.Column("rpc_password", sa.String(length=256), nullable=False, server_default=""),
            sa.Column("wallet_name", sa.String(length=256), nullable=True),
            sa.Column("priority", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("weight", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("healthy", sa.Boolean(), nullable=False, server_default=sa.text("1")),
            sa.Column("disabled", sa.Boolean(), nullable=False, server_default=sa.text("0")),
            sa.Column("fail_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("cooldown_expires_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_error", sa.String(length=512), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.ForeignKeyConstraint(["wallet_config_id"], ["walletconfig.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(
            "ix_walletendpoint_wallet_config_id",
            "walletendpoint",
            ["wallet_config_id"],
        )
        op.create_index(
            "ix_walletendpoint_priority",
            "walletendpoint",
            ["priority"],
        )

    walletendpoint_table = sa.table(
        "walletendpoint",
        sa.column("wallet_config_id", sa.Integer()),
        sa.column("label", sa.String(length=64)),
        sa.column("rpc_host", sa.String(length=256)),
        sa.column("rpc_port", sa.Integer()),
        sa.column("rpc_user", sa.String(length=256)),
        sa.column("rpc_password", sa.String(length=256)),
        sa.column("wallet_name", sa.String(length=256)),
        sa.column("priority", sa.Integer()),
        sa.column("weight", sa.Integer()),
        sa.column("healthy", sa.Boolean()),
        sa.column("disabled", sa.Boolean()),
        sa.column("fail_count", sa.Integer()),
    )

    if inspector.has_table("walletconfig") and inspector.has_table("walletendpoint"):
        existing = bind.execute(sa.text("SELECT COUNT(*) FROM walletendpoint")).scalar()
        if existing == 0:
            rows = bind.execute(
                sa.text(
                    "SELECT id, rpc_host, rpc_port, rpc_user, rpc_password, wallet_name FROM walletconfig"
                )
            ).fetchall()
            seed_rows = [
                {
                    "wallet_config_id": row.id,
                    "label": None,
                    "rpc_host": row.rpc_host,
                    "rpc_port": row.rpc_port,
                    "rpc_user": row.rpc_user,
                    "rpc_password": row.rpc_password,
                    "wallet_name": row.wallet_name,
                    "priority": 0,
                    "weight": 1,
                    "healthy": True,
                    "disabled": False,
                    "fail_count": 0,
                }
                for row in rows
            ]
            if seed_rows:
                op.bulk_insert(walletendpoint_table, seed_rows)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("walletendpoint"):
        op.drop_index("ix_walletendpoint_priority", table_name="walletendpoint")
        op.drop_index("ix_walletendpoint_wallet_config_id", table_name="walletendpoint")
        op.drop_table("walletendpoint")
