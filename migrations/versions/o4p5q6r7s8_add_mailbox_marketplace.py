"""Add mailbox marketplace (listings + bids)

Revision ID: o4p5q6r7s8
Revises: n3o4p5q6r7
Create Date: 2026-05-04 00:00:00.000000

Item 2 of MIAB billing branch: scrip-priced limit-order-style
mailbox marketplace. Sellers post a ``mailbox_listing`` ASK at a
chosen scrip price; buyers either buy immediately or place a
``mailbox_bid`` (escrowing scrip) and let the matching engine fill.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "o4p5q6r7s8"
down_revision: Union[str, None] = "n3o4p5q6r7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if not inspector.has_table("mailbox_listing"):
        op.create_table(
            "mailbox_listing",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("seller_user_id", sa.Integer(), nullable=False),
            sa.Column("email_address_id", sa.Integer(), nullable=False),
            sa.Column("domain", sa.String(length=253), nullable=False),
            sa.Column(
                "ask_scrip",
                sa.DECIMAL(precision=20, scale=4),
                nullable=False,
            ),
            sa.Column(
                "status",
                sa.String(length=32),
                nullable=False,
                server_default="open",
            ),
            sa.Column("buyer_user_id", sa.Integer(), nullable=True),
            sa.Column(
                "fill_price_scrip",
                sa.DECIMAL(precision=20, scale=4),
                nullable=True,
            ),
            sa.Column("matched_bid_id", sa.Integer(), nullable=True),
            sa.Column(
                "created_time",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=True,
            ),
            sa.Column(
                "filled_time",
                sa.DateTime(timezone=True),
                nullable=True,
            ),
            sa.Column(
                "cancelled_time",
                sa.DateTime(timezone=True),
                nullable=True,
            ),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.ForeignKeyConstraint(["seller_user_id"], ["user.id"]),
            sa.ForeignKeyConstraint(["buyer_user_id"], ["user.id"]),
            sa.ForeignKeyConstraint(
                ["email_address_id"], ["emailaddress.id"]
            ),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "email_address_id", name="uq_mailbox_listing_email_address_id"
            ),
        )
        op.create_index(
            "ix_mailbox_listing_seller_user_id",
            "mailbox_listing",
            ["seller_user_id"],
        )
        op.create_index(
            "ix_mailbox_listing_domain", "mailbox_listing", ["domain"]
        )
        op.create_index(
            "ix_mailbox_listing_status", "mailbox_listing", ["status"]
        )
        op.create_index(
            "ix_mailbox_listing_buyer_user_id",
            "mailbox_listing",
            ["buyer_user_id"],
        )
        op.create_index(
            "ix_mailbox_listing_matched_bid_id",
            "mailbox_listing",
            ["matched_bid_id"],
        )

    if not inspector.has_table("mailbox_bid"):
        op.create_table(
            "mailbox_bid",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("bidder_user_id", sa.Integer(), nullable=False),
            sa.Column("domain", sa.String(length=253), nullable=True),
            sa.Column(
                "max_scrip",
                sa.DECIMAL(precision=20, scale=4),
                nullable=False,
            ),
            sa.Column(
                "escrowed_scrip",
                sa.DECIMAL(precision=20, scale=4),
                nullable=False,
                server_default="0",
            ),
            sa.Column(
                "status",
                sa.String(length=32),
                nullable=False,
                server_default="open",
            ),
            sa.Column("matched_listing_id", sa.Integer(), nullable=True),
            sa.Column(
                "fill_price_scrip",
                sa.DECIMAL(precision=20, scale=4),
                nullable=True,
            ),
            sa.Column(
                "created_time",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=True,
            ),
            sa.Column(
                "filled_time",
                sa.DateTime(timezone=True),
                nullable=True,
            ),
            sa.Column(
                "cancelled_time",
                sa.DateTime(timezone=True),
                nullable=True,
            ),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.ForeignKeyConstraint(["bidder_user_id"], ["user.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(
            "ix_mailbox_bid_bidder_user_id",
            "mailbox_bid",
            ["bidder_user_id"],
        )
        op.create_index(
            "ix_mailbox_bid_domain", "mailbox_bid", ["domain"]
        )
        op.create_index(
            "ix_mailbox_bid_status", "mailbox_bid", ["status"]
        )
        op.create_index(
            "ix_mailbox_bid_matched_listing_id",
            "mailbox_bid",
            ["matched_listing_id"],
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table("mailbox_bid"):
        op.drop_index("ix_mailbox_bid_matched_listing_id", "mailbox_bid")
        op.drop_index("ix_mailbox_bid_status", "mailbox_bid")
        op.drop_index("ix_mailbox_bid_domain", "mailbox_bid")
        op.drop_index("ix_mailbox_bid_bidder_user_id", "mailbox_bid")
        op.drop_table("mailbox_bid")
    if inspector.has_table("mailbox_listing"):
        op.drop_index(
            "ix_mailbox_listing_matched_bid_id", "mailbox_listing"
        )
        op.drop_index(
            "ix_mailbox_listing_buyer_user_id", "mailbox_listing"
        )
        op.drop_index("ix_mailbox_listing_status", "mailbox_listing")
        op.drop_index("ix_mailbox_listing_domain", "mailbox_listing")
        op.drop_index(
            "ix_mailbox_listing_seller_user_id", "mailbox_listing"
        )
        op.drop_table("mailbox_listing")
