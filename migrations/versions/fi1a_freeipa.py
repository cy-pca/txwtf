"""FreeIPA: pushed accounts, mapped groups, SSH keys, machines and grants.

F2 of docs/roadmap/FREEIPA_INTEGRATION.md:

- ``freeipa_account``: a txwtf user's account in FreeIPA (uid, state, link);
- ``freeipa_group_map``: a txwtf group pushed to a FreeIPA group;
- ``user_ssh_key``: SSH public keys on a user's profile;
- ``machine``: a machine registered as a FreeIPA host;
- ``machine_grant``: access to a machine for a user or a group.

All are empty until ``freeipa.enabled`` is turned on. Guarded like the other
table additions: fresh deployments get their schema from SQLModel metadata
(``txwtf init-db``), so a table may already exist.

Revision ID: fi1a
Revises: bg1a
Create Date: 2026-12-22
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "fi1a"
down_revision: Union[str, None] = "bg1a"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _created_at() -> sa.Column:
    return sa.Column(
        "created_at",
        sa.DateTime(timezone=True),
        server_default=sa.func.now(),
        nullable=True,
    )


def _tables():
    return {
        "freeipa_account": [
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column(
                "user_id",
                sa.Integer(),
                sa.ForeignKey("user.id"),
                nullable=False,
                unique=True,
            ),
            sa.Column("uid", sa.String(64), nullable=False, unique=True),
            sa.Column("uid_override", sa.String(64), nullable=True),
            sa.Column("state", sa.String(16), nullable=False),
            sa.Column("reason", sa.String(512), nullable=True),
            sa.Column("linked", sa.Boolean(), nullable=False),
            sa.Column("created_in_ipa", sa.Boolean(), nullable=False),
            sa.Column("ssh_keys_hash", sa.String(64), nullable=True),
            sa.Column("synced_at", sa.DateTime(timezone=True), nullable=True),
            _created_at(),
        ],
        "freeipa_group_map": [
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column(
                "group_id",
                sa.Integer(),
                sa.ForeignKey("group.id"),
                nullable=False,
                unique=True,
            ),
            sa.Column("ipa_name", sa.String(255), nullable=False, unique=True),
            sa.Column("implicit", sa.Boolean(), nullable=False),
            sa.Column("created_in_ipa", sa.Boolean(), nullable=False),
            sa.Column(
                "created_by", sa.Integer(), sa.ForeignKey("user.id"), nullable=True
            ),
            _created_at(),
        ],
        "user_ssh_key": [
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column(
                "user_id",
                sa.Integer(),
                sa.ForeignKey("user.id"),
                nullable=False,
                index=True,
            ),
            sa.Column("key_type", sa.String(64), nullable=False),
            sa.Column("key_data", sa.Text(), nullable=False),
            sa.Column("comment", sa.String(255), nullable=False),
            sa.Column("fingerprint", sa.String(64), nullable=False),
            sa.Column("bits", sa.Integer(), nullable=True),
            _created_at(),
            sa.UniqueConstraint("user_id", "fingerprint", name="uix_user_ssh_key_fp"),
        ],
        "machine": [
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("name", sa.String(63), nullable=False),
            sa.Column("fqdn", sa.String(253), nullable=False, unique=True),
            sa.Column(
                "owner_user_id",
                sa.Integer(),
                sa.ForeignKey("user.id"),
                nullable=False,
                index=True,
            ),
            sa.Column("description", sa.String(255), nullable=False),
            sa.Column("state", sa.String(16), nullable=False),
            sa.Column("reason", sa.String(512), nullable=True),
            sa.Column("enrolled_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("synced_at", sa.DateTime(timezone=True), nullable=True),
            _created_at(),
        ],
        "machine_grant": [
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column(
                "machine_id",
                sa.Integer(),
                sa.ForeignKey("machine.id"),
                nullable=False,
                index=True,
            ),
            sa.Column(
                "user_id",
                sa.Integer(),
                sa.ForeignKey("user.id"),
                nullable=True,
                index=True,
            ),
            sa.Column(
                "group_id",
                sa.Integer(),
                sa.ForeignKey("group.id"),
                nullable=True,
                index=True,
            ),
            sa.Column("sudo", sa.Boolean(), nullable=False),
            sa.Column(
                "granted_by", sa.Integer(), sa.ForeignKey("user.id"), nullable=True
            ),
            _created_at(),
            sa.UniqueConstraint("machine_id", "user_id", name="uix_machine_grant_user"),
            sa.UniqueConstraint(
                "machine_id", "group_id", name="uix_machine_grant_group"
            ),
        ],
    }


def upgrade() -> None:
    existing = set(sa.inspect(op.get_bind()).get_table_names())
    for name, columns in _tables().items():
        if name not in existing:
            op.create_table(name, *columns)


def downgrade() -> None:
    existing = set(sa.inspect(op.get_bind()).get_table_names())
    # machine_grant first: it refers to machine.
    for name in reversed(list(_tables())):
        if name in existing:
            op.drop_table(name)
