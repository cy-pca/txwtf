"""adding_profile_bg_fields

Revision ID: f5g6h7i8j9k0
Revises: e4f5g6h7i8j9, a335fa1d1ae0
Create Date: 2026-02-10 12:00:00.000000

This is a merge migration that also adds profile background fields.

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f5g6h7i8j9k0'
down_revision: Union[str, tuple[str, ...], None] = ('e4f5g6h7i8j9', 'a335fa1d1ae0')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    def column_exists(name: str) -> bool:
        try:
            return any(col['name'] == name for col in inspector.get_columns('user'))
        except sa.exc.NoSuchTableError:
            return False

    def fk_exists() -> bool:
        try:
            for fk in inspector.get_foreign_keys('user'):
                if fk.get('constrained_columns') == ['profile_bg_file_id'] and fk.get('referred_table') == 'userfile':
                    return True
        except sa.exc.NoSuchTableError:
            return False
        return False

    if not column_exists('profile_bg_url'):
        op.add_column('user', sa.Column('profile_bg_url', sa.String(length=1024), nullable=True))

    if not column_exists('profile_bg_file_id'):
        op.add_column('user', sa.Column('profile_bg_file_id', sa.Integer(), nullable=True))
    op.create_index(op.f('ix_user_profile_bg_file_id'), 'user', ['profile_bg_file_id'], unique=False, if_not_exists=True)
    if not fk_exists():
        op.create_foreign_key('fk_user_profile_bg_file_id', 'user', 'userfile', ['profile_bg_file_id'], ['id'])


def downgrade() -> None:
    op.drop_constraint(None, 'user', type_='foreignkey')
    op.drop_index(op.f('ix_user_profile_bg_file_id'), table_name='user')
    op.drop_column('user', 'profile_bg_file_id')
    op.drop_column('user', 'profile_bg_url')
