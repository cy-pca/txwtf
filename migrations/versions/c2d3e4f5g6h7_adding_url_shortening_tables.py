"""Adding URL shortening tables

Revision ID: c2d3e4f5g6h7
Revises: b1c2d3e4f5g6
Create Date: 2026-02-06 01:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c2d3e4f5g6h7'
down_revision: Union[str, None] = 'b1c2d3e4f5g6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    if 'shortenedurl' not in existing_tables:
        op.create_table(
            'shortenedurl',
            sa.Column('id', sa.Integer(), nullable=False),
            sa.Column('short_code', sa.String(16), nullable=False),
            sa.Column('original_url', sa.String(4096), nullable=False),
            sa.Column('domain', sa.String(256), nullable=True),
            sa.Column('user_id', sa.Integer(), nullable=True),
            sa.Column('post_id', sa.Integer(), nullable=True),
            sa.Column('og_title', sa.String(512), nullable=True),
            sa.Column('og_description', sa.String(2048), nullable=True),
            sa.Column('og_image_url', sa.String(2048), nullable=True),
            sa.Column('og_site_name', sa.String(256), nullable=True),
            sa.Column('og_type', sa.String(64), nullable=True),
            sa.Column('metadata_fetched', sa.Boolean(), nullable=False, server_default='false'),
            sa.Column('metadata_fetch_error', sa.String(512), nullable=True),
            sa.Column('metadata_fetched_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('click_count', sa.Integer(), nullable=False, server_default='0'),
            sa.Column('enabled', sa.Boolean(), nullable=False, server_default='true'),
            sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
            sa.Column('last_clicked_at', sa.DateTime(timezone=True), nullable=True),
            sa.ForeignKeyConstraint(['user_id'], ['user.id']),
            sa.ForeignKeyConstraint(['post_id'], ['post.id']),
            sa.PrimaryKeyConstraint('id')
        )
    op.create_index('ix_shortenedurl_short_code', 'shortenedurl', ['short_code'], unique=True, if_not_exists=True)
    op.create_index('ix_shortenedurl_user_id', 'shortenedurl', ['user_id'], if_not_exists=True)
    op.create_index('ix_shortenedurl_post_id', 'shortenedurl', ['post_id'], if_not_exists=True)
    op.create_index('ix_shortenedurl_domain', 'shortenedurl', ['domain'], if_not_exists=True)

    if 'linkclick' not in existing_tables:
        op.create_table(
            'linkclick',
            sa.Column('id', sa.Integer(), nullable=False),
            sa.Column('shortened_url_id', sa.Integer(), nullable=False),
            sa.Column('user_id', sa.Integer(), nullable=True),
            sa.Column('referrer', sa.String(2048), nullable=True),
            sa.Column('user_agent', sa.String(1024), nullable=True),
            sa.Column('remote_addr', sa.String(64), nullable=True),
            sa.Column('country_code', sa.String(2), nullable=True),
            sa.Column('clicked_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
            sa.ForeignKeyConstraint(['shortened_url_id'], ['shortenedurl.id']),
            sa.ForeignKeyConstraint(['user_id'], ['user.id']),
            sa.PrimaryKeyConstraint('id')
        )
    op.create_index('ix_linkclick_shortened_url_id', 'linkclick', ['shortened_url_id'], if_not_exists=True)
    op.create_index('ix_linkclick_user_id', 'linkclick', ['user_id'], if_not_exists=True)

    if 'postlink' not in existing_tables:
        op.create_table(
            'postlink',
            sa.Column('id', sa.Integer(), nullable=False),
            sa.Column('post_id', sa.Integer(), nullable=False),
            sa.Column('shortened_url_id', sa.Integer(), nullable=False),
            sa.Column('position', sa.Integer(), nullable=False, server_default='0'),
            sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
            sa.ForeignKeyConstraint(['post_id'], ['post.id']),
            sa.ForeignKeyConstraint(['shortened_url_id'], ['shortenedurl.id']),
            sa.PrimaryKeyConstraint('id'),
            sa.UniqueConstraint('post_id', 'shortened_url_id', name='uix_post_link')
        )
    op.create_index('ix_postlink_post_id', 'postlink', ['post_id'], if_not_exists=True)
    op.create_index('ix_postlink_shortened_url_id', 'postlink', ['shortened_url_id'], if_not_exists=True)


def downgrade() -> None:
    op.drop_table('postlink')
    op.drop_table('linkclick')
    op.drop_table('shortenedurl')
