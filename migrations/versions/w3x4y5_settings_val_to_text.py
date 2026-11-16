"""Convert globalsettings.val from VARCHAR(256) to TEXT.

The comma-joined list of managed mail domains exceeds 256 characters
when many domains are configured, causing a silent truncation / DB error
on save.  Switching to TEXT removes the length limit.

Revision ID: w3x4y5
Revises: v2w3x4
Create Date: 2026-06-14
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "w3x4y5"
down_revision: Union[str, None] = "v2w3x4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("globalsettings") as batch_op:
        batch_op.alter_column(
            "val",
            existing_type=sa.String(length=256),
            type_=sa.Text(),
            existing_nullable=True,
        )


def downgrade() -> None:
    with op.batch_alter_table("globalsettings") as batch_op:
        batch_op.alter_column(
            "val",
            existing_type=sa.Text(),
            type_=sa.String(length=256),
            existing_nullable=True,
        )
