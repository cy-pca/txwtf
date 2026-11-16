"""Add the opt-in email second factor at login (#16).

Adds ``user.login_2fa_email_enabled`` (default false) and the ``LOGIN_2FA``
member of the ``emailverification.purpose`` enum: on Postgres by extending the
native ``emailverificationpurpose`` type, on MySQL by widening the native
``ENUM(...)`` column that SQLModel emits for the field.

Every half is guarded: fresh deployments get their schema from SQLModel
metadata (``txwtf init-db``) and never replay migrations, so the column and
the enum member may already exist. Databases that were migrated from
``h7i8j9k0l2`` store ``emailverification.purpose`` as VARCHAR(32) and need no
type change at all (the MySQL branch only touches a real ENUM column).

Revision ID: e3f4g5
Revises: d2e3f4
Create Date: 2026-09-06
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "e3f4g5"
down_revision: Union[str, None] = "d2e3f4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_TABLE = "user"
_COLUMN = "login_2fa_email_enabled"

# Postgres stores enum members by their Python *name* (SQLAlchemy ``Enum``
# default), so values are added by name. PASSWORD_RESET was appended to the
# Python enum without a migration; ``IF NOT EXISTS`` makes it safe to bring
# an init-db'd Postgres type up to date here as well.
_PURPOSE_VALUES: tuple[str, ...] = ("PASSWORD_RESET", "LOGIN_2FA")

# The full member list, in declaration order, for the MySQL native ENUM
# column. Kept literal (not imported from the model) so the migration keeps
# meaning the same thing after later members are appended with their own
# migration.
_PURPOSE_MEMBERS: tuple[str, ...] = (
    "EMAIL_VERIFY",
    "WITHDRAWAL_2FA",
    "PASSWORD_RESET",
    "LOGIN_2FA",
)
_PURPOSE_TABLE = "emailverification"
_PURPOSE_COLUMN = "purpose"


def _has_column(table: str, column: str) -> bool:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if table not in inspector.get_table_names():
        return True  # nothing to alter
    return any(c["name"] == column for c in inspector.get_columns(table))


def _postgres_enum_exists(bind, type_name: str) -> bool:
    row = bind.execute(
        sa.text("SELECT 1 FROM pg_type WHERE typname = :name"), {"name": type_name}
    ).first()
    return row is not None


def _mysql_purpose_enum_missing_members(bind):
    """Return the reflected ENUM type of ``emailverification.purpose`` when it
    is a native MySQL ENUM that lacks any of ``_PURPOSE_MEMBERS``, else None.

    init-db'd MySQL databases get ``ENUM('EMAIL_VERIFY', ...)`` from SQLModel;
    migrated ones (h7i8j9k0l2) have VARCHAR(32) and are left alone."""
    inspector = sa.inspect(bind)
    if _PURPOSE_TABLE not in inspector.get_table_names():
        return None
    for col in inspector.get_columns(_PURPOSE_TABLE):
        if col["name"] != _PURPOSE_COLUMN:
            continue
        col_type = col["type"]
        current = tuple(getattr(col_type, "enums", None) or ())
        if not current:
            return None  # VARCHAR or something else: nothing to widen
        if all(member in current for member in _PURPOSE_MEMBERS):
            return None
        return col_type
    return None


def upgrade() -> None:
    if not _has_column(_TABLE, _COLUMN):
        op.add_column(
            _TABLE,
            sa.Column(_COLUMN, sa.Boolean(), nullable=False, server_default=sa.false()),
        )

    bind = op.get_bind()
    if bind.dialect.name == "postgresql" and _postgres_enum_exists(
        bind, "emailverificationpurpose"
    ):
        # ``ALTER TYPE ... ADD VALUE`` cannot run inside a transaction block on
        # older Postgres; see s8t9u0v1w2 for the same dance.
        with op.get_context().autocommit_block():
            for value in _PURPOSE_VALUES:
                op.execute(
                    "ALTER TYPE emailverificationpurpose "
                    f"ADD VALUE IF NOT EXISTS '{value}'"
                )
    elif bind.dialect.name == "mysql":
        existing = _mysql_purpose_enum_missing_members(bind)
        if existing is not None:
            # ``ALTER TABLE emailverification MODIFY purpose ENUM(...)``:
            # existing rows keep their value (MySQL matches by string), new
            # members are appended. Without this, inserting LOGIN_2FA into an
            # init-db'd MySQL database raises a DataError at the password step
            # of every 2FA login.
            op.alter_column(
                _PURPOSE_TABLE,
                _PURPOSE_COLUMN,
                type_=sa.Enum(*_PURPOSE_MEMBERS, name="emailverificationpurpose"),
                existing_type=existing,
                existing_nullable=False,
            )


def downgrade() -> None:
    # Postgres cannot drop an enum member without rebuilding the type, and
    # narrowing the MySQL ENUM would fail on any LOGIN_2FA row; the extra
    # member is inert once the column is gone and the code no longer writes
    # it, so only the column is removed.
    if _has_column(_TABLE, _COLUMN):
        bind = op.get_bind()
        inspector = sa.inspect(bind)
        if _TABLE in inspector.get_table_names():
            op.drop_column(_TABLE, _COLUMN)
