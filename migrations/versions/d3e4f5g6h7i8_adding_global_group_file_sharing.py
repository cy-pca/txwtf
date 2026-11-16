"""Adding global and group file sharing columns to UserFile.

Revision ID: d3e4f5g6h7i8
Revises: c2d3e4f5g6h7
Create Date: 2026-02-08

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'd3e4f5g6h7i8'
down_revision: Union[str, None] = 'c2d3e4f5g6h7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add is_global and shared_with_group_id columns to userfile table."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    def column_exists(table: str, column: str) -> bool:
        try:
            return any(col['name'] == column for col in inspector.get_columns(table))
        except sa.exc.NoSuchTableError:
            return False

    def fk_exists(table: str, fk_name: str) -> bool:
        try:
            return any(fk['name'] == fk_name for fk in inspector.get_foreign_keys(table))
        except sa.exc.NoSuchTableError:
            return False

    if not column_exists('userfile', 'is_global'):
        op.add_column('userfile', sa.Column('is_global', sa.Boolean(), nullable=False, server_default='0'))
    op.create_index('ix_userfile_is_global', 'userfile', ['is_global'], unique=False, if_not_exists=True)

    if not column_exists('userfile', 'shared_with_group_id'):
        op.add_column('userfile', sa.Column('shared_with_group_id', sa.Integer(), nullable=True))
    op.create_index('ix_userfile_shared_with_group_id', 'userfile', ['shared_with_group_id'], unique=False, if_not_exists=True)
    if not fk_exists('userfile', 'fk_userfile_shared_with_group_id'):
        op.create_foreign_key(
            'fk_userfile_shared_with_group_id',
            'userfile', 'group',
            ['shared_with_group_id'], ['id'],
            ondelete='SET NULL'
        )


def downgrade() -> None:
    """Remove is_global and shared_with_group_id columns from userfile table."""
    op.drop_constraint('fk_userfile_shared_with_group_id', 'userfile', type_='foreignkey')
    op.drop_index('ix_userfile_shared_with_group_id', table_name='userfile')
    op.drop_column('userfile', 'shared_with_group_id')
    
    op.drop_index('ix_userfile_is_global', table_name='userfile')
    op.drop_column('userfile', 'is_global')
