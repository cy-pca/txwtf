"""Adding force_password_change column to user table.

Revision ID: e4f5g6h7i8j9
Revises: d3e4f5g6h7i8
Create Date: 2026-02-08

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'e4f5g6h7i8j9'
down_revision: Union[str, None] = 'd3e4f5g6h7i8'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add force_password_change column to user table."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    try:
        columns = inspector.get_columns('user')
    except sa.exc.NoSuchTableError:
        columns = []

    if not any(col['name'] == 'force_password_change' for col in columns):
        op.add_column('user', sa.Column('force_password_change', sa.Boolean(), nullable=False, server_default='0'))


def downgrade() -> None:
    """Remove force_password_change column from user table."""
    op.drop_column('user', 'force_password_change')
