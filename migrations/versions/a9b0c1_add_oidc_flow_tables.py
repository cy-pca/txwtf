"""Add OIDC authorization-code flow tables.

Introduces the three tables backing the OpenID Connect authorization-code +
PKCE flow (see txwtf.core.oidc_flow and docs/roadmap/OIDC_PROVIDER_DESIGN.md):

- ``oidcclient`` — registered relying parties. Client secrets are stored only
  as werkzeug hashes; ``redirect_uris`` is a newline-separated exact-match
  allow-list.
- ``oidc_authorization_code`` — single-use, short-lived codes. Only the SHA-256
  digest of the raw code is stored, bound to the client, redirect URI, and PKCE
  challenge.
- ``oidc_token`` — opaque, revocable access tokens, stored as SHA-256 digests.

Refresh tokens are intentionally out of scope (Phase 4).

Revision ID: a9b0c1
Revises: f7a8b9
Create Date: 2026-07-14
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "a9b0c1"
down_revision: Union[str, None] = "f7a8b9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "oidcclient" not in tables:
        op.create_table(
            "oidcclient",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("client_id", sa.String(length=64), nullable=False),
            sa.Column("client_secret_hash", sa.String(length=256), nullable=True),
            sa.Column("client_name", sa.String(length=256), nullable=False),
            sa.Column("redirect_uris", sa.Text(), nullable=False),
            sa.Column(
                "allowed_scopes",
                sa.String(length=512),
                nullable=False,
                server_default="openid profile email groups",
            ),
            sa.Column(
                "is_confidential",
                sa.Boolean(),
                nullable=False,
                server_default=sa.true(),
            ),
            sa.Column(
                "created_time",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=True,
            ),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(
            "ix_oidcclient_client_id", "oidcclient", ["client_id"], unique=True
        )

    if "oidc_authorization_code" not in tables:
        op.create_table(
            "oidc_authorization_code",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("code_hash", sa.String(length=64), nullable=False),
            sa.Column("client_id", sa.String(length=64), nullable=False),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("redirect_uri", sa.String(length=1024), nullable=False),
            sa.Column("scope", sa.String(length=512), nullable=False),
            sa.Column("nonce", sa.String(length=512), nullable=True),
            sa.Column("code_challenge", sa.String(length=256), nullable=False),
            sa.Column(
                "code_challenge_method",
                sa.String(length=8),
                nullable=False,
                server_default="S256",
            ),
            sa.Column("auth_time", sa.DateTime(timezone=True), nullable=False),
            sa.Column("expires_time", sa.DateTime(timezone=True), nullable=False),
            sa.Column(
                "used", sa.Boolean(), nullable=False, server_default=sa.false()
            ),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.ForeignKeyConstraint(["user_id"], ["user.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(
            "ix_oidc_authorization_code_code_hash",
            "oidc_authorization_code",
            ["code_hash"],
            unique=True,
        )
        op.create_index(
            "ix_oidc_authorization_code_client_id",
            "oidc_authorization_code",
            ["client_id"],
        )
        op.create_index(
            "ix_oidc_authorization_code_user_id",
            "oidc_authorization_code",
            ["user_id"],
        )

    if "oidc_token" not in tables:
        op.create_table(
            "oidc_token",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("token_hash", sa.String(length=64), nullable=False),
            sa.Column("client_id", sa.String(length=64), nullable=False),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("scope", sa.String(length=512), nullable=False),
            sa.Column(
                "created_time",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=True,
            ),
            sa.Column("expires_time", sa.DateTime(timezone=True), nullable=False),
            sa.Column(
                "revoked", sa.Boolean(), nullable=False, server_default=sa.false()
            ),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.ForeignKeyConstraint(["user_id"], ["user.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(
            "ix_oidc_token_token_hash", "oidc_token", ["token_hash"], unique=True
        )
        op.create_index(
            "ix_oidc_token_client_id", "oidc_token", ["client_id"]
        )
        op.create_index("ix_oidc_token_user_id", "oidc_token", ["user_id"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "oidc_token" in tables:
        op.drop_index("ix_oidc_token_user_id", table_name="oidc_token")
        op.drop_index("ix_oidc_token_client_id", table_name="oidc_token")
        op.drop_index("ix_oidc_token_token_hash", table_name="oidc_token")
        op.drop_table("oidc_token")

    if "oidc_authorization_code" in tables:
        op.drop_index(
            "ix_oidc_authorization_code_user_id",
            table_name="oidc_authorization_code",
        )
        op.drop_index(
            "ix_oidc_authorization_code_client_id",
            table_name="oidc_authorization_code",
        )
        op.drop_index(
            "ix_oidc_authorization_code_code_hash",
            table_name="oidc_authorization_code",
        )
        op.drop_table("oidc_authorization_code")

    if "oidcclient" in tables:
        op.drop_index("ix_oidcclient_client_id", table_name="oidcclient")
        op.drop_table("oidcclient")
