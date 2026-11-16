"""Add OIDC Phase 4 schema: signing keys, consent, post-logout redirects.

Backs three Phase 4 capabilities (see docs/roadmap/OIDC_PROVIDER_DESIGN.md):

- ``oidc_signing_key`` — one row per ``kid``. Rotation needs several keys alive
  at once: a token signed by the outgoing key must keep verifying until it
  expires, and relying parties cache the JWKS. The existing single key held in
  ``GlobalSettings`` under ``oidc.signing_private_pem`` is left in place; the
  core migrates it into this table lazily on first use, so a rollback to the
  previous release keeps working.
- ``oidc_consent`` — a user's standing grant to a relying party, so the consent
  screen is not shown on every authorization and ``prompt=none`` becomes
  possible.
- ``oidcclient.post_logout_redirect_uris`` — exact allow-list for RP-initiated
  logout, matched the same way ``redirect_uris`` is.

Revision ID: c1d2e3
Revises: b0c1d2
Create Date: 2026-08-03
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "c1d2e3"
down_revision: Union[str, None] = "b0c1d2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "oidc_signing_key" not in tables:
        op.create_table(
            "oidc_signing_key",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("kid", sa.String(length=64), nullable=False),
            sa.Column("private_pem", sa.Text(), nullable=False),
            sa.Column(
                "algorithm",
                sa.String(length=16),
                nullable=False,
                server_default="RS256",
            ),
            sa.Column(
                "created_time",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=True,
            ),
            sa.Column("retired_time", sa.DateTime(timezone=True), nullable=True),
            sa.Column("expires_time", sa.DateTime(timezone=True), nullable=True),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(
            "ix_oidc_signing_key_kid", "oidc_signing_key", ["kid"], unique=True
        )

    if "oidc_consent" not in tables:
        op.create_table(
            "oidc_consent",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("client_id", sa.String(length=64), nullable=False),
            sa.Column("scope", sa.String(length=512), nullable=False),
            sa.Column(
                "granted_time",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=True,
            ),
            sa.Column(
                "revoked", sa.Boolean(), nullable=False, server_default=sa.false()
            ),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.ForeignKeyConstraint(["user_id"], ["user.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_oidc_consent_user_id", "oidc_consent", ["user_id"])
        op.create_index("ix_oidc_consent_client_id", "oidc_consent", ["client_id"])

    if "oidcclient" in tables:
        columns = {c["name"] for c in inspector.get_columns("oidcclient")}
        if "post_logout_redirect_uris" not in columns:
            op.add_column(
                "oidcclient",
                sa.Column("post_logout_redirect_uris", sa.Text(), nullable=True),
            )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "oidcclient" in tables:
        columns = {c["name"] for c in inspector.get_columns("oidcclient")}
        if "post_logout_redirect_uris" in columns:
            # batch mode so the column drop also works on older SQLite.
            with op.batch_alter_table("oidcclient") as batch_op:
                batch_op.drop_column("post_logout_redirect_uris")

    if "oidc_consent" in tables:
        op.drop_index("ix_oidc_consent_client_id", table_name="oidc_consent")
        op.drop_index("ix_oidc_consent_user_id", table_name="oidc_consent")
        op.drop_table("oidc_consent")

    if "oidc_signing_key" in tables:
        op.drop_index("ix_oidc_signing_key_kid", table_name="oidc_signing_key")
        op.drop_table("oidc_signing_key")
