"""Count wrong guesses against a user's pending email-verification code.

Adds ``user.email_verification_attempts`` (default 0). core.verify_email_code
increments it on every wrong code and burns the code once it reaches
``EMAIL_VERIFY_MAX_ATTEMPTS``, the same cap the EmailVerification-backed codes
(password reset, withdrawal 2FA) have.

Guarded like the other column additions: fresh deployments get their schema
from SQLModel metadata (``txwtf init-db``), so the column may already exist.

This was ``m6n7o8`` on l5m6n7 until the emoji port. The old repository's
``m6n7o8`` (emoji_local_image_copy) already ran on tx.wtf, so that id and the
merge ``n7o8p9`` keep their old meaning, and this migration follows the merge.
Its ids leave the old repository's letter sequence so a later migration there
can't take them.

Revision ID: c1a0e7
Revises: n7o8p9
Create Date: 2026-11-16
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c1a0e7"
down_revision: Union[str, None] = "n7o8p9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_TABLE = "user"
_COLUMN = "email_verification_attempts"


def _columns(inspector, table: str) -> set:
    try:
        return {c["name"] for c in inspector.get_columns(table)}
    except Exception:  # noqa: BLE001 -- table absent on a fresh database
        return set()


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if _TABLE not in set(inspector.get_table_names()):
        return
    if _COLUMN not in _columns(inspector, _TABLE):
        op.add_column(
            _TABLE,
            sa.Column(_COLUMN, sa.Integer(), nullable=False, server_default="0"),
        )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if _COLUMN in _columns(inspector, _TABLE):
        op.drop_column(_TABLE, _COLUMN)
