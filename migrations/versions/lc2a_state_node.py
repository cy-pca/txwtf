"""Settings on the state tree: the ``state_node`` and ``state_acl`` tables.

LC2 of docs/roadmap/LIBCVC_INTEGRATION.md (section 3). Settings move from
``globalsettings`` (a parent-linked tree of strings) and ``userpreference`` to
one path-keyed, typed table:

- ``state_node``: ``path`` (dotted; the key), ``value`` (text), ``type`` (str,
  int, float, bool, decimal, datetime, json), ``secret``, ``owner_id``, ``rev``
  (one more on every write), ``modified_time`` and ``modified_by``.
- ``state_acl``: ``prefix``, ``read_code``, ``write_code``: who may read and
  write the settings under a path prefix, as permission code names.

This revision makes the tables. The next (``lc2b``) fills them from the old
tables, which stay, read-only, for one release.

Guarded like the other table additions: fresh deployments get their schema
from SQLModel metadata (``txwtf init-db``), and the backend's start makes
missing tables too, so they may already exist.

Revision ID: lc2a
Revises: d21c1c
Create Date: 2026-12-10
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "lc2a"
down_revision: Union[str, None] = "d21c1c"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    if "state_node" not in tables:
        op.create_table(
            "state_node",
            sa.Column("path", sa.String(768), primary_key=True),
            sa.Column("value", sa.Text(), nullable=True),
            sa.Column("type", sa.String(16), nullable=False),
            sa.Column(
                "secret", sa.Boolean(), nullable=False, server_default=sa.false()
            ),
            sa.Column(
                "owner_id", sa.Integer(), sa.ForeignKey("user.id"), nullable=True
            ),
            sa.Column("rev", sa.BigInteger(), nullable=False, server_default="0"),
            sa.Column("modified_time", sa.DateTime(timezone=True), nullable=True),
            sa.Column("modified_by", sa.Integer(), nullable=True),
        )
    if "ix_state_node_owner_id" not in {
        i["name"] for i in sa.inspect(bind).get_indexes("state_node")
    }:
        op.create_index("ix_state_node_owner_id", "state_node", ["owner_id"])
    if "state_acl" not in tables:
        op.create_table(
            "state_acl",
            sa.Column("prefix", sa.String(768), primary_key=True),
            sa.Column("read_code", sa.String(512), nullable=True),
            sa.Column("write_code", sa.String(512), nullable=True),
        )


def downgrade() -> None:
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if "state_acl" in tables:
        op.drop_table("state_acl")
    if "state_node" in tables:
        # Its index goes with it (MySQL won't drop it first: the owner_id foreign
        # key needs it).
        op.drop_table("state_node")
