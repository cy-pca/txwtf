"""OIDC for native, terminal and browser clients: device grant + API sessions.

What a client such as nicotina needs to sign a user in with OIDC -- including
a user brokered from a peer instance, who has no local password -- and then
use the REST API:

* ``oidc_device_authorization`` -- one Device Authorization Grant request
  (RFC 8628): hashed device and user codes, the browser handle, status, the
  approving user, and the poll interval the device must keep.
* ``oidcclient.is_first_party`` -- an administrator vouches for the client;
  only such clients may hold ``txwtf.api``, the scope whose access tokens can
  be exchanged for an API session at ``POST /user/login/oidc``.
* ``oidcclient.allow_device_grant`` -- per-client opt-in for the device grant.
* ``authorizedsession.oidc_client_id`` / ``oidc_client_name`` -- which
  application a session was minted for, so the sessions screen can name it
  and withdrawing the application's grant signs the session out.

Revision ID: l5m6n7
Revises: k4l5m6
Create Date: 2026-10-30
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "l5m6n7"
down_revision: Union[str, None] = "k4l5m6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _columns(inspector, table: str) -> set:
    try:
        return {c["name"] for c in inspector.get_columns(table)}
    except Exception:  # noqa: BLE001 -- table absent on a fresh database
        return set()


def _indexes(inspector, table: str) -> set:
    try:
        return {i["name"] for i in inspector.get_indexes(table)}
    except Exception:  # noqa: BLE001
        return set()


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    # New deployments get their schema from SQLModel metadata rather than by
    # replaying migrations, so anything here may already exist.
    if "oidcclient" in tables:
        existing = _columns(inspector, "oidcclient")
        for name in ("is_first_party", "allow_device_grant"):
            if name not in existing:
                op.add_column(
                    "oidcclient",
                    sa.Column(
                        name, sa.Boolean(), nullable=False, server_default=sa.false()
                    ),
                )

    if "authorizedsession" in tables:
        existing = _columns(inspector, "authorizedsession")
        if "oidc_client_id" not in existing:
            op.add_column(
                "authorizedsession",
                sa.Column("oidc_client_id", sa.String(length=64), nullable=True),
            )
        if "oidc_client_name" not in existing:
            op.add_column(
                "authorizedsession",
                sa.Column("oidc_client_name", sa.String(length=256), nullable=True),
            )
        if "ix_authorizedsession_oidc_client_id" not in _indexes(
            inspector, "authorizedsession"
        ):
            op.create_index(
                "ix_authorizedsession_oidc_client_id",
                "authorizedsession",
                ["oidc_client_id"],
            )

    if "oidc_device_authorization" not in tables:
        op.create_table(
            "oidc_device_authorization",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("device_code_hash", sa.String(length=64), nullable=False),
            sa.Column("user_code_hash", sa.String(length=64), nullable=False),
            sa.Column("ref_hash", sa.String(length=64), nullable=True),
            sa.Column("client_id", sa.String(length=64), nullable=False),
            sa.Column("scope", sa.String(length=512), nullable=False),
            sa.Column(
                "status",
                sa.String(length=16),
                nullable=False,
                server_default="pending",
            ),
            sa.Column("user_id", sa.Integer(), nullable=True),
            sa.Column("auth_time", sa.DateTime(timezone=True), nullable=True),
            sa.Column("interval", sa.Integer(), nullable=False, server_default="5"),
            sa.Column("last_poll_time", sa.DateTime(timezone=True), nullable=True),
            sa.Column(
                "created_time",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=True,
            ),
            sa.Column("expires_time", sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.ForeignKeyConstraint(["user_id"], ["user.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(
            "ix_oidc_device_authorization_device_code_hash",
            "oidc_device_authorization",
            ["device_code_hash"],
            unique=True,
        )
        for column in ("user_code_hash", "ref_hash", "client_id", "user_id"):
            op.create_index(
                f"ix_oidc_device_authorization_{column}",
                "oidc_device_authorization",
                [column],
            )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "oidc_device_authorization" in tables:
        op.drop_table("oidc_device_authorization")

    if "authorizedsession" in tables:
        if "ix_authorizedsession_oidc_client_id" in _indexes(
            inspector, "authorizedsession"
        ):
            op.drop_index(
                "ix_authorizedsession_oidc_client_id", table_name="authorizedsession"
            )
        existing = _columns(inspector, "authorizedsession")
        # batch_alter_table so the column drops are SQLite-safe.
        with op.batch_alter_table("authorizedsession") as batch_op:
            for name in ("oidc_client_name", "oidc_client_id"):
                if name in existing:
                    batch_op.drop_column(name)

    if "oidcclient" in tables:
        existing = _columns(inspector, "oidcclient")
        with op.batch_alter_table("oidcclient") as batch_op:
            for name in ("allow_device_grant", "is_first_party"):
                if name in existing:
                    batch_op.drop_column(name)
