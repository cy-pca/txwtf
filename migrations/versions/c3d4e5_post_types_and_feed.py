"""Post types & feed: tipping, paid/locked content, disappearing posts,
promotions, dislike scoring, monetization, treasury, and DM enhancements.

Adds columns to post, user, conversation, conversationparticipant, and
directmessage, plus new tables: posttip, postunlock, postpromotion,
dmunlock, dmreaction, monetizationpayout, monetizationevent.

Revision ID: c3d4e5
Revises: b2c3d4
Create Date: 2026-06-08
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "c3d4e5"
down_revision: Union[str, None] = "b2c3d4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# DECIMAL precision/scale used for all scrip amounts (mirrors model.py).
_DEC = sa.DECIMAL(precision=28, scale=10)


def upgrade() -> None:
    # ------------------------------------------------------------------
    # post table — like/dislike scoring, tipping, paid content,
    # visibility toggles, disappearing posts, promotions
    # ------------------------------------------------------------------
    op.add_column(
        "post", sa.Column("like_count", sa.Integer(), nullable=False, server_default="0")
    )
    op.add_column(
        "post",
        sa.Column("dislike_count", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "post", sa.Column("tip_count", sa.Integer(), nullable=False, server_default="0")
    )
    op.add_column(
        "post",
        sa.Column("tip_total_scrip", _DEC, nullable=False, server_default="0"),
    )
    op.add_column(
        "post",
        sa.Column(
            "is_paid_content",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.add_column("post", sa.Column("price_scrip", _DEC, nullable=True))
    op.add_column(
        "post",
        sa.Column("unlock_count", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "post",
        sa.Column("revenue_scrip", _DEC, nullable=False, server_default="0"),
    )
    op.add_column(
        "post",
        sa.Column(
            "show_tip_total", sa.Boolean(), nullable=False, server_default=sa.true()
        ),
    )
    op.add_column(
        "post",
        sa.Column(
            "show_revenue_total",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.add_column(
        "post", sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "post",
        sa.Column(
            "is_ephemeral", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )
    op.add_column(
        "post",
        sa.Column(
            "is_promoted", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )
    op.add_column(
        "post", sa.Column("promoted_until", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column("post", sa.Column("promotion_tier", sa.String(16), nullable=True))
    op.create_index("ix_post_is_paid_content", "post", ["is_paid_content"])
    op.create_index("ix_post_expires_at", "post", ["expires_at"])
    op.create_index("ix_post_is_ephemeral", "post", ["is_ephemeral"])
    op.create_index("ix_post_is_promoted", "post", ["is_promoted"])

    # ------------------------------------------------------------------
    # user table — monetization + engagement score + read level
    # ------------------------------------------------------------------
    op.add_column(
        "user",
        sa.Column(
            "is_monetized", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )
    op.add_column(
        "user", sa.Column("monetized_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "user", sa.Column("demonetized_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "user", sa.Column("monetization_set_by", sa.Integer(), nullable=True)
    )
    op.add_column(
        "user",
        sa.Column("engagement_score", _DEC, nullable=False, server_default="0"),
    )
    op.add_column(
        "user",
        sa.Column(
            "engagement_score_updated_at", sa.DateTime(timezone=True), nullable=True
        ),
    )
    op.add_column(
        "user",
        sa.Column("read_level", sa.Integer(), nullable=False, server_default="-3"),
    )
    op.create_index("ix_user_is_monetized", "user", ["is_monetized"])
    op.create_foreign_key(
        "fk_user_monetization_set_by", "user", "user", ["monetization_set_by"], ["id"]
    )

    # ------------------------------------------------------------------
    # conversation table — group chat management + disappearing default
    # ------------------------------------------------------------------
    op.add_column(
        "conversation",
        sa.Column(
            "max_participants", sa.Integer(), nullable=False, server_default="50"
        ),
    )
    op.add_column(
        "conversation",
        sa.Column("default_message_ttl", sa.Integer(), nullable=True),
    )

    # ------------------------------------------------------------------
    # conversationparticipant table — roles
    # ------------------------------------------------------------------
    op.add_column(
        "conversationparticipant",
        sa.Column(
            "role", sa.String(16), nullable=False, server_default="member"
        ),
    )
    op.add_column(
        "conversationparticipant",
        sa.Column("invited_by_id", sa.Integer(), nullable=True),
    )
    op.create_foreign_key(
        "fk_conversationparticipant_invited_by_id",
        "conversationparticipant",
        "user",
        ["invited_by_id"],
        ["id"],
    )

    # ------------------------------------------------------------------
    # directmessage table — paid/locked, disappearing, reactions
    # ------------------------------------------------------------------
    op.add_column(
        "directmessage",
        sa.Column(
            "is_paid_content",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.add_column("directmessage", sa.Column("price_scrip", _DEC, nullable=True))
    op.add_column(
        "directmessage",
        sa.Column("unlock_count", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "directmessage",
        sa.Column("revenue_scrip", _DEC, nullable=False, server_default="0"),
    )
    op.add_column(
        "directmessage",
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "directmessage",
        sa.Column(
            "is_ephemeral", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )
    op.add_column(
        "directmessage",
        sa.Column("reaction_count", sa.Integer(), nullable=False, server_default="0"),
    )
    op.create_index(
        "ix_directmessage_is_paid_content", "directmessage", ["is_paid_content"]
    )
    op.create_index("ix_directmessage_expires_at", "directmessage", ["expires_at"])
    op.create_index("ix_directmessage_is_ephemeral", "directmessage", ["is_ephemeral"])

    # ------------------------------------------------------------------
    # posttip table
    # ------------------------------------------------------------------
    op.create_table(
        "posttip",
        sa.Column("id", sa.Integer(), nullable=False, autoincrement=True),
        sa.Column("metadata_id", sa.Integer(), nullable=True),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("post_id", sa.Integer(), nullable=False),
        sa.Column("amount", _DEC, nullable=True),
        sa.Column("fee_amount", _DEC, nullable=True),
        sa.Column("net_amount", _DEC, nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=True,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"]),
        sa.ForeignKeyConstraint(["post_id"], ["post.id"]),
        sa.UniqueConstraint("user_id", "post_id", name="uix_post_tip_user_post"),
    )
    op.create_index("ix_posttip_user_id", "posttip", ["user_id"])
    op.create_index("ix_posttip_post_id", "posttip", ["post_id"])

    # ------------------------------------------------------------------
    # postunlock table
    # ------------------------------------------------------------------
    op.create_table(
        "postunlock",
        sa.Column("id", sa.Integer(), nullable=False, autoincrement=True),
        sa.Column("metadata_id", sa.Integer(), nullable=True),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("post_id", sa.Integer(), nullable=False),
        sa.Column("amount_paid", _DEC, nullable=True),
        sa.Column("fee_amount", _DEC, nullable=True),
        sa.Column("net_amount", _DEC, nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=True,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"]),
        sa.ForeignKeyConstraint(["post_id"], ["post.id"]),
        sa.UniqueConstraint("user_id", "post_id", name="uix_post_unlock_user_post"),
    )
    op.create_index("ix_postunlock_user_id", "postunlock", ["user_id"])
    op.create_index("ix_postunlock_post_id", "postunlock", ["post_id"])

    # ------------------------------------------------------------------
    # postpromotion table
    # ------------------------------------------------------------------
    op.create_table(
        "postpromotion",
        sa.Column("id", sa.Integer(), nullable=False, autoincrement=True),
        sa.Column("metadata_id", sa.Integer(), nullable=True),
        sa.Column("post_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("amount_paid", _DEC, nullable=True),
        sa.Column("promotion_tier", sa.String(16), nullable=False),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=True,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("impressions", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("clicks", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=True,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
        sa.ForeignKeyConstraint(["post_id"], ["post.id"]),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"]),
    )
    op.create_index("ix_postpromotion_post_id", "postpromotion", ["post_id"])
    op.create_index("ix_postpromotion_user_id", "postpromotion", ["user_id"])
    op.create_index("ix_postpromotion_expires_at", "postpromotion", ["expires_at"])

    # ------------------------------------------------------------------
    # dmunlock table
    # ------------------------------------------------------------------
    op.create_table(
        "dmunlock",
        sa.Column("id", sa.Integer(), nullable=False, autoincrement=True),
        sa.Column("metadata_id", sa.Integer(), nullable=True),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("direct_message_id", sa.Integer(), nullable=False),
        sa.Column("amount_paid", _DEC, nullable=True),
        sa.Column("fee_amount", _DEC, nullable=True),
        sa.Column("net_amount", _DEC, nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=True,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"]),
        sa.ForeignKeyConstraint(["direct_message_id"], ["directmessage.id"]),
        sa.UniqueConstraint(
            "user_id", "direct_message_id", name="uix_dm_unlock_user_msg"
        ),
    )
    op.create_index("ix_dmunlock_user_id", "dmunlock", ["user_id"])
    op.create_index(
        "ix_dmunlock_direct_message_id", "dmunlock", ["direct_message_id"]
    )

    # ------------------------------------------------------------------
    # dmreaction table
    # ------------------------------------------------------------------
    op.create_table(
        "dmreaction",
        sa.Column("id", sa.Integer(), nullable=False, autoincrement=True),
        sa.Column("metadata_id", sa.Integer(), nullable=True),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("direct_message_id", sa.Integer(), nullable=False),
        sa.Column("emoji_id", sa.Integer(), nullable=False),
        sa.Column("deleted", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=True,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"]),
        sa.ForeignKeyConstraint(["direct_message_id"], ["directmessage.id"]),
        sa.ForeignKeyConstraint(["emoji_id"], ["emoji.id"]),
        sa.UniqueConstraint(
            "user_id",
            "direct_message_id",
            "emoji_id",
            name="uix_dm_reaction_user_msg_emoji",
        ),
    )
    op.create_index("ix_dmreaction_user_id", "dmreaction", ["user_id"])
    op.create_index(
        "ix_dmreaction_direct_message_id", "dmreaction", ["direct_message_id"]
    )
    op.create_index("ix_dmreaction_emoji_id", "dmreaction", ["emoji_id"])

    # ------------------------------------------------------------------
    # monetizationpayout table
    # ------------------------------------------------------------------
    op.create_table(
        "monetizationpayout",
        sa.Column("id", sa.Integer(), nullable=False, autoincrement=True),
        sa.Column("metadata_id", sa.Integer(), nullable=True),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("amount", _DEC, nullable=True),
        sa.Column("engagement_score", _DEC, nullable=True),
        sa.Column("window_revenue", _DEC, nullable=True),
        sa.Column("pool_total", _DEC, nullable=True),
        sa.Column("share_percent", _DEC, nullable=True),
        sa.Column("cycle_start", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cycle_end", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=True,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"]),
    )
    op.create_index(
        "ix_monetizationpayout_user_id", "monetizationpayout", ["user_id"]
    )
    op.create_index(
        "ix_monetizationpayout_cycle_start", "monetizationpayout", ["cycle_start"]
    )

    # ------------------------------------------------------------------
    # monetizationevent table
    # ------------------------------------------------------------------
    op.create_table(
        "monetizationevent",
        sa.Column("id", sa.Integer(), nullable=False, autoincrement=True),
        sa.Column("metadata_id", sa.Integer(), nullable=True),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("action", sa.String(16), nullable=False),
        sa.Column("set_by_user_id", sa.Integer(), nullable=False),
        sa.Column("reason", sa.String(256), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=True,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"]),
        sa.ForeignKeyConstraint(["set_by_user_id"], ["user.id"]),
    )
    op.create_index(
        "ix_monetizationevent_user_id", "monetizationevent", ["user_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_monetizationevent_user_id", table_name="monetizationevent")
    op.drop_table("monetizationevent")

    op.drop_index(
        "ix_monetizationpayout_cycle_start", table_name="monetizationpayout"
    )
    op.drop_index("ix_monetizationpayout_user_id", table_name="monetizationpayout")
    op.drop_table("monetizationpayout")

    op.drop_index("ix_dmreaction_emoji_id", table_name="dmreaction")
    op.drop_index("ix_dmreaction_direct_message_id", table_name="dmreaction")
    op.drop_index("ix_dmreaction_user_id", table_name="dmreaction")
    op.drop_table("dmreaction")

    op.drop_index("ix_dmunlock_direct_message_id", table_name="dmunlock")
    op.drop_index("ix_dmunlock_user_id", table_name="dmunlock")
    op.drop_table("dmunlock")

    op.drop_index("ix_postpromotion_expires_at", table_name="postpromotion")
    op.drop_index("ix_postpromotion_user_id", table_name="postpromotion")
    op.drop_index("ix_postpromotion_post_id", table_name="postpromotion")
    op.drop_table("postpromotion")

    op.drop_index("ix_postunlock_post_id", table_name="postunlock")
    op.drop_index("ix_postunlock_user_id", table_name="postunlock")
    op.drop_table("postunlock")

    op.drop_index("ix_posttip_post_id", table_name="posttip")
    op.drop_index("ix_posttip_user_id", table_name="posttip")
    op.drop_table("posttip")

    # directmessage
    op.drop_index(
        "ix_directmessage_is_ephemeral", table_name="directmessage"
    )
    op.drop_index("ix_directmessage_expires_at", table_name="directmessage")
    op.drop_index(
        "ix_directmessage_is_paid_content", table_name="directmessage"
    )
    op.drop_column("directmessage", "reaction_count")
    op.drop_column("directmessage", "is_ephemeral")
    op.drop_column("directmessage", "expires_at")
    op.drop_column("directmessage", "revenue_scrip")
    op.drop_column("directmessage", "unlock_count")
    op.drop_column("directmessage", "price_scrip")
    op.drop_column("directmessage", "is_paid_content")

    # conversationparticipant
    op.drop_constraint(
        "fk_conversationparticipant_invited_by_id",
        "conversationparticipant",
        type_="foreignkey",
    )
    op.drop_column("conversationparticipant", "invited_by_id")
    op.drop_column("conversationparticipant", "role")

    # conversation
    op.drop_column("conversation", "default_message_ttl")
    op.drop_column("conversation", "max_participants")

    # user
    op.drop_constraint("fk_user_monetization_set_by", "user", type_="foreignkey")
    op.drop_index("ix_user_is_monetized", table_name="user")
    op.drop_column("user", "read_level")
    op.drop_column("user", "engagement_score_updated_at")
    op.drop_column("user", "engagement_score")
    op.drop_column("user", "monetization_set_by")
    op.drop_column("user", "demonetized_at")
    op.drop_column("user", "monetized_at")
    op.drop_column("user", "is_monetized")

    # post
    op.drop_index("ix_post_is_promoted", table_name="post")
    op.drop_index("ix_post_is_ephemeral", table_name="post")
    op.drop_index("ix_post_expires_at", table_name="post")
    op.drop_index("ix_post_is_paid_content", table_name="post")
    op.drop_column("post", "promotion_tier")
    op.drop_column("post", "promoted_until")
    op.drop_column("post", "is_promoted")
    op.drop_column("post", "is_ephemeral")
    op.drop_column("post", "expires_at")
    op.drop_column("post", "show_revenue_total")
    op.drop_column("post", "show_tip_total")
    op.drop_column("post", "revenue_scrip")
    op.drop_column("post", "unlock_count")
    op.drop_column("post", "price_scrip")
    op.drop_column("post", "is_paid_content")
    op.drop_column("post", "tip_total_scrip")
    op.drop_column("post", "tip_count")
    op.drop_column("post", "dislike_count")
    op.drop_column("post", "like_count")
