"""Adding user timezone column

Revision ID: b1c2d3e4f5g6
Revises: initial_baseline
Create Date: 2026-02-06 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b1c2d3e4f5g6'
down_revision: Union[str, None] = 'initial_baseline'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    existing_columns = {column['name'] for column in inspector.get_columns('user')}

    # Add timezone column to user table if it is missing
    if 'timezone' not in existing_columns:
        op.add_column('user', sa.Column('timezone', sa.String(64), nullable=True))

    # Add timezone_source column to user table (default is 'geoip') if it is missing
    if 'timezone_source' not in existing_columns:
        op.add_column(
            'user',
            sa.Column('timezone_source', sa.String(16), nullable=True, server_default='geoip'),
        )


def downgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    existing_columns = {column['name'] for column in inspector.get_columns('user')}

    # Remove timezone_source column from user table
    if 'timezone_source' in existing_columns:
        op.drop_column('user', 'timezone_source')

    # Remove timezone column from user table
    if 'timezone' in existing_columns:
        op.drop_column('user', 'timezone')
