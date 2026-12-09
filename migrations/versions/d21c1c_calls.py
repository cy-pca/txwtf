"""Calls: the ``call`` and ``call_member`` tables.

C1c of docs/roadmap/CALLS_AND_GUESTS.md. A call belongs to a conversation:

- ``call``: ``id`` (22 URL-safe characters, the call token's ``call``),
  ``conversation_id``, ``creator_id``, ``video``, ``state`` (ringing, active,
  ended), ``end_reason`` and ``created_at``, ``answered_at``, ``ended_at``.
- ``call_member``: ``call_id``, ``user_id``, ``state`` (ringing, accepted,
  declined, missed, left, busy, refused), the session that accepted, and
  ``rung_at``, ``joined_at``, ``left_at``.

Guarded like the other table additions: fresh deployments get their schema
from SQLModel metadata (``txwtf init-db``), so the tables may already exist.

Revision ID: d21c1c
Revises: d21c1b
Create Date: 2026-12-09
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d21c1c"
down_revision: Union[str, None] = "d21c1b"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if "call" not in tables:
        op.create_table(
            "call",
            sa.Column("id", sa.String(22), primary_key=True),
            sa.Column(
                "conversation_id",
                sa.Integer(),
                sa.ForeignKey("conversation.id"),
                nullable=False,
            ),
            sa.Column(
                "creator_id", sa.Integer(), sa.ForeignKey("user.id"), nullable=False
            ),
            sa.Column("video", sa.Boolean(), nullable=False),
            sa.Column("state", sa.String(16), nullable=False),
            sa.Column("end_reason", sa.String(16), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=True,
            ),
            sa.Column("answered_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("ix_call_conversation_id", "call", ["conversation_id"])
        op.create_index("ix_call_creator_id", "call", ["creator_id"])
        op.create_index("ix_call_state", "call", ["state"])
        op.create_index("ix_call_created_at", "call", ["created_at"])
    bind = op.get_bind()
    if bind.dialect.name in ("postgresql", "sqlite") and "uix_call_live_conversation" not in {
        i["name"] for i in sa.inspect(bind).get_indexes("call")
    }:
        # One live call per conversation. Partial, so not on MySQL.
        op.create_index(
            "uix_call_live_conversation",
            "call",
            ["conversation_id"],
            unique=True,
            postgresql_where=sa.text("state <> 'ended'"),
            sqlite_where=sa.text("state <> 'ended'"),
        )
    if "call_member" not in tables:
        op.create_table(
            "call_member",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column(
                "call_id", sa.String(22), sa.ForeignKey("call.id"), nullable=False
            ),
            sa.Column(
                "user_id", sa.Integer(), sa.ForeignKey("user.id"), nullable=False
            ),
            sa.Column("state", sa.String(16), nullable=False),
            sa.Column("session_uuid", sa.String(48), nullable=True),
            sa.Column("rung_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("joined_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("left_at", sa.DateTime(timezone=True), nullable=True),
            sa.UniqueConstraint("call_id", "user_id", name="uix_call_member"),
        )
        op.create_index("ix_call_member_call_id", "call_member", ["call_id"])
        op.create_index("ix_call_member_user_id", "call_member", ["user_id"])
        op.create_index("ix_call_member_state", "call_member", ["state"])


def downgrade() -> None:
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if "call_member" in tables:
        op.drop_table("call_member")
    if "call" in tables:
        op.drop_table("call")
