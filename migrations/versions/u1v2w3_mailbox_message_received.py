"""Add ``MAILBOX_MESSAGE_RECEIVED`` notification + mailbox folder watermark
table used by the new-mail poller.

Adds:

* ``mailboxfolderstate`` table — per ``(email_address_id, folder)`` row
  with the highest IMAP UID we've already emitted a notification for.
* ``MAILBOX_MESSAGE_RECEIVED`` value on the Postgres ``notificationtype``
  enum (no-op on sqlite/mysql). For belt-and-braces we also re-add
  ``MAILBOX_USERNAME_GENERATED`` and ``MAILBOX_TRANSFERRED`` which were
  missed by the previous enum-sync migration.

Revision ID: u1v2w3
Revises: t9u0v3
Create Date: 2026-05-20
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "u1v2w3"
down_revision: Union[str, None] = "t9u0v3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


NEW_ENUM_VALUES: tuple[str, ...] = (
    "MAILBOX_USERNAME_GENERATED",
    "MAILBOX_TRANSFERRED",
    "MAILBOX_MESSAGE_RECEIVED",
)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    # Idempotent table creation: some environments already have
    # ``mailboxfolderstate`` (e.g. bootstrapped via ``create_all`` while the
    # alembic version pointer lagged behind), which would make a bare
    # ``create_table`` raise ``DuplicateTableError`` and abort the upgrade.
    if not inspector.has_table("mailboxfolderstate"):
        op.create_table(
            "mailboxfolderstate",
            sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
            sa.Column(
                "email_address_id",
                sa.Integer(),
                sa.ForeignKey("emailaddress.id"),
                nullable=False,
            ),
            sa.Column("folder", sa.String(length=255), nullable=False),
            sa.Column(
                "last_seen_uid",
                sa.BigInteger(),
                nullable=False,
                server_default=sa.text("0"),
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=True,
            ),
            sa.UniqueConstraint(
                "email_address_id",
                "folder",
                name="uix_mailboxfolderstate_addr_folder",
            ),
        )

    existing_indexes = {
        ix["name"] for ix in inspector.get_indexes("mailboxfolderstate")
    }
    if "ix_mailboxfolderstate_email_address_id" not in existing_indexes:
        op.create_index(
            "ix_mailboxfolderstate_email_address_id",
            "mailboxfolderstate",
            ["email_address_id"],
        )

    if bind.dialect.name != "postgresql":
        return

    with op.get_context().autocommit_block():
        for value in NEW_ENUM_VALUES:
            op.execute(f"ALTER TYPE notificationtype ADD VALUE IF NOT EXISTS '{value}'")


def downgrade() -> None:
    op.drop_index(
        "ix_mailboxfolderstate_email_address_id",
        table_name="mailboxfolderstate",
    )
    op.drop_table("mailboxfolderstate")
    # Postgres enum values are not removed (would require type rebuild).
