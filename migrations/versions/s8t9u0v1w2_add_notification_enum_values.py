"""Add missing NotificationType enum values to the Postgres
``notificationtype`` type.

Production was created when ``NotificationType`` only had the original
banking / market / social member set. New members were added to the
Python enum without a corresponding ``ALTER TYPE … ADD VALUE`` in
Postgres, so any code path that tries to insert one of the newer
notifications (``DIRECT_MESSAGE``, the wallet/scrip/email_verification
notifications, …) fails with::

    invalid input value for enum notificationtype: "DIRECT_MESSAGE"

which then poisons the transaction and surfaces as a generic 500.

This migration is Postgres-only — SQLite and MySQL store the column
as ``VARCHAR`` and do not need DDL changes.

Revision ID: s8t9u0v1w2
Revises: r7s8t9u0v1
Create Date: 2026-05-18
"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "s8t9u0v1w2"
down_revision: Union[str, None] = "r7s8t9u0v1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# Keep in sync with ``txwtf.core.model.NotificationType``. Postgres
# stores enum members by their Python *name* (the default for
# SQLAlchemy ``Enum``), so we ADD VALUE by name. ``IF NOT EXISTS``
# makes the migration idempotent against any prior partial drift.
EXPECTED_VALUES: tuple[str, ...] = (
    "TRANSFER_SENT",
    "TRANSFER_RECEIVED",
    "ORDER_SUBMITTED",
    "ORDER_CANCELLED",
    "ORDER_FILLED",
    "ORDER_COMPLETE",
    "LOAN_OFFER_SUBMITTED",
    "LOAN_OFFER_ACCEPTED",
    "LOAN_OFFER_CANCELLED",
    "LOAN_REQUEST_SUBMITTED",
    "LOAN_REQUEST_ACCEPTED",
    "POST_LIKED",
    "POST_REPLIED",
    "POST_REPOSTED",
    "POST_MENTIONED",
    "USER_FOLLOWED",
    "DIRECT_MESSAGE",
    "DEPOSIT_DETECTED",
    "DEPOSIT_CONFIRMED",
    "DEPOSIT_CREDITED",
    "WITHDRAWAL_PENDING",
    "WITHDRAWAL_APPROVED",
    "WITHDRAWAL_BROADCAST",
    "WITHDRAWAL_CONFIRMED",
    "EMAIL_VERIFICATION_SENT",
    "SCRIP_LOW_BALANCE",
    "SCRIP_TOPUP_CREDITED",
    "SCRIP_CONTRACT_LAPSED",
    "SCRIP_CONTRACT_SUSPENDED",
    "SCRIP_CONTRACT_RESUMED",
    "MAILBOX_PROVISIONED",
    "MAILBOX_DELETED",
    "MAILBOX_SUSPENDED",
    "MAILBOX_RESUMED",
    "MAILBOX_PASSWORD_ROTATED",
    "MAILBOX_RESET",
    "MAILBOX_EXPORTED",
    "MAILBOX_RESTORED",
    "MAILBOX_LISTED",
    "MAILBOX_LISTING_CANCELLED",
    "MAILBOX_BID_PLACED",
    "MAILBOX_BID_CANCELLED",
    "MAILBOX_SOLD",
    "MAILBOX_PURCHASED",
)


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        # SQLite / MySQL store the column as VARCHAR; nothing to do.
        return

    # ``ALTER TYPE … ADD VALUE`` cannot run inside a transaction
    # block on Postgres < 12, and SQLAlchemy 2 refuses to mutate the
    # connection's isolation level once alembic has already opened a
    # transaction. Use alembic's ``autocommit_block`` context manager,
    # which commits the outer transaction, runs the statements with
    # AUTOCOMMIT, then restarts a new transaction for any later work.
    with op.get_context().autocommit_block():
        for value in EXPECTED_VALUES:
            op.execute(
                f"ALTER TYPE notificationtype ADD VALUE IF NOT EXISTS '{value}'"
            )


def downgrade() -> None:
    # Postgres does not support removing values from an enum without
    # rebuilding the type. We don't attempt to drop values on
    # downgrade — the newer notifications are inert if the columns
    # never reference them.
    pass
