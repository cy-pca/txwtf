"""Add app passwords.

``app_password``: passwords a user issues to one kind of outside client,
today the ``nmdc`` scope (a sublevels hub's vanilla NMDC logins; cy-pca/sublevels
docs/IDENTITY.md 3.3, T2). Each row stores the werkzeug hash of a
server-generated secret, the secret's public id prefix, a name, a scope, and
when it was created, last used and revoked.

Revision ID: c1a0ed
Revises: c1a0ec
Create Date: 2026-11-30
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c1a0ed"
down_revision: Union[str, None] = "c1a0ec"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())

    if "app_password" not in tables:
        op.create_table(
            "app_password",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("public_id", sa.String(length=16), nullable=False),
            sa.Column("name", sa.String(length=128), nullable=False),
            sa.Column("scope", sa.String(length=32), nullable=False),
            sa.Column("secret_hash", sa.String(length=256), nullable=False),
            sa.Column(
                "created_time",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=True,
            ),
            sa.Column("last_used_time", sa.DateTime(timezone=True), nullable=True),
            sa.Column("revoked_time", sa.DateTime(timezone=True), nullable=True),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.ForeignKeyConstraint(["user_id"], ["user.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(
            op.f("ix_app_password_user_id"), "app_password", ["user_id"], unique=False
        )
        op.create_index(
            op.f("ix_app_password_public_id"),
            "app_password",
            ["public_id"],
            unique=True,
        )


def downgrade() -> None:
    bind = op.get_bind()
    if "app_password" in set(sa.inspect(bind).get_table_names()):
        op.drop_index(op.f("ix_app_password_public_id"), table_name="app_password")
        op.drop_index(op.f("ix_app_password_user_id"), table_name="app_password")
        op.drop_table("app_password")
