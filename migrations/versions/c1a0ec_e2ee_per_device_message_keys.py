"""Add per-device message keys for multi-device E2EE.

Phase S3 of docs/roadmap/MULTI_DEVICE_E2EE.md (section 3.1):

* ``encrypted_message.sender_device_id``: the device that sent it (null: an
  old client, read as device 1).
* ``encrypted_message_key`` gains ``recipient_device_id`` (null: device 1),
  ``algorithm`` (the key's own format: ``dr-v1``, ``grp-dr-v1``, ``dr-v2``,
  ``rewrap-v2``; null on rows from before this revision, which take the
  message's) and ``envelope`` (that key's X3DH envelope, for a ``dr-v1`` key
  inside a ``dr-v2`` message). Its unique key becomes
  ``(encrypted_message_id, recipient_id, recipient_device_id)``. Rows for the
  sender's own devices have ``recipient_id = sender_id``.

Existing rows keep null in every new column, so they read as device 1's, in
their message's algorithm, as before.

Revision ID: c1a0ec
Revises: c1a0eb
Create Date: 2026-11-29
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c1a0ec"
down_revision: Union[str, None] = "c1a0eb"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_OLD_UQ = "uq_encrypted_message_key_msg_recipient"
_NEW_UQ = "uq_encrypted_message_key_msg_recipient_device"
_KEY_COLUMNS = (
    ("recipient_device_id", sa.Integer()),
    ("algorithm", sa.String(length=32)),
    ("envelope", sa.Text()),
)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "encrypted_message" in tables:
        columns = {c["name"] for c in inspector.get_columns("encrypted_message")}
        if "sender_device_id" not in columns:
            with op.batch_alter_table("encrypted_message") as batch:
                batch.add_column(
                    sa.Column("sender_device_id", sa.Integer(), nullable=True)
                )

    if "encrypted_message_key" in tables:
        columns = {c["name"] for c in inspector.get_columns("encrypted_message_key")}
        uniques = {
            u["name"] for u in inspector.get_unique_constraints("encrypted_message_key")
        }
        with op.batch_alter_table("encrypted_message_key") as batch:
            for name, type_ in _KEY_COLUMNS:
                if name not in columns:
                    batch.add_column(sa.Column(name, type_, nullable=True))
            if _OLD_UQ in uniques:
                batch.drop_constraint(_OLD_UQ, type_="unique")
            if _NEW_UQ not in uniques:
                batch.create_unique_constraint(
                    _NEW_UQ,
                    ["encrypted_message_id", "recipient_id", "recipient_device_id"],
                )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "encrypted_message_key" in tables:
        columns = {c["name"] for c in inspector.get_columns("encrypted_message_key")}
        if "recipient_device_id" in columns:
            # Only device 1's rows fit the old one-key-per-recipient key.
            op.execute(
                sa.text(
                    "DELETE FROM encrypted_message_key"
                    " WHERE recipient_device_id IS NOT NULL"
                    " AND recipient_device_id <> 1"
                )
            )
        uniques = {
            u["name"] for u in inspector.get_unique_constraints("encrypted_message_key")
        }
        with op.batch_alter_table("encrypted_message_key") as batch:
            if _NEW_UQ in uniques:
                batch.drop_constraint(_NEW_UQ, type_="unique")
            for name, _ in reversed(_KEY_COLUMNS):
                if name in columns:
                    batch.drop_column(name)
            if _OLD_UQ not in uniques:
                batch.create_unique_constraint(
                    _OLD_UQ, ["encrypted_message_id", "recipient_id"]
                )

    if "encrypted_message" in tables:
        columns = {c["name"] for c in inspector.get_columns("encrypted_message")}
        if "sender_device_id" in columns:
            with op.batch_alter_table("encrypted_message") as batch:
                batch.drop_column("sender_device_id")
