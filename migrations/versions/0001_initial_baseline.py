"""Initial baseline - represents existing database schema

This migration represents the existing database schema as created by SQLModel.metadata.create_all().
It serves as a baseline for all future migrations.

For existing databases: Run `alembic stamp initial_baseline` to mark as applied.
For new databases: This migration will create all tables.

Revision ID: initial_baseline
Revises: 
Create Date: 2026-02-06 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'initial_baseline'
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """
    This is a baseline migration representing the existing schema.
    
    For existing production databases that were created with SQLModel.metadata.create_all(),
    this migration should be stamped without running:
    
        alembic stamp initial_baseline
    
    For new databases, the application's init_db() function handles table creation,
    so this migration is also a no-op. After init_db runs:
    
        alembic stamp head
    
    This approach allows us to:
    1. Keep using init_db() for initial schema creation
    2. Use migrations for schema modifications going forward
    """
    pass


def downgrade() -> None:
    """
    Downgrading from initial baseline is not supported.
    This would require dropping all tables.
    """
    raise RuntimeError(
        "Cannot downgrade past initial baseline. "
        "If you need to reset the database, use reset_db() or drop the database manually."
    )
