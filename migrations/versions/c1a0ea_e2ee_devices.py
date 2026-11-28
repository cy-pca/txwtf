"""Add E2EE devices: every published identity becomes its user's device 1.

Phase S1 of docs/roadmap/MULTI_DEVICE_E2EE.md (section 3.1):

* ``e2ee_device`` (new): one row per device of an account, with its own
  public identity keys, registration id, protocols and status. ``device_id``
  is unique per user.
* Every ``user_identity_key`` row is copied in as that user's device 1,
  ``active``, protocols ``dr-v1``. ``user_identity_key`` stays as device 1 for
  the old endpoints.
* ``user_signed_prekey`` and ``user_one_time_prekey`` gain ``device_id``
  (default 1, so every existing prekey is device 1's), and their unique keys
  become ``(user_id, device_id, key_id)``.

The later S2/S3 tables and columns (account keys, signed device lists,
per-device message keys) are not part of this revision.

Revision ID: c1a0ea
Revises: c1a0e9
Create Date: 2026-11-28
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c1a0ea"
down_revision: Union[str, None] = "c1a0e9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# (table, old unique constraint, new unique constraint)
_PREKEY_TABLES = (
    (
        "user_signed_prekey",
        "uq_user_signed_prekey_user_key",
        "uq_user_signed_prekey_user_device_key",
    ),
    (
        "user_one_time_prekey",
        "uq_user_one_time_prekey_user_key",
        "uq_user_one_time_prekey_user_device_key",
    ),
)


def _unique_names(inspector, table):
    return {uc["name"] for uc in inspector.get_unique_constraints(table)}


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "e2ee_device" not in tables:
        op.create_table(
            "e2ee_device",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("metadata_id", sa.Integer(), nullable=True),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("device_id", sa.Integer(), nullable=False),
            sa.Column("name", sa.String(length=64), nullable=True),
            sa.Column("identity_key_ed25519", sa.String(length=128), nullable=False),
            sa.Column("identity_key_x25519", sa.String(length=128), nullable=False),
            sa.Column("registration_id", sa.Integer(), nullable=False),
            sa.Column("protocols", sa.String(length=64), nullable=False),
            sa.Column("status", sa.String(length=16), nullable=False),
            sa.Column("claim_id", sa.String(length=128), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
            sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
            sa.ForeignKeyConstraint(["user_id"], ["user.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "user_id", "device_id", name="uq_e2ee_device_user_device"
            ),
        )
        op.create_index(
            op.f("ix_e2ee_device_user_id"), "e2ee_device", ["user_id"], unique=False
        )
        op.create_index(
            op.f("ix_e2ee_device_status"), "e2ee_device", ["status"], unique=False
        )

    if "user_identity_key" in tables:
        # Device 1 for every published identity, once (a rerun adds nothing).
        op.execute(
            sa.text(
                "INSERT INTO e2ee_device (user_id, device_id, identity_key_ed25519,"
                " identity_key_x25519, registration_id, protocols, status,"
                " created_at, last_seen_at)"
                " SELECT k.user_id, 1, k.identity_key_ed25519,"
                " k.identity_key_x25519, k.registration_id, 'dr-v1', 'active',"
                " k.created_at, COALESCE(k.updated_at, k.created_at)"
                " FROM user_identity_key k"
                " WHERE NOT EXISTS (SELECT 1 FROM e2ee_device d"
                " WHERE d.user_id = k.user_id AND d.device_id = 1)"
            )
        )

    for table, old_uq, new_uq in _PREKEY_TABLES:
        if table not in tables:
            continue
        columns = {c["name"] for c in inspector.get_columns(table)}
        uniques = _unique_names(inspector, table)
        with op.batch_alter_table(table) as batch:
            if "device_id" not in columns:
                batch.add_column(
                    sa.Column(
                        "device_id",
                        sa.Integer(),
                        nullable=False,
                        server_default=sa.text("1"),
                    )
                )
            if old_uq in uniques:
                batch.drop_constraint(old_uq, type_="unique")
            if new_uq not in uniques:
                batch.create_unique_constraint(
                    new_uq, ["user_id", "device_id", "key_id"]
                )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    for table, old_uq, new_uq in _PREKEY_TABLES:
        if table not in tables:
            continue
        columns = {c["name"] for c in inspector.get_columns(table)}
        if "device_id" not in columns:
            continue
        # Only device 1's prekeys fit the old one-device-per-user keys.
        op.execute(sa.text(f"DELETE FROM {table} WHERE device_id <> 1"))
        uniques = _unique_names(inspector, table)
        with op.batch_alter_table(table) as batch:
            if new_uq in uniques:
                batch.drop_constraint(new_uq, type_="unique")
            batch.drop_column("device_id")
            if old_uq not in uniques:
                batch.create_unique_constraint(old_uq, ["user_id", "key_id"])

    if "e2ee_device" in tables:
        op.drop_index(op.f("ix_e2ee_device_status"), table_name="e2ee_device")
        op.drop_index(op.f("ix_e2ee_device_user_id"), table_name="e2ee_device")
        op.drop_table("e2ee_device")
