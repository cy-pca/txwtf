"""Add billing tables and quota contracts (scrip)

Revision ID: n3o4p5q6r7
Revises: m2n3o4p5q6
Create Date: 2026-05-03 12:00:00.000000

Item 7: scrip + quota-contract billing.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "n3o4p5q6r7"
down_revision: Union[str, None] = "m2n3o4p5q6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if not inspector.has_table("billing_sku"):
        op.create_table(
            "billing_sku",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("code", sa.String(length=64), nullable=False),
            sa.Column("kind", sa.String(length=32), nullable=False),
            sa.Column("name", sa.String(length=255), nullable=False),
            sa.Column("description", sa.String(length=1024), nullable=True),
            sa.Column("price_cents", sa.Integer(), nullable=True),
            sa.Column("currency", sa.String(length=8), nullable=False, server_default="USD"),
            sa.Column("daily_scrip_cost", sa.DECIMAL(precision=20, scale=4), nullable=True),
            sa.Column("scrip_amount", sa.DECIMAL(precision=20, scale=4), nullable=True),
            sa.Column("config_json", sa.Text(), nullable=False, server_default="{}"),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("1")),
            sa.Column("created_time", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
            sa.Column("modified_time", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("code", name="uq_billing_sku_code"),
        )
        op.create_index("ix_billing_sku_code", "billing_sku", ["code"], unique=True)
        op.create_index("ix_billing_sku_kind", "billing_sku", ["kind"])
        op.create_index("ix_billing_sku_enabled", "billing_sku", ["enabled"])

    if not inspector.has_table("billing_order"):
        op.create_table(
            "billing_order",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("sku_id", sa.Integer(), nullable=False),
            sa.Column("sku_code", sa.String(length=64), nullable=False),
            sa.Column("sku_kind", sa.String(length=32), nullable=False),
            sa.Column("price_cents", sa.Integer(), nullable=False),
            sa.Column("currency", sa.String(length=8), nullable=False, server_default="USD"),
            sa.Column("scrip_amount", sa.DECIMAL(precision=20, scale=4), nullable=False, server_default="0"),
            sa.Column("status", sa.String(length=32), nullable=False, server_default="draft"),
            sa.Column("idempotency_key", sa.String(length=64), nullable=False),
            sa.Column("square_order_id", sa.String(length=128), nullable=True),
            sa.Column("fulfillment_error", sa.String(length=2048), nullable=True),
            sa.Column("credited_ledger_entry_id", sa.Integer(), nullable=True),
            sa.Column("created_time", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
            sa.Column("paid_time", sa.DateTime(timezone=True), nullable=True),
            sa.Column("credited_time", sa.DateTime(timezone=True), nullable=True),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.ForeignKeyConstraint(["user_id"], ["user.id"]),
            sa.ForeignKeyConstraint(["sku_id"], ["billing_sku.id"]),
            sa.ForeignKeyConstraint(["credited_ledger_entry_id"], ["ledgerentry.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("idempotency_key", name="uq_billing_order_idem"),
        )
        op.create_index("ix_billing_order_user_id", "billing_order", ["user_id"])
        op.create_index("ix_billing_order_status", "billing_order", ["status"])
        op.create_index("ix_billing_order_idem", "billing_order", ["idempotency_key"], unique=True)

    if not inspector.has_table("billing_payment"):
        op.create_table(
            "billing_payment",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("order_id", sa.Integer(), nullable=False),
            sa.Column("square_payment_id", sa.String(length=128), nullable=False),
            sa.Column("amount_cents", sa.Integer(), nullable=False),
            sa.Column("currency", sa.String(length=8), nullable=False),
            sa.Column("status", sa.String(length=32), nullable=False),
            sa.Column("receipt_url", sa.String(length=1024), nullable=True),
            sa.Column("raw_json", sa.Text(), nullable=False, server_default=""),
            sa.Column("created_time", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.ForeignKeyConstraint(["order_id"], ["billing_order.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("square_payment_id", name="uq_billing_payment_sqid"),
        )
        op.create_index("ix_billing_payment_order_id", "billing_payment", ["order_id"])
        op.create_index("ix_billing_payment_sqid", "billing_payment", ["square_payment_id"], unique=True)

    if not inspector.has_table("billing_refund"):
        op.create_table(
            "billing_refund",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("payment_id", sa.Integer(), nullable=False),
            sa.Column("square_refund_id", sa.String(length=128), nullable=False),
            sa.Column("amount_cents", sa.Integer(), nullable=False),
            sa.Column("reason", sa.String(length=255), nullable=True),
            sa.Column("status", sa.String(length=32), nullable=False),
            sa.Column("raw_json", sa.Text(), nullable=False, server_default=""),
            sa.Column("scrip_clawed_back", sa.DECIMAL(precision=20, scale=4), nullable=False, server_default="0"),
            sa.Column("created_time", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.ForeignKeyConstraint(["payment_id"], ["billing_payment.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("square_refund_id", name="uq_billing_refund_sqid"),
        )
        op.create_index("ix_billing_refund_payment_id", "billing_refund", ["payment_id"])
        op.create_index("ix_billing_refund_sqid", "billing_refund", ["square_refund_id"], unique=True)

    if not inspector.has_table("quota_contract"):
        op.create_table(
            "quota_contract",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("sku_id", sa.Integer(), nullable=False),
            sa.Column("sku_code", sa.String(length=64), nullable=False),
            sa.Column("sku_kind", sa.String(length=32), nullable=False),
            sa.Column("daily_scrip_cost", sa.DECIMAL(precision=20, scale=4), nullable=False),
            sa.Column("email_address_id", sa.Integer(), nullable=True),
            sa.Column("params_json", sa.Text(), nullable=False, server_default="{}"),
            sa.Column("status", sa.String(length=32), nullable=False, server_default="active"),
            sa.Column("started_time", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
            sa.Column("last_charged_date", sa.DateTime(timezone=True), nullable=True),
            sa.Column("lapsed_since", sa.DateTime(timezone=True), nullable=True),
            sa.Column("cancelled_time", sa.DateTime(timezone=True), nullable=True),
            sa.Column("suspended_time", sa.DateTime(timezone=True), nullable=True),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.ForeignKeyConstraint(["user_id"], ["user.id"]),
            sa.ForeignKeyConstraint(["sku_id"], ["billing_sku.id"]),
            sa.ForeignKeyConstraint(["email_address_id"], ["emailaddress.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_quota_contract_user_id", "quota_contract", ["user_id"])
        op.create_index("ix_quota_contract_status", "quota_contract", ["status"])
        op.create_index("ix_quota_contract_email_address_id", "quota_contract", ["email_address_id"])
        op.create_index("ix_quota_contract_last_charged_date", "quota_contract", ["last_charged_date"])

    if not inspector.has_table("quota_contract_charge"):
        op.create_table(
            "quota_contract_charge",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("contract_id", sa.Integer(), nullable=False),
            sa.Column("charge_date", sa.DateTime(timezone=True), nullable=False),
            sa.Column("scrip_cost", sa.DECIMAL(precision=20, scale=4), nullable=False),
            sa.Column("success", sa.Boolean(), nullable=False, server_default=sa.text("0")),
            sa.Column("ledger_entry_id", sa.Integer(), nullable=True),
            sa.Column("error", sa.String(length=255), nullable=True),
            sa.Column("created_time", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.ForeignKeyConstraint(["contract_id"], ["quota_contract.id"]),
            sa.ForeignKeyConstraint(["ledger_entry_id"], ["ledgerentry.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("contract_id", "charge_date", name="uix_contract_charge_day"),
        )
        op.create_index("ix_quota_contract_charge_contract_id", "quota_contract_charge", ["contract_id"])
        op.create_index("ix_quota_contract_charge_charge_date", "quota_contract_charge", ["charge_date"])

    if not inspector.has_table("scrip_warn_state"):
        op.create_table(
            "scrip_warn_state",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("last_warned_threshold", sa.Integer(), nullable=True),
            sa.Column("last_warned_time", sa.DateTime(timezone=True), nullable=True),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.ForeignKeyConstraint(["user_id"], ["user.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("user_id", name="uq_scrip_warn_state_user"),
        )
        op.create_index("ix_scrip_warn_state_user_id", "scrip_warn_state", ["user_id"], unique=True)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    for tbl, idxs in [
        ("scrip_warn_state", ["ix_scrip_warn_state_user_id"]),
        ("quota_contract_charge", ["ix_quota_contract_charge_charge_date", "ix_quota_contract_charge_contract_id"]),
        ("quota_contract", ["ix_quota_contract_last_charged_date", "ix_quota_contract_email_address_id", "ix_quota_contract_status", "ix_quota_contract_user_id"]),
        ("billing_refund", ["ix_billing_refund_sqid", "ix_billing_refund_payment_id"]),
        ("billing_payment", ["ix_billing_payment_sqid", "ix_billing_payment_order_id"]),
        ("billing_order", ["ix_billing_order_idem", "ix_billing_order_status", "ix_billing_order_user_id"]),
        ("billing_sku", ["ix_billing_sku_enabled", "ix_billing_sku_kind", "ix_billing_sku_code"]),
    ]:
        if inspector.has_table(tbl):
            for idx in idxs:
                try:
                    op.drop_index(idx, table_name=tbl)
                except Exception:
                    pass
            op.drop_table(tbl)
