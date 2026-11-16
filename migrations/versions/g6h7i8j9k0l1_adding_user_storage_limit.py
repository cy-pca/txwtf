"""adding_user_storage_limit

Revision ID: g6h7i8j9k0l1
Revises: f5g6h7i8j9k0
Create Date: 2026-02-10 03:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'g6h7i8j9k0l1'
down_revision: Union[str, None] = 'f5g6h7i8j9k0'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Add storage_limit column to user table (2GB default = 2147483648 bytes)
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    try:
        columns = inspector.get_columns('user')
    except sa.exc.NoSuchTableError:
        columns = []

    if not any(col['name'] == 'storage_limit' for col in columns):
        op.add_column('user', sa.Column('storage_limit', sa.BigInteger(), nullable=True, server_default='2147483648'))


def downgrade() -> None:
    op.drop_column('user', 'storage_limit')
