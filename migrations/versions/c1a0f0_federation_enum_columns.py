"""Federation status and policy columns become the enum types the model uses.

The federation migrations (x4y5z6, k4l5m6, a7b8c9) created these columns as
strings, while the model maps them to PostgreSQL enum types, which is what a
database created from the model (init-db) has. On a database built by these
migrations every query that compares one of them failed:

    operator does not exist: character varying = federatedpeerstatus

(the federation sync job on tx.wtf, several times a minute). On PostgreSQL this
converts each column that is still a string to its enum type, creating the
type when it is missing. Stored values are enum names (``ACTIVE``); the old
lowercase server defaults (``pending``, ``push+pull``) are mapped too. SQLite
and MySQL compare these columns as strings already, so nothing changes there.

Revision ID: c1a0f0
Revises: c1a0ef
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c1a0f0"
down_revision: Union[str, None] = "c1a0ef"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# (table, column, enum type, ((name, value), ...), default name)
COLUMNS = (
    (
        "federated_peer",
        "status",
        "federatedpeerstatus",
        (
            ("PENDING", "pending"),
            ("ACTIVE", "active"),
            ("SUSPENDED", "suspended"),
            ("BLOCKED", "blocked"),
        ),
        "PENDING",
    ),
    (
        "federated_peer",
        "peering_policy",
        "federationpeeringpolicy",
        (
            ("PUSH_PULL", "push+pull"),
            ("PULL_ONLY", "pull-only"),
            ("SUSPENDED", "suspended"),
        ),
        "PUSH_PULL",
    ),
    (
        "federated_auth_provider",
        "group_policy",
        "federatedauthgrouppolicy",
        (("IGNORE", "ignore"), ("MAP", "map"), ("MIRROR", "mirror")),
        "IGNORE",
    ),
    (
        "federated_transfer",
        "status",
        "federatedtransferstatus",
        (
            ("PENDING", "pending"),
            ("SETTLED", "settled"),
            ("RECEIVED", "received"),
            ("FAILED", "failed"),
            ("REFUNDED", "refunded"),
        ),
        "PENDING",
    ),
)


def _column_type(bind, table: str, column: str):
    return bind.execute(
        sa.text(
            "SELECT data_type FROM information_schema.columns "
            "WHERE table_schema = current_schema() "
            "AND table_name = :t AND column_name = :c"
        ),
        {"t": table, "c": column},
    ).scalar()


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    for table, column, type_name, members, default in COLUMNS:
        if _column_type(bind, table, column) not in ("character varying", "text"):
            continue  # missing table, or already the enum type
        names = [name for name, _ in members]
        exists = bind.execute(
            sa.text("SELECT 1 FROM pg_type WHERE typname = :n"), {"n": type_name}
        ).scalar()
        if not exists:
            labels = ", ".join(f"'{n}'" for n in names)
            op.execute(f"CREATE TYPE {type_name} AS ENUM ({labels})")
        cases = " ".join(
            f"WHEN {column} IN ('{name}', '{value}') THEN '{name}'"
            for name, value in members
        )
        op.execute(f"ALTER TABLE {table} ALTER COLUMN {column} DROP DEFAULT")
        op.execute(
            f"ALTER TABLE {table} ALTER COLUMN {column} TYPE {type_name} "
            f"USING (CASE {cases} ELSE upper({column}) END)::{type_name}"
        )
        op.execute(
            f"ALTER TABLE {table} ALTER COLUMN {column} "
            f"SET DEFAULT '{default}'::{type_name}"
        )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    for table, column, type_name, _members, default in COLUMNS:
        if _column_type(bind, table, column) != "USER-DEFINED":
            continue
        length = 32 if table == "federated_peer" else 16
        op.execute(f"ALTER TABLE {table} ALTER COLUMN {column} DROP DEFAULT")
        op.execute(
            f"ALTER TABLE {table} ALTER COLUMN {column} "
            f"TYPE varchar({length}) USING {column}::text"
        )
        op.execute(
            f"ALTER TABLE {table} ALTER COLUMN {column} SET DEFAULT '{default}'"
        )
