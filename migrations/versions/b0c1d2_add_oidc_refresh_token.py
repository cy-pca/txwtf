"""Add the OIDC refresh-token table + token->code linkage.

Backs the ``refresh_token`` grant introduced in OIDC Phase 3B (see
txwtf.core.oidc_flow and docs/roadmap/OIDC_PROVIDER_DESIGN.md):

- ``oidc_refresh_token`` — rotating refresh tokens issued when the granted
  scope includes ``offline_access``. Only the SHA-256 digest of the raw token
  is stored. Every use marks the row ``used`` and mints a successor sharing
  its ``family_id``; presenting a ``used`` token again revokes the whole
  family (rotation reuse detection). ``auth_time`` preserves the end user's
  original authentication time for ID tokens minted on refresh.
- ``oidc_token.code_id`` — links each access token to the authorization code
  it descends from, so replaying a code revokes every token the first
  exchange produced (RFC 6749 §4.1.2).

Revision ID: b0c1d2
Revises: a9b0c1
Create Date: 2026-08-02
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "b0c1d2"
down_revision: Union[str, None] = "a9b0c1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "oidc_refresh_token" not in tables:
        op.create_table(
            "oidc_refresh_token",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("token_hash", sa.String(length=64), nullable=False),
            sa.Column("client_id", sa.String(length=64), nullable=False),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("scope", sa.String(length=512), nullable=False),
            sa.Column("family_id", sa.String(length=64), nullable=False),
            sa.Column("code_id", sa.Integer(), nullable=True),
            sa.Column("auth_time", sa.DateTime(timezone=True), nullable=False),
            sa.Column(
                "created_time",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=True,
            ),
            sa.Column("expires_time", sa.DateTime(timezone=True), nullable=False),
            sa.Column("used", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column(
                "revoked", sa.Boolean(), nullable=False, server_default=sa.false()
            ),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.ForeignKeyConstraint(["user_id"], ["user.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(
            "ix_oidc_refresh_token_token_hash",
            "oidc_refresh_token",
            ["token_hash"],
            unique=True,
        )
        op.create_index(
            "ix_oidc_refresh_token_client_id", "oidc_refresh_token", ["client_id"]
        )
        op.create_index(
            "ix_oidc_refresh_token_user_id", "oidc_refresh_token", ["user_id"]
        )
        op.create_index(
            "ix_oidc_refresh_token_family_id", "oidc_refresh_token", ["family_id"]
        )
        op.create_index(
            "ix_oidc_refresh_token_code_id", "oidc_refresh_token", ["code_id"]
        )

    if "oidc_token" in tables:
        columns = {c["name"] for c in inspector.get_columns("oidc_token")}
        if "code_id" not in columns:
            op.add_column(
                "oidc_token", sa.Column("code_id", sa.Integer(), nullable=True)
            )
            op.create_index("ix_oidc_token_code_id", "oidc_token", ["code_id"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "oidc_token" in tables:
        columns = {c["name"] for c in inspector.get_columns("oidc_token")}
        if "code_id" in columns:
            op.drop_index("ix_oidc_token_code_id", table_name="oidc_token")
            # batch mode so the column drop also works on older SQLite.
            with op.batch_alter_table("oidc_token") as batch_op:
                batch_op.drop_column("code_id")

    if "oidc_refresh_token" in tables:
        op.drop_index("ix_oidc_refresh_token_code_id", table_name="oidc_refresh_token")
        op.drop_index(
            "ix_oidc_refresh_token_family_id", table_name="oidc_refresh_token"
        )
        op.drop_index("ix_oidc_refresh_token_user_id", table_name="oidc_refresh_token")
        op.drop_index(
            "ix_oidc_refresh_token_client_id", table_name="oidc_refresh_token"
        )
        op.drop_index(
            "ix_oidc_refresh_token_token_hash", table_name="oidc_refresh_token"
        )
        op.drop_table("oidc_refresh_token")
