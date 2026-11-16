"""Add attachment-quota SKU kind and Square catalog columns on BillingSKU

Revision ID: p5q6r7s8t9
Revises: o4p5q6r7s8
Create Date: 2026-05-04 00:00:00.000000

Adds three nullable columns to ``billing_sku`` linking each SKU to a
Square catalog item / variation, and an index on
``square_catalog_object_id`` for reverse lookups during webhook
handling.

The ``QUOTA_USER_ATTACHMENT`` SKU kind itself requires no schema
change — ``BillingSKU.kind`` is a free-form ``VARCHAR`` enum.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "p5q6r7s8t9"
down_revision: Union[str, None] = "o4p5q6r7s8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = {c["name"] for c in inspector.get_columns("billing_sku")}

    if "square_catalog_object_id" not in existing:
        op.add_column(
            "billing_sku",
            sa.Column(
                "square_catalog_object_id",
                sa.String(length=64),
                nullable=True,
            ),
        )
        op.create_index(
            "ix_billing_sku_square_catalog_object_id",
            "billing_sku",
            ["square_catalog_object_id"],
            unique=False,
        )

    if "square_variation_id" not in existing:
        op.add_column(
            "billing_sku",
            sa.Column(
                "square_variation_id",
                sa.String(length=64),
                nullable=True,
            ),
        )

    if "square_synced_time" not in existing:
        op.add_column(
            "billing_sku",
            sa.Column(
                "square_synced_time",
                sa.DateTime(timezone=True),
                nullable=True,
            ),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = {c["name"] for c in inspector.get_columns("billing_sku")}
    indexes = {i["name"] for i in inspector.get_indexes("billing_sku")}

    if "ix_billing_sku_square_catalog_object_id" in indexes:
        op.drop_index(
            "ix_billing_sku_square_catalog_object_id",
            table_name="billing_sku",
        )

    for col in (
        "square_synced_time",
        "square_variation_id",
        "square_catalog_object_id",
    ):
        if col in existing:
            op.drop_column("billing_sku", col)
