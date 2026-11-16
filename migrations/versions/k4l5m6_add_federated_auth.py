"""Add federated authentication (identity brokering) tables and columns.

Lets one txwtf instance broker logins for its peers, so a relying party
integrates with a single issuer instead of N (docs/roadmap/FEDERATED_AUTH.md).

Three new tables:

* ``federated_auth_provider`` -- a peer we delegate authentication to, the OIDC
  client credentials we hold *at* that peer, cached discovery/JWKS, and the
  group policy applied to identities from it.
* ``federated_identity``     -- the immutable link ``(origin_domain, remote_subject)
  -> local user``. Keyed on the pair, never the subject alone: subjects are only
  unique within their issuer.
* ``federated_auth_request`` -- one in-flight delegated login (state, nonce,
  PKCE verifier), consumed exactly once so a captured callback cannot be
  replayed.

And two columns on ``user`` plus one on ``oidcclient``:

* ``user.subject_uuid``      -- stable opaque OIDC subject, assigned lazily.
* ``user.home_domain``       -- set on shadow accounts standing in for a person
  whose credentials live on a peer; NULL for local accounts.
* ``oidcclient.subject_format`` -- per-relying-party override of the deployment
  subject format, so existing RPs keep the ``sub`` they were onboarded with.

Revision ID: k4l5m6
Revises: j3k4l5
Create Date: 2026-09-08
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "k4l5m6"
down_revision: Union[str, None] = "j3k4l5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _columns(inspector, table: str) -> set:
    try:
        return {c["name"] for c in inspector.get_columns(table)}
    except Exception:  # noqa: BLE001 -- table absent on a fresh database
        return set()


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "federated_auth_provider" not in tables:
        op.create_table(
            "federated_auth_provider",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("domain", sa.String(length=253), nullable=False),
            sa.Column("display_name", sa.String(length=256), nullable=True),
            sa.Column("issuer", sa.String(length=512), nullable=False),
            sa.Column("client_id", sa.String(length=128), nullable=False),
            sa.Column("client_secret", sa.Text(), nullable=True),
            sa.Column(
                "scopes",
                sa.String(length=512),
                nullable=False,
                server_default="openid profile email groups",
            ),
            sa.Column(
                "enabled",
                sa.Boolean(),
                nullable=False,
                server_default=sa.true(),
            ),
            sa.Column(
                "auto_registered",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            ),
            sa.Column("discovery_json", sa.Text(), nullable=True),
            sa.Column("jwks_json", sa.Text(), nullable=True),
            sa.Column(
                "discovery_fetched_at", sa.DateTime(timezone=True), nullable=True
            ),
            sa.Column("jwks_fetched_at", sa.DateTime(timezone=True), nullable=True),
            # Enum columns are stored as strings here, matching how
            # federated_peer.status is migrated.
            sa.Column(
                "group_policy",
                sa.String(length=16),
                nullable=False,
                server_default="ignore",
            ),
            sa.Column("group_policy_json", sa.Text(), nullable=True),
            sa.Column(
                "created_time",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=True,
            ),
            sa.Column("modified_time", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_login_at", sa.DateTime(timezone=True), nullable=True),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("domain", name="uq_federated_auth_provider_domain"),
        )
        op.create_index(
            "ix_federated_auth_provider_domain",
            "federated_auth_provider",
            ["domain"],
        )
        op.create_index(
            "ix_federated_auth_provider_enabled",
            "federated_auth_provider",
            ["enabled"],
        )

    if "federated_identity" not in tables:
        op.create_table(
            "federated_identity",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("origin_domain", sa.String(length=253), nullable=False),
            sa.Column("remote_subject", sa.String(length=255), nullable=False),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("remote_username", sa.String(length=256), nullable=True),
            sa.Column("remote_email", sa.String(length=256), nullable=True),
            sa.Column(
                "remote_email_verified",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            ),
            sa.Column("remote_groups_json", sa.Text(), nullable=True),
            sa.Column(
                "link_method",
                sa.String(length=16),
                nullable=False,
                server_default="auto",
            ),
            sa.Column(
                "enabled", sa.Boolean(), nullable=False, server_default=sa.true()
            ),
            sa.Column(
                "created_time",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=True,
            ),
            sa.Column("last_login_at", sa.DateTime(timezone=True), nullable=True),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.ForeignKeyConstraint(["user_id"], ["user.id"]),
            sa.PrimaryKeyConstraint("id"),
            # The pair is the key. Keying on remote_subject alone would merge
            # unrelated people from different instances.
            sa.UniqueConstraint(
                "origin_domain",
                "remote_subject",
                name="uix_federated_identity_origin_sub",
            ),
        )
        op.create_index(
            "ix_federated_identity_origin_domain",
            "federated_identity",
            ["origin_domain"],
        )
        op.create_index(
            "ix_federated_identity_remote_subject",
            "federated_identity",
            ["remote_subject"],
        )
        op.create_index(
            "ix_federated_identity_user_id", "federated_identity", ["user_id"]
        )

    if "federated_auth_request" not in tables:
        op.create_table(
            "federated_auth_request",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("state", sa.String(length=128), nullable=False),
            sa.Column("nonce", sa.String(length=128), nullable=False),
            sa.Column("code_verifier", sa.String(length=160), nullable=False),
            sa.Column("provider_domain", sa.String(length=253), nullable=False),
            sa.Column(
                "mode", sa.String(length=8), nullable=False, server_default="oidc"
            ),
            sa.Column("flow_params_json", sa.Text(), nullable=True),
            sa.Column("return_to", sa.String(length=1024), nullable=True),
            sa.Column(
                "consumed", sa.Boolean(), nullable=False, server_default=sa.false()
            ),
            sa.Column(
                "created_time",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=True,
            ),
            sa.Column("expires_time", sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("state", name="uq_federated_auth_request_state"),
        )
        op.create_index(
            "ix_federated_auth_request_state", "federated_auth_request", ["state"]
        )
        op.create_index(
            "ix_federated_auth_request_provider_domain",
            "federated_auth_request",
            ["provider_domain"],
        )
        op.create_index(
            "ix_federated_auth_request_consumed",
            "federated_auth_request",
            ["consumed"],
        )

    user_columns = _columns(inspector, "user")
    if "user" in tables and "subject_uuid" not in user_columns:
        op.add_column(
            "user", sa.Column("subject_uuid", sa.String(length=48), nullable=True)
        )
        # Unique, but assigned lazily, so existing rows stay NULL until each
        # user's first token is minted. NULLs do not collide under a unique
        # index on any backend this project supports.
        op.create_index(
            "ix_user_subject_uuid", "user", ["subject_uuid"], unique=True
        )
    if "user" in tables and "home_domain" not in user_columns:
        op.add_column(
            "user", sa.Column("home_domain", sa.String(length=253), nullable=True)
        )
        op.create_index("ix_user_home_domain", "user", ["home_domain"])

    if "oidcclient" in tables and "subject_format" not in _columns(
        inspector, "oidcclient"
    ):
        op.add_column(
            "oidcclient",
            sa.Column("subject_format", sa.String(length=16), nullable=True),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "oidcclient" in tables and "subject_format" in _columns(
        inspector, "oidcclient"
    ):
        op.drop_column("oidcclient", "subject_format")

    user_columns = _columns(inspector, "user")
    if "home_domain" in user_columns:
        op.drop_index("ix_user_home_domain", table_name="user")
        op.drop_column("user", "home_domain")
    if "subject_uuid" in user_columns:
        op.drop_index("ix_user_subject_uuid", table_name="user")
        op.drop_column("user", "subject_uuid")

    for table in (
        "federated_auth_request",
        "federated_identity",
        "federated_auth_provider",
    ):
        if table in tables:
            op.drop_table(table)
