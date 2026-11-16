"""Add email_address and mail_user_session tables for MiaB-backed mailboxes

Revision ID: m2n3o4p5q6
Revises: l1m2n3o4p6
Create Date: 2026-05-02 23:45:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "m2n3o4p5q6"
down_revision: Union[str, None] = "l1m2n3o4p6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if not inspector.has_table("emailaddress"):
        op.create_table(
            "emailaddress",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("email", sa.String(length=320), nullable=False),
            sa.Column("domain", sa.String(length=253), nullable=False),
            sa.Column("address_type", sa.String(length=32), nullable=False, server_default="additional"),
            sa.Column("owner_user_id", sa.Integer(), nullable=True),
            sa.Column("owner_group_id", sa.Integer(), nullable=True),
            sa.Column("owner_type", sa.String(length=16), nullable=False, server_default="user"),
            sa.Column("quota_mb", sa.Integer(), nullable=False, server_default="1024"),
            sa.Column("quota_used_bytes", sa.BigInteger(), nullable=False, server_default="0"),
            sa.Column("status", sa.String(length=32), nullable=False, server_default="pending"),
            sa.Column("miab_password_enc", sa.String(length=2048), nullable=True),
            sa.Column("miab_synced", sa.Boolean(), nullable=False, server_default=sa.text("0")),
            sa.Column("miab_last_sync", sa.DateTime(timezone=True), nullable=True),
            sa.Column("miab_sync_error", sa.String(length=1024), nullable=True),
            sa.Column("forward_targets", sa.String(length=2048), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.ForeignKeyConstraint(["owner_user_id"], ["user.id"]),
            sa.ForeignKeyConstraint(["owner_group_id"], ["group.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("email", name="uq_emailaddress_email"),
        )
        op.create_index(
            "ix_emailaddress_email", "emailaddress", ["email"], unique=True
        )
        op.create_index(
            "ix_emailaddress_domain", "emailaddress", ["domain"]
        )
        op.create_index(
            "ix_emailaddress_owner_user_id", "emailaddress", ["owner_user_id"]
        )
        op.create_index(
            "ix_emailaddress_owner_group_id", "emailaddress", ["owner_group_id"]
        )
        op.create_index(
            "ix_emailaddress_status", "emailaddress", ["status"]
        )

    if not inspector.has_table("mailusersession"):
        op.create_table(
            "mailusersession",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("address_id", sa.Integer(), nullable=False),
            sa.Column("session_token", sa.String(length=128), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
            sa.ForeignKeyConstraint(["user_id"], ["user.id"]),
            sa.ForeignKeyConstraint(["address_id"], ["emailaddress.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("session_token", name="uq_mailusersession_token"),
        )
        op.create_index(
            "ix_mailusersession_user_id", "mailusersession", ["user_id"]
        )
        op.create_index(
            "ix_mailusersession_address_id", "mailusersession", ["address_id"]
        )
        op.create_index(
            "ix_mailusersession_token", "mailusersession", ["session_token"], unique=True
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("mailusersession"):
        op.drop_index("ix_mailusersession_token", table_name="mailusersession")
        op.drop_index("ix_mailusersession_address_id", table_name="mailusersession")
        op.drop_index("ix_mailusersession_user_id", table_name="mailusersession")
        op.drop_table("mailusersession")

    if inspector.has_table("emailaddress"):
        op.drop_index("ix_emailaddress_status", table_name="emailaddress")
        op.drop_index("ix_emailaddress_owner_group_id", table_name="emailaddress")
        op.drop_index("ix_emailaddress_owner_user_id", table_name="emailaddress")
        op.drop_index("ix_emailaddress_domain", table_name="emailaddress")
        op.drop_index("ix_emailaddress_email", table_name="emailaddress")
        op.drop_table("emailaddress")
